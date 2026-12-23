"""Host step for one original, approved target. No scheduler, CLI or automatic retries."""
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
from decimal import Decimal
import hashlib
import logging
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic_ns

from shared import db, direct_chain, direct_clips, media, media_errors, direct_archive, direct_execution as execution
from shared.credit_ledger import Receipt
from shared.direct_local import admitted_step, finish_receipt, run_local, run_sql
from shared.direct_media import DirectMediaAdapter
from shared.direct_media_http import HTTPS
from shared.direct_outputs import CollectionError, collect_output
from shared.direct_plan import Plan
from shared.errors import Failure, OperationError
from shared.error_diagnostics import exception_details, report
from shared.media_reconciliation import reconcile
from shared.transfers import remaining


@dataclass(frozen=True, slots=True, repr=False)
class Step:
    attempt: execution.Attempt | None
    receipt: Receipt | None
    reconciliation: str | None = None


def _invalid():
    return OperationError(Failure('generation_reconfirmation_required', '生成方案或报价已变更',
                                  'authorization', '请核对原订单和生成方案，重新确认后再提交'))


def _progress(transaction, e, stage):
    job = dict(id=e.job_id, conversation_id=e.conversation_id, lease=e.lease)
    media.progress(job, stage, item_id=e.target, transaction=transaction)


def _directory(stack, root, prefix):
    return Path(stack.enter_context(TemporaryDirectory(dir=root, prefix=prefix)))


def _log(e, incident):
    try:
        incident.log()
    except Exception as exc:
        # A diagnostic sink is not part of the original receipt transaction.
        report('media.direct.diagnostic_failed', level=logging.ERROR, job_id=e.job_id,
               request_key=e.request, reference=incident.reference, **exception_details(exc))


def _collection_incident(prior, operation, error):
    if isinstance(error, CollectionError):
        issue, status = error.issue, error.http_status
    else:
        issue = error.issue if isinstance(error, direct_archive.ArchiveError) else (
            'timeout' if isinstance(error, TimeoutError) else 'storage')
        status = None
    return media_errors.collection(prior.scope, operation, issue, status)


async def _collection_failure(transaction, e, prior, operation, error):
    def save(incident):
        _log(e, incident)
        with transaction() as cur:
            return execution.note_collection(cur, e, prior, incident)

    try:
        incident = _collection_incident(prior, operation, error)
        retry = await run_sql(save, incident)
        if isinstance(error, CollectionError):
            error.validation_retry = retry
    except Exception as exc:
        report('media.direct.collection_diagnostic_failed', level=logging.ERROR, job_id=e.job_id,
               request_key=e.request, **exception_details(exc))


async def _save(transaction, store, root, deadline, e, prior, result):
    ref = None
    if result.incident:
        _log(e, result.incident)
    if result.state == 'succeeded':
        stack = ExitStack()
        try:
            folder = await run_local(_directory, stack, root, 'direct-receipt-')
            ref = await direct_archive.async_archive_result(store, folder, prior.scope, result, deadline=deadline)
        except Exception as exc:
            # Commit the upstream fact, usage and archive failure together. A
            # takeover may query an accepted task, never repeat the creation.
            incident = _collection_incident(prior, 'receipt_archive', exc)
            _log(e, incident)
            completed = replace(result, state='completed', artifact=None, incident=incident)
            await run_sql(_observe, transaction, e, prior, completed, None)
            raise
        finally:
            await run_local(stack.close)
    return await run_sql(_observe, transaction, e, prior, result, ref)


def _observe(transaction, e, prior, result, ref):
    try:
        with transaction() as cur:
            observed = execution.observe(cur, e, result, result_ref=ref)
    except Exception as exc:
        report('media.direct.receipt_unconfirmed', level=logging.ERROR, job_id=e.job_id, request_key=e.request,
               attempt=prior.scope.attempt, route=e.route.ref.route_id, error_phase='reconciliation',
               error_code='direct_receipt_unconfirmed', state=result.state, duration_ms=result.elapsed_ms,
               operation='submit' if prior.fresh else 'query' if prior.accepted else 'lookup_submission',
               usage=dict(result.usage), **exception_details(exc))
        raise
    wire = {}
    if prior.fresh and result.body_sha256:
        wire.update(body_sha256=result.body_sha256, body_bytes=result.body_bytes)
    if result.accepted:
        wire['upstream_id_sha256'] = hashlib.sha256(result.accepted.provider_task_id.encode()).hexdigest()
    report('media.direct.observed', job_id=e.job_id, request_key=e.request,
           attempt=prior.scope.attempt, route=e.route.ref.route_id,
           operation='submit' if prior.fresh else 'query' if prior.accepted else 'lookup_submission',
           state=observed.state, duration_ms=result.elapsed_ms, usage=dict(result.usage), **wire)
    stage = {'accepted': 'provider_accepted', 'unknown': 'provider_unconfirmed',
             'completed': 'artifact_pending', 'rejected': 'provider_rejected',
             'failed': 'provider_failed', 'cancelled': 'provider_cancelled'}.get(observed.state)
    if observed.state == 'accepted' and result.state == 'pending':
        stage = 'provider_status_unavailable' if result.issue else 'provider_waiting'
    if stage:
        try:
            _progress(transaction, e, stage)
        except db.LeaseLost:
            # Original facts survive takeover. Only a live owner can display a stage.
            pass
    notice = Receipt(reason='cannot_cancel') if prior.cancel_requested and prior.accepted else None
    return Step(observed, notice)


def _missing_original(transaction, e, prior, finalize):
    # A synchronous completion has no status endpoint. Recheck the durable
    # facts under the lease before deciding that no recovery source remains.
    with transaction() as cur:
        execution._job(cur, e)
        original = execution._original(cur, e)
        if not original:
            raise _invalid()
        row, link = original
        if (e.route.reconciliation.execution_mode != 'sync' or row['state'] != 'completed'
                or row['task_id'] or prior.scope != execution._scope(e, row['pk_id'])
                or link['result_ref'] is not None or link['delivery_digest'] is not None):
            raise _invalid()
        receipt = execution.settle(cur, e, evidence='missing.' + e.request, undeliverable=True)
        if receipt.posted:
            finalize(cur, e, receipt, None)
    return Step(prior, receipt)


def _publish(transaction, e, compiled, prior, finalize, output, ref):
    delivery = execution.Delivery(prior.result_ref, output.sha256, compiled.item.quantity)
    with transaction() as cur:
        receipt = execution.settle(cur, e, evidence='publish.' + output.sha256, deliver=delivery)
        if receipt.posted:
            finalize(cur, e, receipt, ref if receipt.can_publish else None, output.content_type)
    return Step(prior, receipt)


def _prepare(e, plan, authority, registry, deadline, finalize, transaction, recovery_only, compiled):
    remaining(deadline)
    if (compiled.quote != e.approved.quote or (plan.owner_id, plan.conversation_id, plan.target)
            != (e.owner_id, e.conversation_id, e.target)):
        raise _invalid()

    def authorize(cur, original):
        from shared import direct_channel
        if plan.intent.mode == direct_chain.MODE:
            parent = plan.reference
            if type(parent) is not direct_chain.Parent or parent.loaded is None:
                raise _invalid()
            direct_chain.source(cur, original, parent.identity(), expected=parent.loaded.identity())
        choice, current = authority(cur, original)
        offers = direct_channel.current()
        if offers is not None:
            offer = offers.resolve(e.route.adapter.role, e.route.model, e.route.provider)
            if (offer.route != e.route or offer.ttl_seconds != plan.ttl_seconds
                    or offer.policy_for(plan.intent, reference_images=direct_clips.image_count(plan.intent)) != plan.policy):
                raise _invalid()
        if current != compiled.quote:
            raise _invalid()
        return registry.authorize_submission(choice, approved=e.approved, scope_digest=current.scope_digest,
                                             quote_digest=current.quote_digest, video_policy_key=current.video_policy_key)

    def check_terms(run_id, row):
        item = compiled.item
        if (run_id != plan.run_id or row['amount_units'] != compiled.units
                or row['quantity'] != item.quantity or row['reference_images'] != item.reference_images
                or any(row[k] != Decimal(getattr(item.policy, k))
                       for k in ('unit_weight', 'reference_weight', 'minimum'))):
            raise _invalid()

    try:
        with transaction() as cur:
            prior = execution.intent(cur, e, authorize=authorize, recovery_only=recovery_only,
                                     check_terms=check_terms)
            if prior and prior.fresh:
                if plan.intent.mode == direct_chain.MODE:
                    direct_chain.bind(cur, e, plan.reference)
                stage = ('provider_waiting_response' if e.route.reconciliation.execution_mode == 'sync'
                         else 'provider_submitting')
                _progress(lambda: nullcontext(cur), e, stage)
            elif prior and prior.state == 'unknown' and not prior.settlement_due:
                _progress(lambda: nullcontext(cur), e, 'provider_unconfirmed')
            remaining(deadline)
    except OperationError as exc:
        if exc.failure.code == 'direct_input_policy':
            with transaction() as cur:
                decision = execution.settle(cur, e, evidence='direct_input_policy.' + e.request,
                                            undeliverable=True)
                if decision.posted:
                    finalize(cur, e, decision, None)
            return compiled, Step(None, decision)
        if exc.failure.code not in ('direct_cancelled', 'direct_hold_closed'):
            raise
        # A late hold check can fail after inserting the intent. Roll it
        # back before settling against the actual committed evidence.
        prior = None
    if prior is None or prior.settlement_due:
        with transaction() as cur:
            decision = execution.settle(cur, e, evidence='decision.' + e.request)
            if decision.posted:
                finalize(cur, e, decision, None)
        return compiled, Step(prior, decision)

    return compiled, Step(prior, None)


class SendFenced(db.LeaseLost):
    """Stop the step. A committed intent never recovers send permission."""


def _check_send(prior, check_lease):
    lost = None
    try:
        if check_lease is not None:
            check_lease()
        if type(prior.lease_until_ns) is not int or type(prior.hold_until_ns) is not int:
            reason = 'missing_send_limits'
        else:
            cutoff = min(prior.lease_until_ns, prior.hold_until_ns)
            if monotonic_ns() < cutoff:
                return
            reason = 'hold_limit' if cutoff == prior.hold_until_ns else 'lease_limit'
    except db.LeaseLost as exc:
        reason, lost = 'renewal_lost', exc
    scope = prior.scope
    report('media.direct.submit_fenced', level=logging.WARNING, job_id=scope.job, target=scope.item,
           request_key=scope.request, attempt=scope.attempt, operation='submit', actual_bytes=0,
           error_code='direct_send_fenced', error_phase='submission', side_effect_state='none',
           reason=reason, **(exception_details(lost) if lost else {}))
    raise SendFenced() from lost


async def _advance(e, plan: Plan, *, authority, registry, transport, store, root, deadline, allowed_hosts,
                   finalize, transaction=db.tx, recovery_only=False, recovered=None, check_lease=None):
    """Advance one step under host admission and a bounded transport.

    authority(cur,e) reloads selection and validated scope under parent locks.
    finalize(cur,e,receipt,ref,content_type) writes the authorized reference and event in
    this transaction or raises. A release always supplies None. No remote IO
    in callbacks. A fresh invocation must reconstruct original trusted facts.
    """
    if type(deadline) not in (float, int) or not isfinite(deadline):
        raise ValueError('invalid generation deadline')
    if isinstance(transport, HTTPS) and (transport.route != e.route or transport.deadline > deadline):
        raise _invalid()
    remaining(deadline)
    if recovered is not None and not recovery_only:
        raise _invalid()
    compiled = recovered or await run_local(plan.compile)
    compiled, step = await run_sql(_prepare, e, plan, authority, registry, deadline,
                                   finalize, transaction, recovery_only, compiled)
    prior = step.attempt
    if step.receipt is not None:
        return step
    remaining(deadline)
    adapter = DirectMediaAdapter(e.route, prior.scope)
    if prior.fresh:
        if recovered is not None:
            raise _invalid()

        def before_post():
            _check_send(prior, check_lease)

        before_post()
        if isinstance(transport, HTTPS):
            transport = replace(transport, submission_trace=prior.submission_trace, before_post=before_post)
        if plan.intent.mode == direct_chain.MODE:
            result = await adapter.submit(compiled.intent, transport, clips=(plan.reference.loaded.data,))
        elif type(plan.reference) is tuple:
            result = await adapter.submit(compiled.intent, transport, clips=tuple(clip.data for clip in plan.reference))
        else:
            result = await adapter.submit(compiled.intent, transport)
    elif prior.state == 'completed' and prior.result_ref:
        # Keep ownership outside the cancellable await. run_local drains its
        # worker before propagating cancellation, including during creation.
        operation = 'prepare'

        def before_verify():
            nonlocal operation
            operation = 'verify'
            _progress(transaction, e, 'artifact_verifying')

        stack = ExitStack()
        try:
            directory = await run_local(_directory, stack, root, 'direct-collect-')
            operation = 'receipt_restore'
            result = await direct_archive.async_restore_result(store, directory, prior, deadline=deadline)
            operation = 'prepare'
            if isinstance(result.artifact, str):
                operation = 'download'
                await run_sql(_progress, transaction, e, 'artifact_downloading')
            output = await collect_output(
                adapter, compiled.intent, result, directory, allowed_hosts=allowed_hosts, deadline=deadline,
                before_verify=before_verify,
                recovered_edit=recovered is not None and compiled.item.reference_images == 1,
            )
            await run_sql(_progress, transaction, e, 'publishing')
            operation = 'output_archive'
            ref = await direct_archive.async_archive_output(store, output, deadline=deadline)
        except (OperationError, OSError) as exc:
            if (not isinstance(exc, OperationError) or isinstance(exc, CollectionError)
                    or exc.failure.code == 'artifact_collection_failed'):
                await _collection_failure(transaction, e, prior, operation, exc)
            raise
        finally:
            await run_local(stack.close)
        return await run_sql(_publish, transaction, e, compiled, prior, finalize, output, ref)
    elif prior.state == 'completed' and not prior.accepted and e.route.reconciliation.execution_mode == 'sync':
        return await run_sql(_missing_original, transaction, e, prior, finalize)
    elif prior.state == 'unknown' or prior.accepted and prior.state in ('accepted', 'completed'):
        finding = await reconcile(registry, e, prior,
                                  operation='query_task' if prior.accepted else 'lookup_submission',
                                  transport=transport, deadline=deadline, prompt=compiled.intent.prompt,
                                  enable_audio=compiled.intent.enable_audio, duration_sec=compiled.intent.duration_sec)
        if finding.result is None:
            return Step(prior, None, finding.status)
        result = finding.result
    else:
        return Step(prior, None)
    return await finish_receipt(_save, transaction, store, root, deadline, e, prior, result)


advance = admitted_step(_advance)


def _input_source(e, selector):
    """Only a new authorized intent needs the original asset. Never fetch while locked."""
    from shared import direct_references
    with db.tx() as cur:
        job = execution._job(cur, e)
        terms = execution._approval(cur, e, job)
        if execution._original(cur, e):
            return None
        if job['cancel_requested'] is not None:
            raise OperationError(Failure('direct_cancelled','已停止提交','submission'))
        if direct_chain.symbolic(selector):
            scope, assets = direct_chain.source(cur,e,selector)
        else:
            scope, assets = direct_references.verify(cur,e.owner_id,e.conversation_id,{e.target:selector})
        item = execution._hold(cur,e,terms)
        if item['state'] != 'frozen' or execution._clock(cur,job) >= item['deadline_us']:
            raise OperationError(Failure('direct_hold_closed','本次积分冻结已失效','authorization'))
        return scope,assets


def _without_submission(e, code):
    with db.tx() as cur:
        job = execution._job(cur,e)
        if execution._original(cur,e):
            raise _invalid()
        receipt = execution.settle(cur,e,evidence=code + '.' + e.request,
                                   undeliverable=job['cancel_requested'] is None)
        return Step(None,receipt)


@admitted_step
async def advance_original(e, snapshot, *, authority, store, deadline, **resources):
    """Reconstruct one approved target. Only host-selected asset IDs are accepted."""
    from shared import direct_references, direct_snapshot, reference_formats, direct_gesture
    key = dict(expected_quote_digest=e.batch_digest,target=e.target)
    plan, compiled = await run_local(direct_snapshot.recover_one, snapshot, **key)
    if compiled.quote != e.approved.quote:
        raise _invalid()
    if not compiled.item.reference_images and not direct_clips.kinds(compiled.intent):
        return await _advance(e,plan,authority=authority,store=store,deadline=deadline,**resources)
    selectors = await run_local(direct_snapshot.reference_identities, snapshot, expected_quote_digest=e.batch_digest)
    selector = selectors[e.target]

    def authorized(cur, original):
        direct_references.verify(cur,e.owner_id,e.conversation_id,{e.target:selector})
        return authority(cur,original)

    try:
        source = await run_sql(_input_source,e,selector)
        if source is None:
            # Existing committed intent. Metadata can verify outputs, never authorize a POST.
            return await _advance(e,plan,authority=authority,store=store,deadline=deadline,
                                  recovered=compiled,recovery_only=True,**resources)
        scope,bound = source
        await run_sql(_progress,db.tx,e,'processing_inputs')
        if direct_chain.symbolic(selector):
            loaded = await scope.async_load(bound, store=store, deadline=deadline, max_bytes=direct_chain.LIMIT,
                                            expected_sha256=bound.identity()['sha256'])
            parent = direct_chain.Parent(selector['target'], loaded)
            try:
                restored = await run_local(direct_snapshot.decode_one,snapshot,reference=parent,**key)
            except ValueError:
                raise direct_references.changed() from None
            return await _advance(e, restored, authority=authority, store=store, deadline=deadline, **resources)
        loaded = []
        for ref in direct_references.parts(selector):
            if 'continuation' in ref:
                from shared import direct_tail
                loaded.append(await direct_tail.load(scope, bound[ref['asset_id']], direct_tail.validate(ref, e.target),
                                                     store=store, deadline=deadline, expected=ref))
                continue
            kind = 'design' if compiled.intent.mode == 'design_to_video' else ref['kind']
            derived = 'original' in ref
            if derived and (kind == 'design' or compiled.intent.mode == direct_gesture.MODE):
                raise direct_references.changed()
            clip = await scope.async_load(
                bound[ref['asset_id']], store=store, deadline=deadline, normalize=derived,
                max_bytes=reference_formats.source_limit(kind) if derived else direct_clips.LIMITS[kind],
                expected_sha256=ref.get('original',ref)['sha256'],
                clip_route=direct_clips.decoder(e.route.ref.route_id, compiled.intent) if type(selector) is list else None)
            if clip.identity() != ref:
                raise direct_references.changed()
            loaded.append(clip)
        reference = tuple(loaded) if type(selector) is list else loaded[0]
        restored = await run_local(direct_snapshot.decode_one,snapshot,reference=reference,**key)
        return await _advance(e,restored,authority=authorized,store=store,deadline=deadline,**resources)
    except OperationError as error:
        code = error.failure.code
        if code not in ('direct_cancelled','direct_hold_closed') and not code.startswith('direct_input_'):
            raise
        if code in ('direct_input_busy','direct_input_read','direct_input_timeout'):
            raise
        step = await run_sql(_without_submission,e,code)
        report('media.direct.input_closed',job_id=e.job_id,error_code=code,target=e.target,
               request_key=e.request, **exception_details(error))
        return step

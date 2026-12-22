"""Consume one leased direct job step. SQL and file operations stay off the I/O loop."""
import asyncio
from functools import partial
import logging
import time

from shared import (agent_settings, credit_ledger, db, direct_chain, direct_execution, direct_snapshot,
                    generation_scope, materials, media, media_errors, media_queue, telemetry)
from shared.direct_local import CapacityBusy, run_sql
from shared.direct_outputs import CollectionError
from shared.direct_takes import asset_id as _asset_id
from shared.errors import Failure, OperationError
from shared.error_diagnostics import exception_details, report
from shared.media_routes import RouteChoice
from shared.runtime_config import value
from direct_generation import SendFenced, advance_original
import direct_publication as publication


def _batch(job, args):
    batch = direct_snapshot.batch_manifest(args['_direct_snapshot'],expected_quote_digest=args['quote_digest'])
    if (args['_direct_order'] != 'direct.' + args['approval_id'] or batch.targets != tuple(args['shot_ids'])
            or (job['owner_id'],job['conversation_id'],job['run_id'],job['generation_domain']) !=
               (batch.owner_id,batch.conversation_id,batch.run_id,batch.domain)):
        raise credit_ledger.LedgerError()
    return batch


def _execution(job, args, batch, target):
    return batch.execution(target, approval_id=args['approval_id'], job_id=job['id'],
                           order_key=args['_direct_order'], lease=job['lease'])


def _authority(cur, execution, *, frozen):
    # Called only on fresh intent, after direct_execution locked the original parent and approval.
    e = execution
    cur.execute('SELECT run_id,scope FROM approvals WHERE id=%s AND conversation_id=%s '
                'AND consumed_job_id=%s AND is_deleted=0',(e.approved.approval_id,e.conversation_id,e.job_id))
    original = cur.fetchone()
    scope = db.decode(original['scope'])
    generation_scope.require_current(cur,e.conversation_id,original['run_id'],scope)
    role = e.route.adapter.role
    settings = agent_settings.resolve(cur,dict(id=e.conversation_id,owner_id=e.owner_id),role)
    if (settings != scope.get('generation_settings') or settings != frozen or settings['model'] != e.route.model
            or settings.get('provider', e.route.provider) != e.route.provider):
        raise OperationError(Failure('generation_reconfirmation_required','生成方案已变更','authorization',
                                     '请按新方案重新确认'))
    return RouteChoice(role=role,selection_revision=settings['selection_revision'],explicit=e.route.ref),e.approved.quote


def _asset(cur, execution, ref, mime):
    ext = {'image/png':'png','image/jpeg':'jpg','video/mp4':'mp4'}[mime]
    aid = _asset_id(execution.job_id, execution.target)
    name = f'{aid}-{execution.target}.{ext}'
    cur.execute('INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES (%s,%s,%s,%s,%s)',
                (aid, execution.conversation_id, name, mime, db.encode(ref)))
    from contextlib import nullcontext
    media.progress(dict(id=execution.job_id, lease=execution.lease, conversation_id=execution.conversation_id),
                   'publishing',item_id=execution.target,message='已交付并完成结算',
                   transaction=lambda:nullcontext(cur),delivery_receipt=True)


def _finalize(cur, execution, receipt, ref, content_type=None):
    if ref is not None:
        if not receipt.can_publish:
            raise credit_ledger.LedgerError()
        _asset(cur,execution,ref,content_type)


def _rows(cur, job, args):
    cur.execute("""SELECT target,state,decision_key FROM credit_order_items FORCE INDEX(uk_credit_target)
                   WHERE owner_id=%s AND order_key=%s AND is_deleted=0 ORDER BY target LIMIT %s""",
                (job['owner_id'],args['_direct_order'],credit_ledger.MAX_ITEMS+1))
    items = list(cur.fetchall())
    if not items or [i['target'] for i in items] != args['shot_ids']:
        raise credit_ledger.LedgerError()
    return items


def _asset_rows(cur, job, settled):
    if not settled:
        return {}
    ids = [_asset_id(job['id'], target) for target in settled]
    marks = ','.join(['%s']*len(ids))
    cur.execute(f"""SELECT id,name,media_type,object_ref FROM assets FORCE INDEX(uk_asset_id)
                    WHERE conversation_id=%s AND is_deleted=0 AND JSON_STORAGE_SIZE(object_ref)<=16384
                    AND id IN ({marks}) LIMIT %s""", (job['conversation_id'],*ids,len(ids)))
    rows = {row['id']:row for row in cur.fetchall()}
    if set(rows) != set(ids):
        raise credit_ledger.LedgerError()
    return {target:dict(rows[aid],object_ref=db.decode(rows[aid]['object_ref']))
            for target,aid in zip(settled,ids,strict=True)}


_DIAGNOSTICS = 8
_AGENT_BYTES = 16 * 1024
_INPUT_FAILURES = frozenset('direct_input_' + kind for kind in (
    'parent', 'missing', 'changed', 'invalid', 'size', 'denied', 'format', 'decode', 'policy'))


def _agent_records(records, incomplete):
    """Keep the primary cause at the established top level and mark omitted evidence."""
    if not records:
        return dict(incomplete=True, allow_resubmit=False) if incomplete else None
    primary = dict(records[0])
    if len(db.encode(primary).encode()) > _AGENT_BYTES - 64:
        primary['causes'] = primary['causes'][:1]
        incomplete = True
    extra = []
    for record in records[1:_DIAGNOSTICS]:
        candidate = dict(primary, additional=extra + [record], incomplete=True)
        if len(db.encode(candidate).encode()) <= _AGENT_BYTES:
            extra.append(record)
        else:
            incomplete = True
    if extra:
        primary['additional'] = extra
    if incomplete or len(records) > _DIAGNOSTICS:
        primary['incomplete'] = True
    return primary


def _incidents(meta, scope):
    # The local delivery step never overwrites a provider receipt. Verify each
    # independent source and keep at most one copy of an identical reference.
    collection = meta.get('collection') or {}
    count = collection.get('count', 0)
    if type(count) is not int or not 0 <= count <= 10**6:
        raise ValueError('invalid collection count')
    seen, records = set(), []
    incomplete = count > 2
    for local, source in ((True, collection.get('first')), (False, meta.get('latest')),
                          (False, meta.get('first')), (True, collection.get('latest'))):
        if source is None:
            continue
        try:
            incident = media_errors.restore(source, scope)
            if local != bool(incident.collection_issue) or (local and not count):
                raise ValueError('diagnostic source mismatch')
        except (KeyError, TypeError, ValueError, PermissionError) as exc:
            report('media.direct.diagnostic_unavailable', level=logging.ERROR, job_id=scope.job,
                   request_key=scope.request, **exception_details(exc))
            incomplete = True
            continue
        if incident.reference in seen:
            continue
        seen.add(incident.reference)
        detail = incident.for_agent(scope)['untrusted_diagnostic']
        if incident.collection_issue:
            detail['collection_count'] = count
        records.append((incident, detail))
    return records, incomplete


_UNDELIVERED = {
    'unsent': ('本项未提交生成请求', 'none'),
    'unknown': ('本项是否已受理尚未确认', 'unknown'),
    'accepted': ('本项已受理，最终结果尚未确认', 'accepted'),
    'completed': ('本项生成已完成，但未能交付', 'completed'),
    'failed': ('本项已受理，生成失败', 'accepted'),
    'rejected': ('本项生成请求未受理', 'none'),
    'cancelled': ('本项已确认取消', 'accepted'),
}


def _released_facts(cur, job, batch, released):
    """The parent lock fences submission/observation. Read one bounded page, no diagnostic bodies."""
    keys = {direct_execution.request_key(job['id'], target): target for target in released}
    marks = ','.join(['%s'] * len(keys))
    cur.execute(f"""SELECT pk_id,conversation_id,media_kind,item_id,request_key,state,
                          task_id IS NOT NULL AS accepted, receipt->>'$.direct' AS marker,
                          LEFT(receipt->>'$.late_reconciliation.status',16) AS late_state
                   FROM provider_attempts FORCE INDEX(uk_provider_request)
                   WHERE job_id=%s AND request_key IN ({marks}) ORDER BY request_key LIMIT %s""",
                (job['id'], *keys, len(keys) + 1))
    facts = {}
    for row in cur.fetchall():
        target = row['item_id']
        if (target in facts or keys.get(row['request_key']) != target or row['marker'] != '1'
                or row['conversation_id'] != job['conversation_id'] or row['media_kind'] != batch.domain):
            raise credit_ledger.LedgerError()
        state = row['state']
        if state == 'expired_unknown':
            state = row['late_state'] or ('accepted' if row['accepted'] else 'unknown')
        if state == 'submitting':
            state = 'unknown'
        if state not in _UNDELIVERED or state == 'unsent':
            raise credit_ledger.LedgerError()
        facts[target] = (state, row['pk_id'])
    return facts


def _unconfirmed(cur, job, batch, released, releases, pending, fallback):
    facts = _released_facts(cur, job, batch, released)
    # One unresolved sibling makes a new batch unsafe. Diagnostic pages are
    # bounded independently, so absence of a timeout is not a final receipt.
    selected = public = candidate = None
    for state, outcome in (('unknown', 'unknown'), ('accepted', 'pending')):
        for target in released:
            actual, attempt = facts.get(target, (None, None))
            if actual != state:
                continue
            candidate = candidate or target
            incident, detail = pending.get(target, (None, None))
            if incident and incident.outcome == outcome and incident.scope.attempt == str(attempt):
                public, selected, candidate = incident.public(), detail, target
                break
        if candidate is not None:
            break
    if candidate is None:
        if fallback is not None:
            return fallback, None
        candidate = next((target for target in released if target in facts), released[0])
    elif len(released) > 1 and selected is None:
        action = 'reconcile_original' if state == 'unknown' else 'query_original'
        selected = dict(phase='delivery', target=candidate, side_effect_state=state,
                        action=action, allow_resubmit=False)
    if public is None:
        state = facts[candidate][0] if candidate in facts else 'unsent'
        message, effect = _UNDELIVERED[state]
        public = Failure('direct_delivery_unavailable', message, 'delivery',
                         '请查看原任务的交付与积分记录，避免重复提交', False, effect).public(job['id'])
    else:
        public['guidance'] = '请保留排查编号并核对原任务，避免重复提交'
    if any(r['target'] == candidate and r['reason'] == 'expired' for r in releases):
        public['message'] += '，本项冻结已到期'
    public['message'] += '，未交付项已解冻'
    return public, selected


def _failure(cur, job, args, batch, released, releases):
    marks = ','.join(['%s'] * len(released))
    cur.execute(f"""SELECT target,attempt_id,
                   CASE WHEN JSON_STORAGE_SIZE(diagnostics)<=131072 THEN JSON_OBJECT(
                       'first',diagnostics->'$.first','latest',diagnostics->'$.latest',
                       'collection',diagnostics->'$.collection') END AS diagnostics
                   FROM direct_execution_bindings
                   WHERE job_id=%s AND target IN ({marks}) AND is_deleted=0
                   AND (diagnostics->'$.latest' IS NOT NULL OR diagnostics->'$.collection' IS NOT NULL)
                   ORDER BY target LIMIT %s""",(job['id'],*released,_DIAGNOSTICS+1))
    rows = cur.fetchall()
    incomplete = len(rows) > _DIAGNOSTICS
    primary, history, pending = [], [], {}
    public = None
    for row in rows[:_DIAGNOSTICS]:
        if row['target'] not in released:
            raise credit_ledger.LedgerError()
        e = _execution(job,args,batch,row['target'])
        scope = direct_execution._scope(e,row['attempt_id'])
        try:
            records, omitted = _incidents(db.decode(row['diagnostics']), scope)
        except (AttributeError, KeyError, TypeError, ValueError, PermissionError) as exc:
            report('media.direct.diagnostic_unavailable', level=logging.ERROR, job_id=job['id'],
                   request_key=e.request, **exception_details(exc))
            incomplete = True
            continue
        incomplete |= omitted or not records
        if not records:
            continue
        incident, detail = records[0]
        history.extend(record for _, record in records[1:])
        if incident.outcome in ('rejected','failed','completed'):
            if public is None:
                public = incident.public()
                public['message'] += '，未交付项已解冻'
            primary.append(detail)
        else:
            pending[row['target']] = (incident, detail)
    for release in releases:
        target = release['target']
        code, _, request = release['evidence'].partition('.')
        if (release['reason'] != 'undeliverable' or code not in _INPUT_FAILURES
                or target not in released or request != direct_execution.request_key(job['id'],target)):
            continue
        primary.append(dict(phase='input_validation',code=code,target=target,allow_resubmit=False))
        if public is None and code == 'direct_input_parent':
            public = Failure('direct_input_unavailable','本批原图未交付，关联编辑未发送，积分已解冻',
                             'input_validation','请核对原图任务结果').public(job['id'])
        if public is None and code == 'direct_input_policy':
            public = Failure('provider_content_rejected','该镜头相同内容此前未通过审核，本次未提交，积分已解冻',
                             'input_validation','请修改提示词或更换参考素材后重新确认').public(job['id'])
        if public is None:
            public = Failure('direct_input_unavailable','参考素材无法使用，未交付项已解冻',
                             'input_validation','请重新选择当前对话中的原件并确认生成方案').public(job['id'])
    mixed_expiry = len(released) > 1 and any(r['reason'] == 'expired' for r in releases)
    if public is None or mixed_expiry:
        public, selected = _unconfirmed(cur, job, batch, released, releases, pending, public)
        if selected is not None:
            primary.insert(0, selected)
            if len(released) > 1:
                public['message'] += '。请勿重复提交本批任务'
    history.extend(detail for _, detail in pending.values() if detail not in primary)
    if len(released) > 1:
        public['message'] = '其中一项未交付。' + public['message']
    return public, _agent_records(primary + history, incomplete)


def _finish(cur, job, args, batch, items, delivered, plan):
    settled = [i['target'] for i in items if i['state']=='settled']
    released = [i['target'] for i in items if i['state']=='released']
    if len(settled) + len(released) != len(items):
        raise credit_ledger.LedgerError()
    assets = [dict(id=a['id'], name=a['name'], media_type=a['media_type'],
                   url=f"./api/conversations/{job['conversation_id']}/assets/{a['id']}") for a in delivered.values()]
    status = 'completed'
    diagnostic = None
    result = dict(message='生成结果已交付',delivered=settled,released=released,phase=args['phase'])
    field, key = ('design_results','design_id') if batch.domain == 'image' else ('video_results','shot_id')
    result[field] = [{key:i['target'], 'status':'completed', 'asset_id':delivered[i['target']]['id']}
                     if i['state']=='settled' else {key:i['target'], 'status':'failed'} for i in items]
    if released:
        keys = [i['decision_key'] for i in items if i['state']=='released']
        marks = ','.join(['%s']*len(keys))
        cur.execute(f"""SELECT target,reason,evidence FROM credit_transactions WHERE owner_id=%s AND order_key=%s
                        AND op_key IN ({marks}) AND kind='release' AND is_deleted=0 ORDER BY target LIMIT %s""",
                    (job['owner_id'],args['_direct_order'],*keys,len(keys)+1))
        releases = cur.fetchall()
        if len(releases) != len(released) or {r['target'] for r in releases} != set(released):
            raise credit_ledger.LedgerError()
        cancelled = {r['target'] for r in releases if r['reason'] in ('cancelled_before_send','provider_cancelled')}
        for item in result[field]:
            if item[key] in cancelled:
                item['status'] = 'cancelled'
        if job['cancel_requested'] and len(cancelled) == len(released):
            status = 'cancelled'
            result['message'] = ('已交付项无法取消，已按实际交付结算。其余项已取消并解冻' if settled
                                 else '已停止生成，未交付项已解冻')
        else:
            status = 'failed'
            result['error'],diagnostic = _failure(cur,job,args,batch,released,releases)
            if job['cancel_requested'] and settled:
                result['error']['message'] += '。已交付项无法取消，已按实际交付结算'
            result['message'] = result['error']['message']
    elif job['cancel_requested']:
        result['message'] = '已受理的生成无法取消，结果已交付并按实际交付结算'
    if isinstance(plan, publication.Unavailable):
        result['plan_update'] = 'unavailable'
        result['message'] += '。已交付的文件保存在对话附件中，未能同步到拍摄方案，请勿重复生成'
        report('media.direct.plan_unavailable', job_id=job['id'], error_code=plan.code)
        if diagnostic is None:
            diagnostic = dict(phase='plan_update',code=plan.code)
    elif plan == 'attached':
        result['plan_update'] = plan
    cur.execute("""UPDATE media_jobs SET status=%s,phase='done',result=%s,lease=NULL,lease_until=NULL,
                   finished_at=NOW(6) WHERE id=%s AND lease=%s AND lease_until>NOW(6) AND is_deleted=0""",
                (status,db.encode(result),job['id'],job['lease']))
    if cur.rowcount != 1:
        raise db.LeaseLost()
    media_queue.finish(cur,job)
    media.publish(cur,job,status,result,assets,provider_diagnostic=diagnostic)
    materials.release(cur,'media',job['id'])
    return status, sum(item['status']=='failed' for item in result[field])


def _retry_seconds(retry, after, pending):
    base = value('MEDIA_RETRY_SECONDS')
    if pending != [after] or retry.target != after:
        return base
    # Keep at least two renewal opportunities inside the active member TTL.
    cap = (value('PRIORITY_ACTIVE_CACHE_SECONDS') - 1) // 2
    delay = min(cap, base << min(retry.count - 1, cap.bit_length()))
    left = retry.until_ns - time.monotonic_ns()
    # Queue precision is seconds. Independent expiry uses the locked DB clock.
    return min(delay, max(1, left // 1_000_000_000)) if left > 0 else 0


def _select(job, args, batch, *, after=None, delay=None, prepared=None):
    with db.tx() as cur:
        cur.execute('SELECT id FROM conversations WHERE id=%s AND owner_id=%s AND is_deleted=0 FOR UPDATE',
                    (job['conversation_id'],job['owner_id']))
        if not cur.fetchone():
            raise db.LeaseLost()
        row = media.owned(cur,job,lock=True)
        items = _rows(cur,row,args)
        pending = [i['target'] for i in items if i['state']=='frozen']
        if not pending:
            delivered = _asset_rows(cur,row,[i['target'] for i in items if i['state']=='settled'])
            plan = None
            if delivered:
                source = publication.capture(cur,row,args,delivered)
                if prepared is None and isinstance(source, publication.Source):
                    return source
                plan = publication.commit(cur,row,source,prepared)
                if plan == 'waiting':
                    return None
            status, failed_count = _finish(cur,row,args,batch,items,delivered,plan)
        elif after is None:
            cursor = args.get('_direct_cursor','')
            return direct_chain.select(args['_direct_snapshot']['plans'], items, cursor,
                                       cancelled=row['cancel_requested'] is not None)
        else:
            cur.execute("""UPDATE media_jobs SET payload=JSON_SET(payload,'$._direct_cursor',%s)
                           WHERE id=%s AND lease=%s AND is_deleted=0""",(after,job['id'],job['lease']))
            if isinstance(delay, direct_execution.CollectionRetry):
                delay = _retry_seconds(delay, after, pending)
            media.pause_owned(cur,row,delay,'await_provider')
            return None
    # Announce a terminal job only after the publication transaction commits.
    failed = dict(error_code='direct_terminal_failed', error_phase='delivery',
                  failed_count=failed_count) if status == 'failed' else {}
    report('media.direct.finishing', job_id=job['id'], status=status,
           asset_count=len(delivered), committed=True, **failed)


def _start(job):
    media.started(job)
    if job.get('recovering'):
        media.progress(job,'recovering')
    args = db.decode(job['payload'])
    batch = _batch(job,args)
    return args,batch,_select(job,args,batch)


async def _publish(job, args, batch, source, runtime):
    prepared = await publication.prepare(job, source, runtime)
    await run_sql(_select, job, args, batch, prepared=prepared)


async def _step(job, runtime, *, check_lease=None):
    args,batch,target = await run_sql(_start,job)
    if target is None:
        return
    if isinstance(target, publication.Source):
        return await _publish(job, args, batch, target, runtime)
    if type(target) is tuple:
        intervals = {}
        token = direct_chain.INTERVALS.set(intervals)
        try:
            calls = (_one(job, runtime, args, batch, t, check_lease=check_lease) for t in target)
            steps = await asyncio.gather(*calls, return_exceptions=True)
        finally:
            direct_chain.INTERVALS.reset(token)
        for outcome in steps:
            if isinstance(outcome, BaseException):
                raise outcome
        keys = [direct_execution.request_key(job['id'], t) for t in target]
        overlap = direct_chain.overlap(intervals, keys)
        if overlap:
            report('media.direct.parallel', job_id=job['id'], request_key=keys[0],
                   peer_request=keys[1], overlap_ns=overlap)
        # Per-target validation must never hold up sibling work.
        target, delay = target[0], min(value('MEDIA_RETRY_SECONDS')
                                       if isinstance(s, direct_execution.CollectionRetry) else s for s in steps)
    else:
        delay = await _one(job, runtime, args, batch, target, check_lease=check_lease)
    source = await run_sql(_select,job,args,batch,after=target,delay=delay)
    if isinstance(source, publication.Source):
        await _publish(job, args, batch, source, runtime)


async def _one(job, runtime, args, batch, target, *, check_lease=None):
    e = _execution(job,args,batch,target)
    delay = value('GENERATION_POLL_SECONDS')
    try:
        if runtime is None or runtime.routes.get(e.route.ref) != e.route:
            raise OperationError(Failure('direct_route_unavailable','生成通道暂不可用','authorization'))
        deadline = time.monotonic() + value('TRANSFER_SECONDS')
        authority = partial(_authority, frozen=args.get('_generation_settings'))
        step = await advance_original(e,args['_direct_snapshot'],authority=authority,finalize=_finalize,
                                      check_lease=check_lease, **runtime.resources(e.route,deadline=deadline))
    except db.LeaseLost:
        raise
    except Exception as exc:
        if isinstance(exc, CapacityBusy) or isinstance(exc, OperationError) and exc.failure.code == 'direct_capacity':
            await run_sql(media.progress,job,'provider_capacity_wait',item_id=target)
        else:
            # Re-read the original ledger under the active lease. A broken item
            # cannot monopolize all subsequent turns, including sibling polls.
            _step_failed(exc, target=target)
            delay = value('MEDIA_RETRY_SECONDS')
            if isinstance(exc, CollectionError) and isinstance(exc.validation_retry, direct_execution.CollectionRetry):
                delay = exc.validation_retry
    else:
        if (step.receipt and step.receipt.reason == 'cannot_cancel' and step.attempt
                and step.attempt.state == 'accepted' and step.attempt.accepted):
            await run_sql(media.progress,job,'provider_waiting',item_id=target,
                            message='供应商已受理，无法取消。生成将继续，按交付结果结算',cancel_notice=True)
        if ((step.receipt and step.receipt.posted)
                or (step.attempt and (step.attempt.state in ('failed','rejected','cancelled')
                    or (step.attempt.state=='completed' and step.attempt.result_ref)))):
            delay = 0
    return delay


def _step_failed(exc, *, target=None):
    failure = exc.failure if isinstance(exc, OperationError) else None
    report('media.direct.step_failed', level=logging.ERROR, error_type=type(exc).__name__,
           error_code=failure.code if failure else 'direct_step_failed',
           error_phase=failure.phase if failure else 'execution',
           side_effect_state=failure.side_effect_state if failure else 'unknown',
           target=target, **exception_details(exc))


async def execute(job,runtime):
    from direct_loop import keep_lease
    with telemetry.bind(trace_id=job.get('trace_id') or job['id'],conversation_id=job['conversation_id'],
                        job_id=job['id'],turn_id=job['turn_id']):
        try:
            async with keep_lease(job) as check_lease:
                await _step(job, runtime, check_lease=check_lease)
        except SendFenced:
            # Already logged. Leave the original intent to normal takeover.
            return
        except db.LeaseLost:
            telemetry.event('media.direct.lease_lost',job_id=job['id'])
        except Exception as exc:
            _step_failed(exc)
            try:
                await run_sql(media.pause,job,value('MEDIA_RETRY_SECONDS'),'await_provider')
            except db.LeaseLost:
                pass

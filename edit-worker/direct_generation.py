"""Host step for one original, approved target. No scheduler, CLI or automatic retries."""
from dataclasses import dataclass, replace
from decimal import Decimal
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory

from shared import db, direct_archive, direct_execution as execution, telemetry
from shared.credit_ledger import Receipt
from shared.direct_media import DirectMediaAdapter
from shared.direct_media_http import HTTPS
from shared.direct_outputs import collect_output
from shared.direct_plan import Plan
from shared.errors import Failure, OperationError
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


def _save(transaction, store, root, deadline, e, prior, result):
    ref = None
    if result.incident:
        result.incident.log()
    if result.state == 'succeeded':
        try:
            with TemporaryDirectory(dir=root, prefix='direct-receipt-') as folder:
                ref = direct_archive.archive_result(store, Path(folder), prior.scope, result, deadline=deadline)
        except Exception:
            # An archive outage must not erase upstream success or permit a new POST.
            with transaction() as cur:
                execution.observe(cur, e, result)
            raise
    with transaction() as cur:
        observed = execution.observe(cur, e, result, result_ref=ref)
    telemetry.event('media.direct.observed', job_id=e.job_id, request_key=e.request,
                    attempt=prior.scope.attempt, route=e.route.ref.route_id,
                    operation='submit' if prior.fresh else 'query' if prior.accepted else 'lookup_submission',
                    state=observed.state,
                    duration_ms=result.elapsed_ms, usage=dict(result.usage))
    notice = Receipt(reason='cannot_cancel') if prior.cancel_requested and prior.accepted else None
    return Step(observed, notice)


def _publish(transaction, store, root, deadline, hosts, e, compiled, adapter, prior, finalize):
    with TemporaryDirectory(dir=root, prefix='direct-collect-') as folder:
        directory = Path(folder)
        result = direct_archive.restore_result(store, directory, prior, deadline=deadline)
        output = collect_output(adapter, compiled.intent, result, directory, allowed_hosts=hosts, deadline=deadline)
        ref = direct_archive.archive_output(store, output, deadline=deadline)
        delivery = execution.Delivery(prior.result_ref, output.sha256, compiled.item.quantity)
        with transaction() as cur:
            receipt = execution.settle(cur, e, evidence='publish.' + output.sha256, deliver=delivery)
            if receipt.posted:
                finalize(cur, e, receipt, ref if receipt.can_publish else None)
    return Step(prior, receipt)


def advance(e, plan: Plan, *, authority, registry, transport, store, root, deadline, allowed_hosts,
            finalize, transaction=db.tx, recovery_only=False):
    """Advance one step under host admission and a bounded transport.

    authority(cur,e) reloads selection and validated scope under parent locks.
    finalize(cur,e,receipt,ref) writes the authorized reference and event in
    this transaction or raises. A release always supplies None. No remote IO
    in callbacks. A fresh invocation must reconstruct original trusted facts.
    """
    if type(deadline) not in (float, int) or not isfinite(deadline):
        raise ValueError('invalid generation deadline')
    if isinstance(transport, HTTPS) and (transport.route != e.route or transport.deadline > deadline):
        raise _invalid()
    remaining(deadline)
    compiled = plan.compile()
    if (compiled.quote != e.approved.quote or (plan.owner_id, plan.conversation_id, plan.target)
            != (e.owner_id, e.conversation_id, e.target)):
        raise _invalid()

    def authorize(cur, original):
        choice, current = authority(cur, original)
        if current != compiled.quote:
            raise _invalid()
        return registry.authorize_submission(choice, approved=e.approved, scope_digest=current.scope_digest,
                                             quote_digest=current.quote_digest)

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
            remaining(deadline)
    except OperationError as exc:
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
        return Step(prior, decision)

    adapter = DirectMediaAdapter(e.route, prior.scope)
    if prior.fresh:
        if isinstance(transport, HTTPS):
            transport = replace(transport, submission_trace=prior.submission_trace)
        result = adapter.submit(compiled.intent, transport)
    elif prior.state == 'completed' and prior.result_ref:
        return _publish(transaction, store, root, deadline, allowed_hosts, e, compiled, adapter, prior, finalize)
    elif prior.state == 'unknown' or prior.accepted and prior.state in ('accepted', 'completed'):
        finding = reconcile(registry, e, prior, operation='query_task' if prior.accepted else 'lookup_submission',
                            transport=transport, deadline=deadline, prompt=compiled.intent.prompt)
        if finding.result is None:
            return Step(prior, None, finding.status)
        result = finding.result
    else:
        return Step(prior, None)
    return _save(transaction, store, root, deadline, e, prior, result)

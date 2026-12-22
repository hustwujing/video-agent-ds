"""Read one original provider fact. No submission, publication or credit writes."""
from dataclasses import dataclass
from math import isfinite
from types import MappingProxyType
from uuid import UUID

from . import direct_execution as host
from .direct_media import DirectMediaAdapter, Result
from .direct_media_http import HTTPS
from .errors import Failure, OperationError
from .media_routes import AcceptedRequest, MediaRoute, Reconciler, ReconciliationPolicy
from .transfers import remaining


# Candidate profiles only. The deployed provider + model must explicitly
# bind a policy on its own versioned MediaRoute. Never infer it by model name.
CANDIDATE_POLICIES = MappingProxyType({
    'openai-image': ReconciliationPolicy(),
    'ark-image': ReconciliationPolicy(),
    'ark-video': ReconciliationPolicy(query_task=True, evidence_id='A2-T1'),
    'happywan': ReconciliationPolicy(query_task=True, evidence_id='H1-T1'),
    'pixverse-v7': ReconciliationPolicy(query_task=True, evidence_id='PVT1'),
})


@dataclass(frozen=True, slots=True, repr=False)
class Original:
    route: MediaRoute
    request: str
    submission_trace: str
    accepted: AcceptedRequest | None


@dataclass(frozen=True, slots=True, repr=False)
class Submission:
    original: Original
    task_id: str


@dataclass(frozen=True, slots=True, repr=False)
class Bill:
    original: Original
    evidence: str
    kind: str
    unit: str
    amount: str


@dataclass(frozen=True, slots=True, repr=False)
class Finding:
    status: str
    result: Result | None = None
    bill: Bill | None = None


def _conflict():
    return OperationError(Failure('direct_identity_conflict', '无法确认对账凭据属于原请求',
                                  'reconciliation', '请保留原订单联系管理员核查，避免重复提交',
                                  False, 'unknown'))


def _original(e, prior):
    if type(prior) is not host.Attempt or type(e) is not host.Execution:
        raise _conflict()
    scope = prior.scope
    if (prior.fresh or type(prior.submission_trace) is not str
            or (scope.request, scope.owner, scope.job, scope.item, scope.revision, scope.route_version)
            != (e.request, e.owner_id, e.job_id, e.target, e.input_digest, e.route.ref.version)):
        raise _conflict()
    try:
        trace = UUID(prior.submission_trace)
    except ValueError:
        raise _conflict() from None
    if trace.version != 4 or str(trace) != prior.submission_trace:
        raise _conflict()
    if prior.accepted is not None and (prior.accepted.route != e.route or prior.accepted.request_id != e.request):
        raise _conflict()
    return Original(e.route, e.request, prior.submission_trace, prior.accepted)


def reconcile(registry, e, prior, *, operation, transport, deadline, prompt=''):
    """Run at most one configured lookup, outside locks, with no fallback.

    The trusted reader must verify evidence in the original account. A miss,
    an ambiguous record or a missing capability is not negative evidence.
    """
    if operation not in ('query_task', 'lookup_submission', 'lookup_charge'):
        raise ValueError('unknown reconciliation operation')
    original = _original(e, prior)
    reader = registry.reconciler(original.route)
    handler = getattr(reader, operation)
    if handler is None:
        return Finding('unsupported')
    if operation == 'query_task' and not original.accepted:
        raise _conflict()
    if operation == 'lookup_submission' and (original.accepted or prior.state != 'unknown'):
        raise _conflict()
    if (type(deadline) not in (float, int) or not isfinite(deadline)
            or isinstance(transport, HTTPS) and (transport.route != e.route or transport.deadline > deadline)):
        raise _conflict()
    remaining(deadline)
    evidence = handler(original, scope=prior.scope, transport=transport, deadline=deadline,
                       prompt=prompt if operation == 'query_task' else '')
    if evidence is None:
        return Finding('unconfirmed')
    if operation == 'lookup_charge':
        if type(evidence) is not Bill or evidence.original != original or evidence.kind not in ('charge', 'reverse'):
            raise _conflict()
        return Finding('observed', bill=evidence)
    if operation == 'lookup_submission':
        if type(evidence) is not Submission or evidence.original != original or not evidence.task_id:
            raise _conflict()
        accepted = AcceptedRequest(e.route, e.request, evidence.task_id)
        return Finding('observed', result=Result('accepted', accepted=accepted))
    if (type(evidence) is not Result or evidence.accepted != original.accepted
            or evidence.state not in ('pending', 'succeeded', 'completed', 'failed', 'cancelled')):
        raise _conflict()
    return Finding('observed', result=evidence)


def record_bill(cur, e, prior, bill, *, fence):
    """Call in a new transaction under a valid independent reconciliation claim."""
    original = _original(e, prior)
    if (not e.route.reconciliation.lookup_charge or type(bill) is not Bill
            or bill.original != original or bill.kind not in ('charge', 'reverse')
            or fence(cur, e) is not True):
        raise _conflict()
    return host.record_cost(cur, e, provider=original.route.provider, account_scope=original.route.account_scope,
                            request=original.request, task_id=original.accepted.provider_task_id if original.accepted else None,
                            submission_trace=original.submission_trace, evidence=bill.evidence,
                            kind=bill.kind, unit=bill.unit, amount=bill.amount)


def _task(original, *, scope, transport, deadline, prompt):
    remaining(deadline)
    adapter = DirectMediaAdapter(original.route, scope)
    return adapter.query(original.accepted, transport, prompt=prompt)


def direct_reader(route):
    """Only the three observed video protocols implement a GET today."""
    policy = route.reconciliation
    if policy.query_task and route.adapter.protocol not in ('ark_video', 'happywan_video', 'pixverse_video'):
        raise ValueError('该协议尚未实现原任务查询')
    return Reconciler(route=route, query_task=_task if policy.query_task else None)

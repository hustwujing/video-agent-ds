"""Transactional bridge from frozen paid items to original provider attempts.

Host only. Abort the whole transaction on any exception. Never call the
provider before commit or reuse a fresh result after a process interruption.
A late observation cannot publish an artifact or change a credit balance.
"""
from dataclasses import asdict, dataclass
import os
import re
from time import monotonic_ns
from uuid import uuid4

from pymysql.err import IntegrityError

from . import credit_ledger, db, media_errors, provider_capacity, provider_costs
from .credit_settlement import DeliveryState, ProviderState
from .direct_batch import approved_terms
from .direct_media import Result, safe_report_field
from .errors import Failure, OperationError
from .media_routes import AcceptedRequest, ApprovedQuote, MediaRoute
from .runtime_config import OPTIONS, value


_ID = re.compile('[A-Za-z0-9][A-Za-z0-9_.-]{0,127}')
_KEY = re.compile('[A-Za-z0-9_.:-]{1,96}')
_UUID = re.compile('[0-9a-f]{32}')
_DIGEST = re.compile('[0-9a-f]{64}')
_TERMINAL = {'completed', 'failed', 'rejected', 'cancelled'}
_OCCUPANCY_PAGE = 32
_PROVIDER = {
    'submitting': ProviderState.UNKNOWN, 'unknown': ProviderState.UNKNOWN,
    'expired_unknown': ProviderState.UNKNOWN,
    'accepted': ProviderState.ACCEPTED, 'completed': ProviderState.COMPLETED,
    'failed': ProviderState.FAILED, 'rejected': ProviderState.FAILED,
    'cancelled': ProviderState.CANCELLED,
}


def request_key(job_id, target):
    return db.fingerprint(['direct-v1', job_id, target])


def expire_occupancy(cur, *, after=None):
    """One independent, local-only sweep page. Reuse the cursor only after commit."""
    if cur.connection.get_autocommit():
        raise ValueError('occupancy expiry requires caller transaction')
    start, through = after or (0, 2**63-1)
    # The deadline is NOT an index key. Limit each exact prefix before
    # testing deadlines, so even a full page of future requests is bounded.
    probe = """(SELECT pk_id,unconfirmed_until<=NOW(6) AS due
                FROM provider_attempts FORCE INDEX(ix_provider_reconcile)
                WHERE state=%s AND reconcile_at IS NULL AND pk_id>%s AND pk_id<=%s
                ORDER BY pk_id LIMIT %s)"""
    states = ('submitting', 'accepted', 'unknown')
    params = tuple(arg for state in states for arg in (state, start, through, _OCCUPANCY_PAGE))
    cur.execute(' UNION ALL '.join([probe] * len(states)), params)
    page = sorted(cur.fetchall(), key=lambda r: r['pk_id'])[:_OCCUPANCY_PAGE]
    cursor = None
    if len(page) == _OCCUPANCY_PAGE:
        if after is None:
            # New traffic cannot indefinitely postpone revisiting skipped locks.
            cur.execute('SELECT pk_id FROM provider_attempts ORDER BY pk_id DESC LIMIT 1')
            through = cur.fetchone()['pk_id']
        cursor = page[-1]['pk_id'], through
    ids = [row['pk_id'] for row in page if row['due']]
    if not ids:
        return cursor, []

    # Lock no parent, binding or credit row. A confirmed query may have
    # extended the deadline or closed the attempt since the discovery read.
    marks = ','.join(['%s'] * len(ids))
    cur.execute(f"""SELECT pk_id,job_id,item_id,request_key,media_kind FROM provider_attempts FORCE INDEX(PRIMARY)
                    WHERE pk_id IN ({marks}) AND state IN ('submitting','accepted','unknown')
                    AND reconcile_at IS NULL AND reconcile_token IS NULL AND unconfirmed_until<=NOW(6)
                    AND receipt->'$.direct'=CAST('1' AS JSON) ORDER BY pk_id FOR UPDATE SKIP LOCKED""", ids)
    rows = [r for r in cur.fetchall() if r['request_key'] == request_key(r['job_id'], r['item_id'])]
    if rows:
        marks = ','.join(['%s'] * len(rows))
        cur.execute(f"""UPDATE provider_attempts FORCE INDEX(PRIMARY)
                        SET review_at=COALESCE(review_at,NOW(6)),review_reason='direct_unconfirmed_deadline',
                            receipt=JSON_SET(receipt,'$.reconciliation',JSON_OBJECT(
                                'local_occupancy_released',TRUE,'remote_outcome','unknown','prior_state',state,
                                'release_policy','unconfirmed_deadline','deadline',unconfirmed_until)),
                            state='expired_unknown'
                        WHERE pk_id IN ({marks}) AND state IN ('submitting','accepted','unknown')
                        AND reconcile_at IS NULL AND reconcile_token IS NULL AND unconfirmed_until<=NOW(6)""",
                    [r['pk_id'] for r in rows])
        if cur.rowcount != len(rows):
            raise _conflict()
    return cursor, rows


def _check(pattern, *values):
    if any(type(v) is not str or not pattern.fullmatch(v) for v in values):
        raise ValueError('invalid direct execution identifier')


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class Execution:
    owner_id: str
    conversation_id: str
    job_id: str
    lease: str
    order_key: str
    target: str
    approved: ApprovedQuote
    input_digest: str
    batch_digest: str | None = None

    def __post_init__(self):
        if type(self.approved) is not ApprovedQuote or self.approved.quote.scope_digest != self.input_digest:
            raise ValueError('input does not match the approved scope')
        _check(_UUID, self.owner_id, self.conversation_id, self.job_id, self.lease, self.approved.approval_id)
        _check(_KEY, self.order_key, self.target)
        _check(_ID, self.target)
        _check(_DIGEST, self.input_digest)
        if self.batch_digest is not None:
            _check(_DIGEST, self.batch_digest)

    @property
    def route(self):
        return self.approved.quote.route

    @property
    def request(self):
        # Changing a model, lease or input must never generate a second key.
        return request_key(self.job_id, self.target)

    def binding(self):
        data = asdict(self)
        del data['lease']
        if self.batch_digest is None:
            del data['batch_digest']  # Preserve existing single-target bindings.
        return data


@dataclass(frozen=True, slots=True, repr=False)
class Attempt:
    fresh: bool
    state: str
    scope: media_errors.Scope
    accepted: AcceptedRequest | None
    result_ref: str | None
    cancel_requested: bool
    incident: media_errors.MediaIncident | None
    settlement_due: bool = False
    submission_trace: str | None = None
    # Local to the transaction winner. Never persist or restore a send permit.
    lease_until_ns: int | None = None
    hold_until_ns: int | None = None
    # Scheduling only, from the original frozen item. Never a send permit.
    collection_deadline_us: int | None = None


@dataclass(frozen=True, slots=True, repr=False)
class CollectionRetry:
    target: str
    count: int
    until_ns: int


@dataclass(frozen=True, slots=True)
class Delivery:
    result_ref: str
    digest: str
    quantity: int

    def __post_init__(self):
        _check(_ID, self.result_ref)
        _check(_DIGEST, self.digest)
        if type(self.quantity) is not int or not 0 < self.quantity < 2**63:
            raise ValueError('invalid delivery quantity')


def _conflict():
    return OperationError(Failure('direct_identity_conflict', '生成记录与原请求不一致', 'reconciliation',
                                  '请保留原任务并联系管理员核查，不要重新提交', False, 'unknown'))


def _transaction(cur, e):
    if type(e) is not Execution or cur.connection.get_autocommit():
        raise ValueError('direct execution requires an original identity and caller transaction')


def _job(cur, e, *, observation=False):
    _transaction(cur, e)
    if not observation:
        cur.execute("""SELECT id,owner_id FROM conversations WHERE id=%s AND owner_id=%s
                       AND deletion_state='active' AND is_deleted=0 FOR UPDATE""",
                    (e.conversation_id, e.owner_id))
        conversation = cur.fetchone()
        if not conversation or (conversation['id'], conversation['owner_id']) != (e.conversation_id, e.owner_id):
            raise _conflict()
    # A stale worker may append facts to a retained original request only.
    cur.execute("""SELECT id,owner_id,conversation_id,generation_domain,kind,status,lease,lease_until,
                          is_deleted,run_id,cancel_requested,JSON_UNQUOTE(payload->'$.approval_id') AS approval_id,
                          JSON_UNQUOTE(payload->'$.quote_digest') AS quote_digest
                   FROM media_jobs WHERE id=%s FOR UPDATE""", (e.job_id,))
    job = cur.fetchone()
    if not job or (job['id'], job['owner_id'], job['conversation_id'], job['generation_domain'],
                   job['kind'], job['approval_id']) != (
            e.job_id, e.owner_id, e.conversation_id, e.route.adapter.role, 'run_generation', e.approved.approval_id):
        raise _conflict()
    if not observation:
        if job['lease'] != e.lease or job['status'] != 'running' or job['is_deleted']:
            raise db.LeaseLost()
        _clock(cur, job)
    return job


def _clock_sample(cur, job):
    # NOW() at the start of a statement that waits for locks can be stale.
    cur.execute("""SELECT TIMESTAMPDIFF(MICROSECOND,NOW(6),%s) AS lease_us,
                   CAST(UNIX_TIMESTAMP(NOW(6))*1000000 AS UNSIGNED) AS now_us""", (job['lease_until'],))
    row = cur.fetchone()
    if row['lease_us'] is None or row['lease_us'] <= 0:
        raise db.LeaseLost()
    return row


def _clock(cur, job):
    return _clock_sample(cur, job)['now_us']


def _send_limits(cur, job, item):
    # Charge SQL roundtrip and commit time against BOTH budgets. Wall clocks
    # on the media worker and database need not agree. A renewal after this
    # sample cannot prolong this one-shot permission.
    start = monotonic_ns()
    sample = _clock_sample(cur, job)
    hold_us = item['deadline_us'] - sample['now_us']
    if hold_us <= 0:
        raise OperationError(Failure('direct_hold_closed', '本次积分冻结已失效', 'authorization',
                                     '请先核对原订单和解冻记录'))
    return start + sample['lease_us'] * 1000, start + hold_us * 1000


def _approval(cur, e, job):
    cur.execute("""SELECT id,conversation_id,run_id,consumed_job_id,scope FROM approvals
                   WHERE id=%s AND status='consumed' AND is_deleted=0 AND JSON_STORAGE_SIZE(scope)<=%s
                   FOR UPDATE""", (e.approved.approval_id, OPTIONS['GENERATION_SCOPE_MAX_BYTES'][2]))
    row = cur.fetchone()
    if not row or (row['id'], row['conversation_id'], row['run_id'], row['consumed_job_id']) != (
            e.approved.approval_id, e.conversation_id, job['run_id'], e.job_id):
        raise _conflict()
    scope = db.decode(row['scope'])
    if type(scope) is not dict:
        raise _conflict()
    if e.batch_digest is not None:
        terms = approved_terms(scope, e, job['run_id'])
        if terms is None or job['quote_digest'] != e.batch_digest:
            raise _conflict()
        return terms
    if ('direct_batch' in scope or scope.get('shot_ids') != [e.target]
            or job['quote_digest'] not in (None, e.approved.quote.quote_digest)
            or scope.get('domain') != e.route.adapter.role
            or scope.get('quote_digest') != e.approved.quote.quote_digest):
        raise _conflict()
    return None


def _hold(cur, e, terms):
    # Same order as credit_ledger.resolve. Keep account serialization even
    # when this operation is only checking permission to create a request.
    cur.execute('SELECT id FROM credit_accounts WHERE owner_id=%s AND is_deleted=0 FOR UPDATE', (e.owner_id,))
    if not cur.fetchone():
        raise _conflict()
    cur.execute("""SELECT approval_id,job_id,quote_digest,total_units FROM credit_orders
                   WHERE owner_id=%s AND order_key=%s AND is_deleted=0 FOR UPDATE""", (e.owner_id, e.order_key))
    order = cur.fetchone()
    if not order or (order['approval_id'], order['job_id'], order['quote_digest']) != (
            e.approved.approval_id, e.job_id, e.batch_digest or e.approved.quote.quote_digest):
        raise _conflict()
    cur.execute("""SELECT id,media,state,deadline_us,amount_units,quantity,reference_images,
                          unit_weight,reference_weight,minimum FROM credit_order_items
                   WHERE owner_id=%s AND order_key=%s AND target=%s AND is_deleted=0 FOR UPDATE""",
                (e.owner_id, e.order_key, e.target))
    item = cur.fetchone()
    if not item or item['media'] != e.route.adapter.role:
        raise _conflict()
    if terms and (order['total_units'] != terms.total or not terms.matches(item)):
        raise _conflict()
    return item


def _scope(e, attempt_id):
    return media_errors.Scope(e.owner_id, e.job_id, e.target, e.input_digest, str(attempt_id),
                              e.request, e.route.ref.version)


def _remote_identity(e, task_id=None):
    if task_id is None:
        return db.fingerprint(['request', e.request])
    return db.fingerprint(['remote', e.route.provider, e.route.region, e.route.account_scope, task_id])


def _original(cur, e, *, retained=False):
    cur.execute("""SELECT pk_id,job_id,conversation_id,request_key,item_id,media_kind,state,task_id,
                          is_deleted,reconcile_at,receipt->>'$.late_reconciliation.status' AS late_state
                   FROM provider_attempts
                   WHERE job_id=%s AND request_key=%s FOR UPDATE""", (e.job_id, e.request))
    row = cur.fetchone()
    cur.execute("""SELECT id,attempt_id,credit_item_id,remote_identity,submission_lease_hash,binding,diagnostics,result_ref,
                          delivery_digest,delivery_evidence,is_deleted,submission_trace,account_scope,cost_pending,
                          CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED) AS observed_at_us
                   FROM direct_execution_bindings WHERE job_id=%s AND target=%s FOR UPDATE""", (e.job_id, e.target))
    link = cur.fetchone()
    if not row and not link:
        return None
    if (not row or not link or row['pk_id'] != link['attempt_id'] or row['state'] not in _PROVIDER
            or row['reconcile_at'] is not None or db.decode(link['binding']) != e.binding()
            or link['account_scope'] != e.route.account_scope
            or link['remote_identity'] != _remote_identity(e, row['task_id'])
            or (not retained and (row['is_deleted'] or link['is_deleted']))
            or (row['job_id'], row['conversation_id'], row['request_key'], row['item_id'], row['media_kind'])
            != (e.job_id, e.conversation_id, e.request, e.target, e.route.adapter.role)):
        raise _conflict()
    return row, link


def _resume(e, job, original, *, settlement_due=False, collection_deadline_us=None):
    row, link = original
    scope = _scope(e, row['pk_id'])
    accepted = None
    if row['task_id']:
        accepted = AcceptedRequest(e.route, e.request, row['task_id'])
    try:
        diagnostic = (db.decode(link['diagnostics']) or {}).get('latest')
        incident = media_errors.restore(diagnostic, scope) if diagnostic else None
    except (KeyError, AttributeError, TypeError, ValueError, PermissionError) as exc:
        from .error_diagnostics import report
        report('media.direct.diagnostic_unavailable', job_id=e.job_id, request_key=e.request,
               error_type=type(exc).__name__)
        incident = None
    return Attempt(False, row['state'], scope, accepted, link['result_ref'],
                   job['cancel_requested'] is not None, incident, settlement_due, link['submission_trace'],
                   collection_deadline_us=collection_deadline_us)


def intent(cur, execution, *, authorize, recovery_only=False, check_terms=None):
    """authorize must revalidate the current plan and return its exact approved route."""
    e = execution
    job = _job(cur, e)
    terms = _approval(cur, e, job)
    existing = _original(cur, e)
    if existing:
        row, link = existing
        item = _hold(cur, e, terms)
        if item['id'] != link['credit_item_id']:
            raise _conflict()
        if check_terms:
            check_terms(job['run_id'], item.copy())
        if row['state'] == 'submitting' and link['submission_lease_hash'] != db.fingerprint(e.lease):
            # The old worker may have sent the request. Its original lease can
            # still report the result, but takeover can never authorize a resend.
            cur.execute("""UPDATE provider_attempts SET state='unknown'
                           WHERE pk_id=%s AND request_key=%s AND state='submitting'""",
                        (row['pk_id'], e.request))
            if cur.rowcount != 1:
                raise _conflict()
            row['state'] = 'unknown'
        now = _clock(cur, job)
        due = (item['state'] != 'frozen' or now >= item['deadline_us']
               or row['state'] in ('failed', 'rejected', 'cancelled'))
        collecting = not due and row['state'] == 'completed' and link['result_ref']
        return _resume(e, job, existing, settlement_due=due,
                       collection_deadline_us=item['deadline_us'] if collecting else None)
    if recovery_only is not False or os.getenv('XIAOBAI_MEDIA_RECOVERY_ONLY'):
        raise _conflict()
    _check(_KEY, e.route.account_scope)  # Must fit the original billing journal.
    if job['cancel_requested'] is not None:
        raise OperationError(Failure('direct_cancelled', '本项已停止提交', 'submission',
                                     '请查看原任务的积分解冻记录'))
    # The parent lock serializes intent creation. A legacy job must never
    # acquire its first direct binding during recovery or protocol cutover.
    cur.execute("""SELECT receipt->'$.direct' AS marker FROM provider_attempts
                   WHERE job_id=%s ORDER BY request_key LIMIT 1 FOR UPDATE""", (e.job_id,))
    previous = cur.fetchone()
    if previous and previous['marker'] != '1':
        raise _conflict()
    route = authorize(cur, e)
    if type(route) is not MediaRoute or route != e.route:
        raise _conflict()
    policy_key = e.approved.quote.video_policy_key
    if e.route.adapter.role == 'video' and e.batch_digest and not policy_key:
        raise _conflict()
    if policy_key:
        # Current read, including retained facts. Lock before ledger accounts.
        cur.execute("""SELECT id FROM direct_execution_bindings FORCE INDEX(ix_direct_policy_refusal)
                       WHERE policy_refusal=%s LIMIT 1 FOR SHARE""", (policy_key,))
        if cur.fetchone():
            raise OperationError(Failure('direct_input_policy', '该镜头相同内容此前未通过审核', 'input_validation',
                                         '请修改提示词或更换参考素材后重新确认'))
    item = _hold(cur, e, terms)
    if check_terms:
        check_terms(job['run_id'], item.copy())
    if item['state'] != 'frozen' or _clock(cur, job) >= item['deadline_us']:
        raise OperationError(Failure('direct_hold_closed', '本次积分冻结已失效', 'authorization',
                                     '请先核对原订单和解冻记录'))
    domain = e.route.adapter.role
    if provider_capacity.blocked(cur, domain):
        raise OperationError(Failure('direct_capacity', '生成名额已满', 'submission',
                                     '请等待原任务获取名额', True))
    seconds = value('PROVIDER_' + domain.upper() + '_UNKNOWN_RELEASE_SECONDS')
    cur.execute("""INSERT INTO provider_attempts
                   (job_id,request_key,media_kind,item_id,conversation_id,receipt,unconfirmed_until)
                   VALUES (%s,%s,%s,%s,%s,%s,NOW(6)+INTERVAL %s SECOND)""",
                (e.job_id, e.request, domain, e.target, e.conversation_id, db.encode({'direct': 1}), seconds))
    attempt_id = cur.lastrowid
    trace = str(uuid4())
    cur.execute("""INSERT INTO direct_execution_bindings
                   (job_id,target,attempt_id,credit_item_id,remote_identity,submission_lease_hash,binding,
                    submission_trace,account_scope,cost_pending)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,1)""",
                (e.job_id, e.target, attempt_id, item['id'], _remote_identity(e),
                 db.fingerprint(e.lease), db.encode(e.binding()), trace, e.route.account_scope))
    lease_ns, hold_ns = _send_limits(cur, job, item)
    return Attempt(True, 'submitting', _scope(e, attempt_id), None, None, False, None,
                   submission_trace=trace, lease_until_ns=lease_ns, hold_until_ns=hold_ns)


def _merge(row, e, result):
    """Only original identity evidence advances state, never diagnostic prose."""
    previous, task = row['state'], row['task_id']
    observed = {'pending': 'accepted', 'succeeded': 'completed'}.get(result.state, result.state)
    if observed not in _PROVIDER or observed in ('submitting', 'expired_unknown'):
        raise _conflict()
    accepted = result.accepted
    if observed in {'unknown', 'rejected'}:
        if accepted is not None:
            raise _conflict()
    elif e.route.reconciliation.execution_mode == 'sync':
        if observed != 'completed' or accepted is not None:
            raise _conflict()
    else:
        if (type(accepted) is not AcceptedRequest or accepted.route != e.route
                or accepted.request_id != e.request or not accepted.provider_task_id
                or (task and task != accepted.provider_task_id)
                or (not task and result.state != 'accepted')):
            raise _conflict()
        task = accepted.provider_task_id
    if previous in _TERMINAL:
        if observed in _TERMINAL and previous != observed:
            raise _conflict()
        if previous == 'rejected' and task:
            raise _conflict()
        return previous, task
    if previous == 'accepted':
        if observed == 'rejected':
            raise _conflict()
        if observed == 'unknown':
            return previous, task
    return observed, task


def _add_collection(meta, incident):
    previous = meta.get('collection')
    record = incident.private_record()
    collection = dict(first=record, count=1)
    if previous is not None:
        first = media_errors.restore(previous['first'], incident.scope)
        last = media_errors.restore(previous.get('latest', previous['first']), incident.scope)
        count = previous['count']
        if not first.collection_issue or not last.collection_issue or type(count) is not int or not 1 <= count <= 10**6:
            raise _conflict()
        if incident.reference in (first.reference, last.reference):
            return False
        collection = dict(first=previous['first'], latest=record, count=min(count + 1, 10**6))
    meta['collection'] = collection
    return True


def _diagnostics(e, row, link, result):
    meta = db.decode(link['diagnostics']) or {}
    if result.incident is not None:
        incident = result.incident
        expected = 'failed' if result.state == 'cancelled' else result.state
        if (type(incident) is not media_errors.MediaIncident or incident.scope != _scope(e, row['pk_id'])
                or incident.outcome != expected):
            raise _conflict()
        if incident.collection_issue:
            if incident.collection_operation != 'receipt_archive':
                raise _conflict()
            _add_collection(meta, incident)
        else:
            record = incident.private_record()
            meta.setdefault('first', record)
            if row['state'] not in _TERMINAL or 'latest' not in meta:
                meta['latest'] = record
    if result.candidate_task_id is not None:
        _check(_ID, result.candidate_task_id)
        if result.state != 'unknown':
            raise _conflict()
        meta.setdefault('candidate', result.candidate_task_id)
    stale = row['state'] in _TERMINAL and result.state in {'accepted', 'pending'}
    if result.reported and not stale:
        if (type(result.reported) is not tuple or len(result.reported) > 64
                or result.report_source != ('submit' if e.route.adapter.role == 'image' else 'query')
                or result.state not in {'succeeded', 'completed'}):
            raise ValueError('invalid provider report')
        fields = {}
        for path, value in result.reported:
            if not safe_report_field(e.route, path, value) or path in fields:
                raise ValueError('invalid provider report')
            fields[path] = value
        # Keep the first observation time of identical polls. SQL time is
        # the platform observation, never a provider charge timestamp.
        reports = meta.get('provider_reported', {})
        prior = reports.get(result.state, {})
        if prior.get('fields') != fields or prior.get('source') != result.report_source:
            snapshot = dict(source=result.report_source, observed_at_us=link['observed_at_us'], fields=fields)
            if prior:
                # Keep each response intact, including the first observation.
                snapshot['first'] = prior.get('first', prior)
            trial = db.encode(dict(meta, provider_reported={**reports, result.state: snapshot}))
            if len(trial.encode()) <= 65536:
                return trial
            # Ancillary observations cannot invalidate the original receipt.
    encoded = db.encode(meta)
    if len(encoded.encode()) > 65536:
        raise ValueError('direct evidence overflow')
    return encoded


def observe(cur, execution, result: Result, *, result_ref=None):
    """Record an authenticated adapter result only. Never store result bytes or URLs."""
    e = execution
    job = _job(cur, e, observation=True)
    original = _original(cur, e, retained=True)
    if not original or type(result) is not Result:
        raise _conflict()
    row, link = original
    if e.lease != job['lease'] and db.fingerprint(e.lease) != link['submission_lease_hash']:
        raise db.LeaseLost()
    # After occupancy release the admission state is permanent. Merge late
    # remote facts against their own previous status, never reopen the row.
    expired = row['state'] == 'expired_unknown'
    prior = row
    if expired:
        previous = row['late_state'] or ('accepted' if row['task_id'] else 'unknown')
        prior = dict(row, state=previous)
    state, task = _merge(prior, e, result)
    if result_ref is not None:
        _check(_ID, result_ref)
        if result.state != 'succeeded' or link['result_ref'] not in (None, result_ref):
            raise _conflict()
    # Keep a completed fact even when archiving the raw result failed. Only a
    # later verified reference for that same request may make it deliverable.
    diagnostics = _diagnostics(e, prior, link, result)
    if (state in ('failed', 'rejected') and result.state == state and result.incident
            and result.incident.failure().code == 'provider_content_rejected'
            and e.approved.quote.video_policy_key):
        cur.execute("""UPDATE direct_execution_bindings SET policy_refusal=%s
                       WHERE id=%s AND attempt_id=%s AND policy_refusal IS NULL""",
                    (e.approved.quote.video_policy_key, link['id'], row['pk_id']))
    if row['task_id'] != task:
        try:
            cur.execute('''UPDATE direct_execution_bindings SET remote_identity=%s
                           WHERE id=%s AND remote_identity=%s''',
                        (_remote_identity(e, task), link['id'], link['remote_identity']))
        except IntegrityError as exc:
            if exc.args[0] == 1062:
                raise _conflict() from exc
            raise
        if cur.rowcount != 1:
            raise _conflict()
    if expired:
        if row['late_state'] != state or row['task_id'] != task:
            cur.execute("""UPDATE provider_attempts SET task_id=%s,
                           receipt=JSON_SET(receipt,'$.late_reconciliation',JSON_OBJECT('status',%s))
                           WHERE pk_id=%s AND state='expired_unknown' AND request_key=%s""",
                        (task, state, row['pk_id'], e.request))
            if cur.rowcount != 1:
                raise _conflict()
            row.update(task_id=task)
    elif row['state'] != state or row['task_id'] != task:
        cur.execute("""UPDATE provider_attempts SET state=%s,task_id=%s,error_code=%s
                       WHERE pk_id=%s AND state=%s AND request_key=%s""",
                    (state, task, result.incident.failure().code if result.incident else None,
                     row['pk_id'], row['state'], e.request))
        if cur.rowcount != 1:
            raise _conflict()
        row.update(state=state, task_id=task)
    elif (state == 'accepted' and result.state == 'pending'
          and result.issue is None and result.incident is None):
        # Only an authenticated report of a still active original task,
        # never a transport error represented by pending, renews the window.
        seconds = value('PROVIDER_' + row['media_kind'].upper() + '_UNKNOWN_RELEASE_SECONDS')
        cur.execute("""UPDATE provider_attempts SET unconfirmed_until=GREATEST(
                           unconfirmed_until,NOW(6)+INTERVAL %s SECOND)
                       WHERE pk_id=%s AND state='accepted' AND request_key=%s AND task_id=%s""",
                    (seconds, row['pk_id'], e.request, task))
    if ((result_ref is not None and result_ref != link['result_ref'])
            or db.decode(diagnostics) != (db.decode(link['diagnostics']) or {})):
        cur.execute("""UPDATE direct_execution_bindings SET diagnostics=%s,result_ref=COALESCE(result_ref,%s)
                       WHERE id=%s AND attempt_id=%s""", (diagnostics, result_ref, link['id'], row['pk_id']))
        link.update(diagnostics=diagnostics, result_ref=result_ref or link['result_ref'])
    return _resume(e, job, original)


def note_collection(cur, e, prior, incident):
    """Attach a local failure to the leased original. Do not advance any remote or credit state."""
    job = _job(cur, e)
    original = _original(cur, e)
    if not original:
        raise _conflict()
    row, link = original
    if (type(prior) is not Attempt or prior.fresh or prior.state != 'completed' or row['state'] != 'completed'
            or not prior.result_ref or prior.result_ref != link['result_ref'] or link['delivery_digest'] is not None
            or prior.scope != _scope(e, row['pk_id']) or type(incident) is not media_errors.MediaIncident
            or incident.scope != prior.scope or not incident.collection_issue):
        raise _conflict()
    meta = db.decode(link['diagnostics']) or {}
    previous = meta.get('collection') or {}
    if not _add_collection(meta, incident):
        return
    encoded = db.encode(meta)
    if len(encoded.encode()) > 65536:
        raise ValueError('direct evidence overflow')
    cur.execute("""UPDATE direct_execution_bindings SET diagnostics=%s
                   WHERE id=%s AND attempt_id=%s AND result_ref=%s AND delivery_digest IS NULL AND is_deleted=0""",
                (encoded, link['id'], row['pk_id'], prior.result_ref))
    if cur.rowcount != 1:
        raise _conflict()
    start = monotonic_ns()
    now = _clock(cur, job)
    # _add_collection authenticated the prior record. Count all original
    # collection failures, but only slow down on a repeated verification issue.
    last = previous.get('latest', previous.get('first'))
    if (prior.collection_deadline_us is not None and incident.collection_operation == 'verify'
            and incident.collection_issue in ('format', 'spec') and last
            and last.get('collection_operation') == 'verify'
            and last.get('collection_issue') == incident.collection_issue):
        return CollectionRetry(e.target, meta['collection']['count'],
                               start + (prior.collection_deadline_us - now) * 1000)


def pending_costs(cur, account_scope, *, after=0, limit=50) -> list[dict]:
    """Private candidates only, including archived requests. Restart each pass from zero."""
    _check(_ID, account_scope)
    _check(_KEY, account_scope)
    if type(after) is not int or not 0 <= after < 2**63 or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('invalid cost reconciliation page')
    cur.execute("""SELECT id,job_id,target,submission_trace FROM direct_execution_bindings
                   FORCE INDEX(ix_direct_pending_cost)
                   WHERE account_scope=%s AND cost_pending=1 AND id>%s ORDER BY id LIMIT %s""",
                (account_scope, after, limit))
    return list(cur.fetchall())


def record_cost(cur, execution, *, provider, account_scope, request, task_id, evidence, kind, unit, amount,
                submission_trace=None):
    """Verified billing observation only. Host must fence the reconciliation claim.

    A bill may arrive long after the user's hold and the job's lease end.
    Use the original binding and the independently authenticated bill identity.
    Only an authoritative request total can be entered as a charge.
    """
    e = execution
    _transaction(cur, e)
    if (provider, account_scope, request) != (e.route.provider, e.route.account_scope, e.request):
        raise _conflict()
    original = _original(cur, e, retained=True)
    if (not original or original[0]['task_id'] != task_id
            or submission_trace is not None and original[1]['submission_trace'] != submission_trace):
        raise _conflict()
    posted = provider_costs.record(cur, e.job_id, request, account_scope=account_scope, evidence=evidence,
                                   kind=kind, unit=unit, amount=amount)
    link = original[1]
    if kind == 'charge' and link['cost_pending']:
        cur.execute("""UPDATE direct_execution_bindings SET cost_pending=0
                       WHERE id=%s AND attempt_id=%s AND account_scope=%s AND cost_pending=1""",
                    (link['id'], link['attempt_id'], account_scope))
        if cur.rowcount != 1:
            raise _conflict()
    return posted


def settle(cur, execution, *, evidence, deliver=None, undeliverable=False):
    """Commit referenced delivery and events with this receipt, under the same lease."""
    e = execution
    _check(_KEY, evidence)
    if type(undeliverable) is not bool or (deliver is not None and (type(deliver) is not Delivery or undeliverable)):
        raise ValueError('invalid delivery facts')
    job = _job(cur, e)
    terms = _approval(cur, e, job)
    original = _original(cur, e)
    item = _hold(cur, e, terms)
    if original and original[1]['credit_item_id'] != item['id']:
        raise _conflict()
    provider = _PROVIDER[original[0]['state']] if original else ProviderState.NOT_SENT
    delivery = DeliveryState.UNDELIVERABLE if undeliverable else DeliveryState.PENDING
    if deliver:
        if (provider is not ProviderState.COMPLETED or original[1]['result_ref'] != deliver.result_ref
                or original[1]['delivery_digest'] not in (None, deliver.digest)
                or original[1]['delivery_evidence'] not in (None, evidence)):
            raise _conflict()
        delivery = DeliveryState.PUBLISHING
    if undeliverable and provider in (ProviderState.ACCEPTED, ProviderState.UNKNOWN):
        raise _conflict()
    _clock(cur, job)
    cancelling = job['cancel_requested'] is not None and provider in (
        ProviderState.NOT_SENT, ProviderState.ACCEPTED)
    # A scheduled check may reuse its evidence id after cancellation or a
    # late provider observation. Distinguish those facts from a replay of
    # the identical decision. The locked hold still has one terminal state.
    key = db.fingerprint(['direct-settle', e.request, evidence, provider.value, cancelling])
    receipt = credit_ledger.resolve(
        cur, e.owner_id, key,
        order_key=e.order_key,
        job_id=e.job_id, target=e.target, provider=provider, evidence=evidence, delivery=delivery,
        quantity=deliver.quantity if deliver else None,
        cancel_requested=cancelling)
    if receipt.can_publish:
        cur.execute("""UPDATE direct_execution_bindings SET delivery_digest=%s,delivery_evidence=%s
                       WHERE id=%s AND delivery_digest IS NULL AND result_ref=%s AND is_deleted=0""",
                    (deliver.digest, evidence, original[1]['id'], deliver.result_ref))
        if cur.rowcount != 1:
            raise _conflict()
    _clock(cur, job)
    return receipt


def lock_expired(cur, candidate, *, fence):
    """For credit_ledger.reconcile_expired. The scheduler must fence its own claim.

    Read immutable parent IDs only to locate the locks. Revalidate the same
    facts under lock. No live media lease is required to release an overdue
    hold. This entry point never authorizes submission, query or publication.
    """
    owner, order, target = (candidate[k] for k in ('owner_id', 'order_key', 'target'))
    _check(_UUID, owner)
    _check(_KEY, order, target)
    if cur.connection.get_autocommit():
        raise ValueError('expiry requires caller transaction')
    cur.execute("""SELECT job_id FROM credit_orders WHERE owner_id=%s AND order_key=%s
                   AND is_deleted=0""", (owner, order))
    order_row = cur.fetchone()
    if not order_row:
        raise credit_ledger.LedgerError()
    job_id = order_row['job_id']
    cur.execute('SELECT conversation_id FROM media_jobs WHERE id=%s AND owner_id=%s', (job_id, owner))
    parent = cur.fetchone()
    if not parent:
        raise credit_ledger.LedgerError()
    cid = parent['conversation_id']
    # Archived parents still own outstanding liabilities. No UI permissions.
    cur.execute('SELECT id,owner_id FROM conversations WHERE id=%s FOR UPDATE', (cid,))
    conversation = cur.fetchone()
    cur.execute("""SELECT id,conversation_id,owner_id,kind FROM media_jobs WHERE id=%s FOR UPDATE""", (job_id,))
    job = cur.fetchone()
    if (not conversation or (conversation['id'], conversation['owner_id']) != (cid, owner)
            or not job or (job['id'], job['conversation_id'], job['owner_id'], job['kind']) != (
                job_id, cid, owner, 'run_generation') or fence(cur, job_id) is not True):
        raise credit_ledger.LedgerError()
    cur.execute("""SELECT credit_item_id,delivery_digest FROM direct_execution_bindings
                   WHERE job_id=%s AND target=%s FOR UPDATE""", (job_id, target))
    binding = cur.fetchone()
    cur.execute('SELECT id FROM credit_accounts WHERE owner_id=%s AND is_deleted=0 FOR UPDATE', (owner,))
    if not cur.fetchone():
        raise credit_ledger.LedgerError()
    cur.execute("""SELECT job_id FROM credit_orders WHERE owner_id=%s AND order_key=%s
                   AND is_deleted=0 FOR UPDATE""", (owner, order))
    if cur.fetchone() != order_row:
        raise credit_ledger.LedgerError()
    cur.execute("""SELECT id,state,deadline_us FROM credit_order_items
                   WHERE owner_id=%s AND order_key=%s AND target=%s AND is_deleted=0 FOR UPDATE""",
                (owner, order, target))
    item = cur.fetchone()
    if (not item or item['id'] != candidate['id'] or item['deadline_us'] != candidate['deadline_us']
            or (binding and (binding['credit_item_id'] != item['id']
                             or binding['delivery_digest'] and item['state'] == 'frozen'))):
        raise credit_ledger.LedgerError()
    return job_id

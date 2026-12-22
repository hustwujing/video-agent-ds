"""Original-request reconciliation and explicit, audited local occupancy expiry.

Remote outcome and local occupancy are distinct. Expiry never proves cancellation
or billing settlement and never authorizes another submission of the same work.
"""
import json
import logging
import os
import re
import tempfile
from threading import Lock
import uuid

from . import db, process, telemetry as obs
from .error_diagnostics import exception_details, report
from .errors import record, exception_site
from .runtime_config import value
from .settings import DATA

PENDING = ('submitting', 'accepted', 'unknown')
RELEASED_UNKNOWN = ('closed_unknown', 'expired_unknown')


def release_seconds(kind):
    if kind not in {'image', 'video', 'audio', 'music', 'text'}:
        raise ValueError('Unsupported upstream resource type')
    return value('PROVIDER_' + kind.upper() + '_UNKNOWN_RELEASE_SECONDS')


def lookup_identity(kind, key, command):
    """Freeze the upstream UUID-v5 identity before sending a generation request.

    The account and deterministic scheme are verified during deployment.
    A lookup reply must match the queried identity; existing receipts win.
    """
    user = os.getenv('XIAOBAI_PROVIDER_ACCOUNT_ID', '')
    if not user:
        return {}
    if not re.fullmatch(r'[1-9][0-9]{0,19}', user):
        raise ValueError('Invalid provider account identity')
    team = command[command.index('--team') + 1] if '--team' in command else None
    if team is not None and not re.fullmatch(r'[1-9][0-9]{0,19}', team):
        raise ValueError('Invalid provider workspace identity')
    scope = 'team:' + team if team else 'personal'
    ident = str(uuid.uuid5(uuid.NAMESPACE_URL, f'updream:{kind}:{scope}:{user}:{key}'))
    return {'lookup': {'scheme': 'updream-uuid5-v1', 'task_id': ident,
                       'scope': scope, 'account_id': user}}


def lookup_command(row):
    receipt = record(db.decode(row['receipt']))
    if 'direct' in receipt:
        return None
    identity = record(receipt.get('lookup'))
    task = row['task_id'] or identity.get('task_id')
    if not isinstance(task, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', task):
        return None
    command = ['updream', '--timeout-http', str(value('EXTERNAL_RECONCILE_REQUEST_SECONDS')) + 's']
    if row['project_id']:
        command += ['--project', row['project_id']]
    scope = identity.get('scope', 'personal')
    if scope != 'personal':
        if not re.fullmatch(r'team:[1-9][0-9]{0,19}', scope):
            return None
        command += ['--team', scope[5:]]
    return [*command, 'task', 'get', task]


def query(command):
    # systemd need not define HOME. The installed CLI resolves its config path
    # even with explicit credentials; never inherit an operator's CLI account.
    with tempfile.TemporaryDirectory(prefix='provider-query-', dir=DATA / 'tmp') as directory:
        environment = {**os.environ, 'HOME': directory, 'UPDREAM_NO_TELEMETRY': '1'}
        result = process.run(command, timeout=value('EXTERNAL_RECONCILE_REQUEST_SECONDS'),
                             output_limit=256 * 1024, on_stderr=lambda _: None, env=environment)
    reply = json.loads(result.stdout)
    if not isinstance(reply, dict):
        raise ValueError('Invalid provider lookup response')
    return reply


def claim_provider():
    token = db.ident()
    with db.tx() as cur:
        probe = "(SELECT * FROM provider_attempts FORCE INDEX(ix_provider_reconcile) WHERE state=%s AND reconcile_at<=NOW(6) ORDER BY reconcile_at,pk_id LIMIT 1 FOR UPDATE SKIP LOCKED)"
        # Each state has its own ordered range. Lock at most three state heads,
        # then choose the oldest; all unselected locks end with this short tx.
        cur.execute(' UNION ALL '.join([probe]*len(PENDING)), PENDING)
        row = min(cur.fetchall(), key=lambda row:(row['reconcile_at'],row['pk_id']), default=None)
        if not row:
            return None
        if 'direct' in record(db.decode(row['receipt'])):
            # A mis-scheduled direct attempt must never reach the legacy CLI.
            cur.execute("""UPDATE provider_attempts SET reconcile_token=NULL,reconcile_at=NULL
                           WHERE pk_id=%s""", (row['pk_id'],))
            return None
        cur.execute('UPDATE provider_attempts SET reconcile_token=%s,reconcile_at=NOW(6)+INTERVAL %s SECOND '
                    'WHERE pk_id=%s', (token, value('EXTERNAL_RECONCILE_REQUEST_SECONDS') + 10, row['pk_id']))
    return {**row, 'reconcile_token': token}


def finish_provider(row, reply=None, *, lookup_error=None):
    from .provider import ACTIVE, SUCCESS, TERMINAL_ERROR, task_data, reply_matches_task, receipt_fields, error_code, response_reason
    reply = record(reply)
    data, returned_id = task_data(reply)
    task = record(data.get('task')) or data
    status = str(task.get('status') or '').lower()
    command = lookup_command(row)
    expected_id = command[-1] if command else None
    # A successful lookup must identify the exact original request. Absence,
    # 404, or an error body with a tempting status is never terminal evidence.
    reason = lookup_error
    if not reason:
        if reply.get('ok') is not True:
            reason = error_code(reply.get('error')) or 'provider_lookup_unavailable'
        elif not returned_id or expected_id is None:
            reason = 'provider_lookup_identity_missing'
        elif str(returned_id) != expected_id or not reply_matches_task(reply, expected_id):
            reason = 'provider_lookup_identity_mismatch'
        elif status not in SUCCESS | TERMINAL_ERROR | ACTIVE:
            reason = 'provider_lookup_status_invalid' if status else 'provider_lookup_status_missing'
    confirmed = not reason
    error_details = record(reply.get('error'))
    diagnostics = {}
    terminal_diagnostic = {}
    if confirmed and status in TERMINAL_ERROR:
        from .provider import private_failure
        diagnostics['upstream_error_code'] = error_code(task.get('error')) or error_code({'code':task.get('error_code')})
        terminal_diagnostic = private_failure(reply, diagnostics['upstream_error_code'], task)
        diagnostics['terminal_reason'] = terminal_diagnostic.get('reason', '')
        for field in ('provider_code', 'provider_type'):
            if field in terminal_diagnostic:
                diagnostics[field] = terminal_diagnostic[field]
    if not confirmed:
        code = error_code(error_details)
        backend = error_code({'code': record(error_details.get('details')).get('backend_code')})
        http_status = error_details.get('http_status')
        if code: diagnostics['lookup_error_code'] = code
        if backend: diagnostics['lookup_backend_code'] = backend
        if type(http_status) is int and 100 <= http_status <= 599:
            diagnostics['lookup_http_status'] = http_status
        diagnostics['lookup_reason'] = response_reason(reply)
        if reason.startswith(('provider_lookup_identity_', 'provider_lookup_status_')):
            diagnostics.update(error_code=reason,error_phase='reconciliation',side_effect_state='unknown',
                               result_count=0)
    with db.tx() as cur:
        cur.execute('SELECT *,unconfirmed_until<=NOW(6) AS expired FROM provider_attempts '
                    'WHERE pk_id=%s FOR UPDATE', (row['pk_id'],))
        current = cur.fetchone()
        if not current or 'direct' in record(db.decode(current['receipt'])):
            return False
        if current['reconcile_token']!=row['reconcile_token'] or current['state'] not in PENDING:
            if confirmed and current['state'] in RELEASED_UNKNOWN and current['task_id'] in (None,expected_id):
                previous=record(db.decode(current['receipt']))
                patch={k:v for k,v in receipt_fields(data).items() if k not in previous}
                patch['late_reconciliation']={'status':status,'task_id':expected_id,'remote_outcome_confirmed':True}
                cur.execute('UPDATE provider_attempts SET task_id=COALESCE(task_id,%s),'
                            'receipt=JSON_MERGE_PATCH(COALESCE(receipt,JSON_OBJECT()),%s) WHERE pk_id=%s',
                            (expected_id,db.encode(patch),row['pk_id']))
            return False
        receipt = record(db.decode(current['receipt']))
        audit = record(receipt.get('reconciliation'))
        count = min(int(audit.get('queries') or 0) + 1, 1000000)
        audit.update(queries=count, last_status=status[:32] if confirmed else 'unconfirmed',
                     reason=None if confirmed else reason)
        state = current['state']
        task_id = current['task_id']
        error = current['error_code']
        if confirmed:
            if task_id is not None and task_id != expected_id:
                return False
            task_id = expected_id
            receipt.update({k: v for k, v in receipt_fields(data).items() if k not in receipt})
            state = 'completed' if status in SUCCESS else 'failed' if status in TERMINAL_ERROR else 'accepted'
            error = None
            if state == 'failed':
                from .provider import terminal_task_code
                if terminal_diagnostic:
                    receipt.setdefault('terminal_diagnostic', terminal_diagnostic)
                error = terminal_task_code(current['media_kind'], status, task, error_details,
                                           receipt.get('video_input'), diagnostics['upstream_error_code'])
        elif current['expired']:
            state = 'expired_unknown'
            audit.update(local_occupancy_released=True, remote_outcome='unknown',
                         release_policy='unconfirmed_deadline', deadline=str(current['unconfirmed_until']))
        receipt['reconciliation'] = audit
        delay = min(30 * 2 ** min(count - 1, 8), value('EXTERNAL_RECONCILE_BACKOFF_SECONDS'))
        cur.execute('UPDATE provider_attempts SET state=%s,task_id=%s,error_code=%s,receipt=%s,'
                    'reconcile_token=NULL,reconcile_at=IF(%s,IF(%s,NOW(6)+INTERVAL %s SECOND,'
                    'LEAST(NOW(6)+INTERVAL %s SECOND,unconfirmed_until)),NULL),'
                    'unconfirmed_until=IF(%s,NOW(6)+INTERVAL %s SECOND,unconfirmed_until),'
                    'review_at=IF(%s,COALESCE(review_at,NOW(6)),review_at),'
                    'review_reason=IF(%s,%s,review_reason) WHERE pk_id=%s AND reconcile_token=%s',
                    (state, task_id, error, db.encode(receipt), state in PENDING,confirmed,delay,delay,
                     confirmed and state == 'accepted', release_seconds(current['media_kind']),
                     state == 'expired_unknown', state == 'expired_unknown', reason,
                     row['pk_id'], row['reconcile_token']))
    if confirmed:
        reason = None
    if confirmed and state == 'failed' and error == 'TASK_CONTENT_POLICY':
        diagnostics.update(error_code=error,error_phase='reconciliation',side_effect_state='accepted')
        reason = 'confirmed_original_video_content_rejection'
    obs.event('provider.reconciliation', job_id=row['job_id'], request_key=row['request_key'],
              provider_job_id=task_id, media_kind=row['media_kind'], status=state,
              outcome='confirmed' if confirmed else 'unconfirmed', reason=reason,
              local_occupancy_released=state == 'expired_unknown', attempt=count, **diagnostics)
    return True


def reconcile_provider(runner=None):
    row = claim_provider()
    if row is None:
        return False
    command = lookup_command(row)
    reply = None
    reason = 'provider_lookup_identity_missing' if command is None else None
    if command:
        try:
            reply = (runner or query)(command)
        except Exception as error:
            reason = 'provider_lookup_failed'
            obs.event('provider.reconciliation_failed', job_id=row['job_id'], request_key=row['request_key'],
                      error_type=type(error).__name__, frames=exception_site(error))
    return finish_provider(row, reply, lookup_error=reason)


def expire_discovery():
    """One original model request per transaction; no replay or budget refund."""
    with db.tx() as cur:
        probe = "(SELECT id,job_id,request_key,error,unconfirmed_until FROM discovery_model_attempts FORCE INDEX(idx_discovery_expiry) WHERE state=%s AND unconfirmed_until<=NOW(6) ORDER BY unconfirmed_until,id LIMIT 1 FOR UPDATE SKIP LOCKED)"
        cur.execute(probe+' UNION ALL '+probe, ('started','unknown'))
        row = min(cur.fetchall(), key=lambda row:(row['unconfirmed_until'],row['id']), default=None)
        if row is None:
            return False
        error = record(db.decode(row['error']))
        error['occupancy_expiry'] = {'remote_outcome': 'unknown', 'deadline': str(row['unconfirmed_until']),
                                     'local_occupancy_released': True}
        cur.execute("UPDATE discovery_model_attempts SET state='expired_unknown',error=%s WHERE id=%s",
                    (db.encode(error), row['id']))
    obs.event('discovery.occupancy_expired', job_id=row['job_id'], request_key=row['request_key'],
              side_effect_state='unknown', local_occupancy_released=True)
    return True


class _DirectExpiry:
    """Only a scheduling hint is local. The original SQL row fences every write."""

    def __init__(self):
        self.lock = Lock()
        self.after = None

    def __call__(self):
        from .direct_execution import expire_occupancy
        if not self.lock.acquire(blocking=False):
            return
        try:
            with db.tx() as cur:
                after, rows = expire_occupancy(cur, after=self.after)
            self.after = after
        finally:
            self.lock.release()
        for row in rows:
            report('provider.reconciliation', job_id=row['job_id'], request_key=row['request_key'],
                   media_kind=row['media_kind'], status='expired_unknown', outcome='unconfirmed',
                   reason='direct_unconfirmed_deadline', local_occupancy_released=True)


expire_direct = _DirectExpiry()


def run_once():
    try:
        expire_direct()
    except Exception as error:
        # A failed page retains its cursor. Do not starve other ledgers.
        report('provider.direct_expiry_failed', level=logging.ERROR, error_type=type(error).__name__,
               error_code='direct_expiry_failed', error_phase='reconciliation', retryable=True,
               side_effect_state='unknown', **exception_details(error))
    from .model_requests import expire_one
    expire_one()
    from .director_model_requests import expire_one as expire_director
    expire_director()
    expire_discovery()
    reconcile_provider()

"""Bounded, public generation counts from the original provider receipts."""
from .errors import ACCEPTED_FAILURES, PROVIDER
from .media_errors import progress_message


# At most 100 authorized targets and three routes per generation job. Use the
# supported maximum, not a current setting that could be lowered during work.
MAX_ATTEMPTS = 300


def counts(cur, job_id):
    cur.execute("SELECT media_kind,item_id,state,error_code FROM provider_attempts "
                "FORCE INDEX(uk_provider_request) WHERE job_id=%s AND is_deleted=0 "
                "ORDER BY request_key LIMIT %s", (job_id, MAX_ATTEMPTS + 1))
    attempts = cur.fetchall()
    if len(attempts) > MAX_ATTEMPTS:
        raise ValueError('Generation progress receipt bound exceeded')
    targets = {}
    for attempt in attempts:
        targets.setdefault((attempt['media_kind'], attempt['item_id']), []).append(attempt)
    result = {}
    for (kind, _), rows in targets.items():
        summary = result.setdefault(kind, {'completed': 0, 'pending': 0, 'failed': 0, 'reasons': []})
        states = {row['state'] for row in rows}
        if 'completed' in states:
            summary['completed'] += 1
        elif states & {'accepted', 'submitting', 'unknown'}:
            summary['pending'] += 1
            if 'unknown' in states and 'accepted' not in states:
                summary['unconfirmed'] = summary.get('unconfirmed', 0) + 1
        elif states & {'rejected', 'failed'}:
            summary['failed'] += 1
            for row in rows:
                if row['state'] in {'rejected', 'failed'}:
                    # Fixed public messages only; never provider response text.
                    code = row['error_code']
                    failure = PROVIDER.get(code, PROVIDER['TASK_FAILED'])
                    # Only a confirmed terminal task is failed. Pre-dispatch refusals are rejected.
                    if row['state'] == 'failed':
                        failure = ACCEPTED_FAILURES.get(code, failure)
                    message = progress_message(code) or failure.message
                    if message not in summary['reasons']:
                        summary['reasons'].append(message)
    for summary in result.values():
        summary['reasons'].sort()
    return result


_STAGES = frozenset((
    'workspace_preparing', 'processing_inputs', 'recovering', 'provider_capacity_wait',
    'provider_submitting', 'provider_waiting_response', 'provider_accepted', 'provider_waiting',
    'provider_status_unavailable', 'provider_unconfirmed', 'provider_rejected', 'provider_failed', 'provider_cancelled',
    'artifact_pending', 'artifact_downloading', 'artifact_verifying', 'publishing', 'archive_retry',
))


def latest(cur, cid, jid):
    """Last durable progress for one authorized running job. Never query the vendor."""
    from . import db
    cur.execute("SELECT payload FROM conversation_events FORCE INDEX(ix_event_ref) "
                "WHERE conversation_id=%s AND ref_type='job' AND ref_id=%s AND is_deleted=0 "
                "AND kind='job.progress' ORDER BY seq DESC LIMIT 1", (cid, jid))
    row = cur.fetchone()
    data = db.decode(row['payload']) if row else {}
    stage = data.get('stage') if isinstance(data, dict) else None
    if not isinstance(stage, str) or stage not in _STAGES:
        return {'stage': 'preparing' if not row else 'running'}
    result = {'stage': stage}
    if stage == 'provider_waiting' and data.get('cancel_notice') is True:
        result['cancel_notice'] = True
    started = data.get('stage_started_at') or data.get('observed_at') or data.get('at')
    if type(started) is int and started > 0:
        result['stage_started_at'] = started
    target = data.get('item_id')
    if isinstance(target, str) and 0 < len(target) <= 128:
        result['item_id'] = target
    percent = data.get('percent')
    if stage == 'provider_waiting' and type(percent) in (int, float) and 0 <= percent <= 100:
        result['percent'] = percent
    return result

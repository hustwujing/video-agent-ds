"""Bounded, public generation counts from the original provider receipts."""
from .errors import ACCEPTED_MODERATION, PROVIDER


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
        elif states & {'rejected', 'failed'}:
            summary['failed'] += 1
            for row in rows:
                if row['state'] in {'rejected', 'failed'}:
                    # Fixed public messages only; never provider response text.
                    code = row['error_code']
                    failure = PROVIDER.get(code, PROVIDER['TASK_FAILED'])
                    # Only a confirmed terminal task is failed. Pre-dispatch refusals are rejected.
                    if row['state'] == 'failed':
                        failure = ACCEPTED_MODERATION.get(code, failure)
                    if failure.message not in summary['reasons']:
                        summary['reasons'].append(failure.message)
    for summary in result.values():
        summary['reasons'].sort()
    return result

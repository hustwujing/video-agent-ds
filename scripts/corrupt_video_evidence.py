"""Recognize the single failed probe of a deliberately invalid uploaded MP4."""
SELECTOR = 'user_corrupt_video'
POINT = 'broken_mp4'
RULES = [
    dict(code='subprocess_nonzero_exit', phase='execution', injection_point=POINT,
         min_count=1, max_count=1, expected_data={'exit_code': 1}),
    dict(code='video_probe_failed', phase='video_probe', injection_point=POINT,
         min_count=2, max_count=2, expected_data={'result_count': 0}),
]


def match(rows, cid):
    """Bind errors only across a unique queued call, worker attempt and recovery turn."""
    if not cid:
        return {}
    owned = [r for r in rows if r['identities'].get('conversation_id') == cid]
    events = {}
    for row in owned:
        events.setdefault(row['event'], []).append(row)
    names = ('mcp.start', 'job.enqueued', 'mcp.end', 'job.start', 'cli.start', 'cli.end',
             'job.result.prepared', 'job.end')
    if any(len(events.get(name, [])) != 1 for name in names):
        return {}
    begin, queue, done, start, cli, failure, prepared, end = [events[name][0] for name in names]
    call = begin['identities']
    job = start['identities']
    if (not call.get('call_id') or not call.get('turn_id') or not call.get('trace_id')
            or not job.get('job_id') or done['identities'] != call
            or queue['identities'] != dict(call, job_id=job['job_id'])
            or job != {k:v for k,v in queue['identities'].items() if k != 'call_id'}
            or begin.get('operation') != 'video_read' or done.get('operation') != 'video_read'
            or begin.get('outcome') != 'started' or done.get('outcome') != 'completed'
            or cli.get('operation') != 'video-read' or failure.get('operation') != 'video-read'):
        return {}
    callback = [r for r in events.get('turn.enqueued', []) if r['identities'].get('job_id') == job['job_id']]
    if len(callback) != 1:
        return {}
    resumed = callback[0]['identities']
    if (not resumed.get('turn_id') or resumed['turn_id'] == job['turn_id']
            or resumed.get('origin_turn_id') != job['turn_id'] or resumed.get('trace_id') != job['trace_id']):
        return {}
    for group in ((begin, queue, done), (start, cli, failure, prepared, callback[0], end)):
        if (not group[0]['source_id'].startswith('service_log_')
                or len({r['source_id'] for r in group}) != 1
                or any(a['line'] >= b['line'] for a,b in zip(group, group[1:]))):
            return {}
    if (begin['source_id'] == start['source_id'] or not prepared.get('failed_video_probe')
            or prepared.get('side_effect_state') != 'none' or prepared.get('reason') != 'video_probe_failed'
            or end.get('reason') or prepared['data'].get('result_count') != 0
            or failure['data'].get('exit_code') != 1 or failure.get('error_code') != 'subprocess_nonzero_exit'
            or failure.get('error_phase') != 'execution' or failure.get('reason') != 'subprocess_exited_nonzero'
            or failure['signals'] != ['exit_code','structured_error']
            or any(r['identities'] != job for r in (cli, failure, prepared, end))
            or any(r.get('status') != 'failed' or r.get('error_code') != 'video_probe_failed'
                   or r.get('error_phase') != 'video_probe'
                   or r['signals'] != ['failed_or_unknown_outcome','structured_error'] for r in (prepared, end))):
        return {}
    receipt = [r for r in events.get('case.assertion', []) if r.get('case') == SELECTOR
               and r.get('operation') == POINT and r.get('phase') == 'execution'
               and r['source_id'] in ('audit_assertions', 'process_output') and not r['signals']
               and r.get('outcome') == 'passed' and r['data'].get('result_count') == 0
               and r['identities'].get('job_id') == job['job_id']
               and r['identities'].get('origin_turn_id') == job['turn_id']
               and r['identities'].get('turn_id') == resumed['turn_id']]
    if len(receipt) != 1:
        return {}
    # job.end omits the result count. Carry it only from this attempt's prepared record.
    terminal = dict(end, reason=prepared['reason'], data=dict(end['data'], result_count=prepared['data']['result_count']),
                    related_observation_ref=prepared['sha256'])
    return {r['sha256']: dict(r, injection_point=POINT) for r in (failure, prepared, terminal)}

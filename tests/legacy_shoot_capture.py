"""Owned template shoots. Audit original calls, worker receipts and decoded assets."""
from collections import Counter
import json
from pathlib import Path

from generation_domain_capture import complete_lifecycle
from real_edit_acceptance import runner_claim
from scripts.real_machine_acceptance import REQUIRED_CHECKS
from shared.runtime_config import value
from shared.settings import DATA
from v6_video_acceptance import MediaPoolProof, VideoAudit


def delivered_videos(jid, assets, result, requests, expected):
    """Bind new Takes to their original task. A job can also publish reference videos."""
    import re
    completed = [r for r in requests if r.get('state') == 'completed']
    videos = [v for v in result.get('video_results', []) if v.get('status') == 'completed']
    wanted = {(r['item_id'], r['task_id']) for r in completed}
    if (not expected or len(completed) != expected or len(videos) != expected
            or any(r['job_id'] != jid or not r['task_id'] for r in completed)
            or len({s for s, _ in wanted}) != expected or len({t for _, t in wanted}) != expected
            or {(v.get('shot_id'), v.get('task_id')) for v in videos} != wanted):
        raise ValueError('Completed Takes differ from original provider tasks')
    selected = []
    for v in videos:
        sid, version = v['shot_id'], v.get('version')
        filename = f'{sid}_v{version}.mp4'
        if (type(version) is not int or version < 1 or v.get('tech_ok') is not True
                or v.get('media_job_id') not in (None, jid)
                or Path(v.get('local_path') or '').name != filename):
            raise ValueError('Invalid original Take version, job or technical result')
        pattern = re.escape(jid[:8]) + r'-[0-9]{1,2}-' + re.escape(filename)
        matches = [asset for asset in assets if re.fullmatch(pattern, asset['name'])]
        if len(matches) != 1:
            raise ValueError('Missing or ambiguous asset for original Take')
        selected.append((matches[0], dict(job_id=jid, shot_id=sid, task_id=v['task_id'], version=version)))
    if len({asset['id'] for asset, _ in selected}) != expected:
        raise ValueError('Asset reused across Takes')
    return selected


def cancelled_lifecycle(rows):
    edges = [r for r in rows if r['event'] in ('job.start','job.deferred','job.end')]
    if (len(edges) < 2 or len(edges)%2 or edges[0]['event']!='job.start'
            or edges[0].get('phase')!='queued' or edges[-1]['event']!='job.end'
            or edges[-1].get('status')!='cancelled'):
        return False
    return all(defer['event']=='job.deferred' and defer.get('phase') in ('await_provider','recover_provider')
               and resume['event']=='job.start' and resume.get('phase')==defer['phase']
               for defer,resume in zip(edges[1:-1:2],edges[2::2]))


def exact_generation(attempt, rows, *, cancelled=False):
    cid, jid = attempt['cid'], attempt['job_id']
    requests = attempt['provider_requests']
    targets = attempt['shot_ids']
    if cancelled and attempt.get('cancel_intent') != dict(job_id=jid,cid=cid):
        return False
    if (not attempt['settled'] or attempt['state'] != ('cancelled' if cancelled else 'completed') or not targets
            or not attempt.get('approval_id') or not attempt.get('reserved_credits')
            or Counter(r['item_id'] for r in requests) != Counter(targets)
            or len({r['task_id'] for r in requests}) != len(targets)
            or len({r['request_key'] for r in requests}) != len(targets)):
        return False
    local = [r for r in rows if r['identities'].get('conversation_id') == cid]
    lifecycle = cancelled_lifecycle if cancelled else complete_lifecycle
    if (not lifecycle(local) or any(
            r['identities'].get('job_id') != jid for r in local
            if r['event'].startswith(('job.', 'provider.', 'updream.generate.')))):
        return False
    events = Counter(r['event'] for r in local)
    if any(events[event] != len(requests) for event in
           ('provider.submit.start','provider.submit.end','updream.generate.invoked')):
        return False
    for request in requests:
        task, key = request['task_id'], request['request_key']
        if (not task or not key or request['state'] != 'completed'
                or request['conversation_id'] != cid or request['job_id'] != jid):
            return False
        original = [r for r in local if r['identities'].get('request_key') == key]
        waits = [r for r in original if r['event'] in ('provider.wait.start','provider.wait.end')]
        if (not waits or len(waits)%2 or any(r['identities'].get('provider_job_id') != task
                or r['event'] != ('provider.wait.end' if i%2 else 'provider.wait.start')
                for i,r in enumerate(waits)) or waits[-1].get('status') != 'completed'):
            return False
        if (sum(r['event']=='provider.submit.start' for r in original) != 1
                or sum(r['event']=='updream.generate.invoked' and r.get('invocation_state')=='returned'
                       and bool(r.get('params_sha256')) for r in original) != 1
                or sum(r['event']=='provider.submit.end' and r.get('status')=='accepted'
                       and r['identities'].get('provider_job_id')==task for r in original) != 1
                or sum(r['event']=='provider.wait.end' and r.get('status')=='completed'
                       and r['identities'].get('provider_job_id')==task for r in original) != 1):
            return False
    return True


def restart_inventory(pool, intent):
    from media_restart_proof import check_replacement
    after = pool.snapshot()
    check_replacement(intent['before'],intent['after'])
    for key, snapshot in [('before',pool.before), ('after',after)]:
        if {int(r['MainPID']) for r in intent[key].values()} != {r['supervisor_pid'] for r in snapshot['supervisors']}:
            raise ValueError('Original media service inventory changed outside the restart')
    return dict(before=pool.before,after=after,complete=True)


class ShootCapture(VideoAudit):
    def __init__(self, budget, selector, logs):
        self.offset = len(budget.report['attempts'])
        self.budget = budget
        self.returned = []
        from shared import db
        self.run_id = db.ident()
        self.logs = [Path(path).resolve() for path in logs]
        pool = MediaPoolProof(DATA, self.logs, value('MEDIA_WORKER_COUNT'))
        self.media_source = 'service_log_' + str(self.logs.index(pool.log.resolve()))
        if selector.startswith('paid_edit_') and (pool.data/'logs/model-gateway.log').resolve() not in self.logs:
            raise ValueError('Model gateway log required before paid sandbox admission')
        super().__init__(self.logs, budget.output.parent / (selector + '.process'), selector, pool=pool)

    def submit(self, case, operation, action):
        ids = dict(conversation_id=case['cid'], turn_id=case['tid'])
        ids.update(request_id=self.run_id)
        result = self.call(ids, operation, action,
                           lambda row: dict(result_category='original_job',result_count=int(bool(row['job_id']))))
        self.returned.append(result['job_id'])
        return result

    def verify(self, result, rows):
        attempts = self.budget.report['attempts'][self.offset:]
        duplicate = self.selector == 'paid_duplicate_confirmation'
        change = self.selector == 'paid_generation_change_mind'
        cancel = self.selector == 'paid_cancel_after_acceptance'
        count = 3 if self.selector == 'paid_v3_trouble_sequential' else 2 if change else 1
        if (not result.get('passed') or self.budget.report['credit_budget']['blocked']
                or len(attempts) != count or len({a['cid'] for a in attempts}) != count
                or len({a['approval_id'] for a in attempts}) != count
                or len({a['job_id'] for a in attempts}) != count):
            return False
        jobs = [a['job_id'] for a in attempts]
        delivered = jobs[1:] if change else jobs
        if (delivered != result.get('jobs',[result.get('replacement_job_id' if change else 'job_id')])
                or self.returned != jobs * (2 if duplicate else 1)
                or [c['name'] for c in self.calls] != ['submit_when_admitted'] * count + ['media.submit'] * int(duplicate)
                or [(c['conversation_id'],c['turn_id']) for c in self.calls]
                   != [(a['cid'],a['turn_id']) for a in attempts] * (2 if duplicate else 1)
                or duplicate and attempts[0].get('duplicate_job_id') != jobs[0]):
            return False
        videos = result.get('videos',[] if cancel else [result])
        if (len(videos) != sum(len(a['shot_ids']) for a in attempts if a['state']=='completed')
                or len({v.get('asset_id') for v in videos}) != len(videos)
                or not all(v.get('asset_id') and v['content']['bytes'] > 0
                           and len(v['content']['sha256']) == 64 and v['duration_sec'] > 0
                           and v.get('packets',v.get('video_packets',0)) > 0 for v in videos)):
            return False
        expected = Counter((a['job_id'], r['item_id'], r['task_id']) for a in attempts if a['state']=='completed'
                           for r in a['provider_requests'])
        if (Counter((v.get('job_id'), v.get('shot_id'), v.get('task_id')) for v in videos) != expected
                or any(type(v.get('version')) is not int or v['version'] < 1 for v in videos)):
            return False
        tasks = []
        for index,attempt in enumerate(attempts):
            cid = attempt['cid']
            owned = [r for r in rows if r['identities'].get('conversation_id') == cid]
            deliveries = [r for r in owned if r['source_id'] == self.media_source]
            fixtures = [f for f in self.budget.report['fixtures'] if f['identity']['cid'] == cid]
            if (len(fixtures) != 1 or not fixtures[0]['cleanup_complete']
                    or fixtures[0]['identity']['tid'] != attempt['turn_id']
                    or not exact_generation(attempt, deliveries, cancelled=cancel or change and index==0)
                    or any(r['event'].startswith(('mcp.','tool.')) and r['source_id'] != 'audit_assertions'
                           for r in owned)):
                return False
            tasks.extend(r['task_id'] for r in attempt['provider_requests'])
        if len(tasks) != len(set(tasks)):
            return False
        if change:
            return (len(tasks)==2 and tasks[0]==result.get('stopped_provider_task')
                    and tasks[1:]==result.get('replacement_provider_tasks'))
        if cancel or self.selector=='paid_restart_after_acceptance':
            return tasks == [result.get('provider_task')]
        return not result.get('provider_tasks') or Counter(tasks) == Counter(result['provider_tasks'])

    def pool_receipt(self):
        if self.selector != 'paid_restart_after_acceptance':
            return self.pool.finish()
        attempt, = self.budget.report['attempts'][self.offset:]
        intent = attempt['restart_intent']
        original, = attempt['provider_requests']
        if (not intent.get('pending_after_restart') or intent['job_id']!=attempt['job_id']
                or any(intent['original'][key]!=original[key] for key in ('request_key','task_id'))):
            raise ValueError('Restart did not preserve the original pending provider request')
        return restart_inventory(self.pool,intent)

    def finish_result(self, result):
        self.finished = True
        self.capture.finish(directory=self.directory)
        pool = self.pool_receipt()
        (self.directory / 'media-pool.json').write_text(json.dumps(pool))
        rows = self.collector.observations
        signals = [r for r in rows if r['signals']]
        checked = (pool['complete'] and not self.collector.missing and not signals
                   and self.verify(result, rows))
        attempts = self.budget.report['attempts'][self.offset:]
        sandbox = self.selector.startswith('paid_edit_')
        ids = dict(conversation_id=attempts[0]['cid']) if len(attempts)==1 else dict(request_id=self.run_id)
        refs = {}
        for phase, count in [('submission',len(self.returned)), ('execution',len(attempts)),
                             ('delivery',len(result.get('videos',[] if self.selector=='paid_cancel_after_acceptance' else [result]))), ('cleanup',len(attempts))]:
            refs[phase] = [self.emit('case.phase', ids, phase=phase,
                                    outcome='completed' if checked else 'not_checked',result_count=count)]
        checks = {}
        for name in REQUIRED_CHECKS:
            ref = self.emit('case.assertion', ids, operation=name, phase='execution',
                            outcome='passed' if checked else 'not_checked',
                            matched_count=len(attempts) if checked else 0, expected_count=len(attempts))
            checks[name] = dict(passed=True if checked else None, observation_refs=[ref],
                               evidence=('original_sandbox_tool_gateway_pairs_and_verified_text' if sandbox else
                                         'original_submission_job_provider_receipts_and_verified_video_bytes'))
        self.collector.finish_source('audit_assertions')
        sources = [dict(source_id=key) for key in self.collector.sources]
        claim = dict(schema_version=1, collection_scope='distributed', identities=ids,
                     process_logs=dict(complete=checked, sources=sources, phases=list(refs),
                                       phase_refs=refs, errors=[]),
                     tool_routing=dict(complete=checked, sources=sources, mode='agent' if self.selector.startswith('paid_edit_') else 'direct_tools',
                                       calls=self.calls, checks=checks))
        (self.directory / 'review.json').write_text(json.dumps(dict(claim=claim,collection=self.collector.report())))
        print(json.dumps(dict(result,acceptance=runner_claim(claim))),flush=True)
        if not checked:
            if signals:
                source = signals[0]
                status = source['data'].get('status')
                event = source['event'] if source['event'] == 'http.server.end' else 'process'
                raise ValueError(f'Unresolved process signals: {len(signals)}, first={event}, '
                                 f'status={status if type(status) is int else "unknown"}')
            if self.collector.missing or not pool['complete']:
                raise ValueError('Incomplete original service logs or worker inventory')
            raise ValueError('Original paid task, tool, delivery or cleanup receipts did not match')


def run_verified(budget, selector, logs, action):
    if not logs:
        result = action()
        budget.result(result)
        print(json.dumps(result,ensure_ascii=False),flush=True)
        return
    capture_type = ShootCapture
    if selector in ('paid_edit_restart_mid_execution','paid_edit_change_mind'):
        from seeded_sandbox_receipts import SandboxCapture
        capture_type = SandboxCapture
    capture = capture_type(budget,selector,logs)
    budget.audit = capture
    try:
        result = action()
        budget.result(result)
        capture.finish_result(result)
    except BaseException as error:
        if not capture.finished:
            try:
                capture.capture.finish(directory=capture.directory)
            except Exception as secondary:
                error.add_note('Unable to preserve service observations: ' + type(secondary).__name__)
        raise
    finally:
        budget.audit = None

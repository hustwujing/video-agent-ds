"""Owned paid stages. Match actual worker events to SQL receipts before claiming coverage."""
from collections import Counter
import json

from scripts.real_machine_acceptance import REQUIRED_CHECKS
from real_edit_acceptance import runner_claim
from shared.runtime_config import value
from shared.settings import DATA
from v6_video_acceptance import MediaPoolProof, VideoAudit


def complete_lifecycle(rows):
    # A deferred job gives up the worker. Reclaiming it for another poll
    # emits a fresh start without creating a second provider request.
    lifecycle = [(r['event'], r.get('phase'), r.get('status')) for r in rows
                 if r['event'] in ('job.start', 'job.deferred', 'job.end')]
    if (len(lifecycle) < 2 or lifecycle[0][:2] != ('job.start', 'queued')
            or lifecycle[-1][::2] != ('job.end', 'completed') or len(lifecycle) % 2):
        return False
    return all(lifecycle[i][:2] == ('job.deferred', 'await_provider')
               and lifecycle[i + 1][:2] == ('job.start', 'await_provider')
               for i in range(1, len(lifecycle) - 1, 2))


def verified_jobs(jobs, rows, conversation):
    if not 1 <= len(jobs) <= 2:
        return False
    owned = [r for r in rows if r['identities'].get('conversation_id') == conversation]
    submitted = [r for r in owned if r['event'] == 'provider.submit.end']
    if {r['identities'].get('job_id') for r in submitted} != {j['job_id'] for j in jobs}:
        return False
    tasks = set()
    for job in jobs:
        receipts = job['provider_receipts']
        if (not job['budget_verified_completed'] or not job['artifacts'] or job['state'] != 'completed'
                or not receipts or Counter(job['selected']) != Counter(r['item_id'] for r in receipts)
                or any(r['state'] != 'completed' or r['media_kind'] != job['domain'] for r in receipts)):
            return False
        local = [r for r in owned if r['identities'].get('job_id') == job['job_id']]
        events = Counter(r['event'] for r in local)
        if (not complete_lifecycle(local)
                or events['provider.submit.start'] != len(receipts)
                or events['provider.submit.end'] != len(receipts)):
            return False
        accepted = [r for r in local if r['event'] == 'provider.submit.end' and r.get('status') == 'accepted']
        for receipt in receipts:
            task = receipt['task_id']
            if not task or task in tasks:
                return False
            tasks.add(task)
            matches = [r for r in accepted if r['identities'].get('provider_job_id') == task]
            if len(matches) != 1:
                return False
            key = matches[0]['identities'].get('request_key')
            if not key:
                return False
            original = [r for r in local if r['identities'].get('request_key') == key]
            if (sum(r['event'] == 'provider.submit.start' for r in original) != 1
                    or sum(r['event'] == 'provider.submit.end' for r in original) != 1
                    or sum(r['event'] == 'provider.wait.end' and r.get('status') == 'completed'
                           and r['identities'].get('provider_job_id') == task for r in original) != 1):
                return False
    return all(len({j[key] for j in jobs}) == len(jobs) for key in ('approval_id', 'job_id'))


class DomainCapture(VideoAudit):
    def __init__(self, flow, logs):
        self.flow = flow
        self.refs = {}
        pool = MediaPoolProof(DATA, logs, value('MEDIA_WORKER_COUNT'))
        super().__init__(logs, flow.output.with_suffix('.evidence'), flow.report['case'], pool=pool)

    @property
    def ids(self):
        return {'conversation_id': self.flow.case['cid'], 'turn_id': self.flow.case['tid']}

    def phase(self, name, count):
        ref = self.emit('case.phase', self.ids, phase=name, outcome='completed', result_count=count)
        self.refs.setdefault(name, []).append(ref)

    def generate(self, domain, phase):
        flow = self.flow
        self.call(self.ids, 'Canary.generate',
                  lambda: flow.generate(domain, phase, max_credits=flow.remaining_credits()),
                  lambda _: {'result_category': 'verified_' + domain,
                             'result_count': len(flow.report['jobs'][-1]['provider_receipts'])})
        job = flow.report['jobs'][-1]
        self.phase('submission', len(job['provider_receipts']))
        self.phase('delivery', len(job['artifacts']))

    def close_capture(self, success):
        self.capture.finish(directory=self.directory)
        self.finished = True
        if not success:
            return
        report = self.flow.report
        self.phase('cleanup', int(report['cleanup_complete']))
        self.phase('execution', len(self.calls))
        pool = self.pool.finish()
        (self.directory / 'media-pool.json').write_text(json.dumps(pool))
        jobs = report['jobs']
        rows = self.collector.observations
        checked = (pool['complete'] and report['cleanup_complete'] and report['passed']
                   and len(self.calls) == len(jobs) and all(c['name'] == 'Canary.generate' for c in self.calls)
                   and not self.collector.missing and not any(r['signals'] for r in rows)
                   and verified_jobs(jobs, rows, self.ids['conversation_id']))
        checks = {}
        for name in REQUIRED_CHECKS:
            ref = self.emit('case.assertion', self.ids, operation=name, phase='execution',
                            outcome='passed' if checked else 'not_checked',
                            matched_count=len(jobs) if checked else 0, expected_count=len(jobs))
            checks[name] = {'passed': True if checked else None, 'observation_refs': [ref],
                            'evidence': 'original_job_receipts_bound_to_worker_submission_and_decoded_artifacts'}
        self.collector.finish_source('audit_assertions')
        sources = [{'source_id': key} for key in self.collector.sources]
        claim = {'schema_version': 1, 'collection_scope': 'distributed', 'identities': self.ids,
                 'process_logs': {'complete': checked, 'sources': sources, 'phases': list(self.refs),
                                  'phase_refs': self.refs, 'errors': []},
                 'tool_routing': {'complete': checked, 'sources': sources, 'mode': 'direct_tools',
                                  'calls': self.calls, 'checks': checks}}
        print(json.dumps({'case': self.selector, 'passed': report['passed'],
                          'acceptance': runner_claim(claim)}), flush=True)

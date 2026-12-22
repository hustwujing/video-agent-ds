"""Owned paid stages. Match actual worker events to SQL receipts before claiming coverage."""
from collections import Counter
import json

from scripts.real_machine_acceptance import REQUIRED_CHECKS
from real_edit_acceptance import runner_claim
from shared.runtime_config import value
from shared.settings import DATA
from v6_video_acceptance import MediaPoolProof, VideoAudit, direct_wire_evidence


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
    if not 1 <= len(jobs) <= 2 or any(len({j[k] for j in jobs}) != len(jobs) for k in ('job_id','approval_id')):
        return False
    observed, finish = 'media.direct.observed', 'media.direct.finishing'
    owned = [r for r in rows if r['identities'].get('conversation_id') == conversation
             and r['event'] in (observed, finish)]
    if {r['identities'].get('job_id') for r in owned} != {j['job_id'] for j in jobs}:
        return False
    tasks, requests = set(), set()
    for job in jobs:
        receipts = job['provider_receipts']
        if (not job['budget_verified_completed'] or not receipts or len(job['artifacts']) != len(receipts)
                or job['state'] != 'completed' or job['domain'] not in {'image','video'}
                or Counter(job['selected']) != Counter(r['item_id'] for r in receipts)
                or any(r['state'] != 'completed' or r['media_kind'] != job['domain'] for r in receipts)):
            return False
        local = [r for r in owned if r['identities'].get('job_id') == job['job_id']]
        if (not local or local[-1]['event'] != finish or local[-1].get('status') != 'completed'
                or any(r['event'] != observed for r in local[:-1])
                or {r['identities'].get('request_key') for r in local[:-1]} != {r['request_key'] for r in receipts}):
            return False
        for receipt in receipts:
            key, task = receipt['request_key'], receipt['task_id']
            if not key or key in requests:
                return False
            requests.add(key)
            events = [(r.get('operation'), r.get('state')) for r in local[:-1]
                      if r['identities'].get('request_key') == key]
            if job['domain'] == 'image':
                if task is not None or events != [('submit','completed')]:
                    return False
            else:
                if (not task or task in tasks or len(events) < 2 or events[0] != ('submit','accepted')
                        or events[-1] != ('query','completed')
                        or any(pair != ('query','accepted') for pair in events[1:-1])):
                    return False
                tasks.add(task)
    return True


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
        from generation_duration import DURATIONS
        duration = self.selector.removeprefix('generation_domain_') in DURATIONS
        chain = self.selector == 'generation_domain_image_parallel_chain'
        business = report.get('business_passed') if duration or chain else report['passed']
        checked = (pool['complete'] and report['cleanup_complete'] and business is True
                   and len(self.calls) == len(jobs) and all(c['name'] == 'Canary.generate' for c in self.calls)
                   and not self.collector.missing and not any(r['signals'] for r in rows)
                   and verified_jobs(jobs, rows, self.ids['conversation_id']))
        if duration or chain:
            job, = jobs
            if chain:
                import generation_chain
                wire = generation_chain.evidence(self.journal_records(), job['wire_expected'])
            else:
                wire = direct_wire_evidence(self.journal_records(), job['wire_expected'])
            (self.directory / 'wire.json').write_text(json.dumps(wire))
            checked = checked and wire['complete'] and not self.collector.missing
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
        acceptance = runner_claim(claim)
        if duration or chain:
            report['passed'] = checked
            self.flow.save()
        print(json.dumps({'case': self.selector, 'passed': report['passed'],
                          'acceptance': acceptance}), flush=True)

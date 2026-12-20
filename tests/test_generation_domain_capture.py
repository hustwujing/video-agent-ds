"""Offline receipt binding checks. No generation authorization or service calls."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.real_machine_acceptance import ProcessCollector, FileLogCapture, evaluate_collected, evidence_record
from generation_domain_capture import DomainCapture

from generation_domain_capture import verified_jobs


class DomainCaptureTest(unittest.TestCase):
    def setUp(self):
        self.job = dict(job_id='job', approval_id='approval', state='completed', artifacts=['decoded'],
                        selected=['parent'], domain='image', budget_verified_completed=True,
                        provider_receipts=[dict(media_kind='image', item_id='parent', state='completed', task_id='task')])
        self.rows = [dict(event=event, identities=dict(conversation_id='cid', job_id='job'))
                     for event in ('job.start', 'provider.submit.start', 'provider.submit.end', 'job.end')]
        self.rows[0].update(phase='queued')
        self.rows[-1].update(status='completed')
        self.rows[1]['identities']['request_key'] = 'key'
        self.rows[2]['identities']['request_key'] = 'key'
        self.rows[2].update(status='accepted')
        self.rows[2]['identities']['provider_job_id'] = 'task'

        self.rows.insert(3, dict(event='provider.wait.end', status='completed',
                                 identities=dict(self.rows[2]['identities'])))

    def test_worker_resume_is_not_a_second_submission(self):
        ids = self.rows[0]['identities']
        pair = [dict(event=event, phase='await_provider', identities=ids)
                for event in ('job.deferred', 'job.start')]
        for extra, expected in ((pair * 5, True), (pair[:1], False), (pair[1:], False),
                                (pair[::-1], False), (pair + self.rows[1:3], False)):
            observed = self.rows[:3] + extra + self.rows[3:]
            self.assertEqual(verified_jobs([self.job], observed, 'cid'), expected)

    def test_exact_identity_and_cleanup_boundary(self):
        self.assertTrue(verified_jobs([self.job], self.rows, 'cid'))
        self.assertFalse(verified_jobs([self.job], self.rows, 'other'))
        for key, value in [('domain', 'video'), ('state', 'pending'), ('budget_verified_completed', False),
                           ('artifacts', []), ('selected', ['child']), ('job_id', 'replaced')]:
            with self.subTest(field=key):
                self.assertFalse(verified_jobs([{**self.job, key: value}], self.rows, 'cid'))

    def test_real_collector_rebinds_service_bytes_and_missing_job_end_does_not_pass(self):
        selector = 'generation_domain_image'
        root = Path(__file__).resolve().parents[1]
        cases = json.loads((root / 'tests/real_machine_cases.json').read_bytes())['cases']
        case = next(c for c in cases if c['selector'] == selector)
        for omit in (False, True):
            with tempfile.TemporaryDirectory(dir=root / '.data') as directory, \
                    patch('generation_domain_capture.MediaPoolProof') as pool:
                pool.return_value.before = {}
                pool.return_value.finish.return_value = {'complete': True}
                log = Path(directory) / 'media.log'
                log.touch()
                outer = ProcessCollector()
                outer.add_source('process_output')
                capture = FileLogCapture([log], outer)
                report = dict(case=selector, jobs=[], passed=True, cleanup_complete=True)

                def generate(domain, phase, max_credits):
                    report['jobs'].append(self.job)
                    with log.open('a') as stream:
                        for item in self.rows[:-1] if omit else self.rows:
                            stream.write(json.dumps(dict(event=item['event'], phase=item.get('phase'), status=item.get('status'),
                                                         **item['identities'])) + '\n')

                flow = SimpleNamespace(output=Path(directory) / 'report.json', case=dict(cid='cid', tid='tid'),
                                       generate=generate, remaining_credits=lambda: 1, report=report)
                out = StringIO()
                with redirect_stdout(out):
                    audit = DomainCapture(flow, [log])
                    audit.generate('image', 'design')
                    audit.close_capture(True)
                outer.feed('process_output', out.getvalue().encode())
                outer.finish_source('process_output')
                capture.finish()
                gate = evaluate_collected(case, evidence_record(selector, out.getvalue()), outer.report(),
                                          single_selector=True)
                self.assertEqual(gate['status'], 'needs_review' if omit else 'passed', gate['reasons'])

    def test_missing_duplicate_or_foreign_receipt(self):
        for index in range(len(self.rows)):
            self.assertFalse(verified_jobs([self.job], self.rows + [self.rows[index]], 'cid'))
            self.assertFalse(verified_jobs([self.job], self.rows[:index] + self.rows[index + 1:], 'cid'))
        self.assertFalse(verified_jobs([self.job, self.job], self.rows, 'cid'))
        self.rows[2]['identities']['provider_job_id'] = 'other'
        self.assertFalse(verified_jobs([self.job], self.rows, 'cid'))

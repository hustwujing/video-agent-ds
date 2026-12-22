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
                        provider_receipts=[dict(media_kind='image', item_id='parent', state='completed',
                                                task_id=None,request_key='key')])
        ids = dict(conversation_id='cid',job_id='job')
        self.rows = [dict(event='media.direct.observed',identities=dict(ids,request_key='key'),
                          operation='submit',state='completed'),
                     dict(event='media.direct.finishing',identities=ids,status='completed')]

    def test_worker_resume_is_not_a_second_submission(self):
        receipt, = self.job['provider_receipts']
        video = dict(self.job, domain='video',
                     provider_receipts=[dict(receipt,media_kind='video',task_id='original-task')])
        first = dict(self.rows[0],state='accepted')
        query = dict(first,operation='query')
        final = dict(query,state='completed')
        ending = self.rows[-1]
        for extra, expected in (([query]*5, True), ([], True), ([first], False), ([final], False),
                                ([dict(query,state='failed')], False), ([self.rows[0]], False)):
            self.assertEqual(verified_jobs([video],[first,*extra,final,ending],'cid'),expected)
        for rows in ([first,ending], [first,query,ending], [final,ending], [final,first,ending]):
            self.assertFalse(verified_jobs([video],rows,'cid'))
        video['provider_receipts'][0]['task_id'] = None
        self.assertFalse(verified_jobs([video],[first,final,ending],'cid'))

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
                            stream.write(json.dumps(dict(event=item['event'], operation=item.get('operation'),
                                                         state=item.get('state'),status=item.get('status'),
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
        self.rows[0]['identities']['request_key'] = 'other'
        self.assertFalse(verified_jobs([self.job], self.rows, 'cid'))

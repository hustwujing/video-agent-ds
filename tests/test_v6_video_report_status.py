"""Offline report aggregation only; no supplier or database calls."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import run_real_v6_video_acceptance as entry
from run_real_generation_domains import Canary


class VideoReportStatus(unittest.TestCase):
    def run_entry(self, *, verified=True, cleanup=True, process_status='passed', finish_error=False,
                  cleanup_error=False):
        directory = tempfile.TemporaryDirectory(); self.addCleanup(directory.cleanup)
        output = Path(directory.name) / 'report.json'
        class Flow:
            save = Canary.save
            def __init__(self, name, output, *, max_credits):
                self.name, self.output = name, output
                self.report = {'passed': False, 'jobs': [], 'credit_budget': {'max_credits': max_credits}}
                self.case = {'cid': 'owned-cid', 'tid': 'original-turn'}
                self.save()
            def start(self):pass
            def compile_video(self):pass
            def owned_for_submission(self):pass
            def generate(self, *args, **kwargs):
                self.report['jobs'].append({'verified': verified, 'selected': kwargs['selected'],
                    'quote': {'estimated_credits': 1}, 'wire_expected': {'job_id': 'original-job'}})
        audit = Mock()
        audit.call.side_effect = lambda ids, operation, action, summarize: action()
        if finish_error:audit.finish.side_effect = RuntimeError('controlled collector failure')
        else:audit.finish.return_value = {'status': process_status, 'observed_errors': 0}
        argv = ['entry', 'start', '--case', 'duration45', '--output', str(output),
                '--max-credits', '5', '--process-log', str(Path(directory.name) / 'local.log')]
        with ExitStack() as stack:
            stack.enter_context(patch.object(entry, 'direct_preflight'))
            stack.enter_context(patch.object(sys, 'argv', argv))
            stack.enter_context(patch.object(entry, 'workflow_class', return_value=Flow))
            stack.enter_context(patch.object(entry, 'MediaPoolProof'))
            stack.enter_context(patch.object(entry, 'VideoAudit', return_value=audit))
            stack.enter_context(patch('run_real_material_shoot.require_enabled'))
            stack.enter_context(patch('v6_video_fixture_cleanup.cleanup',
                side_effect=RuntimeError('controlled cleanup failure') if cleanup_error else None,
                return_value={'cleanup_complete': cleanup}))
            if finish_error or cleanup_error:
                with self.assertRaisesRegex(RuntimeError, 'controlled .* failure'):entry.main()
            else:entry.main()
        return json.loads(output.read_text()), audit

    def test_success_updates_persisted_default_only_after_all_three_gates(self):
        report, audit = self.run_entry()
        self.assertIs(report['passed'], True)
        self.assertIs(report['business_passed'], True)
        self.assertEqual(report['credit_budget']['max_credits'], 5)
        self.assertIs(report['cleanup_complete'], True)
        self.assertEqual(report['process_review']['status'], 'passed')
        audit.finish.assert_called_once()

    def test_each_missing_or_failed_gate_keeps_report_false(self):
        for kwargs in ({'verified': False}, {'cleanup': False}, {'process_status': 'needs_review'},
                       {'process_status': 'failed'}, {'process_status': None}):
            with self.subTest(kwargs=kwargs):
                report, _ = self.run_entry(**kwargs)
                self.assertIs(report['passed'], False)

    def test_collector_or_cleanup_exception_cannot_leave_a_passed_report(self):
        for kwargs in ({'finish_error': True}, {'cleanup_error': True}):
            with self.subTest(kwargs=kwargs):
                report, _ = self.run_entry(**kwargs)
                self.assertIs(report['passed'], False)
                if kwargs.get('cleanup_error'):
                    self.assertEqual(report['error_type'], 'RuntimeError')


if __name__ == '__main__':unittest.main()

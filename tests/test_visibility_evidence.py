"""Offline-only structure, attribution and exact traceback tests. No SQL or child launch."""
import ast
import inspect
import io
import logging
from pathlib import Path
import re
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.migrate_credit_ledger import _restore
from scripts.real_machine_acceptance import ProcessCollector, REQUIRED_CHECKS, evaluate_collected, evidence_record
from scripts.real_machine_hooks import DirectToolEvidence
from shared import telemetry
from shared.maintenance import restore_into_empty
from visibility_evidence import RESTORES, VisibilityProfile, checksum_trace
from visibility_fault_catalog import CASES, EXPECTED_ERRORS


TESTS = Path(__file__).resolve().parent


class VisibilityContracts(unittest.TestCase):
    def test_catalog_matches_independent_implementations(self):
        catalog = ast.parse((TESTS/'visibility_fault_catalog.py').read_text())
        literals = {node.targets[0].id: ast.literal_eval(node.value)
                    for node in catalog.body if isinstance(node, ast.Assign)}
        self.assertEqual(literals, dict(CASES=CASES, EXPECTED_ERRORS=EXPECTED_ERRORS))
        names = [row[2] for row in CASES]
        self.assertEqual(len(names), len(set(names)))
        self.assertFalse(set(EXPECTED_ERRORS) - set(names))
        self.assertFalse(set(RESTORES) - set(names))
        self.assertTrue(all(row[3].strip() for row in CASES))
        for filename, cls in {(row[0], row[1]) for row in CASES}:
            registered = [name for script, owner, name, _ in CASES if (script, owner) == (filename, cls)]
            if cls:
                module = ast.parse((TESTS.parent/filename).read_text())
                suite = next(node for node in module.body if isinstance(node, ast.ClassDef) and node.name == cls)
                bases = [node.id for node in suite.bases if isinstance(node, ast.Name)]
                if 'IsolatedApp' in bases:
                    self.assertEqual(filename, 'tests/check_credit_views.py')
                    fixture = next(node for node in module.body
                                   if isinstance(node, ast.ClassDef) and node.name == 'IsolatedApp')
                    self.assertFalse(any(isinstance(node, ast.FunctionDef) and node.name.startswith('test_')
                                         for node in fixture.body))
                    bases = [node.id for node in fixture.bases if isinstance(node, ast.Name)]
                self.assertEqual(bases, ['VisibilityEvidence'])
                actual = [node.name for node in suite.body
                          if isinstance(node, ast.FunctionDef) and node.name.startswith('test_')]
            else:
                self.assertEqual(filename, 'tests/run_credit_visibility_browser.py')
                browser = (TESTS/'check_credit_client.cjs').read_text()
                actual = re.findall(r'^  (credit_ui_\w+):', browser, re.M)
                self.assertCountEqual(actual, re.findall(r'case "(credit_ui_\w+)":', browser))
            self.assertCountEqual(actual, registered)

    def test_only_exact_checksum_exception_and_sites(self):
        prefix = 'Traceback (most recent call last):\n  File "<string>", line 1, in <module>\n'
        for function, token in ((_restore, 'maintenance.restore_into_empty(directory)'),
                                (restore_into_empty, 'Backup checksum mismatch')):
            lines, first = inspect.getsourcelines(function)
            index = next(i for i, line in enumerate(lines) if token in line)
            prefix += f'  File "{inspect.getfile(function)}", line {first+index}, in {function.__name__}\n'
            prefix += '    ' + lines[index].strip() + '\n'
        raw = (prefix + 'RuntimeError: Backup checksum mismatch\n').encode()
        self.assertTrue(checksum_trace(raw))
        for invalid in (raw[:-1], raw + b'warning\n', b'ERROR\n' + raw, raw + raw,
                        raw.replace(b'_restore', b'_other'), raw.replace(b'RuntimeError:', b'ValueError:'),
                        raw.replace(b'Backup checksum mismatch', b'Isolated restore mismatch')):
            self.assertFalse(checksum_trace(invalid))

    def test_profile_rejects_unexpected_or_repeated_child(self):
        profile = VisibilityProfile(self.test_profile_rejects_unexpected_or_repeated_child)
        frame = SimpleNamespace(f_code=SimpleNamespace(co_name='_execute_child'),
                                f_globals={'__name__': 'subprocess'}, f_locals={'args': ['wrong']})
        profile.active = True
        profile.pending = ('owned',)
        profile(frame, 'call', None)
        self.assertEqual((profile.external, profile.children), (1, 0))
        frame.f_locals['args'] = ['owned']
        profile(frame, 'call', None)
        profile(frame, 'call', None)
        self.assertEqual((profile.external, profile.children), (2, 1))

    def check_policy(self, selector, logs):
        # Unit fixtures stay in StringIO. No runner, persisted reports, service or tool invocations.
        stream = io.StringIO()
        logger = logging.Logger('in_memory_test_only', level=logging.INFO)
        logger.addHandler(logging.StreamHandler(stream))
        with patch.object(telemetry, 'log', logger), DirectToolEvidence(
                selector, {'execution_id': 'e' * 32}, stream=stream) as evidence:
            def event_fixture():
                for event, fields in logs:
                    telemetry.event(event, **fields)
                return len(logs)

            observed = evidence.call('unit.fixture', event_fixture,
                                     lambda n: dict(result_category='unit', result_count=n),
                                     injection_point=selector)
            for name in REQUIRED_CHECKS:
                evidence.assertion(name, lambda: dict(matched_count=observed))
        collector = ProcessCollector()
        collector.add_source('process_output')
        collector.feed('process_output', stream.getvalue().encode())
        collector.finish_source('process_output')
        case = dict(selector=selector, acceptance_policy=dict(
            schema_version=1, agent_required=False, log_phases=['execution'], expected_errors=EXPECTED_ERRORS[selector]))
        return evaluate_collected(case, evidence_record(selector, stream.getvalue()), collector.report())['status']

    def test_online_raw_rejection_requires_exact_error_and_status(self):
        selector = 'test_online_raw_upload_rejected_before_body'
        data = dict(error_code='attachment_direct_required', error_phase='input_validation',
                    reason='raw_body_for_managed_bucket', status=409)
        logs = [('http.server.end', data)]
        self.assertEqual(self.check_policy(selector, logs), 'passed')
        for wrong in ([], logs * 2, [('http.server.end', dict(data, status=503))]):
            self.assertNotEqual(self.check_policy(selector, wrong), 'passed')

    def test_aggregate_requires_exact_read_rejection(self):
        selector = 'test_balance_rate_disabled'
        data = dict(status_counts={'503': 1}, rejection_counts={'read.rate_disabled': 1}, window_seconds=5)
        self.assertEqual(self.check_policy(selector, [('http.admission.rejected', data)]), 'passed')
        data.update(rejection_counts={'write.rate_disabled': 1})
        self.assertNotEqual(self.check_policy(selector, [('http.admission.rejected', data)]), 'passed')

    def test_outage_requires_both_diagnostic_and_response(self):
        selector = 'test_storage_outage_does_not_zero'
        data = dict(error_code='credit_read_unavailable', error_phase='infrastructure',
                    reason='credit_read_unavailable', attempt=1)
        logs = [('credit.read_unavailable', data), ('http.server.end', dict(data, status=503))]
        self.assertEqual(self.check_policy(selector, logs), 'passed')
        for incorrect in ([], logs[:1], logs[1:] * 2, logs + logs[1:]):
            self.assertNotEqual(self.check_policy(selector, incorrect), 'passed')

    def test_reconnect_requires_one_redis_diagnostic_and_one_refusal(self):
        selector = 'test_same_owner_relogin_after_sse_and_redis_loss'
        data = dict(error_code='state_cache_unavailable', error_phase='state_read',
                    reason='state_cache_unavailable', attempt=1)
        cause = ('state.read.unavailable', dict(data, error_type='ConnectionError'))
        refusal = ('http.server.end', dict(data, status=503))
        self.assertEqual(self.check_policy(selector, [cause, refusal]), 'passed')
        for incorrect in ([], [cause], [refusal], [cause, cause], [refusal, refusal],
                          [cause, refusal, refusal], [cause, (refusal[0], dict(data, status=429))]):
            self.assertNotEqual(self.check_policy(selector, incorrect), 'passed')

    def test_restore_error_exit_is_narrow(self):
        selector = 'test_restore_mismatch_does_not_create_source_tables'
        data = dict(error_code='backup_checksum_mismatch', error_phase='restore',
                    reason='backup_checksum_mismatch', exit_code=1)
        self.assertEqual(self.check_policy(selector, [('credit.restore.checksum', data)]), 'passed')
        for invalid in (0, 2, -9):
            self.assertNotEqual(self.check_policy(selector, [
                ('credit.restore.checksum', dict(data, exit_code=invalid))]), 'passed')


if __name__ == '__main__':
    unittest.main()

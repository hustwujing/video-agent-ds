import json
import unittest

from scripts import real_machine_acceptance as audit


class RealMachineAcceptance(unittest.TestCase):
    def setUp(self):
        self.case = {'selector': 'owned', 'acceptance_policy': {'schema_version': 1,
            'log_phases': ['execution'], 'expected_errors': [], 'agent_required': True}}
        source = {'kind': 'process_output', 'scope': 'owned execution, original IDs',
                  'records': 4, 'sha256': '1' * 64, 'complete': True}
        self.evidence = {'schema_version': 1,
            'process_logs': {'complete': True, 'sources': [source], 'phases': ['execution'], 'errors': []},
            'tool_routing': {'complete': True, 'sources': [source], 'mode': 'agent',
                'calls': [{'id': 'call-1', 'name': 'owned_tool', 'outcome': 'completed'}],
                'checks': {name: {'passed': True, 'evidence': 'verified original call and receipt'}
                           for name in audit.REQUIRED_CHECKS}}}

    def result(self):
        return audit.evaluate(self.case, self.evidence)

    def test_complete_evidence_passes(self):
        self.assertEqual(self.result(), {'status': 'passed', 'reasons': []})

    def test_success_without_process_evidence_needs_review(self):
        self.assertEqual(audit.evaluate(self.case, None)['status'], 'needs_review')

    def test_recovered_unexpected_error_still_fails(self):
        self.evidence['process_logs']['errors'] = [{'code': 'unexpected', 'phase': 'execution',
            'count': 1, 'reason': 'recovered later', 'data': {'exit_code': 1}, 'recovery_asserted': True}]
        self.assertEqual(self.result()['status'], 'failed')

    def test_incomplete_capture_cannot_hide_an_observed_error(self):
        self.evidence['process_logs']['complete'] = False
        self.evidence['process_logs']['errors'] = [{'code': 'unexpected', 'phase': 'execution'}]
        self.assertEqual(self.result()['status'], 'failed')

    def expected(self):
        self.case['acceptance_policy']['expected_errors'] = [{'code': 'fixture_timeout', 'phase': 'execution', 'max_count': 1}]
        self.evidence['process_logs']['errors'] = [{'code': 'fixture_timeout', 'phase': 'execution',
            'count': 1, 'reason': 'injected deadline', 'data': {'timeout_ms': 100}, 'recovery_asserted': True}]

    def test_exact_expected_fault_with_recovery_and_data_passes(self):
        self.expected()
        self.assertEqual(self.result()['status'], 'passed')

    def test_split_error_rows_cannot_bypass_count_limit(self):
        self.expected()
        self.evidence['process_logs']['errors'] *= 2
        self.assertEqual(self.result()['status'], 'failed')

    def test_expected_fault_without_recovery_or_data_is_not_passed(self):
        self.expected()
        self.evidence['process_logs']['errors'][0]['data'] = {}
        self.assertEqual(self.result()['status'], 'needs_review')

    def test_malformed_phase_evidence_never_crashes_or_passes(self):
        self.evidence['process_logs']['phases'] = [{}]
        self.assertEqual(self.result()['status'], 'needs_review')

    def test_malformed_tool_outcome_never_crashes_or_passes(self):
        self.evidence['tool_routing']['calls'][0]['outcome'] = {'invalid': True}
        self.assertEqual(self.result()['status'], 'needs_review')

    def test_missing_scope_or_truncated_source_needs_review(self):
        self.evidence['process_logs']['sources'][0]['complete'] = False
        self.assertEqual(self.result()['status'], 'needs_review')

    def test_no_agent_requires_exact_absence_evidence(self):
        self.case['acceptance_policy']['agent_required'] = False
        self.evidence['tool_routing'].update(mode='not_applicable', reason='isolated SQL only',
                                             agent_calls=False, absence_asserted=True)
        self.assertEqual(self.result()['status'], 'needs_review')
        self.evidence['tool_routing']['agent_calls'] = 0
        self.assertEqual(self.result()['status'], 'passed')
        self.case['acceptance_policy']['agent_required'] = True
        self.assertEqual(self.result()['status'], 'failed')

    def test_detour_assertion_failure_blocks_final_success(self):
        self.evidence['tool_routing']['checks']['dedicated_tools_first']['passed'] = False
        self.assertEqual(self.result()['status'], 'failed')

    def test_repeated_tool_identity_is_incomplete(self):
        self.evidence['tool_routing']['calls'] *= 2
        self.assertEqual(self.result()['status'], 'needs_review')

    def test_later_audit_cannot_overwrite_earlier_failure(self):
        record = json.dumps({'case': 'owned', 'acceptance': self.evidence})
        self.assertEqual(audit.evidence_record('owned', record), self.evidence)
        self.assertIsNone(audit.evidence_record('owned', record + '\n' + record))
        self.assertIsNone(audit.evidence_record('different', record))


if __name__ == '__main__':
    unittest.main()

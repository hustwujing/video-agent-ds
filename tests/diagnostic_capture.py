"""Bind owned diagnostic operations and outcomes to the original test invocation."""
import uuid
from scripts.real_machine_hooks import DirectToolEvidence
from shared import telemetry
from shared.errors import OperationError


class DiagnosticTrace:
    def setUp(self):
        super().setUp()
        self.trace_id = uuid.uuid4().hex
        self.enterContext(telemetry.bind(trace_id=self.trace_id))
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id':self.trace_id}))

    def checked(self, name, invoke, measure):
        def failed(exc):
            if not isinstance(exc, OperationError):
                return {}
            error = exc.failure
            return dict(error_code=error.code, error_phase=error.phase, reason=error.code,
                        side_effect_state=error.side_effect_state, data={'result_count':0})

        return self.trace.call(name, invoke, lambda result: dict(result_category='diagnostic_result',
                               result_count=measure(result)), failure=failed, injection_point=self._testMethodName)

    def verify_trace(self, routes, original, effects, expected):
        def identity():
            self.assertTrue(original)
            self.assertEqual(set(original), {self.trace_id})
            return dict(matched_count=len(original))

        def route():
            self.assertEqual([row['name'] for row in self.trace.calls], routes)
            return dict(result_count=len(self.trace.calls), expected_count=len(routes))

        def unique():
            self.assertEqual(len(effects), expected)
            self.assertEqual(len(set(effects)), expected)
            self.assertEqual(len({item['id'] for item in self.trace.calls}), len(routes))
            return dict(result_count=len(effects), expected_count=expected)

        self.trace.assertion('original_identity_preserved',identity)
        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',unique)

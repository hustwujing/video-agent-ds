"""Three isolated lifecycle selectors: measured hooks and exact fault policy only."""
from scripts.real_machine_hooks import DirectToolEvidence
from shared import telemetry


class OriginalScopeEvidence(DirectToolEvidence):
    """Carry actual scoped IDs into the wrapper events; never rewrite runtime logs."""
    def _emit(self, event, **fields):
        context = telemetry.context.get()
        original = {key: context[key] for key in ('conversation_id', 'turn_id', 'job_id', 'request_key', 'provider_job_id')
                    if context.get(key)}
        return super()._emit(event, **{**original, **fields})


def base_policy(errors):
    return {'schema_version': 1, 'log_phases': ['execution'], 'agent_required': False,
            'expected_errors': errors}


POLICIES = {
    'test_late_terminal_receipt_races_cleanup_without_reopening': base_policy([
        {'code': 'lease_lost', 'phase': 'ownership', 'injection_point': 'late_terminal_receipt_fenced',
         'min_count': 2, 'max_count': 2, 'expected_data': {'result_count': 0}}]),
    'test_duplicate_create_never_calls_provider_twice': base_policy([
        {'code': 'sandbox_create_receipt_timeout', 'phase': 'sandbox_allocation',
         'injection_point': 'original_sandbox_create_receipt_lost', 'min_count': 1, 'max_count': 1,
         'expected_data': {'submit_count': 1, 'result_count': 0}},
        {'code': 'sandbox_allocation_pending', 'phase': 'sandbox_allocation',
         'injection_point': 'original_sandbox_create_receipt_lost', 'min_count': 1, 'max_count': 1,
         'expected_data': {'submit_count': 1, 'result_count': 0}}]),
    'test_installed_native_sdk_does_not_repeat_unknown_post': base_policy([
        {'code': 'director_model_outcome_unknown', 'phase': 'model_request',
         'injection_point': 'native_sdk_reset_after_post', 'min_count': 4, 'max_count': 4,
         'expected_data_by_event': {
             'model.http.stream_error': {'response_bytes': 0, 'request_sent': True},
             'director.model_result': {'model_completed': False},
             'model.http.end': {'response_bytes': 0, 'request_sent': True},
             'tool.end': {'submit_count': 1, 'result_count': 0}}}]),
}

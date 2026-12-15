"""Predeclared exact faults for instrumented owned V6 cases; no observed allowlist."""
EXPECTED_ERRORS = {
    'test_get_and_reference_permissions_never_trigger_model': [
        {'code':'invalid_input','phase':'input_validation','injection_point':'unowned_storyboard_reference',
         'min_count':2,'max_count':2,'expected_data':{'failed_attempt':1}}],
    'test_clarification_then_reply_and_revision_reject_stale_injection': [
        {'code':'invalid_input','phase':'input_validation','injection_point':'stale_storyboard_revision',
         'min_count':2,'max_count':2,'expected_data':{'failed_attempt':1}}],
}

EXPECTED_ERRORS.update({
    'test_completed_model_with_invalid_json_is_not_replayed': [
        {'code':'invalid_input','phase':'response_validation','injection_point':'invalid_storyboard_protocol',
         'min_count':4,'max_count':4,'expected_data':{'model_completed':True}},
        {'code':'subprocess_nonzero_exit','phase':'execution','injection_point':'invalid_storyboard_protocol',
         'min_count':1,'max_count':1,'expected_data':{'exit_code':1}}],
    'test_completed_transport_failure_keeps_original_error_after_replay': [
        {'code':'storyboard_output_incomplete','phase':'model_request','injection_point':'incomplete_model_response',
         'min_count':3,'max_count':3,'expected_data':{'model_completed':True}}],
    'test_original_response_recovers_result_storage_failure_without_second_model': [
        {'code':'storyboard_storage_timeout','phase':'result_storage','injection_point':'result_storage_timeout',
         'min_count':2,'max_count':2,'expected_data':{'model_completed':True}}],
    'test_response_read_failure_retains_completed_fact_and_original_reference': [
        {'code':'storyboard_storage_timeout','phase':'result_storage','injection_point':'original_response_unreadable',
         'min_count':2,'max_count':2,'expected_data':{'model_completed':True}},
        {'code':'storyboard_storage_timeout','phase':'recovery','injection_point':'original_response_unreadable',
         'min_count':2,'max_count':2,'expected_data':{'model_completed':True}}],
    'test_cancel_before_and_after_send_preserves_original_outcome': [
        {'code':'storyboard_cancelled','phase':'model_request','injection_point':'model_transport_cancel',
         'min_count':6,'max_count':6,'expected_data':{'model_completed':False}}],
})

# Lifecycle rules describe explicit faults injected by each test. They never
# exempt unrelated errors or infer a policy from collected output.
_LIFECYCLE_FAULTS = {
 'test_cancelled_parent_does_not_create_a_child': [('turn_cancelled','cancellation',{'resource_count':0})],
 'test_cross_conversation_get_does_not_expose_reference': [('storyboard_not_found','storyboard',{'resource_count':1})],
 'test_get_adopts_late_original_failure_without_reopening_work': [('storyboard_outcome_unknown','storyboard',{'resource_count':1})],
 'test_late_result_only_records_original_operation': [('lease_lost','fencing',{'resource_count':1})],
 'test_lease_expired_between_object_write_and_reserve_is_rejected': [('lease_lost','fencing',{'resource_count':0})],
 'test_process_exit_after_send_is_unknown_and_late_receipt_can_be_explicitly_recovered': [('storyboard_outcome_unknown','recovery',{'revision':1})],
 'test_process_exit_before_send_has_explicit_failure_and_old_worker_cannot_start': [
  ('storyboard_interrupted_before_send','recovery',{'revision':1}),('lease_lost','fencing',{'resource_count':1})],
 'test_raw_response_checkpoint_is_immutable_and_does_not_publish_after_takeover': [
  ('storyboard_response_conflict','response_storage',{'resource_count':1}),
  ('storyboard_response_identity_mismatch','response_storage',{'resource_count':1}),
  ('storyboard_original_result_pending','recovery',{'revision':1})],
 'test_recovery_rejects_wrong_revision_object_or_cancelled_current_parent': [
  ('storyboard_context_mismatch','storyboard',{'resource_count':1}),
  ('storyboard_receipt_mismatch','storyboard',{'resource_count':1}),
  ('turn_cancelled','cancellation',{'resource_count':1})],
 'test_reply_revision_cas_allows_only_one_concurrent_answer': [('storyboard_version_conflict','storyboard',{'resource_count':2})],
 'test_request_budget_failure_rolls_back_revision_and_operation': [('storyboard_budget_exhausted','storyboard',{'resource_count':1})],
 'test_takeover_keeps_known_model_completion_when_local_result_was_not_saved': [('storyboard_original_response_missing','recovery',{'revision':1})],
 'test_unknown_result_blocks_revision_without_releasing_history': [('storyboard_outcome_unknown','storyboard',{'resource_count':1})],
}
for _selector, _faults in _LIFECYCLE_FAULTS.items():
 EXPECTED_ERRORS[_selector]=[{'code':code,'phase':phase,'injection_point':_selector,
     'min_count':1,'max_count':1,'expected_data':data} for code,phase,data in _faults]

# These two stages share a normalized failure but expose different measured facts.
EXPECTED_ERRORS['test_request_budget_failure_rolls_back_revision_and_operation'][0].update(
 min_count=2,max_count=2,expected_data_by_event={
  'storyboard.budget_rejected':{'used':1,'requested':1,'limit':1},
  'tool.end':{'resource_count':1}})
EXPECTED_ERRORS['test_original_recovery_cannot_create_a_missing_attempt']=[{
 'code':'provider_submission_unknown','phase':'reconciliation',
 'injection_point':'test_original_recovery_cannot_create_a_missing_attempt','min_count':2,'max_count':2,
 'expected_data_by_event':{'provider.original_missing':{'actual_rows':0,'expected_rows':1},'tool.end':{'result_count':0}}}]
# A failed direct call records both the original runtime error and refusal to
# repeat an already completed/unknown side effect; neither event is ignored.
EXPECTED_ERRORS['test_completed_model_with_invalid_json_is_not_replayed'][0].update(min_count=6,max_count=6)
EXPECTED_ERRORS['test_completed_transport_failure_keeps_original_error_after_replay'][0].update(min_count=6,max_count=6)
EXPECTED_ERRORS['test_original_response_recovers_result_storage_failure_without_second_model'][0].update(min_count=3,max_count=3)
for _rule in EXPECTED_ERRORS['test_response_read_failure_retains_completed_fact_and_original_reference']:
 _rule.update(min_count=3,max_count=3)
EXPECTED_ERRORS['test_cancel_before_and_after_send_preserves_original_outcome']=[
 {'code':'storyboard_cancelled','phase':'model_request','injection_point':'model_transport_cancel',
  'min_count':7,'max_count':7,'expected_data':{'model_completed':False}},
 {'code':'cancelled','phase':'model_request','injection_point':'model_transport_cancel',
  'min_count':2,'max_count':2,'expected_data':{'model_completed':False}}]

_STORAGE_FAULTS={
 'test_cancellation_reaps_inflight_transfer':('storyboard_storage_interrupted',100000,'storage'),
 'test_immutable_roundtrip_and_corruption_are_checked_in_child':('stored_file_corrupt',14,'storyboard'),
 'test_missing_original_logs_specific_cause_and_bounded_data':('stored_file_missing',23,'storyboard'),
 'test_oversize_reference_does_not_create_output':('storyboard_storage_failed',8388609,'storyboard'),
 'test_slow_trickle_has_total_deadline_and_no_retry':('storyboard_storage_timeout',100000,'storyboard'),
}
for _selector,(_code,_bytes,_phase) in _STORAGE_FAULTS.items():
 EXPECTED_ERRORS[_selector]=[{'code':_code,'phase':_phase,'injection_point':_selector,'min_count':2,'max_count':2,
  'expected_data_by_event':{'storyboard.storage_result':{'object_bytes':_bytes},'tool.end':{'actual_bytes':_bytes}}}]
EXPECTED_ERRORS['test_schema_drift_rejects_before_creating_missing_table']=[{
 'code':'schema_drift','phase':'schema_validation','injection_point':'test_schema_drift_rejects_before_creating_missing_table',
 'min_count':1,'max_count':1,'expected_data':{'resource_count':1}}]
EXPECTED_ERRORS['test_v5_layout_rejects_unknown_order_type_index_and_comment_before_ddl']=[{
 'code':'schema_drift','phase':'schema_validation','injection_point':'test_v5_layout_rejects_unknown_order_type_index_and_comment_before_ddl',
 'min_count':4,'max_count':4,'expected_data':{'resource_count':1}}]
EXPECTED_ERRORS['test_cancel_interrupts_real_blocked_response_headers_without_another_post']=[{
 'code':'turn_cancelled','phase':'cancellation','injection_point':'test_cancel_interrupts_real_blocked_response_headers_without_another_post',
 'min_count':1,'max_count':1,'expected_data':{'submit_count':1,'request_sent':True}}]

EXPECTED_ERRORS['test_unavailable_and_partial_checks_are_never_reported_as_pass']=[{
 'code':'video_tech_check_unavailable','phase':'technical_check',
 'injection_point':'test_unavailable_and_partial_checks_are_never_reported_as_pass','min_count':2,'max_count':2,
 'expected_data_by_event':{'video.tech_check_failed':{'path_exists':False},'tool.end':{'result_count':5}}}]

EXPECTED_ERRORS['test_cancel_interrupts_real_blocked_response_headers_without_another_post'].append({
 'code':'storyboard_outcome_unknown','phase':'model_request',
 'injection_point':'test_cancel_interrupts_real_blocked_response_headers_without_another_post',
 'min_count':2,'max_count':2,'expected_data':{'model_completed':False,'request_sent':True,'response_bytes':0}})

# Exact research fences: actual ValueError/lease/transaction/schema failures.
_RESEARCH_INVALID_COUNTS = {
    'test_actual_finish_blocks_until_exact_selection_and_preserves_unselected_guard':2,
    'test_explicit_skip_releases_pending_without_authorizing_candidate':1,
    'test_click_rollback_owner_and_revision_preserve_pending':3,
    'test_independent_same_label_groups_cannot_be_merged_or_silently_cleared':2,
    'test_concurrent_clicks_commit_only_one_exact_selection':1,
    'test_design_exact_pack_source_and_layer_exemptions':6,
    'test_pending_budget_does_not_count_preserved_completed_history':1,
    'test_partial_refresh_replaces_exact_group_and_old_revision_cannot_select':2,
    'test_concurrent_search_admission_reserves_one_job_with_two_group_headroom':2,
    'test_malformed_batch_fails_as_input_without_sql_or_side_effect':4,
}
for _selector,_count in _RESEARCH_INVALID_COUNTS.items():
    EXPECTED_ERRORS[_selector]=[{'code':'invalid_input','phase':'input_validation','injection_point':_selector,
        'min_count':_count,'max_count':_count,'expected_data':{'result_count':0}}]
for _selector,_code,_phase in (
    ('test_cancelled_late_completion_never_creates_pending_group','lease_lost','ownership'),
    ('test_finish_rollback_preserves_original_running_job_and_replays_no_search','injected_finish_rollback','persistence'),
    ('test_drift_rejected_before_missing_table_creation','schema_drift','schema_validation')):
    EXPECTED_ERRORS[_selector]=[{'code':_code,'phase':_phase,'injection_point':_selector,
        'min_count':1,'max_count':1,'expected_data':{'result_count':0}}]
for _selector in ('test_pending_research_blocks_real_tool_before_compilation_and_receipt',
                  'test_new_pending_group_during_actual_cli_cannot_publish_late_plan',
                  'test_confirmed_character_rejects_ambiguous_text_design_and_accepts_scene'):
    EXPECTED_ERRORS[_selector]=[{'code':'invalid_input','phase':'input_validation','injection_point':_selector,
        'min_count':2,'max_count':2,'expected_data_by_event':{
            'tool.end':{'result_count':0},'tool.correction.allowed':{'failed_attempt':1,'retry_limit':5}}}]

EXPECTED_ERRORS['test_sequence_revision_execution_and_lease_rollback_emit_nothing']=[
 {'code':code,'phase':phase,'injection_point':'test_sequence_revision_execution_and_lease_rollback_emit_nothing',
  'min_count':count,'max_count':count,'expected_data':{'result_count':0}}
 for code,phase,count in (('invalid_input','input_validation',3),('lease_lost','ownership',1))]

for _selector,_count in {
 'test_unrelated_gate_control_fields_are_never_exempt_from_preservation':5,
 'test_target_card_revision_change_is_not_hidden_by_allowed_expiry':1,
 'test_wrong_usage_decrement_is_rejected_before_ready':1,
 'test_zero_release_usage_mtime_cannot_change':1,
 'test_unrelated_reference_release_is_rejected':1,
}.items():
 EXPECTED_ERRORS[_selector]=[{'code':'migration_preservation_failed','phase':'migration_verification',
  'injection_point':_selector,'min_count':_count,'max_count':_count,'expected_data':{'result_count':0}}]
for _selector in ('test_verification_index_capacity_exhaustion_never_marks_ready','test_verification_disk_failure_never_marks_ready'):
 EXPECTED_ERRORS[_selector]=[{'code':'migration_guard_storage_failed','phase':'migration_verification',
  'injection_point':_selector,'min_count':1,'max_count':1,'expected_data':{'result_count':0}}]

EXPECTED_ERRORS['test_interrupted_projection_keeps_backup_and_restarts_without_ready']=[{
 'code':'injected_process_exit','phase':'migration_verification',
 'injection_point':'test_interrupted_projection_keeps_backup_and_restarts_without_ready',
 'min_count':1,'max_count':1,'expected_data':{'resource_count':1}}]
EXPECTED_ERRORS['test_control_json_row_and_batch_limits_fail_before_projection']=[{
 'code':'migration_guard_resource_limit','phase':'migration_verification',
 'injection_point':'test_control_json_row_and_batch_limits_fail_before_projection',
 'min_count':2,'max_count':2,'expected_data':{'result_count':0}}]
for _selector,_count in (('test_historical_stage_preserves_all_original_columns_and_v6_runs_outside',1),
                         ('test_partial_historical_stage_never_implies_v6_ready',2)):
 EXPECTED_ERRORS[_selector]=[{'code':'schema_incomplete','phase':'schema_validation','injection_point':_selector,
  'min_count':_count,'max_count':_count,'expected_data':{'result_count':0}}]
EXPECTED_ERRORS['test_historical_verifier_cannot_be_used_without_offline_authority']=[{
 'code':'maintenance_required','phase':'migration_validation','injection_point':'test_historical_verifier_cannot_be_used_without_offline_authority',
 'min_count':1,'max_count':1,'expected_data':{'result_count':0}}]
EXPECTED_ERRORS['test_historical_v4_rejects_unrelated_card_control_mutation']=[{
 'code':'migration_preservation_failed','phase':'migration_verification','injection_point':'test_historical_v4_rejects_unrelated_card_control_mutation',
 'min_count':1,'max_count':1,'expected_data':{'result_count':0}}]

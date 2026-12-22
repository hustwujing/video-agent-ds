"""Predeclared exact faults for instrumented owned V6 cases; no observed allowlist."""
EXPECTED_ERRORS = {
    'test_per_target_invalidation_preserves_original_approval_history': [
        {'code': 'approval_scope_fixture_rejected', 'phase': 'approval',
         'injection_point': 'stale_scope_approval', 'min_count': 2, 'max_count': 2,
         'expected_data_by_event': {'http.server.end': {'status': 409}}}],
    'test_cache_miss_and_unavailable_never_read_database': [
        dict(code='redis_unavailable', phase='priority_read',
             injection_point='test_cache_miss_and_unavailable_never_read_database',
             min_count=1,max_count=1,expected_data=dict(failed_count=1))],
    'test_cache_update_failure_does_not_rollback_committed_task_or_counts': [
        dict(code='redis_unavailable', phase='priority_publish',
             injection_point='test_cache_update_failure_does_not_rollback_committed_task_or_counts',
             min_count=1,max_count=1,expected_data=dict(failed_count=1))],
    'test_grid_decomposition_has_no_audit_or_adaptation_instructions': [
        {'code':'vision_timeout','phase':'reference_analysis','injection_point':'vision_timeout',
         'min_count':1,'max_count':1,'expected_data':{'submit_count':1}}],
    'test_fifth_preview_is_rendered_in_real_bounded_ffmpeg_sheet': [
        {'code':'preview_limit','phase':'input_validation','injection_point':'preview_limit',
         'min_count':1,'max_count':1,'expected_data':{'result_count':0}}],
    'test_failed_refinement_preserves_originals_and_diagnostic': [
        {'code':'discovery_source_unavailable','phase':'reference_research','injection_point':'title_timeout',
         'min_count':1,'max_count':1,'expected_data':{'result_count':1}}],
    'test_settings_change_during_refresh_prevents_publication': [
        {'code':'invalid_input','phase':'input_validation','injection_point':'test_settings_change_during_refresh_prevents_publication',
         'min_count':1,'max_count':1,'expected_data':{'result_count':0}}],
    'test_get_and_reference_permissions_never_trigger_model': [
        {'code':'invalid_input','phase':'input_validation','injection_point':'unowned_storyboard_reference',
         'min_count':2,'max_count':2,'expected_data':{'failed_attempt':1}}],
    'test_segment_revision_changed_during_compilation_cannot_publish': [
        {'code':'invalid_input','phase':'input_validation','injection_point':'segment_revision_during_compile',
         'min_count':2,'max_count':2,'expected_data_by_event':{
             'tool.correction.allowed':{'failed_attempt':1,'retry_limit':5},
             'tool.end':{'failed_attempt':1,'submit_count':2}}}],
    'test_clarification_then_reply_and_revision_reject_stale_injection': [
        {'code':'invalid_input','phase':'input_validation','injection_point':'stale_storyboard_revision',
         'min_count':2,'max_count':2,'expected_data':{'failed_attempt':1}}],
}

EXPECTED_ERRORS.update({
    'test_completed_model_with_invalid_json_is_not_replayed': [
        {'code':'storyboard_response_invalid','phase':'response_validation','injection_point':'invalid_storyboard_protocol',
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
 'test_frozen_model_survives_default_change_but_removal_blocks_new_calls': [('storyboard_model_removed','storyboard',{'resource_count':1})],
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
 'test_oversize_reference_does_not_create_output':('storyboard_object_size_invalid',8388609,'storyboard'),
 'test_slow_trickle_has_total_deadline_and_no_retry':('storyboard_storage_timeout',100000,'storyboard'),
}
for _selector,(_code,_bytes,_phase) in _STORAGE_FAULTS.items():
 EXPECTED_ERRORS[_selector]=[{'code':_code,'phase':_phase,'injection_point':_selector,'min_count':2,'max_count':2,
  'expected_data_by_event':{'storyboard.storage_result':{'object_bytes':_bytes},'tool.end':{'actual_bytes':_bytes}}}]
EXPECTED_ERRORS['test_catalog_encoder_uses_its_own_bound_and_keeps_storyboard_limit']=[
 {'code':'storyboard_object_size_invalid','phase':'storyboard',
  'injection_point':'test_catalog_encoder_uses_its_own_bound_and_keeps_storyboard_limit','min_count':2,'max_count':2,
  'expected_data_by_event':{'storyboard.storage_result':{'object_bytes':8388609,'maximum_bytes':8388608},
                            'tool.end':{'actual_bytes':0}}},
 {'code':'catalog_encoder_object_size_invalid','phase':'catalog_encoder',
  'injection_point':'test_catalog_encoder_uses_its_own_bound_and_keeps_storyboard_limit','min_count':2,'max_count':2,
  'expected_data_by_event':{'catalog_encoder.storage_result':{'object_bytes':8388609,'maximum_bytes':8388608},
                            'tool.end':{'actual_bytes':8388609}}}]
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
    'test_probe_excludes_implicit_use_and_adopts_only_clicked_video':1,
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

# Each real generation batch rotates its lease twice and probes the old owner.
# The two fatal scenarios use one disposable job per concurrency setting.
for selector in (
    'test_pending_receipts_do_not_starve_later_shots_after_takeover',
    'test_collection_retry_keeps_all_original_receipts_without_new_submissions',
    'test_cancelled_job_still_reconciles_every_accepted_shot',
    'test_approved_batch_starts_all_items_once_with_bounded_concurrency',
    'test_pending_images_do_not_starve_siblings_after_takeover',
    'test_image_collection_retries_original_receipts_without_resubmission',
    'test_cancelled_image_job_reconciles_all_accepted_siblings',
    'test_cancelled_image_dag_still_reconciles_previously_accepted_children',
    'test_cancelled_image_takeover_recovers_originals_without_local_references',
    'test_cancelled_video_takeover_recovers_originals_without_local_references',
    'test_independent_images_submit_once_with_bounded_parallelism',
    'test_fatal_original_image_still_drains_accepted_siblings_outside_current_wave',
    'test_fatal_original_video_still_drains_accepted_siblings_outside_current_wave',
):
    EXPECTED_ERRORS[selector] = [{'code':'lease_lost','phase':'ownership','injection_point':selector,
        'min_count':2,'max_count':2,'expected_data':{'result_count':0}}]
    if 'collection_retr' in selector:
        EXPECTED_ERRORS[selector].append({'code':'COLLECTION_FAILED','phase':'collection','injection_point':selector,
            'min_count':2,'max_count':2,'expected_data':{'result_count':7}})
    if 'fatal_original' in selector:
        EXPECTED_ERRORS[selector].append({'code':'TASK_FAILED','phase':'collection','injection_point':selector,
            'min_count':2,'max_count':2,'expected_data':{'result_count':0}})
for domain in ('image','video'):
    selector = f'test_unknown_{domain}_submission_never_switches_route_or_resubmits'
    EXPECTED_ERRORS[selector] = [
        {'code':'UPSTREAM_ERROR','phase':'submission','injection_point':selector,
         'min_count':1,'max_count':1,'expected_data':{'result_count':0}},
        {'code':'SUBMISSION_UNKNOWN','phase':'reconciliation','injection_point':selector,
         'min_count':2,'max_count':2,'expected_data':{'result_count':1}}]
selector = 'test_full_provider_budget_never_switches_video_or_image_route'
EXPECTED_ERRORS[selector] = [{'code':'PROVIDER_CAPACITY','phase':'admission','injection_point':selector,
    'min_count':4,'max_count':4,'expected_data':{'result_count':1}}]

# Owned provider fixtures use the real request ledger, with injected refusals.
for selector, faults in {
    'test_removed_model_blocks_fresh_call_but_original_receipt_is_still_read': [
        ('generation_reconfirmation_required','authorization',2)],
    'test_mutated_frozen_settings_and_missing_model_never_reach_provider': [
        ('generation_reconfirmation_required','authorization',2)],
    'test_progress_receipts_have_indexed_hard_bound': [('invalid_input','input_validation',1)],
    'test_partial_rejection_visible_while_original_request_still_running': [
        ('INSUFFICIENT_CREDIT','submission',1)],
    'test_installed_cli_queue_refusal_releases_slot_and_keeps_original_receipt': [
        ('PROVIDER_QUEUE_FULL','submission',2)],
    'test_known_rejections_apply_to_images_and_videos_without_message_matching': [
        ('INSUFFICIENT_CREDIT','submission',2)],
    'test_new_codes_http_status_and_rejection_text_alone_remain_unknown': [
        ('UNRECOGNIZED_NEW_CODE','submission',1), ('UPSTREAM_ERROR','submission',3),
        ('INVALID_ARGUMENT','submission',1)],
    'test_untrusted_conflicting_acceptance_never_polls_or_replays': [('INVALID_ARGUMENT','submission',3)],
    'test_late_rejection_settles_only_original_request_after_parent_lease_loss': [
        ('INVALID_ARGUMENT','submission',1)],
}.items():
    EXPECTED_ERRORS[selector] = [
        {'code':code, 'phase':phase, 'injection_point':selector, 'min_count':count, 'max_count':count,
         'expected_data':{'result_count':0}} for code, phase, count in faults]

selector = 'test_installed_cli_queue_refusal_releases_slot_and_keeps_original_receipt'
EXPECTED_ERRORS[selector].append({'code':'subprocess_nonzero_exit','phase':'execution',
    'injection_point':selector,'min_count':2,'max_count':2,'expected_data':{'exit_code':1}})

for selector, count in (
    ('test_video_requires_script_consent_and_bad_scope_never_consumes', 1),
    ('test_private_execution_projection_ignores_forged_json_and_survives_progress', 1),
    ('test_provider_original_receipt_survives_scope_change_and_forbids_new_paid_target', 1),
):
    EXPECTED_ERRORS[selector] = [{'code':'invalid_input','phase':'input_validation',
        'injection_point':selector,'min_count':count,'max_count':count,'expected_data':{'result_count':0}}]
for selector,code,phase in (
    ('test_video_requires_script_consent_and_bad_scope_never_consumes','generation_reconfirmation_required','authorization'),
    ('test_provider_original_receipt_survives_scope_change_and_forbids_new_paid_target','direct_identity_conflict','reconciliation'),
):
    EXPECTED_ERRORS[selector].append({'code':code,'phase':phase,'injection_point':selector,
                                      'min_count':1,'max_count':1,'expected_data':{'result_count':0}})
selector = 'test_full_image_queue_rolls_back_consumption_then_accepts_after_release'
EXPECTED_ERRORS[selector] = [{'code':'queue_full','phase':'admission',
    'injection_point':selector,'min_count':2,'max_count':2,'expected_data_by_event':{
        'admission.rejected':{'total':1,'limit':1}, 'tool.end':{'result_count':0}}}]

for selector in (
    'test_url_group_state_change_rejects_other_drift_before_any_persistent_ddl',
    'test_approval_index_upgrade_rejects_other_drift_before_new_tables',
    'test_writer_drift_preflight_precedes_missing_settings_ddl',
    'test_old_storyboard_unknown_drift_blocks_all_persistent_changes',
    'test_old_index_build_drift_blocks_all_ddl',
    'test_all_tables_first_install_and_idempotent_rerun_preserve_original_columns',
):
    code = 'offline_required' if selector.startswith('test_all_tables_') else 'schema_drift'
    EXPECTED_ERRORS[selector] = [{'code':code,'phase':'schema_validation',
        'injection_point':selector,'min_count':1,'max_count':1,'expected_data':{'result_count':0}}]

# Exact SQL branch failures. The invocation and committed operation counts are asserted independently.
for selector, faults in {
    'test_two_connections_accept_identical_create_once': [('scriptwriter_disabled', 'script_writer')],
    'test_concurrent_answers_cas_and_clarification_has_no_artifact_version': [('scriptwriter_version_conflict', 'script_writer')],
    'test_cancel_expiry_and_cross_conversation_never_reserve': [('lease_lost', 'ownership'), ('cancelled', 'cancellation'), ('scriptwriter_not_found', 'script_writer')],
    'test_frozen_settings_survive_configuration_change_and_new_prepare_race': [('scriptwriter_settings_changed', 'script_writer')],
    'test_local_edit_consumes_no_model_budget_and_invalid_publish_rolls_back': [('scriptwriter_settings_changed', 'script_writer')],
    'test_unknown_blocks_new_revision_and_late_failure_cannot_weaken_fact': [('scriptwriter_outcome_unknown', 'script_writer')],
    'test_late_result_requires_current_parent_and_exact_original_version': [('lease_lost', 'ownership'), ('scriptwriter_artifact_conflict', 'script_writer'), ('scriptwriter_receipt_mismatch', 'script_writer'), ('scriptwriter_result_conflict', 'script_writer')],
    'test_takeover_keeps_checkpoint_and_global_model_completed_fact': [('scriptwriter_response_identity_mismatch', 'script_writer'), ('scriptwriter_response_conflict', 'script_writer')],
    'test_budget_and_event_failure_rollback_task_and_operation': [('writer_event_rollback', 'event_publication'), ('scriptwriter_budget_exhausted', 'script_writer')],
}.items():
    EXPECTED_ERRORS[selector] = [
        {'code':code, 'phase':phase, 'injection_point':selector,
         'min_count':1, 'max_count':1, 'expected_data':{'result_count':0}}
        for code,phase in faults
    ]


def writer_cli_exit(selector, count):
    return {'code':'subprocess_nonzero_exit', 'phase':'execution', 'injection_point':selector,
            'min_count':count, 'max_count':count, 'expected_data':{'exit_code':1}}


for selector, code, phase, count in (
    ('test_invalid_completed_response_retains_original_error_without_replay','scriptwriter_response_invalid','response_validation',5),
    ('test_model_capacity_rejection_records_no_send_and_no_automatic_retry','director_model_capacity','admission',3),
    ('test_storage_failure_recovers_original_response_in_same_tool_without_second_model',
     'scriptwriter_storage_timeout','result_storage',3),
):
    completed = phase != 'admission'
    EXPECTED_ERRORS[selector] = [{'code':code, 'phase':phase, 'injection_point':selector,
        'min_count':count, 'max_count':count, 'expected_data_by_event':{
            'script_writer.step_failed':{'revision':1,'model_completed':completed},
            'tool.retry.blocked':{'model_completed':completed,'retry_limit':0},
            'tool.end':{'result_count':0}}}]
    if phase == 'response_validation':
        EXPECTED_ERRORS[selector].append(writer_cli_exit(selector, 1))

selector = 'test_user_cannot_supply_private_context_or_override_model_and_script_converts_locally'
EXPECTED_ERRORS[selector] = [writer_cli_exit(selector, 2),
    {'code':'invalid_input', 'phase':'input_validation', 'injection_point':selector,
     'min_count':4, 'max_count':4, 'expected_data_by_event':{
         'tool.correction.allowed':{'failed_attempt':1,'retry_limit':5}, 'tool.end':{'result_count':0}}}]


for selector, count in (
    ('test_confirm_is_exact_idempotent_owner_bound_and_never_paid_authorization',1),
    ('test_new_draft_rejects_stale_card_and_clears_old_confirmation',1),
    ('test_inline_edit_queues_original_line_ids_and_host_creates_unconfirmed_next_card',2),
    ('test_confirmation_and_continuation_rollback_atomically',1),
):
    rollback = selector == 'test_confirmation_and_continuation_rollback_atomically'
    EXPECTED_ERRORS[selector] = [{'code':'queue_rollback' if rollback else 'invalid_input',
        'phase':'continuation' if rollback else 'input_validation', 'injection_point':selector,
        'min_count':count, 'max_count':count, 'expected_data':{'result_count':0}}]

for selector in ('test_source_revision_change_between_storyboard_and_plan_is_rejected',
                 'test_invalid_structural_edit_does_not_reserve_an_operation'):
    EXPECTED_ERRORS[selector] = [
        {'code':'invalid_input', 'phase':'input_validation', 'injection_point':selector,
         'min_count':2, 'max_count':2, 'expected_data_by_event':{
             'tool.correction.allowed':{'failed_attempt':1,'retry_limit':5}, 'tool.end':{'result_count':0}}}]
    if selector == 'test_invalid_structural_edit_does_not_reserve_an_operation':
        EXPECTED_ERRORS[selector].append(writer_cli_exit(selector, 1))


for selector, faults in {
    'test_concurrent_cold_load_transfers_once_and_other_requests_leave_promptly': [('encoder_busy',1,24)],
    'test_failure_backoff_keeps_old_encoder_and_recovery_uses_exact_new_object': [
        ('encoder_transfer_timeout',1,0),('encoder_backoff',1,16)],
    'test_reference_bounds_reject_before_transfer_and_do_not_return_other_collection': [('encoder_unavailable',5,0)],
    'test_corrupt_object_never_publishes_and_expired_request_does_not_load': [
        ('encoder_corrupt',1,0),('encoder_unavailable',1,0)],
}.items():
    EXPECTED_ERRORS[selector] = [
        {'code':code,'phase':'encoder_load','injection_point':selector,'min_count':count,
         'max_count':count,'expected_data':{'result_count':size}} for code,count,size in faults]


for selector, codes in {
    'test_spool_initialization_failure_closes_original_sqlite_connection': ['invalid_spool_schema'],
    'test_wall_clock_and_lease_cancellation_reap_blocked_training': ['training_timeout','lease_lost'],
    'test_clean_checkout_still_rejects_broken_shared_asset_contract': ['invalid_template'],
    'test_clean_checkout_still_rejects_broken_adapter_policy': ['invalid_template'],
    'test_existing_local_packs_are_not_mistaken_for_clean_checkout': ['invalid_template'],
}.items():
    EXPECTED_ERRORS[selector] = [
        {'code':code,'phase':'offline_validation' if code=='invalid_template' else 'training',
         'injection_point':selector,'min_count':1,'max_count':1,'expected_data':{'result_count':0}}
        for code in codes]


for selector, errors in {
    'test_invalid_writer_focus_cannot_replace_original_pointer': [
        ('scriptwriter_not_found','script_writer'),('scriptwriter_version_conflict','script_writer'),
        ('lease_lost','ownership')],
    'test_deleted_conversation_rejects_focus_and_archives_pointer_without_touching_other_owner': [('lease_lost','ownership')],
    'test_expired_lease_and_foreign_input_fail_before_object_read': [
        ('context_identity_invalid','context_refresh'),('lease_lost','ownership')],
    'test_cancelled_turn_cannot_refresh_cached_or_new_context': [('lease_lost','ownership')],
    'test_writer_wrong_object_identity_blocks_model_and_clears_cache': [('context_identity_invalid','context_refresh')],
}.items():
    EXPECTED_ERRORS[selector] = [{'code':code,'phase':phase,'injection_point':selector,'min_count':1,
        'max_count':1,'expected_data':{'result_count':0}} for code,phase in errors]

for selector, code in (
    ('test_corrupt_object_clears_summary_and_does_not_poison_future_recovery','stored_file_corrupt'),
    ('test_context_failure_creates_no_model_intent_or_upstream_request','stored_file_missing'),
):
    EXPECTED_ERRORS[selector] = [{'code':code,'phase':'director_memory','injection_point':selector,
        'min_count':2,'max_count':2,'expected_data_by_event':{
            'director_memory.storage_result':{'object_bytes':142,'maximum_bytes':33554432},
            'tool.end':{'result_count':0}}}]

for selector, code, phase in (
    ('test_context_failure_creates_no_model_intent_or_upstream_request','director_context_unavailable','context_restore'),
    ('test_actual_http_requests_refresh_between_steps_and_preserve_duplicate_fence','director_model_duplicate','admission'),
):
    EXPECTED_ERRORS.setdefault(selector,[]).append({'code':code,'phase':phase,'injection_point':selector,
        'min_count':1,'max_count':1,'expected_data':{'status':400,'request_sent':False}})


for selector,count in (
    ('test_over_budget_files_are_rejected_before_the_first_upload',1),
    ('test_empty_directories_and_hidden_files_cannot_bypass_enumeration_bound',2),
    ('test_symbolic_link_is_rejected_without_uploading_prior_files',1),
    ('test_changed_files_rejected_before_any_upload',1),
    ('test_checkpoint_does_not_reset_original_write_budget',1),
    ('test_changed_after_preflight_is_refused_before_storage_write',1),
):
    EXPECTED_ERRORS[selector] = [{'code':'snapshot_rejected','phase':'workspace_preflight',
        'injection_point':selector,'min_count':count,'max_count':count,'expected_data':{'result_count':0}}]


for selector, faults in {
    'test_trickle_cannot_extend_total_deadline_and_does_not_resubmit': [
        ('storyboard_outcome_unknown','storyboard',1),('storyboard_outcome_unknown','model_request',2)],
    'test_truncated_eof_and_cancel_keep_original_unknown': [
        ('storyboard_outcome_unknown','storyboard',1),('storyboard_outcome_unknown','model_request',4),
        ('cancelled','cancellation',1)],
    'test_known_truncation_and_bad_content_preserve_completed_fact': [
        ('storyboard_output_incomplete','storyboard',3),('storyboard_output_incomplete','model_request',3)],
}.items():
    EXPECTED_ERRORS[selector] = [
        {'code':code,'phase':phase,'injection_point':selector,'min_count':count,'max_count':count,
         'expected_data':({'request_sent':True,'model_completed':code!='storyboard_outcome_unknown'}
                          if phase=='model_request' else {'result_count':0})}
        for code,phase,count in faults]


for selector,count in (
    ('test_role_tag_and_variant_precedence_check_actual_compiler_selection',4),
    ('test_alias_resolution_cannot_publish_without_actual_click',2),
    ('test_automatic_visual_style_requires_selected_variant_not_default',2),
    ('test_catalog_manifest_cannot_impersonate_an_upload_by_raw_flags',2),
    ('test_historical_plan_edits_and_removal_need_no_invented_origin_or_consent',2),
    ('test_missing_cli_adoption_receipt_cannot_publish_even_for_nonbinding_patch',2),
    ('test_per_shot_variant_switch_requires_exact_second_click',2),
    ('test_subtitles_and_nonbinding_batch_do_not_require_reconfirming_existing_cast',2),
    ('test_writer_rejects_unconfirmed_library_cast_before_intent_and_cli',2),
    ('test_actual_approval_tool_blocks_until_user_reviews_and_keeps_fee_separate',2),
):
    EXPECTED_ERRORS[selector] = [
        {'code':'invalid_input','phase':'input_validation','injection_point':selector,
         'min_count':count,'max_count':count,'expected_data_by_event':{
             'tool.correction.allowed':{'failed_attempt':1,'retry_limit':5},'tool.end':{'result_count':0}}}]


for selector, code, phase in (
    ('test_first_install_seeds_exact_roles_and_requires_maintenance','settings_migration_rejected','preflight'),
    ('test_migration_rerun_preserves_existing_settings_and_rejects_drift','settings_migration_rejected','preflight'),
    ('test_deleted_conversation_preserves_writer_versions_receipts_and_full_page_bytes','lease_lost','ownership'),
    ('test_real_tool_freezes_full_pages_without_embedding_artifact_or_storage_identity','invalid_input','input_validation'),
):
    EXPECTED_ERRORS[selector] = [{'code':code,'phase':phase,'injection_point':selector,
        'min_count':1,'max_count':1,'expected_data':{'result_count':0}}]

for selector, code, phase, data in (
    ('test_transfer_budget_returns_retry_and_releases_after_failure','stored_file_corrupt',
     'agent_profile',{'object_bytes':33,'maximum_bytes':8388608}),
    ('test_http_owner_revision_range_capacity_corruption_and_history','script_page_unavailable',
     'script_preview',{'revision':1}),
):
    EXPECTED_ERRORS[selector] = [{'code':code,'phase':phase,'injection_point':selector,
        'min_count':1,'max_count':1,'expected_data':data}]


for selector in (
    'test_upload_failure_does_not_publish_partial_conversion_and_can_rerun',
    'test_inconsistent_model_and_missing_evidence_fail_before_row_changes',
    'test_maintenance_required_and_missing_operation_rolls_back',
    'test_maintenance_required_and_repeat_preserves_every_original_fact',
    'test_started_legacy_job_blocks_before_any_queued_conversion',
    'test_even_archived_original_request_evidence_prevents_guessing_a_base',
    'test_existing_scope_must_match_original_job_and_hash',
    'test_queued_legacy_analysis_requires_drain_even_without_model_attempts',
):
    EXPECTED_ERRORS[selector] = [{'code':'conversion_rejected','phase':'offline_conversion',
        'injection_point':selector,'min_count':1,'max_count':1,'expected_data':{'result_count':0}}]

for selector in ('test_preparation_crops_uploaded_window_before_any_model',):
    EXPECTED_ERRORS[selector] = [{'code':'window_unavailable','phase':'media_preparation',
        'injection_point':selector,'min_count':1,'max_count':1,'expected_data':{'result_count':0}}]


for selector, faults in {
    'test_conflict_retains_original_result_and_manifest_without_overwriting_peer':[('media_workspace_conflict','workspace_publish',1)],
    'test_missing_archival_cannot_publish_completed':[('video_analysis_result_missing','video_analysis',1)],
    'test_cancel_and_stale_lease_cannot_affect_sibling_result':[('lease_lost','ownership',1)],
    'test_third_same_kind_disabled_and_host_field_injection_are_rejected':[('invalid_input','input_validation',4)],
    'test_projection_failure_rolls_back_job_queue_workspace_and_receipt':[('transaction_rollback','transaction',1)],
    'test_archive_recovery_is_original_running_job_and_cannot_create_model_calls':[
        ('video_analysis_recovery_request_missing','video_analysis',2)],
    'test_concurrent_original_step_submits_once_and_recovery_reuses_response':[
        ('discovery_model_unknown','reference_research',1),('video_analysis_step_changed','video_analysis',1)],
    'test_removed_model_keeps_original_read_but_blocks_next_segment':[('video_analysis_model_removed','video_analysis',1)],
    'test_unknown_blocks_changed_step_and_new_operation':[
        ('discovery_model_unknown','reference_research',1),('video_analysis_original_unresolved','video_analysis',1)],
    'test_slot_and_attempt_rollback_together_before_any_remote_request':[('transaction_rollback','transaction',1)],
    'test_create_query_refine_freeze_source_and_keep_every_revision':[('video_analysis_window_unavailable','video_analysis',1)],
    'test_missing_media_is_frozen_and_requires_input_without_model_or_artifact':[
        ('transaction_rollback','transaction',2),('lease_lost','ownership',2),
        ('video_analysis_preparation_missing','video_analysis',2),('video_analysis_original_unresolved','video_analysis',4)],
}.items():
    EXPECTED_ERRORS[selector] = [{'code':code,'phase':phase,'injection_point':selector,
        'min_count':n,'max_count':n,'expected_data':{'result_count':0}} for code,phase,n in faults]


for selector,code,phase,data in (
    ('test_upload_analysis_stage_reaches_sql_and_old_lease_or_cancel_cannot_write','lease_lost','ownership',{'result_count':0}),
    ('test_cancel_and_replaced_request_do_not_emit_late_progress','cancelled','cancellation',{'result_count':0}),
    ('test_progress_write_failure_is_not_retried_or_a_model_retry_signal','child_progress_storage_failed','progress',{'retry_limit':0}),
):
    EXPECTED_ERRORS[selector] = [{'code':code,'phase':phase,'injection_point':selector,
        'min_count':1,'max_count':1,'expected_data':data}]


for selector,n in (
    ('test_missing_workspace_path_digest_and_duplicate_proofs_fail_before_transfer',6),
    ('test_index_and_reference_bounds_reject_without_download',3),
):
    EXPECTED_ERRORS[selector] = [{'code':'upload_rejected','phase':'input_validation','injection_point':selector,
        'min_count':n,'max_count':n,'expected_data':{'result_count':0}}]

for selector,code,phase,size in (
    ('test_corrupt_object_preserves_original_local_file_and_index','stored_file_corrupt','plan_upload',21),
    ('test_slow_transfer_uses_one_batch_deadline_without_retry','plan_upload_storage_timeout','plan_upload',100000),
    ('test_cancelled_transfer_reaps_process_and_leaves_no_partial_input','plan_upload_storage_interrupted','storage',100000),
):
    EXPECTED_ERRORS[selector] = [{'code':code,'phase':phase,'injection_point':selector,
        'min_count':2,'max_count':2,'expected_data_by_event':{
            'plan_upload.storage_result':{'object_bytes':size},'tool.end':{'result_count':0}}}]


for selector, faults in {
    'test_stale_revision_foreign_owner_and_lost_lease_cannot_confirm':[('decision_rejected', 'input_validation', 2), ('lease_lost', 'ownership', 1)],
    'test_simultaneous_different_choices_grant_only_winner':[('decision_rejected', 'input_validation', 1)],
    'test_wrong_card_kind_or_mode_and_missing_binding_fail_closed':[('decision_rejected', 'input_validation', 3)],
    'test_explicit_skip_is_distinct_from_decline_and_other_card_cannot_skip':[('decision_rejected', 'input_validation', 1)],
    'test_new_input_or_output_rejects_old_card_and_unchanged_publish_keeps_consent':[('decision_rejected', 'input_validation', 1)],
    'test_foreign_owner_old_revision_expired_card_and_lost_lease_rejected':[('decision_rejected', 'input_validation', 3), ('lease_lost', 'ownership', 1)],
    'test_concurrent_partial_clicks_only_confirm_winning_selection':[('decision_rejected', 'input_validation', 1)],
    'test_real_media_submit_checks_review_before_consuming_paid_approval':[('decision_rejected', 'input_validation', 1)],
    'test_actual_click_restores_across_noninteraction_turn_and_accepts_only_selected_ref':[('decision_rejected', 'input_validation', 1)],
    'test_url_card_confirmation_survives_across_turns_without_promoting_a_tool_boolean':[('decision_rejected', 'input_validation', 1)],
    'test_supplied_url_needs_no_search_decision_but_original_direct_continuation_is_required':[('decision_rejected', 'input_validation', 1)],
    'test_url_without_original_direct_authority_does_not_inherit_a_media_continuation':[('decision_rejected', 'input_validation', 1)],
    'test_click_and_media_admission_roll_back_their_projection':[('transaction_rollback', 'transaction', 1)],
    'test_actual_unknown_finish_and_rediscovery_do_not_restore_pending':[('owned_unknown', 'video_analysis', 1)],
    'test_withdrawal_run_focus_owner_and_expiry_boundaries':[('decision_rejected', 'input_validation', 3), ('lease_lost', 'ownership', 1)],
    'test_offline_backfill_preserves_cancelled_attempt_exact_clicks_and_all_original_columns':[('conversion_rejected', 'offline_conversion', 1)],
    'test_offline_url_conversion_ignores_no_candidate_and_rejects_mismatched_provenance':[('conversion_rejected', 'offline_conversion', 1)],
    'test_migration_interruption_stays_unready_and_resume_cannot_create_second_attempt':[('conversion_rejected', 'offline_conversion', 1)],
    'test_malformed_exact_click_fails_closed_before_ready':[('conversion_rejected', 'offline_conversion', 1)],
}.items():
    EXPECTED_ERRORS[selector] = [{'code':code,'phase':phase,'injection_point':selector,
        'min_count':n,'max_count':n,'expected_data':{'result_count':0}} for code,phase,n in faults]


for selector, count, cli in (
    ('test_old_edit_cannot_overwrite_new_compiled_plan',1,False),
    ('test_partial_post_scope_is_rejected_before_creating_unusable_approval',1,False),
    ('test_stale_take_blocks_post_approval_and_actual_assembler',1,False),
    ('test_model_cannot_bypass_script_batch_through_document_or_batch_wrapper',2,False),
    ('test_declared_script_summary_fields_compile_after_specific_correction',2,True),
    ('test_manual_prompt_dialogue_is_replaced_or_rejected_without_partial_publish',1,True),
    ('test_script_doc_cannot_silently_change_voice_binding',1,True),
):
    correction = {'retry_limit':5}
    if not cli or count == 1:
        correction['failed_attempt'] = 1
    EXPECTED_ERRORS[selector] = [{'code':'invalid_input','phase':'input_validation','injection_point':selector,
        'min_count':count * 2 if cli else count, 'max_count':count * 2 if cli else count,
        'expected_data_by_event':{'tool.correction.allowed':correction, **({'tool.end':{'result_count':0}} if cli else {})}}]
    if cli:
        EXPECTED_ERRORS[selector].append(writer_cli_exit(selector, count))
    else:
        EXPECTED_ERRORS[selector].append({'code':'script_input_rejected','phase':'input_validation',
            'injection_point':selector,'min_count':count,'max_count':count,'expected_data':{'result_count':0}})

selector = 'test_paid_stage_fixture_requires_owned_account_lease_and_current_workspace'
EXPECTED_ERRORS[selector] = [{'code':'fixture_rejected','phase':'input_validation','injection_point':selector,
    'min_count':4,'max_count':4,'expected_data':{'result_count':0}}]


selector = 'test_expired_or_unidentified_analysis_never_stages_or_launches_cli'
EXPECTED_ERRORS[selector] = [
    {'code':code,'phase':'reference_analysis','injection_point':selector,
     'min_count':1,'max_count':1,'expected_data':{'result_count':0}}
    for code in ('reference_analysis_start_missing','reference_analysis_timeout')
]

selector = 'test_real_owner_cli_preserves_argument_diagnostic'
EXPECTED_ERRORS[selector] = [
    {'code':'subprocess_nonzero_exit','phase':'execution','injection_point':selector,
     'min_count':1,'max_count':1,'expected_data':{'exit_code':2}},
    {'code':'cli_arguments_invalid','phase':'input_validation','injection_point':selector,
     'min_count':1,'max_count':1,'expected_data':{'result_count':0}},
]


selector = 'test_fast_failure_matrix_renews_active_jobs_and_clears_terminal_jobs'
EXPECTED_ERRORS[selector] = [
    {'code':code, 'phase':phase, 'injection_point':point, 'min_count':count, 'max_count':count,
     'expected_data':{'resource_count':accepted}}
    for point, code, phase, count, accepted in (
        # All three capacity waits are successful deferrals. Their persisted
        # progress and zero network calls are checked at direct_dispatch.execute.
        ('provider-observation','provider_task_pending','status',1,1),
        ('collection-retry','artifact_collection_failed','sandbox_collection',1,0),
        ('allocation-pending','sandbox_allocation_pending','sandbox_allocation',1,0),
        ('retired-script','storage_unavailable','storage_write',2,0),
        ('terminal-failure','invalid_script','execution',2,0),
    )
]
selector = 'test_fast_cleanup_retries_renew_only_their_own_flag'
EXPECTED_ERRORS[selector] = [{'code':'cleanup_io_error','phase':'cleanup','injection_point':selector,
    'min_count':1,'max_count':1,'expected_data':{'result_count':0}}]


for selector,code,phase,count in (
    ('test_same_video_model_aliases_cannot_repeat_policy_rejection','CONTENT_POLICY','submission',0),
    ('test_nested_policy_after_acceptance_uses_original_video_input','TASK_CONTENT_POLICY','execution',1),
    ('test_legacy_policy_recovery_uses_immutable_video_archive','TASK_CONTENT_POLICY','execution',1),
    ('test_ambiguous_policy_metadata_never_releases_video_request','UPSTREAM_ERROR','submission',0),
):
    EXPECTED_ERRORS[selector] = [{'code':code,'phase':phase,'injection_point':selector,
        'min_count':1,'max_count':1,'expected_data':{'resource_count':count,**({'http_status':503} if code=='UPSTREAM_ERROR' else {})}}]

selector = 'test_reconciliation_keeps_original_video_policy_refusal_and_request_key'
EXPECTED_ERRORS[selector] = [{'code':'TASK_CONTENT_POLICY','phase':'reconciliation','injection_point':selector,
    'min_count':1,'max_count':1,'expected_data':{'attempt':1}}]

for selector,count,cli_exit in (
    ('test_plan_init_clears_writer_focus_only_after_successful_publication',1,False),
    ('test_resolution_rejection_precedes_io_and_allows_only_corrected_parameters',11,False),
    ('test_45_second_quote_and_exact_authorization_follow_compiled_duration',1,True),
    ('test_declared_options_reject_string_boolean_without_publishing_workspace',1,True),
    ('test_native_audio_and_subtitle_edits_invalidate_exact_sql_paid_scope',1,False),
):
    EXPECTED_ERRORS[selector] = [
        {'code':'invalid_input','phase':'input_validation','injection_point':selector,
         'min_count':2*count,'max_count':2*count,'expected_data_by_event':{
             'tool.correction.allowed':{'failed_attempt':1,'retry_limit':5},'tool.end':{'result_count':0}}}]
    if cli_exit:
        EXPECTED_ERRORS[selector].append(writer_cli_exit(selector,1))

selector = 'test_resolution_rejection_precedes_io_and_allows_only_corrected_parameters'
EXPECTED_ERRORS[selector].append({
    'code':'tool_same_input_rejected','phase':'input_validation','injection_point':selector,
    'min_count':20,'max_count':20,'expected_data_by_event':{
        'tool.correction.blocked':{'retry_limit':0},'tool.end':{'result_count':0}}})

selector = 'test_missing_source_is_rejected_before_paid_card_and_visible_in_read_view'
EXPECTED_ERRORS[selector] = [{
    'code':'generation_quote_failed','phase':'generation_quote','injection_point':selector,
    'min_count':2,'max_count':2,'expected_data_by_event':{
        'generation.quote_rejected':{'result_count':1,'failed_count':1,'blocked_count':0},'tool.end':{'result_count':0}}}]

for selector,code,phase,count,data in (
    ('test_memory_changes_cannot_bypass_original_request_deduplication','director_model_duplicate','admission',
     1,{'status':400,'request_sent':False}),
    ('test_memory_validation_precedes_ledger_and_upstream','director_model_body_invalid','input_validation',
     1,{'status':400,'request_sent':False}),
    ('test_memory_validation_precedes_ledger_and_upstream','director_context_unavailable','context_restore',
     1,{'status':400,'request_sent':False}),
    ('test_wrong_nested_terminal_cannot_close_original','provider_lookup_identity_mismatch','reconciliation',
     2,{'result_count':0}),
):
    EXPECTED_ERRORS.setdefault(selector,[]).append(dict(code=code,phase=phase,injection_point=selector,
        min_count=count,max_count=count,expected_data=data))

for selector,count in (
    ('test_invalid_non_character_input_is_rejected_before_persistence',7),
    ('test_replace_slot_rejects_character_binding_and_keeps_atomic_history',3),
):
    EXPECTED_ERRORS[selector] = [dict(code='invalid_slot_input',phase='input_validation',injection_point=selector,
        min_count=count,max_count=count,expected_data={'result_count':0})]

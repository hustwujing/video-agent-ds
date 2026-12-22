"""Predeclared owned HTTPS/SQL faults. No cloud or autonomous-agent claims."""

def fault(code,phase,point,count,*,events=None,data=None):
    item={'code':code,'phase':phase,'injection_point':point,'min_count':count,'max_count':count}
    if events:item['expected_data_by_event']=events
    if data:item['expected_data']=data
    return item

EXPECTED_ERRORS={
 'test_actual_https_completed_reuse_and_changed_input_cannot_resubmit':[
    fault('video_review_request_exists','video_review','changed_completed_input',2,
          events={'video_review.request_rejected':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}})],
 'test_actual_https_timeout_keeps_unknown_and_blocks_all_fallbacks':[
    fault('vision_timeout','image_analysis','https_slow_headers',1,data={'response_bytes':0}),
    fault('video_review_timeout','video_review','https_slow_headers',2,
          events={'video_review.request_failed':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}}),
    fault('video_review_unknown','video_review','unknown_replay',4,
          events={'video_review.request_rejected':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}})],
 'test_explicit_video_review_invalid_completed_json_never_falls_back':[
    fault('video_review_result_invalid','result_validation','invalid_completed_json',4,
          events={'video_review.result_invalid':{'model_completed':True,'result_count':0},'tool.end':{'failed_attempt':1}})],
 'test_original_deadline_and_expired_lease_reject_before_https':[
    fault('video_review_deadline','video_review','original_deadline_expired',2,
          events={'video_review.request_rejected':{'limit':120},'tool.end':{'failed_attempt':1}}),
    fault('video_review_lease_lost','authorization','original_lease_expired',1,data={'failed_attempt':1})],
 'test_cancel_before_send_and_late_receipt_never_reopen_parent':[
    fault('video_review_lease_lost','authorization','cancelled_parent',1,data={'failed_attempt':1})],
 'test_cancelled_running_job_cannot_reserve_first_request':[
    fault('video_review_cancelled','cancellation','cancel_before_request',1,data={'failed_attempt':1})],
 'test_process_exit_after_reservation_keeps_started_original':[
    fault('video_review_unknown','video_review','crashed_original_replay',2,
          events={'video_review.request_rejected':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}})],
 'test_concurrent_connections_share_one_original_request':[
    fault('video_review_unknown','video_review','concurrent_original_request',1,data={'used':1,'limit':1})],
 'test_review_and_discovery_share_global_inflight_and_rate':[
    fault('video_review_busy','admission','global_capacity',2,
          events={'video_review.request_rejected':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}}),
    fault('video_review_rate_limit','admission','global_rate',2,
          events={'video_review.request_rejected':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}})],
 'test_missing_job_and_forged_reference_request_never_send':[
    fault('video_review_job_required','authorization','missing_original_job',1,data={'failed_attempt':1}),
    fault('video_review_request_scope','authorization','forged_reference_request',1,data={'failed_attempt':1})],
 'test_reference_analysis_keeps_existing_original_request':[],
}

EXPECTED_ERRORS.update({
 'test_explicit_read_video_valid_response_and_cached_report':[],
 'test_cancel_during_actual_https_keeps_receipt_without_parent_publication':[],
 'test_default_decision_invalid_result_never_tries_narrative_model':[
    fault('video_review_result_invalid','result_validation','invalid_decision_result',4,
          events={'video_review.result_invalid':{'model_completed':True,'result_count':0},'tool.end':{'failed_attempt':1}})],
 'test_completed_response_storage_failure_recovers_original_without_https_replay':[
    fault('video_review_receipt_failed','result_storage','original_receipt_storage_failure',2,
          events={'video_review.request_failed':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}})],
 'test_both_receipt_writes_fail_then_original_receipt_reconciles_without_resend':[
    fault('video_review_receipt_failed','result_storage','both_receipt_writes_failed',2,
          events={'video_review.request_failed':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}}),
    fault('video_review_receipt_unconfirmed','result_storage','both_receipt_writes_failed',1,data={'failed_attempt':2,'retry_limit':1}),
    fault('video_review_unknown','video_review','unsettled_original_replay',2,
          events={'video_review.request_rejected':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}})],
})
EXPECTED_ERRORS.update({
 'test_expired_unknown_keeps_identity_after_late_receipt':[
    fault('video_review_unknown','video_review','expired_original_replay',2,
          events={'video_review.request_rejected':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}})],
 'test_offline_exact_comment_migration_preserves_rows_and_rejects_drift':[
    fault('schema_drift','schema_validation','unknown_comment_drift',1,data={'failed_attempt':1})],
})

for status in (400,500,502):
 EXPECTED_ERRORS[f'test_actual_https_{status}_keeps_unknown_occupancy']=[
    fault('vision_request_failed','image_analysis','https_unknown_status',2,
          events={'vision.headers':{'status':status},'vision.end':{'response_bytes':0}}),
    fault('video_review_request_failed','video_review','https_unknown_status',2,
          events={'video_review.request_failed':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}}),
    fault('video_review_unknown','video_review','unknown_replay',2,
          events={'video_review.request_rejected':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}})]
for name in ('test_actual_https_rubric_invalid_choice_is_not_pass','test_actual_https_rubric_missing_answer_is_not_pass',
             'test_rubric_overlapping_answers_rejected','test_rubric_grouped_missing_rejected',
             'test_rubric_grouped_boolean_rejected','test_rubric_score_beyond_four_rejected'):
 EXPECTED_ERRORS[name]=[fault('video_review_result_invalid','result_validation','invalid_rubric_answer',4,
          events={'video_review.result_invalid':{'model_completed':True,'result_count':0},'tool.end':{'failed_attempt':1}})]
EXPECTED_ERRORS['test_actual_https_valid_rubric_preserves_actual_answers']=[]
EXPECTED_ERRORS['test_lease_expiry_during_https_preserves_complete_original_receipt']=[
    fault('video_review_progress_failed','progress_storage','lease_expired_after_send',1,data={'failed_attempt':1}),
    fault('video_review_lease_lost','authorization','stale_parent_publish',1,data={'failed_attempt':1})]

EXPECTED_ERRORS['test_pre_send_progress_failure_records_none_without_https']=[
 fault('video_review_progress_failed','progress_storage','pre_send_progress_failure',3,
       events={'vision.end':{'response_bytes':0},'video_review.request_failed':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}}),
 fault('video_review_progress_failed','progress_storage','pre_send_failure_repeat',1,data={'failed_attempt':1})]
EXPECTED_ERRORS['test_actual_https_truncated_output_preserves_completed_failure']=[
 fault('vision_output_truncated','image_analysis','truncated_original_response',1,data={'response_bytes':147}),
 fault('video_review_output_truncated','video_review','truncated_original_response',2,
       events={'video_review.request_failed':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}}),
 fault('video_review_output_truncated','video_review','truncated_original_repeat',1,data={'failed_attempt':1})]

EXPECTED_ERRORS['test_rubric_grouped_probabilities_reuse_receipt']=[]
EXPECTED_ERRORS['test_actual_https_finish_error_blocks_partial_and_replay']=[
 fault('vision_finish_failed','image_analysis','finish_error',1,data={'response_bytes':146}),
 fault('video_review_finish_failed','video_review','finish_error',2,
       events={'video_review.request_failed':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}}),
 fault('video_review_unknown','video_review','finish_error',2,
       events={'video_review.request_rejected':{'used':1,'limit':1},'tool.end':{'failed_attempt':1}})]

"""Exact event shapes of deliberately injected failures in owned fixtures."""
from collections import Counter

PACK = ('material.export.stage','pack_failed','pack',dict(phase='pack',outcome='failed'))
TRANSFER = ('material.export.stage','transfer_failed','transfer',dict(phase='transfer',outcome='failed'))
MISSING = ('object.access_failed','stored_file_missing','storage_read',
           dict(error_code='stored_file_missing',error_phase='storage_read',error_type='FileNotFoundError'))
LOST = ('admission.audit.failed','executor_lost','connect',
        dict(status='incomplete',reason_code='executor_lost',category='discovery',phase='connect'))
RELEASE = ('activity.snapshot.cache_release_failed','cache_release_failed','cache',dict(error_type='RedisError'))


def state(code, kind, phase='state_read'):
    return ('state.read.unavailable',code,phase,dict(error_code=code,error_phase=phase,error_type=kind))


def http(status, auth=None, logout=False):
    fields = dict(method='POST' if logout else 'GET', status=status,
                  route='/api/logout' if logout else '/api/conversations/{cid}/activity',
                  response_complete=True, client_disconnected=False)
    if auth:
        fields.update(auth_rejection_reason=auth, error_phase='authorization')
    return ('http.server.end','http_' + (auth or str(status)), 'authorization' if auth else 'http', fields)


SESSION = [state('session_state_read_failed','RedisError','authorization'),http(503,'session_state_read_failed')]
REVOKED = http(401,'session_not_found')
SANDBOX_UNKNOWN = ('sandbox.model_result','model_outcome_unknown','model_request',
                   dict(status='unknown',error_code=None))
DIRECTOR_REJECTION = ('director.model_result','model_rejected','model_request',
                      dict(status='rejected',error_code=None,error_phase=None,reason=None,
                           side_effect_state='none',model_completed=False))
DEADLINE = ('vision.responses.end','vision_timeout','reference_research',
            dict(outcome='failed',error_code='vision_timeout',error_phase='reference_research',reason='vision_timeout'))
LOOKUP_FAILED = ('provider.reconciliation','provider_task_failed','reconciliation',
                 dict(media_kind='video',status='failed',outcome='confirmed',reason=None,attempt=1))
UNCERTAIN = ('provider.submit.end','UPSTREAM_ERROR','submission',
             dict(media_kind='video',status='unknown',error_code='UPSTREAM_ERROR',
                  reason='provider returned no submission detail'))


def unconfirmed(reason, **fields):
    return ('provider.reconciliation',reason,'reconciliation',
            dict(media_kind='video',status='unknown',outcome='unconfirmed',reason=reason,attempt=1,**fields))


CASES = {
    'check_external_http_deadlines': {
        'test_responses_trickled_body_cannot_extend_total_deadline': [DEADLINE],
        'test_trickled_headers_are_interrupted_without_resubmission': [DEADLINE],
        'test_chat_nonstream_trickle_cannot_extend_total_deadline': [
            ('vision.end','vision_timeout','image_analysis',
             dict(outcome='failed',error_code='vision_timeout',error_type='TimeoutError',error_phase='image_analysis',
                  reason='vision_timeout',phase='waiting_response'))]},
    'check_external_reconciliation': {
        'test_404_or_wrong_identity_does_not_prove_rejection_before_deadline': [
            unconfirmed('NOT_FOUND'), unconfirmed('provider_lookup_identity_mismatch',
            error_code='provider_lookup_identity_mismatch',error_phase='reconciliation',side_effect_state='unknown',result_count=0)],
        'test_installed_cli_systemd_environment_without_home_reconciles_original_task': [LOOKUP_FAILED],
        'test_query_ignores_inherited_operator_cli_configuration': [LOOKUP_FAILED],
        'test_original_identity_and_expiry_are_committed_before_remote_side_effect': [UNCERTAIN],
        'test_video_default_one_hour_is_persisted_and_expiry_never_releases_early': [
            UNCERTAIN, unconfirmed('provider_lookup_identity_missing')]},
    'check_gateway_lifecycle': {
        'test_unknown_blocks_original_and_changed_payload_without_extra_budget': [SANDBOX_UNKNOWN],
        'test_new_execution_cannot_bypass_original_unknown': [SANDBOX_UNKNOWN]},
    'check_director_model_lifecycle': {
        'test_per_input_budget_cannot_be_bypassed_by_rejected_retries': [DIRECTOR_REJECTION]*2,
        'test_known_rejection_allows_retry_but_completed_original_does_not': [
            ('director.model_result','director_model_throttled','model_request',
             dict(status='rejected',error_code='director_model_throttled',error_phase='model_request',
                  reason='original_model_request_rejected',side_effect_state='none',model_completed=False))],
        'test_original_unknown_blocks_changed_payload_and_new_lease': [
            ('director.model_result','director_model_outcome_unknown','model_request',
             dict(status='unknown',error_code='director_model_outcome_unknown',error_phase='model_request',
                  reason='original_model_request_unknown',side_effect_state='unknown',model_completed=False))]},
    'check_material_exports': {
        'test_corrupt_missing_and_over_budget_sources_fail_without_download': [PACK]*3,
        'test_real_remote_transfer_cancel_kills_child_and_releases_capacity': [PACK],
        'test_revocation_blocks_packaging_and_previously_completed_download': [PACK]},
    'check_material_export_delivery': {
        'test_cleanup_between_authorization_and_open_redirects_once': [MISSING],
        'test_lost_create_receipt_never_replays_inside_sdk': [TRANSFER],
        'test_remote_same_size_corruption_never_switches_or_deletes_local': [TRANSFER],
        'test_unknown_completion_reconciles_without_second_upload': [TRANSFER]},
    'check_v4_migration': {'test_missing_historical_object_leaves_migration_closed': [MISSING]},
    'check_admission_audit': {
        'test_failure_backoff_grows_and_success_resets': [
            ('admission.audit.failed','query_failed','connect',dict(category='discovery',status='incomplete',
             reason_code='query_failed',phase='connect',error_type='TimeoutError'))]*2,
        'test_normal_account_and_cluster_limits_still_reject': [
            ('admission.rejected',code,'admission',dict(category='discovery',limit=1,reason=code))
            for code in ('account_limit','queue_count_or_age')],
        'test_process_exit_releases_session_lock_and_other_instance_recovers': [LOST],
        'test_real_mysql_statement_timeout_rolls_back_snapshot': [
            ('admission.audit.failed','query_failed','tasks',dict(category='discovery',status='incomplete',
             reason_code='query_failed',phase='tasks',error_type='OperationalError',database_errno=3024))],
        'test_two_instances_only_one_snapshot_even_after_lease_expiry': [LOST]},
    'check_activity_refresh': {
        'test_admitted_sse_exposes_exact_dependency_failure_and_closes': [state('state_cache_timeout','TimeoutError')],
        'test_cache_unlock_failure_does_not_mask_owner_rejection': [RELEASE],
        'test_cache_write_and_unlock_outage_cannot_fail_completed_sql_read': [
            ('activity.snapshot.cache_write_failed','cache_write_failed','cache',dict(error_type='RedisError')), RELEASE],
        'test_dependency_failure_keeps_backoff_and_never_reads_sql': SESSION,
        'test_logout_does_not_claim_success_if_revocation_cache_write_fails': [
            ('auth.logout.revoke_failed','revoke_failed','authorization',dict(error_type='RedisError')),
            http(503,logout=True),REVOKED],
        'test_native_cluster_and_existing_live_lifecycle': SESSION+[REVOKED],
        'test_session_dependency_failure_is_distinct_from_login_expiry': [
            state('session_state_timeout','TimeoutError','authorization'),http(503,'session_state_timeout')],
        'test_sse_minimum_cursor_uses_one_load_without_regression': [state('state_cursor_behind','ActivityRefreshPending')],
        'test_state_dependency_failures_preserve_specific_public_reason': [
            state('state_cache_timeout','TimeoutError'),http(503),state('state_cache_unavailable','ConnectionError'),
            http(503),state('state_cache_auth_failed','AuthenticationError'),http(503)]},
}


def rules(suite, selector):
    specs = CASES.get(suite, {}).get(selector, [])
    counts = Counter((code, phase) for _,code,phase,_ in specs)
    return [dict(code=code, phase=phase, injection_point=selector, min_count=count, max_count=count,
                 expected_data={'failed_count':1, **{k:v for k,v in fields.items() if k in ('status','limit','model_completed') and type(v) in (int,bool)}})
            for (code,phase),count in counts.items()
            for fields in [next(f for _,c,p,f in specs if c == code and p == phase)]]

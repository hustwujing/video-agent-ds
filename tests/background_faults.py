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


def http(status, auth=None, logout=False, *, state_code=None):
    fields = dict(method='POST' if logout else 'GET', status=status,
                  route='/api/logout' if logout else '/api/conversations/{cid}/activity',
                  response_complete=True, client_disconnected=False)
    if auth:
        fields.update(auth_rejection_reason=auth, error_phase='authorization')
    if status == 503:
        code = 'logout_unconfirmed' if logout else auth or state_code
        if not code:
            raise ValueError('A 503 fixture must identify its exact failure')
        phase = 'authorization' if logout or auth else 'state_read'
        fields.update(error_code=code, error_phase=phase, side_effect_state='unknown' if logout else 'none',
                      retryable=not logout)
        return ('http.server.end',code,phase,fields)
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


def lookup_fault(reason, *, expired=False, attempt=1):
    return ('provider.reconciliation', reason, 'reconciliation',
            dict(media_kind='video', status='expired_unknown' if expired else 'unknown',
                 outcome='unconfirmed', reason=reason, attempt=attempt,
                 error_code=reason, error_phase='reconciliation', side_effect_state='unknown',
                 local_occupancy_released=expired, result_count=0))


REFUSALS = {
    400: ('SandboxException','sandbox_create_invalid','400: controlled refusal'),
    401: ('AuthenticationException','sandbox_create_unauthorized',
          '401: Unauthorized, please check your credentials. - controlled refusal'),
    429: ('RateLimitException','sandbox_create_rate_limited',
          '429: Rate limit exceeded, please try again later. - controlled refusal'),
}


def refused(status):
    kind, code, reason = REFUSALS[status]
    return [('sandbox.create.failed',code,'sandbox_allocation',
             dict(error_type=kind,reason=reason,http_status=status,outcome='rejected')),
            ('sandbox.creation.rejected',code,'sandbox_allocation',dict(http_status=status,error_code=code,allocation_closed=True))]


def ambiguous(**fields):
    return ('sandbox.create.failed','sandbox_creation_unknown','sandbox_allocation',fields)


def cleanup(code, **fields):
    return ('sandbox.cleanup.failed',code,'sandbox_cleanup',fields)


UNKNOWN = 'director_model_outcome_unknown'
INTERRUPTED = 'model_connection_interrupted_after_send'


def blocked(code=UNKNOWN):
    return ('director.model_rejected',code,'admission',
            dict(status=400,error_code=code,error_phase='admission',reason=code,request_sent=False))


def relay_error(status, reason, *, code=UNKNOWN, exception=None, refused=False, retry=False):
    state = 'unknown' if code == UNKNOWN else 'rejected'
    detail = dict(error_phase='model_request',error_code=code)
    sent = code != 'director_model_preconnect_failed'
    events = []
    if refused:
        events.append(('director.upstream_failure',code,'model_request',dict(http_status=status)))
    if exception:
        events.append(('model.http.stream_error',code,'model_request',
                       dict(**detail,error_type=exception,reason=reason,request_sent=sent)))
    events += [
        ('director.model_result',code,'model_request',
         dict(**detail,status=state,reason='original_model_request_'+state,model_completed=False)),
        ('model.http.end',code,'model_request',
         dict(**detail,status=status,route='/v1/messages',reason=reason,outcome=state,request_sent=sent))]
    if retry:
        events.append(blocked())
    return events


DENIED = relay_error(400,'upstream_http_rejected',code='director_model_rejected',refused=True)
UNCONFIRMED = relay_error(503,'upstream_http_result_unconfirmed',refused=True,retry=True)
INCOMPLETE = relay_error(200,'model_response_terminal_not_observed',retry=True)
RESET = relay_error(None,INTERRUPTED,exception='RemoteDisconnected')

RELAY_FAULTS = {
    'test_error_body_trickle_does_not_delay_known_rejection_or_reclassify_unknown': DENIED,
    'test_error_evidence_storage_failure_keeps_provider_detail_and_outcome': DENIED,
    'test_explicit_rejection_permits_bounded_original_retry':
        relay_error(429,'upstream_http_rejected',code='director_model_throttled',refused=True),
    'test_heartbeat_cannot_extend_total_deadline_and_no_repost': INCOMPLETE,
    'test_json_success_stable_identity_and_duplicate_block': [blocked('director_model_duplicate')],
    'test_known_error_preserves_safe_detail_and_private_original_identity': DENIED,
    'test_late_response_after_cancellation_never_finishes_parent': [blocked('director_model_scope_invalid')],
    'test_malformed_and_oversize_error_bodies_never_escape_to_client': DENIED * 3,
    'test_native_sdk_receives_provider_rejection_detail_without_repost': DENIED,
    'test_oversized_response_is_bounded_unknown':
        relay_error(200,'model_transport_failed_before_terminal_result',exception='ValueError'),
    'test_partial_stream_without_message_stop_remains_unknown': INCOMPLETE,
    'test_preconnect_failure_releases_local_occupancy':
        relay_error(None,'model_connection_failed_before_send',
                    code='director_model_preconnect_failed',exception='ConnectionRefusedError'),
    'test_process_death_after_post_keeps_identity_until_injected_expiry': [blocked(),blocked()],
    'test_relay_shutdown_interrupts_only_owned_connections': RESET,
    'test_slow_headers_cannot_extend_total_deadline': relay_error(200,INTERRUPTED,exception='BrokenPipeError'),
    'test_socket_reset_after_post_is_unknown_and_blocks_changed_body': RESET + [blocked()],
    'test_unknown_error_detail_does_not_enable_native_paid_retry': UNCONFIRMED,
    'test_unterminated_stop_stays_unknown_and_cannot_repeat': INCOMPLETE,
    'test_upstream_503_is_not_exposed_as_retryable': UNCONFIRMED,
}

def gateway_result(state='unknown', code='model_outcome_unknown'):
    return ('sandbox.model_result',code,'model_request',dict(status=state,error_code=code))


def gateway_transport(kind='TimeoutError'):
    return [gateway_result(code='model_response_timeout' if kind == 'TimeoutError' else 'model_outcome_unknown'),
            ('sandbox.model_transport_failed','model_outcome_unknown',
                              'model_request',dict(error_type=kind))]


GATEWAY_FAULTS = {
    'test_http_budget_rejections_keep_original_balance': [
        ('sandbox.model_budget_rejected', 'model_context_over_budget', 'model_request',
         dict(status=429, harness='deepseek', side_effect_state='none', count_only=False,
              requests_left=1, budget_left=200, input_estimate=101, output_floor=100)),
        ('sandbox.model_budget_rejected', 'model_budget_exhausted', 'model_request',
         dict(status=429, harness='deepseek', side_effect_state='none', count_only=False,
              requests_left=0, budget_left=185, input_estimate=0, output_floor=0))],
    'test_http_heartbeat_cannot_extend_total_deadline': [
        ('sandbox.model_stream_failed','model_outcome_unknown','model_request',dict(error_type='TimeoutError')),
        gateway_result(code='model_response_timeout')],
    'test_http_known_rejection_can_retry_after_no_effect': [
        ('sandbox.model_upstream','model_throttled','model_request',dict(status=429,harness='deepseek')),
        gateway_result('rejected','model_throttled')],
    'test_http_lost_headers_keeps_budget_and_stops_retry': gateway_transport('RemoteProtocolError'),
    'test_http_slow_headers_total_deadline_blocks_changed_retry': gateway_transport(),
    'test_two_gateway_processes_share_one_global_pending_slot': gateway_transport(),
}



CASES = {
    'check_gateway_transport': GATEWAY_FAULTS,
    'check_director_model_relay': RELAY_FAULTS,
    'check_sandbox_create': {
        'test_command_explicit_errors': [
            ('sandbox.command.rejected', 'sandbox_command_' + kind, 'sandbox_launch',
             dict(background=True, command_step='launch', exit_code=None))
            for kind in ('resource_exhausted', 'unauthenticated', 'invalid_argument')
        ] + [('sandbox.command.rejected', 'sandbox_command_exit', 'sandbox_preparation',
              dict(background=False, command_step='dependencies', exit_code=27))],
        'test_command_silent_launch_retains_unknown': [
            ('sandbox.command.interrupted', 'sandbox_command_deadline', 'sandbox_launch',
             dict(error_type='TimeoutExpired', background=True))],
        'test_command_keepalive_does_not_extend_deadline': [
            ('sandbox.command.interrupted', 'sandbox_command_deadline', 'sandbox_preparation',
             dict(error_type='TimeoutExpired', background=False))],
        'test_explicit_create_refusals_close_original_and_never_auto_recreate': [
            *refused(400), *refused(401), *refused(429)],
        'test_unknown_create_server_error_retains_original_without_replay': [
            ambiguous(error_type='SandboxException', reason='500: controlled refusal',http_status=500,outcome='unknown')],
        'test_post_create_cleanup_auth_error_is_not_creation_rejection': [
            ambiguous(error_type='AuthenticationException',http_status=201,outcome='unknown',
                      reason='401: Unauthorized, please check your credentials. - controlled cleanup authorization failure')],
        'test_late_refusal_after_parent_lease_change_only_closes_original': refused(429),
        'test_late_refusal_after_expiry_preserves_release_and_identity': refused(429),
        'test_conflicting_error_resource_identity_remains_unknown': [
            ambiguous(error_type=REFUSALS[429][0],reason=REFUSALS[429][2],http_status=429,outcome='unknown')],
        'test_restart_after_persisted_refusal_preserves_reason_and_blocks_preparation_retry': refused(429),
        'test_rejected_cleanup_preserves_user_reason_and_stale_cleanup_cannot_reopen': [
            *refused(429),('job.result.prepared','sandbox_create_rate_limited','sandbox_allocation',
            dict(status='failed',error_code='sandbox_create_rate_limited',error_phase='sandbox_allocation',
                 reason='sandbox_create_rate_limited',side_effect_state='none',result_count=0))],
        'test_create_trickle_has_total_deadline_and_never_replays': [ambiguous(error_type='TimeoutExpired')],
        'test_oversized_create_receipt_keeps_unknown_identity_without_replay': [ambiguous(error_type='OutputLimitExceeded')]},
    'check_sandbox_reconciliation': {
        'test_cleanup_failure_retains_before_deadline_and_releases_unknown_after': [
            cleanup('cleanup_timeout',error_type='TimeoutError',reason='bounded lookup')]*2,
        'test_cleanup_releases_resource_projection_exactly_once_without_changing_failure': [
            cleanup('cleanup_unconfirmed',ok=False)],
        'test_configuration_failure_cannot_hold_local_capacity_forever': [
            cleanup('configuration_unavailable',error_type='ValueError',reason='missing configuration')],
        'test_inventory_process_timeout_stays_original_request_observation': [
            ('sandbox.inventory.failed','inventory_timeout','sandbox_inventory',
             dict(error_type='TimeoutExpired',reason="Command 'python' timed out after 0.1 seconds"))]},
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
            UNCERTAIN, lookup_fault('provider_lookup_identity_missing'),
            lookup_fault('provider_lookup_identity_missing', expired=True, attempt=2)],
        'test_unqueryable_request_expires_and_late_receipts_never_reopen_or_resubmit': [
            lookup_fault('provider_lookup_identity_missing', expired=True)],
        'test_review_queue_is_bounded_and_preserves_archived_original_identities': [
            lookup_fault('provider_lookup_identity_missing', expired=True)] * 3,
        'test_foreign_cancel_cannot_override_unknown_deadline': [
            lookup_fault('provider_lookup_identity_mismatch', expired=True)],
        'test_lookup_distinguishes_missing_status_and_identity_from_conflict': [
            lookup_fault('provider_lookup_' + reason) for reason in
            ('identity_missing', 'identity_mismatch', 'status_missing', 'status_invalid')],
        'test_reconciliation_preserves_terminal_code_for_every_resource': [
            ('provider.reconciliation', 'provider_task_failed', 'reconciliation',
             dict(media_kind=kind, status='failed', outcome='confirmed', reason=None, attempt=1))
            for kind in ('image', 'video', 'audio', 'music', 'text') for _ in range(2)]},
    'check_gateway_lifecycle': {
        'test_timeout_cause_scoped_to_original_execution_through_release': [gateway_result(code='model_response_timeout')],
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
            state('state_cache_timeout','TimeoutError'),http(503,state_code='state_cache_timeout'),
            state('state_cache_unavailable','ConnectionError'),http(503,state_code='state_cache_unavailable'),
            state('state_cache_auth_failed','AuthenticationError'),http(503,state_code='state_cache_auth_failed')]},
}


MCP_FAILURES = {
    'test_missing_fields_are_actionable_without_running_the_script': ['script_arguments_invalid'] * 3,
    'test_malformed_calls_do_not_kill_the_protocol_or_echo_values': ['script_arguments_invalid'] * 8,
    'test_timeout_preserves_output_and_next_call_executes_once': ['script_timeout','script_python_error'],
    'test_launch_failure_identifies_operation_and_errno': ['script_input_missing'],
    'test_retired_tool_and_wrong_interpreter_do_not_guess_or_run':
        ['script_arguments_invalid','script_syntax_error'],
    'test_python_exception_identifies_script_line_instead_of_library_line': ['script_python_error'] * 3,
}


def mcp_rules(selector):
    return [dict(code=code,phase='mcp',injection_point=selector,min_count=count,max_count=count,
                 expected_data=dict(exit_code=124 if code=='script_timeout' else 1))
            for code,count in Counter(MCP_FAILURES.get(selector,[])).items()]


def rules(suite, selector):
    if suite == 'check_distributed_faults':
        if selector == 'test_lost_redis_notification_still_discovers_sql_task':
            return [dict(code=code, phase='notification', injection_point=selector, min_count=1, max_count=1,
                         expected_data=dict(failed_count=1))
                    for code in ('parent_publish_failed', 'parent_event_publish_failed',
                                 'waiter_wait_failed', 'waiter_event_publish_failed')] + [
                dict(code='waiter_priority_publish_failed', phase='priority_publish', injection_point=selector,
                     min_count=1, max_count=1, expected_data=dict(failed_count=1))]
        if selector == 'test_kill_after_upstream_acceptance_does_not_submit_again':
            return [dict(code='provider_submission_unknown', phase='reconciliation', injection_point=selector,
                         min_count=1, max_count=1, expected_data=dict(result_count=0))]

    if suite == 'check_milvus_bounds':
        code = {'test_omitted_sdk_internal_timeout_is_bounded_by_parent_deadline':'audit_deadline',
                'test_parent_sigkill_closes_unbounded_iterator_rpc':'audit_parent_killed',
                'test_malformed_hash_preserves_failure_evidence_without_false_checksum':'audit_query_failed'}.get(selector)
        faults = [dict(code=code, phase='audit', injection_point=selector, min_count=1, max_count=1,
                       expected_data={'exit_code':-9,'result_count':1} if code == 'audit_parent_killed' else {'result_count':0})] if code else []
        if code == 'audit_query_failed':
            faults.append(dict(code='audit_invalid_hash', phase='audit', injection_point=selector,
                               min_count=1, max_count=1, expected_data={'result_count':0}))
        return faults

    if suite == 'check_milvus_alias_bounds':
        code = {'test_other_error_does_not_prove_alias_absent':'milvus_alias_read_failed',
                'test_read_deadline_closes_rpc_without_alias_write':'milvus_alias_deadline'}.get(selector)
        faults = [dict(code=code, phase='alias_read', injection_point=selector,
                       min_count=1, max_count=1, expected_data={'result_count':0})] if code else []
        sdk = 'sdk_' + code.removeprefix('milvus_') if code else 'sdk_alias_absent'
        if code or selector == 'test_explicit_alias_not_found_allows_one_create':
            faults.append(dict(code=sdk, phase='alias_read', injection_point=selector,
                               min_count=1, max_count=1, expected_data={'result_count':0,'matched_count':1}))
        return faults

    if suite == 'check_director_inbox_flow':
        def observed(code, phase, count, metrics):
            return dict(code=code, phase=phase, injection_point=selector, min_count=count, max_count=count,
                        expected_data_by_event=metrics)
        if selector == 'test_input_contexts_keep_attachments_handoff_and_unknown_side_effect_guards':
            return [observed('owned_unknown', 'reconciliation', 4,
                             {'tool.retry.blocked': {'retry_limit': 0}, 'tool.end': {'result_count': 0}})]
        lost = selector == 'test_accepted_append_with_lost_rpc_receipt_fails_unknown_without_replay'
        if lost or selector == 'test_native_process_death_fails_both_inputs_without_replaying':
            events = {'model.http.stream_error': {'request_sent': True, 'response_bytes': 0},
                      'model.http.end': {'request_sent': True, 'response_bytes': 0},
                      'director.model_result': {'model_completed': False}}
            faults = []
            if lost:
                faults.append(observed('director_append_unknown', 'reconciliation', 2,
                                       {'director.append.unknown': {'retry_limit': 0}, 'turn.end': {'failed_count': 1}}))
            else:
                events['turn.end'] = {'failed_count': 1}
            return faults + [observed('director_model_outcome_unknown', 'model_request', len(events), events)]
        return []

    if suite=='check_director_inbox_native' and selector=='test_busy_append_is_idempotent_and_reaches_next_step_before_turn_ends':
        return [dict(code='append_conflict',phase='inbox',injection_point=selector,
                     min_count=1,max_count=1,expected_data=dict(result_count=0))]

    if suite == 'check_cancel_result_contract' and selector=='test_completed_failed_missing_and_foreign_jobs_keep_truth':
        return [dict(code='media_job_failed',phase='media',injection_point=selector,
                     min_count=1,max_count=1,expected_data=dict(result_count=0))]

    if suite == 'check_cancel_result_contract' and selector=='test_expired_director_lease_and_cancelled_turn_cannot_request_cancel':
        return [dict(code=code,phase=phase,injection_point=selector,min_count=1,max_count=1,
                     expected_data=dict(result_count=0))
                for code,phase in [('lease_lost','ownership'),('turn_cancelled','cancellation')]]

    if suite == 'check_v4_preview_tools':
        def exact(code,phase,count,**fields):
            return dict(code=code,phase=phase,injection_point=selector,min_count=count,max_count=count,**fields)
        if selector == 'test_missing_style_preview_does_not_create_broken_card':
            return [exact('preview_missing','media_resolution',1,expected_data=dict(result_count=0))]
        if selector == 'test_inventory_keeps_frozen_previews_after_card_archival':
            return []
        faults = []
        if selector in {'test_current_run_frame_cannot_resolve_another_scratch_frame',
                        'test_style_cannot_escape_the_selected_shared_package'}:
            faults.extend([exact('subprocess_nonzero_exit','execution',1,expected_data=dict(exit_code=1)),
                           exact('invalid_input','input_validation',1,expected_data=dict(result_count=0))])
            if selector == 'test_style_cannot_escape_the_selected_shared_package':
                return faults
        if selector in {'test_declared_option_fields_correct_bad_input_then_deliver_real_preview',
                        'test_missing_media_token_is_correctable_without_lookup_or_card_write'}:
            faults.append(exact('invalid_input','input_validation',2,expected_data_by_event={
                'tool.correction.allowed':dict(failed_attempt=1,retry_limit=5),'mcp.end':dict(result_count=0)}))
        reads = 2 if selector=='test_blueprint_demo_and_cover_have_real_http_bytes' else 1
        return faults + [exact(code,'preview_read',reads,expected_data=dict(http_status=status))
                         for code,status in [('preview_revision_conflict',409),('preview_not_found',404)]]

    if suite in {'check_post_audio_approval','check_post_audio_tools'}:
        rejected = {
            'test_expired_lease_and_cancellation_after_preflight_never_publish':['lease_lost','cancelled'],
            'test_expired_lease_or_cancel_after_cli_cannot_publish_plan':['lease_lost','cancelled'],
            'test_changed_workspace_and_failed_preflight_never_publish':['workspace_changed','preflight_timeout'],
            'test_multi_worker_race_and_receipt_replay_preserve_one_committed_version':['workspace_changed'],
        }.get(selector,[])
        return [dict(code=code,phase='publication',injection_point=selector,min_count=1,max_count=1,
                     expected_data=dict(result_count=0)) for code in rejected]

    if suite == 'check_director_failure_evidence':
        written = {
            'test_info_mode_saves_only_sanitized_error_metadata':1,
            'test_failed_sink_preserves_error_and_bounds_malformed_metadata':0,
            'test_inbox_failure_is_logged_before_native_session_disposal':1,
        }[selector]
        return [dict(code='dsh_execution_failed',phase='execution',injection_point=selector,
                     min_count=1,max_count=1,expected_data=dict(result_count=written))]
    if suite == 'check_cli_failure_evidence':
        def exact(code,phase,count,**metrics):
            return dict(code=code,phase=phase,injection_point=selector,min_count=count,max_count=count,**metrics)
        def sink(count):
            return exact('diagnostic_write_failed','diagnostics',count,expected_data=dict(result_count=0))
        if selector == 'test_lock_deadline_and_symlink_file_refusal':
            return [sink(2)]
        if selector == 'test_runtime_failure_survives_info_without_public_detail':
            return [exact('subprocess_nonzero_exit','execution',2,expected_data=dict(exit_code=1)),
                    exact('cli_execution_failed','execution',4,expected_data_by_event={
                        'cli.failed':dict(exit_code=1),'tool.end':dict(result_count=0)})]
        if selector == 'test_unavailable_sink_does_not_change_public_failure':
            return [sink(1),exact('subprocess_nonzero_exit','execution',1,expected_data=dict(exit_code=2)),
                    exact('cli_arguments_invalid','input_validation',1,expected_data=dict(result_count=0))]

    if suite == 'check_sandbox_environment':
        failures = {
            'test_probe_stops_excess_output_and_discards_failed_output':
                [('output_limit',1,0),('unverified',1,0)],
            'test_deadline_kills_descendants_and_cannot_restart_expired_probes':[('timeout',2,0)],
            'test_inventory_truncation_and_invalid_metadata_remain_explicit':
                [('truncated',1,256),('unverified',4,0)],
        }.get(selector,[])
        return [dict(code='inventory_'+status,phase='environment_probe',injection_point=selector,
                     min_count=count,max_count=count,expected_data=dict(result_count=size))
                for status,count,size in failures]
    if suite == 'check_uploaded_sandbox_inputs':
        if selector == 'test_changed_upload_etag_fails_before_sandbox_file_delivery':
            return [dict(code='storage_read_failed',phase='storage_read',injection_point=selector,
                         min_count=2,max_count=2,expected_data_by_event={
                             'object.access_failed':dict(http_status=412),'tool.end':dict(resource_count=0)})]
        if selector == 'test_foreign_conversation_cannot_stage_uploaded_bytes':
            return [dict(code='sandbox_input_missing',phase='input_validation',injection_point=selector,
                         min_count=1,max_count=1,expected_data=dict(resource_count=0))]
    if suite == 'check_agent_only_sandbox':
        if selector == 'test_retired_tool_and_direct_submission_cannot_create_tasks':
            return [dict(code='invalid_input',phase='input_validation',injection_point=selector,
                         min_count=4,max_count=4,expected_data_by_event={
                             'tool.correction.allowed':dict(failed_attempt=1,retry_limit=5),
                             'tool.end':dict(result_count=0)})]
        fault = {
            'test_expired_lease_does_not_admit_agent_task':('lease_lost','ownership',1),
            'test_historical_failed_script_callback_cannot_create_new_agent_task':
                ('sandbox_retry_requires_user','retry_policy',1),
        }.get(selector)
        if fault:
            code,phase,count = fault
            return [dict(code=code,phase=phase,injection_point=selector,min_count=count,max_count=count,
                         expected_data=dict(result_count=0))]
    if suite == 'check_sse_rejections':
        expected = {
            'test_two_conversation_streams_span_instances_and_third_waits_until_release':[('conversation',429,2)],
            'test_owner_total_stays_two_across_conversations':[('owner',429,1)],
            'test_cluster_and_local_rejections_report_distinct_causes':[('cluster',503,1),('local',503,1)],
        }[selector]
        return [dict(code=f'sse_{reason}_capacity',phase='admission',injection_point=selector,
                     min_count=count,max_count=count,expected_data={'result_count':0,'http_status':status})
                for reason,status,count in expected]
    if suite == 'check_edit_failure_diagnostics':
        fault = {
            'test_path_type_error_and_unrelated_name_error_reach_the_same_boundary':('edit_python_error',2),
            'test_dynamic_selector_failure_preserves_evidence_and_execution_phase':('edit_input_selector_invalid',1),
            'test_command_and_timeout_evidence_remains_bounded_and_scrubbed':('edit_timeout',1),
        }.get(selector)
        if fault:
            code,count = fault
            return [dict(code=code,phase='execution',injection_point=selector,min_count=count,max_count=count,
                         expected_data=dict(result_count=0))]
    if suite == 'check_model_bridge':
        def rule(code, count, sent, phase='model'):
            return dict(code=code, phase=phase, injection_point=selector, min_count=count, max_count=count,
                        expected_data=dict(submit_count=sent))
        if selector == 'test_unknown_or_missing_agent_issue_does_not_restart_harness':
            return [rule('harness_stopped',3,1)]
        if selector == 'test_slow_local_headers_use_bounded_slots_and_expire':
            return [rule('bridge_capacity',1,0,'admission')]
        if selector in {'test_original_gateway_unknown_blocks_native_sdk_retry',
                        'test_lost_response_headers_never_replays',
                        'test_slow_headers_are_terminated_by_total_clock',
                        'test_heartbeat_stream_cannot_extend_bridge_deadline',
                        'test_diagnostic_write_failure_cannot_disable_deadline_or_unknown_latch'}:
            return [rule('model_outcome_unknown',1,1),rule('bridge_blocked',1,0)]
    if (suite == "check_model_native_retry"
            and selector == "test_native_sdk_stops_after_original_unknown_without_second_post"):
        return [dict(code='model_outcome_unknown',phase='model',injection_point=selector,
                     min_count=1,max_count=1,expected_data=dict(submit_count=1,response_bytes=0,request_sent=True))]
    if suite == "check_code_tool_diagnostics":
        return mcp_rules(selector)
    specs = CASES.get(suite, {}).get(selector, [])
    counts = Counter((code, phase) for _,code,phase,_ in specs)
    result = []
    for (code, phase), count in counts.items():
        data = {}
        for event, c, p, fields in specs:
            if (code, phase) != (c, p):
                continue
            expected = dict(failed_count=1)
            expected.update({key:value for key,value in fields.items()
                             if key in ('status','limit','model_completed') and type(value) in (int,bool)})
            if data.setdefault(event, expected) != expected:
                raise ValueError('Conflicting fault assertions for the same event')
        requirement = dict(expected_data_by_event=data) if len(data)>1 else dict(expected_data=next(iter(data.values())))
        result.append(dict(code=code,phase=phase,injection_point=selector,
                           min_count=count,max_count=count,**requirement))
    return result

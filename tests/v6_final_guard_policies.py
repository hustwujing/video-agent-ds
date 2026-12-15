"""Exact predeclared faults for the final research identity/cancellation cases."""
EXPECTED_ERRORS={}
for selector,count in {
    'test_selected_unbound_character_rejects_fake_pack_and_accepts_exact_source':1,
    'test_update_repair_and_batch_cannot_erase_original_character_source':3,
    'test_batch_new_character_then_clear_cannot_publish':1,
    'test_selection_during_compile_rechecks_fake_target_before_publication':1,
    'test_unselected_character_token_and_variant_aliases_cannot_bypass_selection':3,
    'test_concrete_source_must_match_original_token_and_bare_candidate_is_not_consent':2,
}.items():
    EXPECTED_ERRORS[selector]=[{'code':'invalid_input','phase':'input_validation','injection_point':selector,
        'min_count':2*count,'max_count':2*count,'expected_data_by_event':{
            'tool.end':{'result_count':0},'tool.correction.allowed':{'failed_attempt':1,'retry_limit':5}}}]

for selector,code,phase in (
    ('test_cancel_while_B_http_runs_drains_original_sibling_and_never_submits_A','turn_cancelled','cancellation'),
    ('test_fast_completed_B_done_then_lease_loss_rejects_new_A','lease_lost','ownership'),
    ('test_nested_new_pool_after_cancel_does_not_fallback_or_submit_A','turn_cancelled','cancellation'),
    ('test_actual_discovery_followup_cannot_schedule_detail_after_search_cancel','turn_cancelled','cancellation'),
    ('test_bounded_fast_independent_nodes_use_one_query_and_original_limit','invalid_input','input_validation'),
):
    EXPECTED_ERRORS[selector]=[{'code':code,'phase':phase,'injection_point':selector,
        'min_count':1,'max_count':1,'expected_data':{'result_count':0}}]

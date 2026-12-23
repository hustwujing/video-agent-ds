"""Generate the versioned real-machine validation catalog."""

import argparse
import ast
import json
import runpy
from pathlib import Path


ROOT=Path(__file__).resolve().parents[1]
CORRUPT_VIDEO = runpy.run_path(str(ROOT/'scripts/corrupt_video_evidence.py'))
MESSAGE_REJECTIONS = runpy.run_path(str(ROOT/'scripts/message_rejections.py'))
V6_EXPECTED_ERRORS=runpy.run_path(str(ROOT/'tests/v6_acceptance_policies.py'))['EXPECTED_ERRORS']
V6_GUARD_ERRORS=runpy.run_path(str(ROOT/'tests/v6_final_guard_policies.py'))['EXPECTED_ERRORS']
if V6_EXPECTED_ERRORS.keys() & V6_GUARD_ERRORS.keys():
    raise ValueError('Duplicate V6 fault declarations')
V6_EXPECTED_ERRORS.update(V6_GUARD_ERRORS)
V6_REVIEW_ERRORS=runpy.run_path(str(ROOT/'tests/v6_video_review_policy.py'))['EXPECTED_ERRORS']
if V6_EXPECTED_ERRORS.keys() & V6_REVIEW_ERRORS.keys():
    raise ValueError('Duplicate V6 video review fault declarations')
V6_EXPECTED_ERRORS.update(V6_REVIEW_ERRORS)
CAPACITY_POLICY=runpy.run_path(str(ROOT/'tests/capacity_acceptance_policy.py'))['CAPACITY_POLICY']

def literal_policy(path, name):
    """Read the declared policy without importing runtime database dependencies."""
    for node in ast.parse((ROOT/path).read_text()).body:
        if isinstance(node,ast.Assign) and any(isinstance(target,ast.Name) and target.id==name for target in node.targets):
            return ast.literal_eval(node.value)
    raise ValueError('Missing declared acceptance policy: '+path+':'+name)


EXPANSION_FAULTS=literal_policy('tests/expansion_capture.py','FAULTS')
BACKGROUND_RULES=runpy.run_path(str(ROOT/'tests/background_faults.py'))['rules']
SQL_FAULTS=literal_policy('tests/sql_case_capture.py','SQL_FAULTS')
DISCOVERY_FAULTS=literal_policy('tests/discovery_process_checks.py','FAULTS')
REAL_EDIT_POLICY=literal_policy('tests/real_edit_acceptance.py','POLICY')
V6_WORKFLOW_POLICY=literal_policy('tests/v6_workflow_acceptance.py','POLICY')
V6_VIDEO_POLICY=literal_policy('tests/v6_video_acceptance.py','POLICY')
MILVUS_EXPECTED_ERRORS=literal_policy('tests/v6_milvus_hooks.py','EXPECTED_ERRORS')
V6_BROWSER_POLICIES=literal_policy('tests/run_v6_browser_contracts.py','POLICIES')
V6_SEARCH_ERRORS=literal_policy('tests/v6_search_publication_hooks.py','EXPECTED_ERRORS')
MEDIA_PLAN_FENCE_ERRORS=literal_policy('tests/check_media_plan_fencing.py','EXPECTED_ERRORS')
IMAGE_SETTINGS_ERRORS=literal_policy('tests/check_image_settings_tools.py','EXPECTED_ERRORS')
CONTINUATION_EXPECTED_ERRORS=literal_policy('tests/provider_outcome_evidence.py','CONTINUATION_EXPECTED_ERRORS')
BATCH_EXPECTED_ERRORS=literal_policy('tests/provider_outcome_evidence.py','BATCH_EXPECTED_ERRORS')
DIRECT_EXPECTED_ERRORS=literal_policy('tests/provider_outcome_evidence.py','DIRECT_EXPECTED_ERRORS')
GENERATION_INPUT_ERRORS=literal_policy('tests/check_generation_input_history.py','EXPECTED_ERRORS')
BOUNDARY_RESPONSE_ERRORS=literal_policy('tests/test_error_boundary_diagnostics.py','EXPECTED_ERRORS')
ASSET_DIAGNOSTIC_ERRORS=literal_policy('tests/test_provider_asset_diagnostics.py','EXPECTED_ERRORS')
REFERENCE_RESPONSE_ERRORS=literal_policy('tests/test_v6_reference_response_diagnostics.py','EXPECTED_ERRORS')
CLAUDE_NATIVE_POLICY=literal_policy('tests/check_claude_native_receipts.py','POLICY')
OWNED_CLEANUP_POLICY=literal_policy('tests/check_owned_case_cleanup.py','POLICY')
SANDBOX_SUBMISSION_POLICY=literal_policy('tests/check_sandbox_submission_contract.py','POLICY')
QUEUE_DEFAULT_POLICY=literal_policy('tests/queue_process_hooks.py','DEFAULT_POLICY')
QUEUE_POLICIES=literal_policy('tests/queue_process_hooks.py','POLICIES')
PROVIDER_DELETION_POLICIES=literal_policy('tests/v6_provider_deletion_hooks.py','POLICIES')
EXPORT_LIMIT_POLICY=literal_policy('tests/check_v6_material_export_limit.py','POLICY')
CURRENT_EXPORT_LIMIT_POLICY=literal_policy('tests/check_v6_material_export_limit.py','CURRENT_POLICY')
EXPANDED_EXPORT_LIMIT_POLICY=literal_policy('tests/check_v6_material_export_limit.py','EXPANDED_POLICY')
PRODUCTION_EXPORT_LIMIT_POLICY=literal_policy('tests/check_v6_material_export_limit.py','PRODUCTION_POLICY')
LIVE_EXPORT_CONTRACT_POLICY=literal_policy('tests/check_live_export_contract.py','POLICY')
PAGINATION_EXPECTED_ERRORS=runpy.run_path(str(ROOT/'tests/v6_pagination_policy.py'))['EXPECTED_ERRORS']


def methods(path,class_name=None):
    tree=ast.parse((ROOT/path).read_text());result=[]
    for node in tree.body:
        if isinstance(node,ast.ClassDef) and (class_name is None or node.name==class_name):
            result.extend(child.name for child in node.body if isinstance(child,(ast.FunctionDef,ast.AsyncFunctionDef)) and child.name.startswith('test_'))
    return sorted(result)


def title(name):return name.removeprefix('test_').replace('_',' ')


def register_credit_faults(cases):
    """Bind each fault to its own command and expected errors without importing live clients."""
    policies = {}
    for suite, cls in (
            ('credit_ledger', 'LedgerTests'), ('credit_grants', 'GrantTests'),
            ('direct_execution', 'ExecutionTests'), ('direct_order', 'OrderReadTests'),
            ('direct_bills', 'DirectBills'), ('direct_occupancy', 'Occupancy')):
        command = f'tests/check_{suite}.py'
        names = methods(command, cls)
        if not names:
            raise ValueError(f'Empty ledger suite {command}')
        add(cases, 'RM-LEDGER', names, command, 'Owned MySQL ledger and controlled provider facts',
            ['mysql', 'credit_ledger', 'provider_costs', 'media_scheduler'], 'new')
        for case in cases[-len(names):]:
            case.update(suite_args=[cls + '.' + case['selector'], '-v'],
                        requires_env=['MYSQL_ROOT_PASSWORD'], fidelity='real_dependency_with_fault_injection',
                        evidence_scope='Isolated SQL transactions. No live provider or commercial billing proof.')
    for category in ('admission', 'transport', 'visibility'):
        path = f'tests/{category}_fault_catalog.py'
        entries = literal_policy(path, 'CASES')
        rules = literal_policy(path, 'EXPECTED_ERRORS')
        if not entries or rules.keys() - {entry[2] for entry in entries}:
            raise ValueError(f'Empty or stale fault catalog {path}')
        for command, cls, selector, label in entries:
            key = (command, selector)
            if key in policies or (cls and selector not in methods(command, cls)):
                raise ValueError(f'Duplicate or missing fault test {key}')
            browser = command == 'tests/run_credit_visibility_browser.py'
            if browser == bool(cls):
                raise ValueError(f'Invalid command binding {key}')
            impacts = ['credit_ledger', 'api', 'frontend'] if browser else [
                'mysql', 'credit_ledger', 'provider', 'media_scheduler']
            if selector == 'test_same_owner_relogin_after_sse_and_redis_loss':
                impacts = ['mysql', 'redis', 'credit_ledger', 'api', 'sse', 'user_visible']
            if selector == 'test_online_raw_upload_rejected_before_body':
                impacts = ['api', 'uploads', 'storage', 'mysql', 'user_visible']
            add(cases, 'RM-FAULT-' + category.upper(), [selector], command, path, impacts, 'new')
            cases[-1].update(
                title=label, suite_args=['--case', selector] if browser else [cls + '.' + selector, '-v'],
                requires_env=['NODE_PATH', 'CHROME_PATH'] if browser else ['MYSQL_ROOT_PASSWORD'],
                fidelity='real_dependency_with_fault_injection',
                evidence_scope=('Chromium and controlled API responses.' if browser else
                                'Isolated SQL and controlled faults. No live provider billing.'))
            policies[key] = rules.get(selector, [])
    command = 'tests/check_credit_boundaries.py'
    for cls, selector, label, errors in (
        ('Submission', 'test_kill_uncommitted_intent', 'C05 意图事务未提交时强杀，回滚后接管原订单',
         [('intent_worker_killed', 'execution', dict(exit_code=-9, submit_count=0, matched_count=0))]),
        ('Submission', 'test_https_unavailable_without_task', 'C05 回环 HTTPS 返回 503，无任务号不得重发',
         [('provider_submission_unknown', 'submission', dict(http_status=503, submit_count=1))]),
        ('Publication', 'test_before_delivery_event', 'C11 交付事件写入前回滚，接管后核销一次',
         [('before_delivery_event', 'delivery', dict(matched_count=0, submit_count=1))]),
        ('Publication', 'test_after_delivery_event', 'C11 交付事件写入后回滚，接管后核销一次',
         [('after_delivery_event', 'delivery', dict(matched_count=1, submit_count=1))]),
        ('Publication', 'test_deleted_conversation_replay', 'C20 会话软删后重放、改绑与原账本可查',
         [('active_delete_blocked', 'deletion', dict(http_status=409)),
          ('credit_key_conflict', 'credit_settlement', dict(submit_count=1)),
          ('direct_identity_conflict', 'reconciliation', dict(submit_count=1))]),
    ):
        if selector not in methods(command, cls):
            raise ValueError('Missing credit boundary selector ' + selector)
        impacts = ['mysql', 'credit_ledger', 'provider_costs', 'provider', 'media_scheduler', 'credit_boundaries']
        if cls == 'Publication':
            impacts += ['delivery', 'storage']
        if selector == 'test_deleted_conversation_replay':
            impacts += ['api', 'deletion']
        add(cases, 'RM-CREDIT-BOUNDARY', [selector], command, 'Disposable SQL and controlled provider', impacts, 'new')
        cases[-1].update(title=label, suite_args=[cls + '.' + selector, '-v'], requires_env=['MYSQL_ROOT_PASSWORD'],
            fidelity='real_dependency_with_fault_injection',
            evidence_scope=('Two real workers and controlled loopback TLS, no live provider.'
                if cls == 'Submission' else 'Controlled image replies, private files and real item publication SQL. No live provider or BOSS.'))
        policies[(command, selector)] = [
            dict(code=code, phase=phase, injection_point=selector, min_count=1, max_count=1, expected_data=data)
            for code, phase, data in errors]
    return policies


def preserve_case_ids(cases):
    """A new alphabetically sorted test must never renumber historical evidence."""
    previous=json.loads((ROOT/'tests/real_machine_cases.json').read_text())['cases']
    def identity(case):
        args=tuple(case.get('suite_args') or [])
        if case['suite_command']=='tests/run_real_v3_template_shoots.py' and not args:
            args=('--case', case['selector'])
        if (case['suite_command']=='tests/check_material_exports.py'
                and case['selector']=='test_real_remote_transfer_cancel_kills_child_and_releases_capacity'):
            return (case['suite_command'],'test_blocked_read_cancel_kills_child_and_releases_capacity',args)
        if (case['suite_command']=='tests/check_submission_burst.py'
                and case['selector']=='test_upload_batch_recovers_original_ticket_and_keeps_exact_bytes'):
            return (case['suite_command'],'test_upload_batch_keeps_exact_bytes_in_private_storage',args)
        if (case['suite_command']=='tests/check_material_exports_client.cjs'
                and case['selector']=='boss_direct_link_and_expired_signature_refresh'):
            return (case['suite_command'],'same_origin_private_download',args)
        # This V6 socket case always meant the real socket class. Its initial
        # catalog accidentally ran the six mocked transport tests as well.
        # Narrow execution without changing its business identity or old reports.
        if (case['suite_command']=='tests/test_v6_storyboard_transport.py'
                and case['selector']=='test_cancel_interrupts_real_blocked_response_headers_without_another_post'
                and not args):
            args=('StoryboardSocketCancellation',)
        # Isolate retention evidence from deliberate malformed MCP requests in sibling tests.
        if (case['suite_command']=='tests/check_v4_preview_tools.py' and not args
                and case['selector']=='test_inventory_keeps_frozen_previews_after_card_archival'):
            args=('PreviewTools.' + case['selector'], '-v')
        if case['suite_command']=='tests/check_v6_material_export_limit.py' and args==('MaterialExportLimit',):
            args=('MaterialExportLimit.' + case['selector'], '-v')
        if (case['suite_command']=='tests/check_external_reconciliation.py' and not args
                and case['selector']!='test_wrong_nested_terminal_cannot_close_original'):
            args = ('--ledger-only',)
        if case['suite_command']=='tests/check_director_model_relay.py' and not args and not isolated_extension(case):
            args = ('--relay-only',)
        if (isolated := isolated_extension(case)) and not args:
            args = tuple(isolated)
        if (case['suite_command']=='tests/check_media_scope_client.cjs' and not args
                and case['selector']=='image_video_post_exact_scope_double_submit_and_stale_confirmation'):
            return ('tests/run_v6_browser_contracts.py', case['selector'], (case['selector'],))
        return (case['suite_command'],case['selector'],args)
    old={identity(case):case for case in previous}
    current={identity(case):case for case in cases}
    if len(old)!=len(previous) or len(current)!=len(cases):raise RuntimeError('Duplicate case execution identity')
    # Retired BOS handoff/redirect assertions have no equivalent network hop in
    # the private archive design. Preserve their historical IDs, never reuse them.
    retired = {'RM-EXPORT-DELIVERY-' + suffix for suffix in (
        '002','004','006','007','008','009','010','011','013','014','015','017','018','019')}
    retired_keys = {key for key,case in old.items() if case['id'] in retired
                    and case['suite_command']=='tests/check_material_export_delivery.py'}
    missing=set(old)-set(current)-retired_keys
    if missing:raise RuntimeError('Historical cases need an explicit replacement, not silent removal: '+repr(sorted(missing)))
    used={case['id'] for case in previous} | retired
    merged=[]
    for prior in previous:
        if identity(prior) in retired_keys:continue
        updated=current[identity(prior)]
        # Some reviewed fault policies are curated in the catalog. An empty
        # generator default cannot silently erase their original assertions.
        prior_errors=prior.get('acceptance_policy',{}).get('expected_errors',[])
        policy=updated.get('acceptance_policy',{})
        if prior_errors and not policy.get('expected_errors'):
            updated={**updated,'acceptance_policy':{**policy,'expected_errors':prior_errors}}
        merged.append({**updated,'id':prior['id'],'origin':prior['origin']})
    for case in cases:
        if identity(case) in old:continue
        prefix=case['id'].rsplit('-',1)[0]
        number=1
        while f'{prefix}-{number:03d}' in used:number+=1
        case={**case,'id':f'{prefix}-{number:03d}','origin':'new'}
        used.add(case['id']);merged.append(case)
    return merged


def add(cases,prefix,names,command,source,impacts,origin):
    start=sum(1 for case in cases if case['id'].startswith(prefix))+1
    for offset,name in enumerate(names):
        fidelity=('browser_contract' if command.endswith(('.sh','.cjs')) else
                  'real_dependency_with_fault_injection' if command=='tests/check_distributed_faults.py' else
                  'real_dependency')
        cases.append({'id':f'{prefix}-{start+offset:03d}','title':title(name),'origin':origin,'source':source,'selector':name,'fidelity':fidelity,
                      'suite_command':command,'impacts':impacts,'asserts':['user_visible','mysql_authority','projection_or_external_state','diagnostic_trace']})


# New scenarios in pre-existing suites also belong to the first release gate.
SOURCE_TODOS_EXTENSIONS = {
    ('tests/test_generation_quote.py', 'test_original_character_must_bind_design_before_image_quote'),
    ('tests/check_director_model_relay.py', 'test_count_tokens_observes_same_ephemeral_memory_without_model_reservation'),
    ('tests/check_director_model_relay.py', 'test_memory_changes_cannot_bypass_original_request_deduplication'),
    ('tests/check_director_model_relay.py', 'test_memory_validation_precedes_ledger_and_upstream'),
    ('tests/check_edit_kit_bundle.py', 'test_center_middle_and_one_rounded_plate_for_multilingual_lines'),
    ('tests/check_edit_kit_bundle.py', 'test_latin_only_font_allows_latin_and_rejects_missing_glyphs_before_any_output'),
    ('tests/check_edit_kit_bundle.py', 'test_width_aware_wrap_keeps_short_latin_lines_and_splits_long_tokens'),
    ('tests/check_external_reconciliation.py', 'test_wrong_nested_terminal_cannot_close_original'),
    ('tests/check_provider_outcomes.py', 'test_untrusted_conflicting_acceptance_never_polls_or_replays'),
    ('tests/check_v6_storyboard_lifecycle.py', 'test_frozen_model_survives_default_change_but_removal_blocks_new_calls'),
    ('tests/check_v6_storyboard_tools.py', 'test_segment_revision_changed_during_compilation_cannot_publish'),
    ('tests/check_v6_storyboard_tools.py', 'test_segment_storyboard_rebases_exact_revision_and_replays_without_new_request'),
    ('tests/check_video_moderation.py', 'test_ambiguous_policy_metadata_never_releases_video_request'),
    ('tests/check_video_moderation.py', 'test_legacy_policy_recovery_uses_immutable_video_archive'),
    ('tests/check_video_moderation.py', 'test_nested_policy_after_acceptance_uses_original_video_input'),
    ('tests/check_video_moderation.py', 'test_reconciliation_keeps_original_video_policy_refusal_and_request_key'),
    ('tests/check_video_moderation.py', 'test_same_video_model_aliases_cannot_repeat_policy_rejection'),
    ('tests/check_video_moderation.py', 'test_unchanged_video_blocks_new_intent_but_queries_accepted_sibling'),
    ('tests/test_v6_storyboard_storage.py', 'test_catalog_encoder_uses_its_own_bound_and_keeps_storyboard_limit'),
    ('tests/test_v6_storyboard_storage.py', 'test_director_memory_child_file_limit_matches_configured_archive_limit'),
}


def isolated_extension(case):
    # Each of these modules also contains dedicated fault-injection selectors.
    # Mixing them into another selector's process obscures error attribution.
    separate = {'tests/test_generation_quote.py':'GenerationQuote',
                'tests/check_provider_outcomes.py':'ProviderOutcomes',
                'tests/check_v6_storyboard_lifecycle.py':'StoryboardLifecycle',
                'tests/test_v6_storyboard_storage.py':'StorageBoundary'}
    if klass := separate.get(case['suite_command']):
        return [klass + '.' + case['selector'], '-v']
    if case['suite_command'] in ('tests/test_task_activity.py', 'tests/test_task_contract.py'):
        klass = 'TaskActivity' if case['suite_command'].endswith('test_task_activity.py') else 'RuntimeTests'
        return [klass + '.' + case['selector'], '-v']
    # A class-wide run also executes the isolated segment conflict injection.
    # Give each storyboard selector its own process and raw log.
    if case['suite_command'] == 'tests/check_v6_storyboard_tools.py':
        return ['StoryboardTools.' + case['selector'], '-v']
    if case['suite_command'] == 'tests/check_cache_side_effects.py':
        return ['CacheSideEffects.' + case['selector']]
    if case['suite_command'] == 'tests/run_real_machine_expansion.py':
        # Keep unrelated failure injections out of normal class captures.
        return [case['source']]
    # The original suite includes unrelated, intentionally failing requests.
    # Keep selector identity, but collect its entire process independently.
    if (case['suite_command'], case['selector']) not in SOURCE_TODOS_EXTENSIONS:
        return None
    classes = {
        'tests/test_generation_quote.py':'GenerationQuote',
        'tests/check_director_model_relay.py':'DirectorModelRelay',
        'tests/check_external_reconciliation.py':'ExternalReconciliation',
        'tests/check_provider_outcomes.py':'ProviderOutcomes',
        'tests/check_v6_storyboard_lifecycle.py':'StoryboardLifecycle',
        'tests/test_v6_storyboard_storage.py':'StorageBoundary',
    }
    if klass := classes.get(case['suite_command']):
        return [klass + '.' + case['selector'], '-v']


def source_todos_cases(cases):
    """Register actual dependency suites; pure unit tests stay separate.

    Registration is not acceptance. The ordinary evidence gate continues to
    reject missing per-case process/tool observations and unexplained errors.
    These component cases do not replace the ten planned live end-to-end cases.
    """
    specs = (
        ('SETTINGS', 'check_agent_settings', 'AgentSettings', ['settings','permissions','mysql','migration']),
        ('SETTINGS-API', 'check_agent_settings_api', 'AgentSettingsAPI', ['settings','permissions','api','storage']),
        ('ENCODER-CACHE', 'check_catalog_encoder_cache', 'EncoderCache', ['catalog','storage','capacity']),
        ('CATALOG-CONSENT', 'check_catalog_selection', 'CatalogSelection', ['catalog','approval','mysql']),
        ('CATALOG-TOOLS', 'check_catalog_selection_tools', 'CatalogSelectionTools', ['catalog','approval','tool_routing','storage']),
        ('CATALOG-SLOTS', 'check_catalog_slot_versions', 'CatalogSlotVersions', ['catalog','materials','mysql']),
        ('CHILD-PROGRESS', 'check_child_progress', 'ChildProgress', ['director_scheduler','observability','mysql']),
        ('DESIGN-TOOLS', 'check_design_review_tools', 'DesignReviewTools', ['approval','tool_routing','api','storage']),
        ('DESIGN-REVIEW', 'check_design_reviews', 'DesignReviews', ['approval','provider','mysql']),
        ('PERMISSIONS', 'check_director_permissions', 'DirectorPermissions', ['approval','context','mysql']),
        ('GENERATION-SETTINGS', 'check_generation_settings', 'GenerationSettings', ['settings','provider','approval']),
        ('GENERATION-TOOLS', 'check_generation_settings_tools', 'GenerationSettingsTools', ['settings','plan','approval','storage']),
        ('IMAGE-SETTINGS', 'check_image_settings_tools', 'ImageSettingsTools', ['settings','plan','approval','api','recovery']),
        ('TAKE-INPUTS', 'check_generation_input_history', 'GenerationInputHistory', ['provider','storage','recovery','capacity']),
        ('WORKSPACE', 'check_media_workspace', 'MediaWorkspace', ['media_scheduler','workspace','mysql','redis']),
        ('MEDIA-PLAN-FENCING', 'check_media_plan_fencing', 'MediaPlanFencing', ['media_scheduler','workspace','plan','tool_routing']),
        ('WORKSPACE-CONVERSION', 'check_media_workspace_conversion', 'MediaWorkspaceConversion', ['media_scheduler','workspace','migration']),
        ('REFERENCE-DISPATCH', 'check_reference_dispatch', 'ReferenceDispatch', ['approval','media_scheduler','migration']),
        ('REFERENCE-PROGRESS', 'check_reference_progress', 'ReferenceProgressSQL', ['media_scheduler','observability','mysql']),
        ('RUNTIME-STREAMS', 'check_runtime_streams', 'RuntimeStreams', ['director_scheduler','runtime','capacity']),
        ('HANDOFF', 'check_script_handoff', 'ScriptHandoff', ['writer','storyboard','approval','plan']),
        ('WRITER-LIFECYCLE', 'check_scriptwriter_lifecycle', 'WriterLifecycle', ['writer','settings','mysql','recovery']),
        ('WRITER-TOOLS', 'check_scriptwriter_tools', 'WriterTools', ['writer','tool_routing','settings','storage']),
        ('PLAN-AUDIO', 'check_v7_plan_audio', 'PlanAudio', ['plan','post_assembly','technical_audio']),
        ('SUBTITLES', 'check_post_subtitle_timing', 'PostSubtitleTiming', ['post_assembly','media_scheduler','technical_audio']),
        ('MIGRATION', 'check_source_todos_migration', 'TodosMigration', ['mysql','migration','recovery']),
        ('STORYBOARD-CONVERSION', 'check_storyboard_settings_conversion', 'Conversion', ['storyboard','migration','storage']),
        ('ANALYSIS-LIFECYCLE', 'check_video_analysis_lifecycle', 'VideoAnalysisLifecycle', ['analysis','media_scheduler','mysql','recovery']),
        ('ANALYSIS-WORKER', 'check_video_analysis_worker', 'VideoAnalysisWorker', ['analysis','tool_routing','storage','recovery']),
        ('MEMORY', 'check_working_memory_restore', 'WorkingMemoryRestore', ['context','director_scheduler','mysql','storage']),
        ('WRITER-CONSENT', 'check_writer_confirmation', 'WriterConfirmation', ['writer','approval','tool_routing']),
        ('WRITER-PAGES', 'check_writer_pages', 'WriterPages', ['writer','api','storage','deletion']),
        ('TRAINING-PROCESS', 'test_catalog_training_process', 'TrainingProcess', ['catalog','indexer','capacity','recovery']),
        ('STREAM-SOCKET', 'test_child_stream_socket', 'Socket', ['observability','model_transport','capacity']),
        ('CHARACTER-DISCOVERY', 'test_character_discovery', 'CharacterDiscovery', ['discovery','approval','storage','tool_routing']),
        ('CHARACTER-ADAPTATION', 'check_character_adaptation', 'CharacterAdaptation', ['plan','storyboard','provider']),
        ('PLAN-UPLOADS', 'test_plan_uploads', 'UploadRestoration', ['uploads','storage','recovery']),
        ('CLEAN-CHECKOUT', 'test_template_clean_checkout', 'TemplateCleanCheckout', ['materials','validation']),
        ('ANALYSIS-PREPARATION', 'test_video_analysis_preparation', 'VideoAnalysisPreparation', ['analysis','storage','media_scheduler']),
        ('SNAPSHOT-BOUNDS', 'test_workspace_snapshot_bounds', 'SnapshotBounds', ['workspace','storage','capacity']),
    )
    for prefix, module, klass, impacts in specs:
        path = 'tests/' + module + '.py'
        # The runner executes a script directly. Discovery alone can find cases in
        # a file which silently exits without starting the selected class.
        tree = ast.parse((ROOT / path).read_text())
        if not any(isinstance(node, ast.If)
                   and ast.unparse(node.test) == "__name__ == '__main__'"
                   and any(isinstance(expr, ast.Call) and ast.unparse(expr.func) == 'unittest.main'
                           for expr in ast.walk(node)) for node in tree.body):
            raise ValueError('Missing direct unittest entry point: ' + path)
        names = methods(path, klass)
        if not names:
            raise ValueError('Missing TODOs dependency cases: ' + path + ':' + klass)
        add(cases, 'RM-TODOS-' + prefix, names, path, klass,
            ['source_todos', *impacts], 'new')
        for case in cases[-len(names):]:
            case.update(suite_args=[klass, '-v'], fidelity='real_dependency_with_fault_injection',
                evidence_scope='owned SQL/files/CLI/processes/HTTP as declared by suite; explicit controlled model/provider and fault fixtures; not live-cloud or 100k acceptance')
            if module == 'check_character_adaptation':
                case.update(fidelity='real_dependency', asserts=['user_visible','original_identity_preserved','diagnostic_trace'],
                    evidence_scope='owned offline plans, character bindings and synthetic media with no paid requests')
            if module == 'check_v7_plan_audio':
                case.update(evidence_scope='owned offline exact template compilation and second segment real FFmpeg mix; no paid media',requires_env=['VIDEO_AGENT_TEMPLATES_ROOT'])
            if module == 'check_post_subtitle_timing':
                case.update(evidence_scope='real FFmpeg and persisted plan with controlled dialogue, ASR segments and timing inputs')
    for selector, impacts in (
        ('child_progress_revision_history', ['observability','browser','recovery']),
        ('agent_settings_builtin_drafts', ['settings','browser','permissions','recovery']),
        ('image_settings_original_request_and_requote', ['settings','browser','approval','recovery']),
        ('take_history_original_inputs', ['provider','browser','recovery']),
        ('video_settings_original_request_and_requote', ['settings','browser','approval','recovery']),
    ):
        add(cases, 'RM-TODOS-BROWSER', [selector], 'tests/run_v6_browser_contracts.py',
            'actual Chromium and owned static server; intercepted loopback API',
            ['source_todos', *impacts], 'new')
        cases[-1].update(suite_args=[selector], fidelity='browser_contract',
            evidence_scope='bounded original subprocess output and executed browser assertions; no real SQL/model/cloud claim')


def build():
    cases=[]
    add(cases,'RM-ADMISSION-AUDIT',methods('tests/check_admission_audit.py','AdmissionAudit'),
        'tests/check_admission_audit.py','isolated MySQL report-only audit, snapshots and process faults',
        ['mysql','admission','multiprocess','materials','maintenance','capacity'],'new')
    for case in cases:case['fidelity']='real_dependency_with_fault_injection'
    add(cases,'RM-AUTH-REASON',methods('tests/check_auth_reasons.py','AuthReasons'),
        'tests/check_auth_reasons.py','owned MySQL/Redis auth diagnostics with controlled dependency faults',
        ['mysql','redis','api','permissions','user_visible','capacity'],'new')
    queue=[]
    for file,klass in (('tests/check_director_claim.py','DirectorClaim'),('tests/check_media_claim.py','MediaClaim'),('tests/check_turn_admission.py','TurnAdmission')):
        queue.extend((file,klass,name) for name in methods(file,klass))
    new_recovery='test_expired_first_lease_becomes_continuation_work'
    orphan_repair='test_deleted_orphan_projection_cannot_starve_live_turn'
    account_four='test_account_four_slots_replay_and_release'
    add(cases,'RM-ACCOUNT-FOUR',[account_four],'tests/run_mysql_queue_checks.py',
        'real MySQL concurrent account admission, replay and release',
        ['mysql','admission','capacity'],'new')
    account_ten='test_account_ten_slots_replay_and_release'
    add(cases,'RM-ACCOUNT-TEN',[account_ten],'tests/run_mysql_queue_checks.py',
        'real MySQL concurrent account admission, replay and release',
        ['mysql','admission','capacity'],'new')
    original_queue=[name for _,_,name in queue if name not in {new_recovery,orphan_repair,account_four,account_ten}]
    add(cases,'RM-QUEUE',original_queue,'tests/run_mysql_queue_checks.py','director/media/admission real MySQL',
        ['mysql','director_scheduler','media_scheduler','admission'],'existing')
    add(cases,'RM-FINAL',methods('tests/check_remaining_db_risks.py','FinalProtocol'),'tests/check_remaining_db_risks.py',
        'final schema and bounded maintenance real MySQL',['mysql','schema','sse','materials','deletion'],'existing')
    add(cases,'RM-HANDOFF',methods('tests/check_distributed_handoffs.py','DistributedHandoffs'),'tests/check_distributed_handoffs.py',
        'cross-worker handoff real MySQL',['mysql','provider','materials','media_scheduler'],'existing')
    add(cases,'RM-FAULT',methods('tests/check_distributed_faults.py','DistributedFaults'),'tests/check_distributed_faults.py',
        'multiprocess TCP/signal/HTTP fault lab',['mysql','multiprocess','provider','redis','storage','maintenance'],'existing')
    browsers=['check_pagination_client.cjs','check_material_ui_info.cjs','check_media_refresh.cjs','check_waiting_client.cjs',
              'check_live_client.cjs','check_auth_notice_client.cjs','check_activity_wait_client.cjs','check_sse_focus.cjs','check_bootstrap_wait.cjs','check_overload_client.cjs','check_frontend_unavailable.cjs']
    add(cases,'RM-BROWSER',browsers,'scripts/run_real_browser_suites.sh','isolated Chromium frontend contracts with stubbed API',
        ['browser','api','pagination','sse','user_visible'],'existing')
    add(cases,'RM-BROWSER',['check_attachment_upload.cjs'],'scripts/run_real_browser_suites.sh',
        'isolated Chromium composer upload and unknown response guard',['browser','api','upload','retry_policy','user_visible'],'new')
    add(cases,'RM-BROWSER',['check_boss_downloads.cjs','check_cross_layer_failures.cjs'],
        'scripts/run_real_browser_suites.sh','Chromium direct asset downloads and provider error presentation with controlled responses',
        ['browser','api','generation','errors','user_visible'],'new')
    add(cases,'RM-PAGE',['all_cursor_sql_collections'],'tests/run_pagination_check.py','real MySQL cursor API traversal',
        ['mysql','api','pagination','browser'],'existing')
    add(cases,'RM-100K',['five_authority_and_projection_sets'],'tests/benchmark_db_standardization.py','100k disposable MySQL capacity',
        ['mysql','capacity','director_scheduler','media_scheduler','sse','materials'],'existing')
    cases[-1]['execution_class']='exclusive'
    add(cases,'RM-MEDIA-RECOVERY',[new_recovery],'tests/run_mysql_queue_checks.py','first media lease continuation recovery',
        ['mysql','media_scheduler','lease','provider'],'new')
    add(cases,'RM-DIRECTOR-REPAIR',[orphan_repair],'tests/run_mysql_queue_checks.py','deleted director projection self-healing',
        ['mysql','director_scheduler','deletion','user_visible'],'new')
    classes={
      'NormalComplexCases':('RM-NORMAL',['normal_flow','mysql','user_visible']),
      'MultiInstanceCases':('RM-MULTI',['multiprocess','mysql','lease','media_scheduler']),
      'SSEExpansionCases':('RM-SSE',['sse','mysql','api']),
      'MaterialVersionCases':('RM-MATERIAL',['materials','mysql','milvus','cache']),
      'BossMediaCases':('RM-BOSS',['storage','media_preview','cache']),
      'PressureExpansionCases':('RM-PRESSURE',['capacity','mysql','memory']),
      'DependencyFailureCases':('RM-DEPENDENCY',['redis','milvus','storage','mysql','user_visible']),
      'RetryPolicyCases':('RM-RETRY',['retry_policy','mysql','user_visible']),
      'InvalidMaterialCases':('RM-INVALID',['materials','upload','user_visible','permissions']),
      'ReferenceWorkflowCases':('RM-REFERENCE',['reference_research','mysql','media_scheduler','user_visible']),
    }
    # Append the two previously omitted regressions so existing report IDs do
    # not change when the catalog catches up with these source selectors.
    uncataloged={
      'MultiInstanceCases':['test_expired_queue_never_waits_job_to_conversation_against_cancel'],
      'MaterialVersionCases':['test_reference_cleanup_and_terminal_release_use_ref_then_usage_order'],
    }
    for klass,(prefix,impacts) in classes.items():
        names=methods('tests/check_real_machine_expansion.py',klass)
        appended=uncataloged.get(klass,[])
        assert set(appended)<=set(names),klass
        names=[name for name in names if name not in appended]+appended
        add(cases,prefix,names,'tests/run_real_machine_expansion.py',
            klass,impacts,'new')
    add(cases,'RM-PROVIDER-DELETION',methods('tests/check_provider_deletion.py','ProviderDeletion'),
        'tests/check_provider_deletion.py','isolated MySQL external receipt and deletion lifecycle',
        ['mysql','provider','deletion','admission','schema','materials'],'new')
    add(cases,'RM-PROVIDER-CLOSURE',methods('tests/check_provider_closure.py','ProviderClosure'),
        'tests/check_provider_closure.py','isolated MySQL authorized closure, no replay and backup recovery',
        ['mysql','provider','maintenance','admission','deletion'],'new')
    names=methods('tests/check_external_reconciliation.py','ExternalReconciliation')
    add(cases,'RM-EXTERNAL-RECONCILIATION',names,'tests/check_external_reconciliation.py',
        'owned MySQL, concurrent connections and real subprocesses with injected deadlines/receipts',
        ['mysql','provider','reconciliation','admission','deletion','schema','lease'],'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
            asserts=['original_request_identity','bounded_query_and_claim','deadline_release_only','no_paid_replay','late_receipt_fence','audit_evidence'],
            evidence_scope='owned SQL deadlines advanced for fast expiry tests; real SQL locks and processes; controlled upstream responses, no paid cloud availability claim')
    names=methods('tests/check_external_http_deadlines.py','ExternalHTTPDeadlines')
    add(cases,'RM-EXTERNAL-HTTP-DEADLINE',names,'tests/check_external_http_deadlines.py',
        'real loopback HTTP trickled headers and JSON, short injected call deadline',
        ['external_deadline','vision','discovery','provider','bounded_resources'],'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
            asserts=['total_deadline','no_automatic_replay','original_request_id','unknown_outcome','successful_response_preserved'],
            evidence_scope='real sockets and shutdown; local HTTP replaces cloud TLS endpoint, no paid model invocation')
    names=methods('tests/check_sandbox_create.py','SandboxCreate')
    add(cases,'RM-SANDBOX-CREATE',names,'tests/check_sandbox_create.py',
        'isolated MySQL, installed SDK and real HTTP/processes with injected slow response and parent death',
        ['mysql','sandbox','reconciliation','lease','bounded_resources'],'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
            asserts=['original_allocation_identity','no_duplicate_create','total_deadline','parent_death_cleanup','local_client_restoration'],
            evidence_scope='owned SQL and loopback sandbox API; short deadline injection, no paid cloud availability claim')
    names=methods('tests/check_sandbox_reconciliation.py','SandboxReconciliation')
    add(cases,'RM-SANDBOX-RECONCILIATION',names,'tests/check_sandbox_reconciliation.py',
        'isolated MySQL, concurrent workers and real deadline-killed processes with sandbox response injection',
        ['mysql','sandbox','reconciliation','lease','bounded_resources','schema'],'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
            asserts=['original_allocation_identity','no_duplicate_create','unknown_release_no_replay','cleanup_fencing','bounded_control_process','preserve_history'],
            evidence_scope='isolated SQL deadline injection; no paid sandbox creation, no remote billing conclusion')
    for prefix,file,klass in (
        ('RM-MODEL-LEDGER','tests/check_gateway_lifecycle.py','GatewayLifecycle'),
        ('RM-MODEL-TRANSPORT','tests/check_gateway_transport.py','GatewayTransport'),
        ('RM-MODEL-BRIDGE','tests/check_model_bridge.py','ModelBridge'),
        ('RM-MODEL-NATIVE','tests/check_model_native_retry.py','NativeModelRetry')):
        names=methods(file,klass)
        add(cases,prefix,names,file,'isolated SQL, real loopback sockets and native runtime fault injection',
            ['model_gateway','sandbox','reconciliation','admission','bounded_resources','schema'],'new')
        for case in cases[-len(names):]:
            case.update(fidelity='real_dependency_with_fault_injection',
                asserts=['original_request_identity','no_unknown_replay','bounded_transport','durable_occupancy','once_only_budget'],
                evidence_scope='isolated SQL deadlines and loopback upstream; no paid model calls or cloud availability conclusion')
    browser_expansion=['complex_background_return','invalid_material_guidance','mixed_media_preview','combined_cursor_exhaustion','dependency_recovery_banner']
    add(cases,'RM-UX',browser_expansion,'scripts/run_real_browser_expansion.sh',
        'isolated Chromium complex/error contracts with stubbed API',['browser','user_visible','pagination','media_preview'],'new')
    cases.append({'id':'RM-V3-GESTURE-001','title':'V3 gesture-control foreground overlay produces a playable portrait video',
        'origin':'new','source':'paid V3 exact-package generation and BOSS delivery','selector':'paid_v3_gesture_control','fidelity':'end_to_end_no_mock',
        'suite_args':['--case','paid_v3_gesture_control'],
        'suite_command':'tests/run_real_v3_template_shoots.py','requires_env':['XIAOBAI_RUN_PAID_MATERIAL_SHOOT'],
        'execution_class':'exclusive',
        'impacts':['materials','provider','storage','media_preview','user_visible'],
        'asserts':['user_visible','mysql_authority','projection_or_external_state','diagnostic_trace']})
    cases.append({'id':'RM-V3-SEAWATER-001','title':'V3 seawater multi-cast prop rewrite produces a playable landscape video',
        'origin':'new','source':'paid V3 exact-package generation and BOSS delivery','selector':'paid_v3_seawater_filter','fidelity':'end_to_end_no_mock',
        'suite_args':['--case','paid_v3_seawater_filter'],
        'suite_command':'tests/run_real_v3_template_shoots.py','requires_env':['XIAOBAI_RUN_PAID_MATERIAL_SHOOT'],
        'execution_class':'exclusive',
        'impacts':['materials','provider','storage','media_preview','user_visible'],
        'asserts':['user_visible','mysql_authority','projection_or_external_state','diagnostic_trace']})
    cases.append({'id':'RM-UPLOAD-RESHOOT-001','title':'user video and character image produce a playable role reshoot',
        'origin':'new','source':'paid user-upload video and character reshoot','selector':'paid_upload_reshoot','fidelity':'end_to_end_no_mock',
        'suite_command':'tests/run_real_upload_reshoot.py','requires_env':['XIAOBAI_RUN_PAID_MATERIAL_SHOOT'],
        'execution_class':'exclusive',
        'impacts':['materials','provider','storage','media_preview','upload','user_visible'],
        'asserts':['user_visible','mysql_authority','projection_or_external_state','diagnostic_trace']})
    paid_matrix=(
      ('RM-PAID-SINGLE-001','V3 seawater single-cast generation is playable','paid_v3_seawater_single',['materials','provider','user_visible']),
      ('RM-PAID-BATCH-001','V3 batch checks all three original deliveries under one approval','paid_v3_trouble_batch',['materials','provider','media_preview','user_visible']),
      ('RM-PAID-SEQUENTIAL-001','V3 Trouble Maker three shots are all playable when admitted sequentially','paid_v3_trouble_sequential',['materials','provider','media_preview','user_visible']),
      ('RM-PAID-DEDUPE-001','duplicate confirmation creates one job and one provider task','paid_duplicate_confirmation',['provider','idempotency','mysql','user_visible']),
      ('RM-PAID-CANCEL-001','cancel after provider acceptance reconciles the original task','paid_cancel_after_acceptance',['provider','cancellation','mysql','user_visible']),
      ('RM-PAID-RESTART-001','generation workers restart after acceptance without resubmission','paid_restart_after_acceptance',['provider','lease','multiprocess','user_visible']),
      ('RM-PAID-CHANGE-001','已受理原单按取消能力完成结算，另单拍摄替代方案','paid_generation_change_mind',['provider','cancellation','normal_flow','user_visible']),
      ('RM-PAID-EDIT-RESTART-001','editing workers restart during a live sandbox execution','paid_edit_restart_mid_execution',['sandbox','lease','multiprocess','user_visible']),
      ('RM-PAID-EDIT-CHANGE-001','mid-edit change appends one revision to the same sandbox job','paid_edit_change_mind',['sandbox','normal_flow','retry_policy','user_visible']),
    )
    for case_id,title,selector,impacts in paid_matrix:
        cases.append({'id':case_id,'title':title,'origin':'new','source':'paid provider or real sandbox workflow',
            'selector':selector,'fidelity':'end_to_end_no_mock','suite_command':'tests/run_real_paid_matrix.py','requires_env':['XIAOBAI_RUN_PAID_MATERIAL_SHOOT'],
            'suite_args':['--case',selector,'--output','.data/real-machine-results/'+selector+'.json'],
            'execution_class':'exclusive',
            'impacts':impacts,'asserts':['user_visible','mysql_authority','projection_or_external_state','diagnostic_trace']})
    for key, selector, title in (
            ('BATCH', 'paid_control_batch', '中性风景与静物三镜同批审批，逐镜交付并核销'),
            ('SEQUENTIAL', 'paid_control_sequential', '中性风景与静物三镜逐次审批，前单结清后再投下一镜')):
        cases.append(dict(id='RM-PAID-CONTROL-'+key+'-001', title=title, origin='new',
            source='Owned text-only sed2 control orders', selector=selector, fidelity='end_to_end_no_mock',
            suite_command='tests/run_real_paid_matrix.py', execution_class='exclusive',
            requires_env=['XIAOBAI_RUN_PAID_MATERIAL_SHOOT'], requires_env_values={'XIAOBAI_RUN_PAID_MATERIAL_SHOOT':'1'},
            suite_args=['--case',selector,'--output','.data/real-machine-results/'+selector+'.json'],
            impacts=['provider','mysql','storage','credit_ledger','generation','idempotency','media_preview','user_visible'],
            asserts=['original_approvals','unique_provider_tasks','frozen_and_settled','three_original_videos',
                     'user_visible','mysql_authority','projection_or_external_state','diagnostic_trace'],
            evidence_scope='One approved group or three serial owned orders. Require service logs and explicit 600..1000 credit ceiling.'))
    stage_matrix=(
      ('RM-ADAPTER-CATALOG-001','real Milvus recall and exact catalog detail','adapter_catalog_real',['materials','milvus','mysql']),
      ('RM-ADAPTER-PLAN-001','real exact-view plan init and patch','adapter_plan_real',['materials','storage','normal_flow']),
      ('RM-ADAPTER-PREPROCESS-001','real media preprocessing through core CLI','adapter_preprocess_real',['materials','storage','media_preview']),
      ('RM-ADAPTER-STYLE-001','real FFmpeg style-frame extraction','adapter_style_frame_real',['materials','media_preview']),
      ('RM-ADAPTER-POST-001','real FFmpeg fallback-source post assembly','adapter_post_assemble_real',['storage','media_preview']),
      ('RM-ADAPTER-VIEW-001','real API run-view through Landlock CLI','adapter_run_view_real',['api','materials','storage','browser']),
      ('RM-ADAPTER-VIDEO-READ-001','real VLM video understanding job','adapter_video_read_real',['provider','media_preview','user_visible']),
      ('RM-ADAPTER-REFERENCE-DISCOVER-001','real public reference discovery job','adapter_reference_discover_real',['reference_research','provider','user_visible']),
      ('RM-ADAPTER-REFERENCE-ANALYZE-001','real confirmed video reference analysis','adapter_reference_analyze_real',['reference_research','provider','media_preview']),
      ('RM-ADAPTER-AGENT-REPORT-001','sandbox Agent inspects selected media and delivers report','adapter_agent_report_real',['sandbox','storage','user_visible']),
    )
    for case_id,title,selector,impacts in stage_matrix:
        cases.append({'id':case_id,'title':title,'origin':'new','source':'no-mock V3 adapter stage matrix',
            'selector':selector,'fidelity':'end_to_end_no_mock','suite_command':'tests/run_real_v3_stage_matrix.py','requires_env':['XIAOBAI_RUN_PAID_MATERIAL_SHOOT'],
            'execution_class':'exclusive','impacts':impacts,
            'asserts':['user_visible','mysql_authority','projection_or_external_state','diagnostic_trace']})
    user_chaos=(
      ('RM-USER-SIMPLE-001','ordinary user asks what Xiaobai can do','simple_help',['api','director_scheduler','user_visible']),
      ('RM-USER-CONFLICT-001','contradictory aspect ratio and execution requirements are handled safely','conflicting_requirements',['api','director_scheduler','user_visible']),
      ('RM-USER-FLIP-001','ambiguous continue and repeated change of mind preserve intent boundaries','ambiguous_flip_flop',['api','director_scheduler','user_visible']),
      ('RM-USER-DEDUPE-001','duplicate user click returns one real turn','duplicate_click',['api','idempotency','mysql']),
      ('RM-USER-ID-CONFLICT-001','reused request id with changed content is rejected clearly','reused_request_id_conflict',['api','idempotency','user_visible']),
      ('RM-USER-BURST-001','rapid messages receive bounded per-account admission','rapid_burst_capacity',['api','admission','director_scheduler','user_visible']),
      ('RM-USER-MISSING-ASSET-001','missing attachment is rejected and recovery guidance remains usable','missing_attachment',['api','upload','user_visible']),
      ('RM-USER-CORRUPT-VIDEO-001','corrupt uploaded video fails through real BOSS and worker with safe guidance','corrupt_video',['api','upload','storage','provider','user_visible']),
      ('RM-USER-WRONG-TYPE-001','unexpected attachment type does not become an internal failure','wrong_type_attachment',['api','upload','user_visible']),
      ('RM-USER-CANCEL-RESUME-001','user cancellation followed by a new idea resumes normally','cancel_and_resume',['api','cancellation','director_scheduler','user_visible']),
      ('RM-USER-COMPLEX-PLAN-001','ordinary complex request builds a V3 plan without accidental paid submission','complex_plan_only',['api','materials','milvus','director_scheduler','user_visible']),
      ('RM-USER-DSH-RESTART-001','all DSH workers restart and checkpoint conversation resumes','restart_and_resume',['api','multiprocess','lease','director_scheduler','user_visible']),
    )
    for case_id,title,selector,impacts in user_chaos:
        cases.append({'id':case_id,'title':title,'origin':'new','source':'no-mock real HTTP user behavior matrix',
            'selector':'user_'+selector if not selector.startswith('user_') else selector,'fidelity':'end_to_end_no_mock',
            'suite_command':'tests/run_real_user_chaos_matrix.py','suite_args':['--case',selector],
            'requires_env':['XIAOBAI_RUN_REAL_USER_CHAOS'],'requires_env_values':{'XIAOBAI_RUN_REAL_USER_CHAOS':'1'},
            'execution_class':'exclusive' if selector=='restart_and_resume' else 'parallel','impacts':['user_chaos',*impacts],
            'asserts':['user_visible','mysql_authority','projection_or_external_state','diagnostic_trace']})
    v3_director_extensions=(
      ('RM-V3-DIRECTOR-NATIVE-001','V3 local blueprint uses native catalog without external discovery','director_native_tool_first',['api','materials','milvus','director_scheduler','user_visible']),
      ('RM-V3-DIRECTOR-QC-001','V3 shot frames use native QC and resume the latest director checkpoint','director_extract_qc_continuation',['materials','media_scheduler','director_scheduler','storage','user_visible']),
      ('RM-V3-EXACT-AUDIT-001','V3 exact-package character references complete one calibrated video audit','exact_reference_video_audit',['materials','provider','media_preview','user_visible']),
      ('RM-V3-DIRECTOR-AGENT-001','V3 director delegates implementation to sandbox Agent and resumes checkpoint','director_agent_custom_work_continuation',['materials','sandbox','media_scheduler','director_scheduler','user_visible']),
    )
    for case_id,title,selector,impacts in v3_director_extensions:
        cases.append({'id':case_id,'title':title,'origin':'new','source':'no-mock V3 distributed director extension',
            'selector':selector,'fidelity':'end_to_end_no_mock','suite_command':'tests/run_real_v3_director_extensions.py',
            'suite_args':['--case',selector],'requires_env':['XIAOBAI_RUN_REAL_USER_CHAOS'],
            'requires_env_values':{'XIAOBAI_RUN_REAL_USER_CHAOS':'1'},'execution_class':'parallel',
            'impacts':['v3_extension',*impacts],
            'asserts':['user_visible','mysql_authority','projection_or_external_state','diagnostic_trace']})
    cases.append({'id':'RM-USER-LIVE-BROWSER-001','title':'ordinary browser message survives reload through Nginx API and DSH',
        'origin':'new','source':'no-mock deployed Chromium through Nginx, API, MySQL, Redis and DSH','selector':'live_browser_user_flow',
        'fidelity':'end_to_end_no_mock','suite_command':'tests/run_real_live_browser.py','requires_env':['XIAOBAI_RUN_REAL_USER_CHAOS'],
        'requires_env_values':{'XIAOBAI_RUN_REAL_USER_CHAOS':'1'},'execution_class':'parallel',
        'impacts':['live_browser','user_chaos','browser','api','director_scheduler','user_visible'],
        'asserts':['user_visible','mysql_authority','projection_or_external_state','diagnostic_trace']})
    cases.append({'id':'RM-ULTIMATE-100K-001','title':'终极 10 万压力测试',
        'origin':'new','source':'100000 real HTTP identities, owned SQL/Redis/API processes, sampled Chromium and controlled external executors','fidelity':'isolated_capacity',
        'selector':'ultimate_100k_arrival_turnover','suite_command':'tests/run_ultimate_100k.py',
        'requires_env':['XIAOBAI_RUN_ULTIMATE_100K'],
        'requires_env_values':{'XIAOBAI_RUN_ULTIMATE_100K':'1'},
        'execution_class':'exclusive',
        'impacts':['ultimate_100k','capacity','admission','mysql','redis','api','director_scheduler','media_scheduler','provider','browser','user_visible','credit_ledger'],
        'load_users':100000,'completed_task_target':3,'next_waiting_user_minimum':1,
        'asserts':['user_visible','mysql_authority','projection_or_external_state','diagnostic_trace','cpu_memory_db_redis_telemetry','bounded_admission_rejection_reasons']})
    for selector in methods('tests/check_material_incremental.py','MaterialIncremental'):
        suite='tests/run_material_incremental_check.py'
        add(cases,'RM-TODOS-INDEX',[selector],suite,'real MySQL and exact owned Milvus collections with controlled faults',
            ['source_todos','materials','catalog','mysql','milvus','recovery'],'new')
        required=['XIAOBAI_RUN_REAL_INCREMENTAL']
        if selector=='test_published_corpus_quality_through_real_shared_search':
            required.extend(['XIAOBAI_TEST_CATALOG_CORPUS','XIAOBAI_TEST_CATALOG_REFERENCE'])
        cases[-1].update(fidelity='real_dependency_with_fault_injection',suite_args=[selector],
                        execution_class='exclusive',requires_env=required,
                        requires_env_values={'XIAOBAI_RUN_REAL_INCREMENTAL':'1'})
    cases.append({'id':'RM-TODOS-MIXED-CAPACITY-001','title':'混合活动、事件续读、取消与资源回收',
        'origin':'new','source':'owned Nginx, two API processes, SQL, Redis and controlled director completion',
        'fidelity':'isolated_capacity','selector':'mixed_activity_stream_cancel_exit_turnover',
        'suite_command':'tests/check_mixed_capacity.py','execution_class':'exclusive',
        'requires_env':['XIAOBAI_RUN_MIXED_CAPACITY'],'requires_env_values':{'XIAOBAI_RUN_MIXED_CAPACITY':'1'},
        'impacts':['source_todos','capacity','api','mysql','redis','director_scheduler','sse','recovery'],
        'asserts':['user_visible','mysql_authority','projection_or_external_state','diagnostic_trace',
                   'cpu_memory_db_redis_telemetry','sse_quota_released']})
    add(cases,'RM-PRIORITY',methods('tests/check_priority_dispatch.py','PriorityDispatch'),
        'tests/check_priority_dispatch.py','owned MySQL/Redis/HTTP and real process priority contracts',
        ['priority','admission','mysql','redis','director_scheduler','lease','user_visible'],'new')
    add(cases,'RM-UPLOAD-INPUT',methods('tests/check_uploaded_sandbox_inputs.py','UploadedInputs'),
        'tests/check_uploaded_sandbox_inputs.py','owned SQL, isolated files and sandbox file fixture',
        ['upload','storage','sandbox','input_contract'],'new')
    for case in cases:
        if case['id'].startswith('RM-UPLOAD-INPUT-'):
            case['fidelity']='real_dependency_with_fault_injection'
            case['evidence_scope']='real SQL and conditional HTTP reads; local sandbox file fixture does not prove cloud availability'
    cases.append({'id':'RM-UPLOAD-EDIT-001','title':'arbitrary upload bytes plus speck removal and exact transparent crop survive real sandbox delivery',
        'origin':'new','source':'owned HTTP identity, direct BOSS upload, director, cloud sandbox and verified downloads',
        'selector':'real_upload_edit_delivery','fidelity':'end_to_end_no_mock',
        'suite_command':'tests/run_real_upload_edit.py','suite_args':['--output','.data/real-machine-results/upload-edit.json'],
        'requires_env':['XIAOBAI_RUN_REAL_UPLOAD_EDIT'],'requires_env_values':{'XIAOBAI_RUN_REAL_UPLOAD_EDIT':'1'},
        'execution_class':'exclusive','impacts':['upload','storage','sandbox','input_contract','director_scheduler','user_visible'],
        'asserts':['user_visible','mysql_authority','projection_or_external_state','diagnostic_trace','exact_downloaded_bytes','all_output_pixels','zero_residual_alpha','exact_content_margins','sandbox_cleanup']})
    for harness in ('claude', 'codex'):
        cases.append(dict(next(case for case in cases if case['id']=='RM-UPLOAD-EDIT-001')))
        cases[-1].update(id='RM-UPLOAD-EDIT-'+harness.upper(),
            title=harness+' image Harness preserves arbitrary uploaded bytes and exact transparent crop',
            selector='real_upload_edit_delivery_'+harness,
            suite_args=['--harness',harness,'--output','.data/real-machine-results/upload-edit-'+harness+'.json'])
    for harness in ('deepseek', 'claude', 'codex'):
        cases.append(dict(next(case for case in cases if case['id']=='RM-UPLOAD-EDIT-001')))
        cases[-1].update(id='RM-VIDEO-EDIT-'+harness.upper(),
            title=harness+' cloud video trim, reorder, scale, overlay and audio delivery',
            selector='real_video_edit_'+harness,
            suite_args=['--harness',harness,'--scenario','video','--output','.data/real-machine-results/video-edit-'+harness+'.json'],
            asserts=['user_visible','mysql_authority','projection_or_external_state','diagnostic_trace',
                     'decoded_frame_order','all_48_frames','overlay_pixels','video_encoding','non_silent_audio','sandbox_cleanup'])
    add(cases,'RM-VIDEO-VERIFY',methods('tests/test_real_video_edit.py','VideoAcceptanceFrames'),
        'tests/test_real_video_edit.py','real local FFmpeg encoding and decoding; synthetic acceptance artifacts',
        ['sandbox','video_acceptance'],'new')
    for case in cases:
        if case['suite_command']=='tests/test_real_video_edit.py':
            case['asserts']=['all_48_frames','first_frame_and_cut_boundary','diagnostic_trace']
            case['evidence_scope']='real local codec and independent verifier; does not prove cloud model reliability'
    for scenario in ('image', 'video'):
        base = next(case for case in cases if case['selector'] ==
                    ('real_upload_edit_delivery' if scenario == 'image' else 'real_video_edit_deepseek'))
        cases.append({**base, 'id':'RM-SANDBOX-TOOLS-'+scenario.upper(),
            'title':'DeepSeek '+scenario+' delivery completes without tool argument errors or script timeouts',
            'suite_args':['--harness','deepseek','--scenario',scenario,'--require-clean-script',
                          '--output','.data/real-machine-results/clean-script-'+scenario+'.json'],
            'asserts':base['asserts']+['zero_execution_issues']})
    add(cases,'RM-SANDBOX-TOOLS-NATIVE',methods('tests/check_sandbox_tools_native.py','SandboxToolsNative'),
        'tests/check_sandbox_tools_native.py','installed native Harness, actual MCP and scripts, local model fault injection',
        ['sandbox','diagnostics','input_contract'],'new')
    for case in cases:
        if case['suite_command']=='tests/check_sandbox_tools_native.py':
            case['fidelity']='real_dependency_with_fault_injection'
            case['evidence_scope']='native Harness forwards schemas and real script results; local model is controlled'
    observer_methods=methods('tests/check_observer_terminals.py','ObserverTerminals')
    archive_case='test_archived_unfinished_rows_leave_pending_without_fake_completion'
    observer_methods.remove(archive_case);observer_methods.append(archive_case)
    add(cases,'RM-OBSERVER',observer_methods,
        'tests/check_observer_terminals.py','owned MySQL and restarted observation subprocesses',
        ['observability','mysql','director_scheduler','media_scheduler'],'new')
    kit_methods=methods('tests/check_edit_kit_bundle.py','EditKitBundle')
    original_kit_methods=['test_agent_kit_selects_arbitrary_authorized_bytes', 'test_missing_ambiguous_and_unlisted_inputs_fail_closed', 'test_card_batch_rejects_invalid_bounds_before_writing', 'test_linux_cards_are_transparent_and_keep_literal_multilingual_text', 'test_missing_cjk_font_is_reported_without_delivering_a_blank_card', 'test_agent_helpers_overlay_five_cards_and_preserve_audio_and_canvas']
    add(cases,'RM-EDIT-KIT',original_kit_methods+[name for name in kit_methods if name not in original_kit_methods],
        'tests/check_edit_kit_bundle.py','actual deployment bundle in real child processes',
        ['sandbox','input_contract','storage'],'new')
    add(cases,'RM-FIXTURE-CLEANUP',methods('tests/check_fixture_cleanup.py','FixtureCleanup'),
        'tests/check_fixture_cleanup.py','owned MySQL fixture teardown and independent connections',
        ['mysql','deletion','lease','test_lifecycle'],'new')
    add(cases,'RM-CODE-DIAGNOSTICS',methods('tests/check_code_tool_diagnostics.py','CodeToolDiagnostics'),
        'tests/check_code_tool_diagnostics.py','real MCP and script subprocesses with an owned local working directory',
        ['sandbox','diagnostics','input_contract'],'new')
    for case in cases:
        if case['id'].startswith('RM-CODE-DIAGNOSTICS-'):
            case['fidelity']='real_dependency_with_fault_injection'
            case['evidence_scope']='real protocol and child processes; only cwd is substituted, no cloud/model availability claim'
    add(cases,'RM-SANDBOX-DIAGNOSTICS',methods('tests/check_sandbox_diagnostics.py','SandboxDiagnostics'),
        'tests/check_sandbox_diagnostics.py','owned MySQL and independent concurrent event replay',
        ['sandbox','diagnostics','mysql','lease'],'new')
    add(cases,'RM-TASK-SOURCES',methods('tests/check_task_sources.py','TaskSources'),
        'tests/check_task_sources.py','owned MySQL source snapshots, concurrent updates, fences and bounded history',
        ['sandbox','input_contract','mysql','lease','media_scheduler'],'new')
    add(cases,'RM-UPLOAD-DOWNLOAD',methods('tests/check_upload_download.py','UploadDownload'),
        'tests/check_upload_download.py','owned loopback HTTP with real Secure cookies and bounded binary downloads',
        ['upload','storage','test_lifecycle'],'new')
    add(cases,'RM-SUBMIT-BURST',methods('tests/check_submission_burst.py','SubmissionBurst'),
        'tests/check_submission_burst.py','real isolated SQL and API request admission with controlled clock',
        ['mysql','api','admission','capacity'],'new')
    for case in cases:
        if case['id'].startswith('RM-SUBMIT-BURST-'):
            case.update(fidelity='real_dependency_with_fault_injection',
                asserts=['first_action_pair','bounded_burst','persistent_idempotency','no_paid_execution'],
                evidence_scope='real MySQL/auth/API; pair/baseline use injected clock, cross-API runs two network processes; uploads use isolated files; Redis unavailable and no worker')
    add(cases,'RM-SSE-REJECTION',methods('tests/check_sse_rejections.py','SSERejections'),
        'tests/check_sse_rejections.py','owned MySQL quotas and actual API rejection middleware',
        ['mysql','api','sse','diagnostics'],'new')
    for case in cases:
        if case['id'].startswith('RM-SSE-REJECTION-'):
            case.update(fidelity='real_dependency_with_fault_injection',
                asserts=['bounded_admission','release_and_duplicate_close','public_error','rejection_scope_trace'],
                evidence_scope='real SQL quotas and HTTP middleware; controlled identity/activity, no service startup or paid requests')
        if case.get('selector') == 'check_sse_focus.cjs':
            case.update(asserts=['focus_preserves_stream','close_reconnect_cooldown','backoff_preserved'],
                evidence_scope='actual Chromium/EventSource and owned HTTP server with injected delayed quota release')
    add(cases,'RM-ACTIVITY-SNAPSHOT',methods('tests/check_activity_refresh.py','ActivityRefresh'),
        'tests/check_activity_refresh.py','owned MySQL/Redis snapshot races, HTTP/SSE and native Redis Cluster',
        ['mysql','redis','api','sse','user_visible'],'new')
    add(cases,'RM-CACHE-SIDE-EFFECTS',methods('tests/check_cache_side_effects.py','CacheSideEffects'),
        'tests/check_cache_side_effects.py','owned SQL/SQLite/file-backed immutable packages with failed optional reports',
        ['mysql','materials','cache','user_visible'],'new')
    add(cases,'RM-VIDEO-MODERATION',methods('tests/check_video_moderation.py','VideoModeration'),
        'tests/check_video_moderation.py','owned SQL and frozen wire inputs with controlled video moderation replies',
        ['video','generation','mysql','errors','user_visible'],'new')
    add(cases,'RM-GENERATION-BATCH',methods('tests/check_generation_batch.py','GenerationBatch'),
        'tests/check_generation_batch.py','owned MySQL, real file locks and bounded thread pools with controlled upstream',
        ['mysql','provider','media_scheduler','lease','user_visible'],'new')
    audio_case='test_technical_audio_expectation_accepts_non_speech_and_rejects_silence'
    add(cases,'RM-AUDIO-EXPECTATION',[audio_case],
        'experiments/video-agent/tests/test_video_read_takes_and_viewmodel.py',
        'real FFmpeg/FFprobe with owned synthetic clips', ['technical_audio','user_visible'],'new')
    cases[-1].update(suite_args=['VideoReadTakesAndViewModelTests.'+audio_case,'-v'],
        asserts=['missing_stream_rejected','silent_stream_rejected','non_speech_audio_accepted','accurate_audio_message'],
        evidence_scope='real technical media checks; no model/cloud or speech recognition claim')
    add(cases,'RM-POST-AUDIO',methods('tests/check_post_audio_expectation.py','PostAudioExpectation'),
        'tests/check_post_audio_expectation.py','real child processes, owned plan files and FFmpeg/FFprobe media',
        ['technical_audio','plan','user_visible'],'new')
    for case in cases[-2:]:
        case.update(fidelity='real_dependency',
            asserts=['explicit_expectation_persisted','required_audio_not_relaxed','invalid_batch_not_persisted','no_paid_request'],
            evidence_scope='real plan patch, persisted reload, both audit prompts and offline technical report; no visual model quality claim')
    add(cases,'RM-POST-AUDIO-TOOLS',methods('tests/check_post_audio_tools.py','PostAudioTools'),
        'tests/check_post_audio_tools.py','owned MySQL and object store with real CLI and publication fault hooks',
        ['technical_audio','plan','mysql','lease'],'new')
    for case in cases[-2:]:
        case.update(fidelity='real_dependency_with_fault_injection',
            asserts=['workspace_cas','receipt_replay','lease_and_cancel_fence','no_media_submission'],
            evidence_scope='real plan tool, concurrent CLI processes, owned SQL/storage; injected expiry/cancellation after CLI')
    for case in cases:
        if case['id'].startswith(('RM-ACTIVITY-SNAPSHOT','RM-CACHE-SIDE-EFFECTS','RM-GENERATION-BATCH')):
            case['fidelity']='real_dependency_with_fault_injection'
            case['evidence_scope']='real isolated dependencies; deterministic commit/lease/report/outage injection, no model calls'
    direct_priority={
      'test_fast_failure_matrix_renews_active_jobs_and_clears_terminal_jobs',
      'test_running_video_survives_director_round_completion',
    }
    injected={
      *direct_priority,
      'test_data_disk_budget_failure_is_user_actionable',
      'test_side_effect_free_parameter_error_corrects_in_same_turn',
      'test_cache_miss_and_unavailable_never_read_database',
      'test_cache_update_failure_does_not_rollback_committed_task_or_counts',
      'test_expired_flag_is_normal_without_sql_or_cache_repopulation',
      'test_missing_worker_flag_expires_but_does_not_release_sql_quota',
    }
    for case in cases:
        if case['selector'] in injected:
            case['fidelity']='real_dependency_with_fault_injection'
            case['evidence_scope']='controlled invariant/failure proof; does not prove the mocked downstream is available'
    for case in cases:
        if case['fidelity']=='browser_contract':
            case['evidence_scope']='real Chromium DOM contract with stubbed API; backend availability is out of scope'
            case['replacement_case_ids']=['RM-USER-LIVE-BROWSER-001']
        elif case['selector']=='test_side_effect_free_parameter_error_corrects_in_same_turn':
            case['replacement_case_ids']=['RM-USER-CONFLICT-001','RM-USER-FLIP-001','RM-USER-CANCEL-RESUME-001']
        elif case['selector'] in direct_priority:
            case['impacts']=list(dict.fromkeys([*case['impacts'],'provider','media_scheduler','credit','recovery']))
            case['evidence_scope']='Real Director approval and direct Worker on isolated SQL and Redis with synthetic catalog, provider HTTP replies and file artifacts'
            case['replacement_case_ids']=['RM-PAID-RESTART-001','RM-PAID-EDIT-RESTART-001','RM-USER-DSH-RESTART-001']
    add(cases,'RM-AGENT-ONLY',methods('tests/check_agent_only_sandbox.py','AgentOnlySandbox'),
        'tests/check_agent_only_sandbox.py','owned MySQL custom task admission and retired tool rejection',
        ['mysql','sandbox','input_contract','admission','lease'],'new')
    add(cases,'RM-AGENT-ENV',methods('tests/check_agent_only_sandbox.py','AgentEnvironment'),
        'tests/check_agent_only_sandbox.py','actual shipped helper, environment probes and local rendering subprocesses',
        ['sandbox','input_contract','diagnostics'],'new')
    add(cases,'RM-SANDBOX-INVENTORY',methods('tests/check_sandbox_environment.py','SandboxEnvironment'),
        'tests/check_sandbox_environment.py','actual local interpreter inventory and owned subprocess fault fixtures',
        ['sandbox','input_contract','diagnostics','bounded_resources'],'new')
    for case in cases[-5:]:
        case.update(fidelity='real_dependency_with_fault_injection',
                    asserts=['current_environment','honest_availability','bounded_output','process_cleanup'],
                    evidence_scope='real local processes and owned dependency/failure fixtures; no cloud or model execution')
    for case in cases:
        if case['selector'] in {'test_missing_optional_media_tools_does_not_block_agent_preparation',
                                'test_context_keeps_remote_inputs_without_host_hydration'}:
            case.update(fidelity='real_dependency_with_fault_injection',
                        evidence_scope='owned SQL/files with injected missing-tool probe or upload metadata; no cloud model execution claim')
    add(cases,'RM-POST-AUDIO-AVAILABILITY',methods('tests/check_post_audio_availability.py','PostAudioAvailability'),
        'tests/check_post_audio_availability.py','owned files, real child processes and FFmpeg/FFprobe',
        ['technical_audio','post_assembly','user_visible','material_view'],'new')
    for case in cases[-6:]:
        case.update(fidelity='real_dependency', asserts=['audio_availability','bounded_inputs','no_paid_request'],
                    evidence_scope='owned media/file presence and actual FFmpeg mix; no speech, music quality or model claim')
    add(cases,'RM-POST-AUDIO-APPROVAL',methods('tests/check_post_audio_approval.py','PostAudioApproval'),
        'tests/check_post_audio_approval.py','owned MySQL/object store, real CLI and publication fault hooks',
        ['mysql','approval','lease','user_visible'],'new')
    for case in cases[-3:]:
        case.update(fidelity='real_dependency_with_fault_injection',
                    asserts=['visible_warning','approval_dedupe','workspace_lease_cancel_fence','no_media_submission'],
                    evidence_scope='real concurrent SQL/CLI publication; injected lease, cancel, revision and timeout; no paid calls')
    for klass, prefix in (('EditFailureProcesses', 'RM-EDIT-ERROR-PROCESS'),
                          ('EditFailureHandoff', 'RM-EDIT-ERROR-HANDOFF')):
        names = methods('tests/check_edit_failure_diagnostics.py', klass)
        appended='test_dynamic_selector_failure_preserves_evidence_and_execution_phase'
        if appended in names:
            names.remove(appended); names.append(appended)
        add(cases, prefix, names, 'tests/check_edit_failure_diagnostics.py',
            'historical script diagnostic fixtures and owned SQL failure handoff',
            ['sandbox','mysql','director_handoff','errors','user_visible'], 'new')
        for case in cases[-len(names):]:
            case.update(fidelity='real_dependency_with_fault_injection' if klass.endswith('Handoff') else 'real_dependency',
                        asserts=['bounded_private_evidence','public_error','no_paid_replay'],
                        evidence_scope='real local scripts and isolated SQL; injected lease, cancel and rollback; no paid calls')
    for file, klass, prefix in (
            ('tests/check_director_inbox.py', 'InboxSQL', 'RM-DIRECTOR-INBOX-SQL'),
            ('tests/check_director_inbox_native.py', 'NativeInbox', 'RM-DIRECTOR-INBOX-NATIVE'),
            ('tests/check_director_inbox_flow.py', 'DirectorInboxFlow', 'RM-DIRECTOR-INBOX-FLOW')):
        names = methods(file, klass)
        add(cases, prefix, names, file, 'owned MySQL and pinned native session inbox; loopback model',
            ['mysql','director_scheduler','lease','admission','director_handoff','user_visible'], 'new')
        for case in cases[-len(names):]:
            case.update(fidelity='real_dependency_with_fault_injection',
                        asserts=['immediate_native_append','message_identity','lease_cancel_recovery',
                                 'bounded_resources','no_automatic_replay'],
                        evidence_scope='real SQL/native/tool bridge with loopback model and owned store; injected faults; no paid cloud calls')
    names = methods('tests/check_cancel_result_contract.py', 'CancelResultContract')
    add(cases, 'RM-CANCEL-RESULT', names, 'tests/check_cancel_result_contract.py',
        'owned MySQL cancellation tool replies and independent connection races',
        ['mysql','cancellation','director_handoff','errors','user_visible'], 'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
                    asserts=['pending_not_terminal','single_cancel_event','quota_release','lease_owner_fence'],
                    evidence_scope='real tools and isolated SQL; injected expired lease and cancellation; no model/provider calls')
    names = methods('tests/check_preview_csp.py', 'PreviewCSP')
    add(cases, 'RM-PREVIEW-CSP', names, 'tests/check_preview_csp.py',
        'real Nginx and Chromium policy with controlled media responses',
        ['browser','api','media_preview','security','ingress'], 'new')
    for case in cases[-len(names):]:
        case.update(fidelity='browser_contract',
                    asserts=['nginx_api_policy_equal','trusted_image_load','untrusted_origin_blocked'],
                    evidence_scope='actual browser CSP enforcement with fixture images and unavailable API; no cloud availability claim')
    contract_names = methods('tests/check_cli_contract.py','CLIContract')
    add(cases,'RM-CLI-CONTRACT',contract_names,
        'tests/check_cli_contract.py','actual media CLI parsers and owner subprocess with controlled Worker staging',
        ['sandbox','input_contract','errors','user_visible'],'new')
    for case in cases[-len(contract_names):]:
        assertion = {
            'test_reference_analysis_uses_original_deadline_including_preparation':'original_deadline',
            'test_expired_or_unidentified_analysis_never_stages_or_launches_cli':'reject_before_staging',
            'test_real_owner_cli_preserves_argument_diagnostic':'structured_argument_error',
        }.get(case['selector'],'command_argument_scope')
        case.update(fidelity='real_dependency_with_fault_injection',
                    asserts=[assertion,'no_paid_request'],
                    evidence_scope='real parser and owner process; controlled staging, no provider/model execution')
    add(cases,'RM-AGENT-REPORT',[
        'test_explicit_reports_are_bounded_deduplicated_and_do_not_set_task_status',
        'test_report_snapshot_rejects_private_raw_or_malformed_content',
        'test_real_code_process_can_report_without_exposing_its_output',
        'test_report_sink_is_bounded_and_failure_does_not_block_work'],
        'tests/test_task_activity.py','actual report helper, child process and controlled monotonic clock',
        ['sandbox','user_visible','bounded_resources'],'new')
    add(cases,'RM-AGENT-REPORT-RUNTIME',['test_public_report_flows_through_runtime_monitor_before_verified_delivery'],
        'tests/test_task_contract.py','actual helper, runtime journal and delivery with controlled Harness',
        ['sandbox','input_contract','user_visible'],'new')
    add(cases,'RM-AGENT-REPORT-SQL',methods('tests/check_task_activity_sql.py','ActivitySQL'),
        'tests/check_task_activity_sql.py','owned MySQL event publication, revision/lease rejection and history reload',
        ['mysql','sandbox','lease','user_visible'],'new')
    for case in cases[-9:]:
        case.update(fidelity='real_dependency_with_fault_injection',
                    asserts=['bounded_public_reports','authoritative_status','refresh_and_revision_fence','no_extra_model_call'],
                    evidence_scope='real local processes/runtime/MySQL; controlled clock, Harness, cancellation and lease; no cloud model claim')
    names=methods('tests/check_review_provenance.py','ReviewProvenance')
    add(cases,'RM-REVIEW-PROVENANCE',names,'tests/check_review_provenance.py',
        'real FFmpeg media and persisted reports with controlled model/ASR responses',
        ['video_review','errors','user_visible'],'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
                    asserts=['configured_model','truthful_audio_scope','persistent_report','single_model_call'],
                    evidence_scope='owned files and child process; model/ASR responses are controlled, no paid calls')
    names=methods('tests/check_cli_failure_evidence.py','CLIFailureEvidence')
    add(cases,'RM-CLI-EVIDENCE',names,'tests/check_cli_failure_evidence.py',
        'real owner subprocess faults and concurrent private diagnostic journal',
        ['errors','observability','cli','user_visible'],'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
                    asserts=['private_failure_evidence','bounded_concurrent_storage','public_error_unchanged','no_paid_replay'],
                    evidence_scope='real local subprocesses/files/locks; injected exceptions and storage faults, no remote model requests')
    names=methods('tests/check_non_character_slots.py','NonCharacterSlots')
    add(cases,'RM-SLOT-TYPES',names,'tests/check_non_character_slots.py',
        'real plan compiler and owned persisted plans with controlled template and upload metadata',
        ['plan','video_review','input_contract','user_visible'],'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
                    asserts=['declared_subject_types','no_character_pollution','atomic_patch','original_results_preserved'],
                    evidence_scope='real compiler, files and locks; controlled local metadata, no provider/model or visual quality claim')
    add(cases,'RM-SYNC-EVIDENCE',['test_real_milvus_sdk_connection_failure_retains_original_rpc_evidence'],
        'tests/test_material_sync_diagnostics.py','owned local listener, actual Milvus SDK and private diagnostic storage',
        ['observability','material_sync','milvus','storage'],'new')
    cases[-1].update(title='real Milvus SDK connection failure retains original RPC evidence',
        fidelity='real_dependency_with_fault_injection',
        suite_args=['MaterialSyncDiagnostics.test_real_milvus_sdk_connection_failure_retains_original_rpc_evidence'],
        asserts=['original_exception_chain','bounded_private_evidence','no_production_fault_injection','no_paid_replay'],
        evidence_scope='actual SDK connection to owned non-gRPC listener; index readiness is a fixture, no production Milvus mutation')
    v4_suites = (
        ('DISCOVERY-QUEUE','tests/check_v4_discovery_queue.py','DiscoveryQueue',['admission','mysql','media_scheduler','capacity']),
        ('DISCOVERY-MODEL','tests/check_v4_discovery_models.py','DiscoveryModels',['provider','mysql','admission','lease','deletion']),
        ('INTERACTION','tests/check_v4_interactions.py','Interactions',['api','mysql','user_visible','lease','materials']),
        ('SCRIPT-CONSENT','tests/check_v4_script_confirmation.py','ScriptConfirmation',['plan','mysql','approval','user_visible']),
        ('SCRIPT-TOOLS','tests/check_v4_script_tools.py','ScriptTools',['plan','mysql','approval','cli','storage']),
        ('PREVIEW','tests/check_v4_preview_tools.py','PreviewTools',['storage','mysql','api','media_preview','permissions']),
        ('MIGRATION','tests/check_v4_migration.py','V4Migration',['schema','mysql','maintenance','storage']),
        ('STAGING','tests/test_v4_discovery_staging.py','DiscoveryStaging',['storage','lease','capacity','cancellation']),
    )
    for prefix, command, klass, impacts in v4_suites:
        names=methods(command,klass)
        add(cases,'RM-V4-'+prefix,names,command,klass,['v4',*impacts],'new')
        for case in cases[-len(names):]:
            case.update(fidelity='real_dependency_with_fault_injection',
                evidence_scope='owned MySQL/files/HTTP or actual subprocesses; controlled dependencies and fault hooks, no paid provider or model availability claim')
            if prefix == 'PREVIEW' and case['selector'] == 'test_inventory_keeps_frozen_previews_after_card_archival':
                case['suite_args'] = [klass + '.' + case['selector'], '-v']
                case['impacts'] = [*case['impacts'], 'source_todos']
    add(cases,'RM-TEMPLATE-ORIGINAL',methods('tests/check_template_original.py','OriginalDelivery'),
        'tests/check_template_original.py','OriginalDelivery',['materials','mysql','storage','lease','user_visible'],'new')
    binding = next(case for case in cases if case['suite_command'] == 'tests/check_template_original.py'
                   and case['selector'] == 'test_pinned_template_members_require_consent_and_publish_once')
    binding.update(fidelity='real_dependency_with_fault_injection',
                   impacts=[*binding['impacts'], 'permissions', 'plan', 'source_todos'],
                   evidence_scope='Owned SQL and Redis, synthetic packages and local digest files. '
                                  'Verify pinned consent, publication rollback and replay without paid generation.')
    add(cases,'RM-V4-BROWSER',['login_preview_refresh_upload_script_confirmation_owner_isolation'],
        'tests/run_v4_browser_e2e.py','real nginx/API/login/SQL/Redis/Chromium and compiler with controlled director and isolated test files',
        ['v4','browser','api','mysql','sse','plan','storage','permissions'],'new')
    cases[-1].update(fidelity='real_dependency_with_fault_injection',
        asserts=['real_login','immutable_preview_bytes','actual_sse','arbitrary_upload','compiled_script_version','persisted_confirmation','owner_isolation','no_paid_submissions'],
        evidence_scope='one complete browser workflow with six paths; no mocked browser transport, controlled director and isolated test files')
    for name in ('discovery', 'script'):
        add(cases, 'RM-V4-LIVE-' + name.upper(), ['live_v4_' + name],
            'tests/run_real_v4_workflows.py', 'deployed API, real director/model, discovery and object storage',
            ['v4', 'api', 'discovery', 'plan', 'storage', 'user_visible'], 'new')
        cases[-1].update(fidelity='end_to_end_no_mock', execution_class='parallel',
            requires_env=['XIAOBAI_RUN_REAL_V4'], requires_env_values={'XIAOBAI_RUN_REAL_V4':'1'},
            suite_args=['--case', name, '--output', '.data/real-machine-results/v4-live-' + name + '.json'],
            asserts=['real_director', 'persisted_card_receipt', 'bounded_dependency_calls', 'no_generation_request'],
            evidence_scope='real deployed API/director/cloud dependencies; owned conversations cleaned only after verified success; failures/unknown retained; no paid generation approval')
    for name in ('storyboard', 'reference', 'writer', 'writer_revision', 'writer_storyboard',
                 'analysis', 'analysis_query', 'analysis_refine', 'design', 'design_video', 'delivery', 'recovery'):
        add(cases, 'RM-V6-LIVE-' + name.upper(), ['live_v6_' + name],
            'tests/run_real_v6_workflows.py', 'deployed API and DSH, original model and research identities',
            ['v6', 'api', 'storyboard', 'discovery', 'tool_routing', 'observability'], 'new')
        cases[-1].update(fidelity='end_to_end_no_mock', execution_class='exclusive',
            requires_env=['XIAOBAI_RUN_REAL_V6_WORKFLOWS'],
            requires_env_values={'XIAOBAI_RUN_REAL_V6_WORKFLOWS':'1'},
            suite_args=['--case', name, '--execute', '--output', '.data/real-machine-results/v6-live-' + name],
            asserts=['real_director', 'original_request_identity', 'persisted_exact_selection_or_storyboard',
                     'no_generation_request', 'four_role_process_logs'],
            evidence_scope='actual deployed workflow; conditional storyboard reply reported separately; owned records retained for review')
        if name in {'design','design_video','delivery','recovery'}:
            gates = ['XIAOBAI_RUN_REAL_V6_WORKFLOWS','XIAOBAI_RUN_PAID_MATERIAL_SHOOT']
            cases[-1].update(impacts=['v6','source_todos','media','api','mysql','storage','tool_routing','generation'],
                requires_env=gates, requires_env_values=dict.fromkeys(gates, '1'),
                asserts=['real_director','original_approvals','bounded_quotes','exact_design_choice','four_role_process_logs']
                        + ([] if name == 'design' else ['sed2_approved_design_jpeg','approved_reference_bytes'])
                        + {'design':[], 'design_video':[], 'delivery':['full_assembly_decode'],
                           'recovery':['original_pending_task_survived_restart']}[name],
                evidence_scope='owned paid API journey, requires explicit --max-credits per case; recovery also requires an exclusive window and --allow-service-restart')
        if name.startswith('analysis'):
            cases[-1].update(impacts=['v6','source_todos','video_analysis','media','api','mysql','storage','tool_routing'],
                asserts=['real_director','original_upload_sha','analysis_task_job_and_request','archived_shot_times',
                         'no_generation_request','four_role_process_logs']
                        + {'analysis': [], 'analysis_query': ['unchanged_artifact','evidence_answer'],
                           'analysis_refine': ['original_media_window','revised_artifact']}[name],
                evidence_scope='BOSS upload, deployed director and Media Worker, original model ledger and object digests')
        if name.startswith('writer'):
            cases[-1].update(impacts=['v6','source_todos','script_writer','storyboard','api','mysql','tool_routing','observability'],
                asserts=['real_director','original_writer_task_and_version','exact_script_card_digest',
                         'bound_published_operation','no_generation_request','four_role_process_logs']
                        + {'writer': ['no_plan'], 'writer_revision': ['single_line_delta','no_plan'],
                           'writer_storyboard': ['confirmed_version','compiled_lineage','no_conversion_model']}[name],
                evidence_scope='deployed short script, complete unpaged drafts and exact turn identities; records retained')
    for name, suffix, selector in (
        ('continuation', 'CONTINUATION', 'v6_real_video_continuation'),
        ('duration45', '45S', 'v6_real_video_45_seconds'),
    ):
        add(cases, 'RM-V6-REAL-VIDEO-' + suffix, [selector],
            'tests/run_real_v6_video_acceptance.py', 'real provider, original SQL receipts and immutable video bytes',
            ['v6', 'video', 'continuation', 'provider', 'mysql', 'storage', 'observability'], 'new')
        cases[-1].update(fidelity='end_to_end_no_mock', execution_class='exclusive',
            requires_env=['XIAOBAI_RUN_PAID_MATERIAL_SHOOT', 'XIAOBAI_REAL_VIDEO_MAX_CREDITS',
                          'XIAOBAI_REAL_VIDEO_PROCESS_LOGS'],
            requires_env_values={'XIAOBAI_RUN_PAID_MATERIAL_SHOOT':'1'},
            suite_args=['start', '--case', name, '--output', '.data/real-machine-results/v6-real-video-' + name + '.json'],
            asserts=['original_provider_identity', 'direct_profile_and_receipt', 'original_take_bytes',
                     'full_video_decode', 'bounded_quote', 'complete_worker_pool_logs', 'owned_fixture_cleanup'],
            evidence_scope='Exact original continuation tail or single 45-second file required. If unavailable stop before first purchase and report the original goal unverified.')
    next_suites=(
        ('SCOPE','tests/check_generation_scope.py','GenerationScope',
         ['test_per_target_invalidation_preserves_original_approval_history',
          'test_image_before_script_consent_and_duplicate_concurrent_submit_consumes_once',
          'test_video_requires_script_consent_and_bad_scope_never_consumes',
          'test_full_image_queue_rolls_back_consumption_then_accepts_after_release',
          'test_private_execution_projection_ignores_forged_json_and_survives_progress',
          'test_batch_material_release_is_scoped_idempotent_and_transactional',
          'test_provider_original_receipt_survives_scope_change_and_forbids_new_paid_target']),
        ('QUEUE','tests/check_generation_domains.py','GenerationDomains',None),
        ('PROVIDER','tests/check_provider_domains.py','ProviderDomains',None),
        ('SCHEDULER','tests/check_media_scheduler_sql.py','MediaSchedulerSQL',None),
        ('FRAME','tests/test_selected_take_frame.py','SelectedTakeFrame',None),
        ('QUOTE','tests/test_generation_quote.py','GenerationQuote',None),
        ('DURATION','experiments/video-agent/tests/test_planned_duration.py','PlannedDurationTests',None),
        ('AUDIO','experiments/video-agent/tests/test_submission_audio.py','SubmissionAudioTests',None),
        ('DEPENDENCIES','tests/check_image_dependencies.py','ImageDependencies',None),
        ('RESEARCH','tests/check_source_research.py','SourceResearch',None),
        ('PLAN-TOOLS','tests/check_source_plan_tools.py','SourcePlanTools',None),
        ('PROMPT','experiments/video-agent/tests/test_prompt_contracts.py','PromptContracts',None),
    )
    for prefix,command,klass,selected in next_suites:
        names=selected or methods(command,klass)
        add(cases,'RM-NEXT-'+prefix,names,command,klass,
            ['next_generation','media_scheduler','approval','provider','plan','storage'],'new')
        for case in cases[-len(names):]:
            case.update(fidelity='real_dependency_with_fault_injection',
                evidence_scope='owned SQL/files/compiler/FFmpeg/threads as applicable; controlled provider and fault hooks; no cloud capacity or semantic quality claim')
            if prefix in {'PROMPT', 'DEPENDENCIES', 'PLAN-TOOLS'}:
                case['impacts'] = [*case['impacts'], 'source_todos']
    add(cases,'RM-CARD-GROUP',['interaction_group_independent_choices'],
        'tests/run_v6_browser_contracts.py','Chromium independent questions in one user turn',
        ['browser','api','user_visible','interaction'],'new')
    cases[-1].update(suite_args=[cases[-1]['selector']], fidelity='browser_contract',
                     evidence_scope='actual Chromium with intercepted API. Test independent drafts, order and replacement.')
    add(cases,'RM-NEXT-BROWSER',['image_video_post_exact_scope_double_submit_and_stale_confirmation'],
        'tests/run_v6_browser_contracts.py','Chromium scoped confirmation cards',
        ['next_generation','browser','approval','user_visible'],'new')
    cases[-1].update(suite_args=[cases[-1]['selector']], fidelity='browser_contract',
                     evidence_scope='actual Chromium, intercepted HTTP fixtures; backend verified separately')
    for name in ('image','image_then_video','video','image_repair','video_repair','duration_audio',
                 'image_parallel_chain','native_bgm','native_subtitles','retimed_video'):
        add(cases,'RM-NEXT-PAID',['generation_domain_'+name],'tests/run_real_generation_domains.py',
            'owned session, deployed Media Worker, real supplier and object store',
            ['next_generation','media_scheduler','provider','approval','storage','direct_media'],'new')
        cases[-1].update(fidelity='end_to_end_no_mock',execution_class='exclusive',
            requires_env=['XIAOBAI_RUN_PAID_MATERIAL_SHOOT'],
            requires_env_values={'XIAOBAI_RUN_PAID_MATERIAL_SHOOT':'1'},
            suite_args=['--case',name,'--output','.data/real-machine-results/next-generation-'+name+'.json'],
            evidence_scope='actual compiled targets, independent paid consent, queue, provider and decoded artifacts; artificial owned director session; does not certify LLM direction or semantic audio quality')
    export_names=methods('tests/check_material_exports.py','ExportSQL')
    add(cases,'RM-EXPORT',export_names,'tests/check_material_exports.py',
        'owned MySQL, real export subprocess and controlled file and SDK faults',
        ['material_exports','materials','api','mysql','storage','media_scheduler','permissions'],'new')
    for case in cases[-len(export_names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
                    evidence_scope='real SQL/processes/files/HTTP, owned fixtures and injected cancellation/crash/corruption; no cloud availability claim')
    delivery_names=methods('tests/check_material_export_delivery.py','DeliverySQL')
    add(cases,'RM-EXPORT-DELIVERY',delivery_names,'tests/check_material_export_delivery.py',
        'owned MySQL, export subprocesses, isolated files and SDK Stubber faults',
        ['material_exports','export_delivery','mysql','storage','api','media_scheduler','permissions'],'new')
    for case in cases[-len(delivery_names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
                    evidence_scope='real SQL/processes, controlled corruption/lost receipt/process death; managed BOSS acceptance recorded separately')
    export_browser_names=['cross_page_selection_idempotent_waiting',
        'task_center_progress_reload_download_and_stable_dom','all_library_cancel_failure_pagination_and_mobile','same_origin_private_download','ordinary_http_submit_and_visible_local_failure','one_second_polling_pauses_and_failure_backoff','mobile_confirmation_visible_actions_and_scroll']
    add(cases,'RM-EXPORT-BROWSER',export_browser_names,
        'tests/check_material_exports_client.cjs','Chromium material export task center with controlled API',
        ['material_exports','browser','materials','user_visible'],'new')
    for case in cases[-len(export_browser_names):]:
        case.update(fidelity='browser_contract',evidence_scope='actual desktop/mobile Chromium, intercepted API responses; live API verified separately')
    for scope in ('selected','all'):
        add(cases,'RM-EXPORT-LIVE',['live_material_export_'+scope],'tests/run_real_material_exports.py',
            'deployed API/media export worker/object store and independently verified download',
            ['material_exports','materials','api','mysql','storage','media_scheduler','user_visible'],'new')
        cases[-1].update(fidelity='end_to_end_no_mock',execution_class='exclusive',
            requires_env=['XIAOBAI_RUN_REAL_MATERIAL_EXPORT'],requires_env_values={'XIAOBAI_RUN_REAL_MATERIAL_EXPORT':'1'},
            suite_args=['--scope',scope,'--output','.data/real-machine-results/material-export-'+scope+'.json'],
            asserts=['all_material_types','frozen_versions','persistent_task_center','owner_scoped_download','all_package_hashes','no_source_mutation','owned_fixture_cleanup'])
    for prefix,file,klass in (
        ('RM-DIRECTOR-MODEL','tests/check_director_model_lifecycle.py','DirectorModelLifecycle'),
        ('RM-DIRECTOR-RELAY','tests/check_director_model_relay.py','DirectorModelRelay'),
        ('RM-DIRECTOR-EVIDENCE','tests/check_director_failure_evidence.py','DirectorFailureEvidence')):
        names=methods(file,klass)
        add(cases,prefix,names,file,'owned SQL, real TCP/processes and installed native SDK with controlled upstream',
            ['director_scheduler','model_requests','mysql','capacity','timeouts','reconciliation'],'new')
        for case in cases[-len(names):]:
            case.update(fidelity='real_dependency_with_fault_injection',
                evidence_scope='isolated MySQL, real sockets/native SDK/process death; short deadline injected only in owned fixture; no paid model or cloud availability claim')
    names=methods('tests/check_provider_outcomes.py','ProviderOutcomes')
    add(cases,'RM-PROVIDER-OUTCOME',names,'tests/check_provider_outcomes.py',
        'isolated SQL and installed provider CLI against controlled HTTP',
        ['provider','generation','mysql','reconciliation','capacity','user_visible'],'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
            evidence_scope='actual MySQL, installed CLI and loopback HTTP; no paid submissions; structured refusal and unknown/late receipt boundaries')
    for prefix,file,klass in (
        ('RM-SQL-BOUNDED','tests/check_sql_bounded.py','SQLBounded'),
        ('RM-SQL-SSE','tests/check_sql_sse.py','SQLSSE'),
        ('RM-SQL-SCAN','tests/check_sql_scan_budget.py','SQLScanBudget'),
        ('RM-SQL-REMEDIATION','tests/check_sql_remediation.py','Remediation'),
        ('RM-SQL-DDL','tests/check_sql_bounds_migration.py','BoundsDDL'),
        ('RM-SQL-CACHE','tests/test_material_cache_counter.py','CacheCounter'),
    ):
        names=methods(file,klass)
        add(cases,prefix,names,file,'owned real MySQL/SQLite and controlled concurrent faults',
            ['mysql','bounded_sql','materials','sse','lease','storage'],'new')
        for case in cases[-len(names):]:
            case.update(fidelity='real_dependency_with_fault_injection',
                        evidence_scope='owned SQL/files and injected faults; no production or cloud throughput claim')
    names=methods('tests/check_milvus_bounds.py','MilvusBounds')
    add(cases,'RM-MILVUS-BOUNDS',names,'tests/check_milvus_bounds.py',
        'installed Milvus SDK, owned gRPC and real subprocess lifecycle',
        ['milvus','materials','indexer','resource_bounds','recovery'],'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
            evidence_scope='owned gRPC, actual SDK/processes/parent SIGKILL; no production collection mutation or capacity certification')
    names=methods('tests/check_milvus_alias_bounds.py','MilvusAliasBounds')
    add(cases,'RM-MILVUS-ALIAS',names,'tests/check_milvus_alias_bounds.py',
        'installed Milvus SDK and owned gRPC alias protocol',
        ['milvus','materials','indexer','resource_bounds','recovery'],'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
            evidence_scope='owned exact-alias gRPC, original SDK error codes and deadline; no production alias mutation')
    names=methods('tests/check_sql_roundtrips.py','SQLRoundTrips')
    add(cases,'RM-SQL-ROUNDTRIPS',names,'tests/check_sql_roundtrips.py',
        'owned MySQL connections, original lease/capacity guards and controlled race hooks',
        ['mysql','bounded_sql','admission','material_exports','export_delivery','lease'],'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
            evidence_scope='real SQL/locks with cancellation, renewal, rollback and absent notification; no cloud throughput claim')
    names=methods('tests/check_sql_scheduling.py','SchedulingSQL')
    add(cases,'RM-SQL-SCHEDULING',names,'tests/check_sql_scheduling.py',
        'owned MySQL scheduler advisory probes and bounded scalar capacity queries',
        ['mysql','bounded_sql','director_scheduler','media_scheduler','admission','provider','lease'],'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
            evidence_scope='owned SQL/locks; cancellation, competing claim, renewal and rollback injection; no paid cloud throughput claim')
    for prefix,file,klass,scope in (
        ('STORYBOARD-LIFECYCLE','tests/check_v6_storyboard_lifecycle.py','StoryboardLifecycle','isolated SQL concurrency, leases, cancellation and explicit recovery'),
        ('STORYBOARD-TOOLS','tests/check_v6_storyboard_tools.py','StoryboardTools','real SQL, owner-isolated compiler and object files; injected model'),
        ('STORYBOARD-MIGRATION','tests/check_v6_storyboard_migration.py','StoryboardMigration','isolated MySQL maintenance, schema drift and empty-database restore'),
        ('CONTINUATION','tests/check_v6_continuation_execution.py','ContinuationExecution','real SQL, FFmpeg and dependency waves; injected paid provider'),
        ('GENERATION-CANCELLATION','tests/check_generation_cancellation.py','GenerationCancellation','real SQL, indexed bounded cancellation snapshots, lease takeover and FFmpeg; injected paid provider'),
        ('L0','tests/check_v6_l0.py','AutomaticL0','real FFmpeg technical checks and injected inspection failures'),
        ('STORYBOARD-STORAGE','tests/test_v6_storyboard_storage.py','StorageBoundary','real storage subprocesses and bounded local HTTP; injected slow response'),
        ('STORYBOARD-SOCKET','tests/test_v6_storyboard_transport.py','StoryboardSocketCancellation','real local HTTP server and socket interruption; injected model ledger'),
        ('REFERENCE-TOKEN','tests/check_v6_reference_tokens.py','ReferenceTokens','real SQL reference-token click and exact task admission; owned local records'),
        ('STORYBOARD-EXISTING','tests/check_v6_storyboard_existing.py','ExistingStoryboard','real SQL and restricted CLI existing-shot revisions; exact owned source clips and retained Takes'),
        ('ASR-CHINESE','tests/test_v6_local_asr.py','ChineseLocalAsr','fixed offline Whisper model and actual Chinese audio through public entry; content quality reviewed separately'),
        ('RESEARCH-SELECTION','tests/check_v6_research_selection.py','ResearchSelection','owned SQL and Redis exact reference selection, cancellation, rollback and indexed history'),
        ('RESEARCH-PLAN','tests/check_v6_research_plan_tools.py','ResearchPlanTools','owned SQL and restricted CLI plan confirmation fences; injected concurrent discovery'),
        ('RESEARCH-MIGRATION','tests/check_v6_research_migration.py','ResearchMigration','owned offline MySQL projection, original consent preservation and empty-database restore'),
        ('HISTORICAL-MIGRATION','tests/check_v6_historical_migration.py','HistoricalMigration','owned offline historical stage verification, exact original-column preservation and strict final V6 readiness'),
        ('RESEARCH-SQL-BOUNDS','tests/test_v6_research_sql_bounds.py','ResearchSQLBounds','owned MySQL exact original reference settlement, 10000-row history, bounded token lookup and deletion pages'),
        ('RESEARCH-DESIGN-GUARD','tests/check_v6_research_design_guard.py','ResearchDesignGuard','owned SQL and actual CLI research identity guards before and after compilation, including concurrent selection'),
        ('SEARCH-CANCEL','tests/check_v6_search_cancel.py','SearchWaveCancellation','owned SQL and real HTTP search-wave cancellation, sibling drain and bounded query counts'),
        ('SANDBOX-TOOL-SQL','tests/check_v6_sandbox_tool_events.py','SandboxToolSQL','owned SQL lease/cursor and post-commit tool telemetry; injected sandbox events, no cloud Agent'),
        ('EDIT-PROCESS-SQL','tests/test_real_edit_acceptance.py','EditProcessSQL','actual local MCP and Journal through owned SQL and process collectors; controlled service lifecycle, no cloud Agent'),
        ('VIDEO-REVIEW','tests/check_v6_video_review_requests.py','VideoReviewRequests','owned MySQL and actual HTTPS, FFmpeg and processes; original review request, cancellation, unknown and completed receipt recovery'),
    ):
        names=methods(file,klass)
        add(cases,'RM-V6-'+prefix,names,file,scope,
            ['v6','storyboard','continuation','observability','tool_routing','distributed_contract'],'new')
        for case in cases[-len(names):]:
            case.update(fidelity='real_dependency_with_fault_injection',evidence_scope=scope+'; no cloud availability claim')
            if prefix in {'L0', 'GENERATION-CANCELLATION'}:
                case['impacts'] = [*case['impacts'], 'source_todos']
            if prefix=='STORYBOARD-SOCKET':
                case['suite_args']=['StoryboardSocketCancellation']
            elif prefix in {'REFERENCE-TOKEN','STORYBOARD-EXISTING','ASR-CHINESE',
                            'RESEARCH-SELECTION','RESEARCH-PLAN','RESEARCH-MIGRATION','RESEARCH-SQL-BOUNDS','HISTORICAL-MIGRATION',
                            'RESEARCH-DESIGN-GUARD','SEARCH-CANCEL',
                            'SANDBOX-TOOL-SQL','EDIT-PROCESS-SQL','VIDEO-REVIEW'}:
                case['suite_args']=[klass]
                if prefix=='VIDEO-REVIEW':
                    case['impacts']=list(dict.fromkeys([*case['impacts'],'video_review','discovery','mysql','provider','admission']))
                if prefix=='EDIT-PROCESS-SQL':
                    case['selector']=klass+'.'+case['selector']
                if prefix=='ASR-CHINESE':
                    case['title']='中文 ASR 机器边界与过程：'+case['title']
                    case['requires_env']=['ASR_CHINESE_REAL_TEST']
                    case['requires_env_values']={'ASR_CHINESE_REAL_TEST':'1'}
    names=methods('tests/check_evidence_retention.py','EvidenceRetentionMachine')
    add(cases,'RM-EVIDENCE-RETENTION',names,'tests/check_evidence_retention.py',
        'owned local child processes, production role rotation locks and private raw evidence files',
        ['acceptance_evidence','observability','multiprocess'],'new')
    for case in cases[-len(names):]:
        case.update(fidelity='real_dependency_with_fault_injection',
            evidence_scope='real local processes/files/locks; bounded stdout and evicted rotation injection; no cloud or Agent availability claim')
    for prefix,selector in (
        ('LIBRARY-PREVIEW','library_preview_scope'),
        ('STORYBOARD-BROWSER','v6_storyboard_browser_contract'),
        ('REFERENCE-NOTICE-BROWSER','v6_reference_source_notice_browser_contract')):
        add(cases,'RM-V6-'+prefix,[selector],'tests/run_v6_browser_contracts.py',
            'actual desktop/mobile Chromium with bounded intercepted API fixtures',
            ['v6','browser','storyboard','discovery','user_visible','observability'],'new')
        cases[-1].update(fidelity='browser_contract',suite_args=[selector],
            evidence_scope='real browser, original subprocess output and executed assertions; controlled API, no cloud availability claim')
        if selector=='library_preview_scope':
            cases[-1]['impacts']=['materials','browser','media_preview','permissions','user_visible','observability']
            cases[-1]['source']='actual desktop Chromium with bounded intercepted API fixtures'
            cases[-1]['asserts']=['catalog_scope','exact_conversation_scope','cross_conversation_covers',
                'process_log_review','tool_path_review','no_unexplained_errors','no_duplicate_side_effects']
    for selector in ('test_real_model_diagnostics_cross_process_boundary',
                     'test_real_cli_parse_failures_keep_private_evidence'):
        add(cases,'RM-ERROR-BOUNDARY-DIAGNOSTICS',[selector],
            'tests/test_error_boundary_diagnostics.py',
            'owned HTTP and actual child processes; bounded failure evidence and host identity',
            ['observability','media','external_effects','tool_routing'],'new')
        cases[-1].update(fidelity='real_dependency_with_fault_injection',
            suite_args=['BoundaryDiagnostics.'+selector],
            asserts=['bounded_failure_diagnostics','original_identity_preserved',
                     'process_log_review','tool_path_review','no_unexplained_errors','no_duplicate_side_effects'],
            evidence_scope='controlled malformed replies over real loopback HTTP/CLI; no public provider availability claim')
    for selector in ('test_real_bad_candidates_preserve_good_image_and_private_causes',
                     'test_real_all_invalid_urls_are_incomplete_with_specific_guidance'):
        add(cases,'RM-REFERENCE-IMAGE-TRANSPORT',[selector],
            'tests/test_reference_image_transport.py',
            'owned HTTP server and actual urllib failures with isolated image cache',
            ['discovery','media','observability','user_visible'],'new')
        cases[-1].update(fidelity='real_dependency_with_fault_injection',
            suite_args=['ReferenceImageTransport.'+selector],
            asserts=['partial_result_preserved','private_cause_preserved','specific_user_guidance',
                     'process_log_review','tool_path_review','no_unexplained_errors','no_duplicate_side_effects'],
            evidence_scope='real invalid URL and malformed HTTP response beside valid PNG; controlled transport routing, no public upstream or paid requests')
    selector='test_real_local_references_and_missing_originals'
    add(cases,'RM-PROVIDER-ASSET-DIAGNOSTICS',[selector],
        'tests/test_provider_asset_diagnostics.py',
        'isolated FFmpeg and FFprobe on platform originals with blocked provider access',
        ['media','observability','external_effects'],'new')
    cases[-1].update(fidelity='real_dependency_with_fault_injection',
        suite_args=['ProviderAssetDiagnostics.'+selector],
        asserts=['missing_sources_reported','original_identity_preserved',
                 'process_log_review','tool_path_review','no_unexplained_errors','no_duplicate_side_effects'],
        evidence_scope='generated PNG, MP4 and WAV beside missing sources and a poisoned cache, with no provider binaries, network calls or paid requests')
    selector='test_real_response_failures_survive_cli_and_host'
    add(cases,'RM-REFERENCE-RESPONSE-DIAGNOSTICS',[selector],
        'tests/test_v6_reference_response_diagnostics.py',
        'owned HTTP source and actual CLI child-to-host diagnostic projection',
        ['discovery','media','observability'],'new')
    cases[-1].update(fidelity='real_dependency_with_fault_injection',
        suite_args=['ReferenceResponseDiagnostics.'+selector],
        asserts=['partial_result_preserved','bounded_response_diagnostics','original_identity_preserved',
                 'process_log_review','tool_path_review','no_unexplained_errors','no_duplicate_side_effects'],
        evidence_scope='13 malformed responses, two search verification challenges and two valid empty reads over local HTTP and real CLI processes; no public upstream or paid requests')
    selector='test_original_completion_persists_notice_and_history_preserves_it'
    add(cases,'RM-V6-SEARCH-ERROR-PUBLICATION',[selector],
        'tests/test_v6_search_error_publication.py',
        'owned HTTP source, actual isolated SQL publication and history decoding',
        ['v6','discovery','mysql','user_visible','observability'],'new')
    cases[-1].update(fidelity='real_dependency_with_fault_injection',
        suite_args=['SearchErrorPublication.'+selector],
        evidence_scope='four original jobs, two exact HTTP 412 faults and two valid empty responses; no public source or cloud availability claim')
    for prefix,file,klass,scope in (
        ('CLAUDE-NATIVE-RECEIPTS','tests/check_claude_native_receipts.py','ClaudeNativeReceipts',
         'actual bounded native-entry subprocesses and Journal receipts with injected Claude protocol; no cloud CLI'),
        ('OWNED-CLEANUP','tests/check_owned_case_cleanup.py','OwnedCaseCleanup',
         'owned MySQL and loopback HTTP; exact deletion identity, refusal, unknown and background completion'),
        ('SANDBOX-SUBMISSION','tests/check_sandbox_submission_contract.py','SandboxSubmissionContract',
         'owned MySQL and Redis; actual director tool validation, media submission, partial update and queued cancellation'),
        ('V6-MATERIAL-EXPORT-LIMIT','tests/check_v6_material_export_limit.py','MaterialExportLimit',
         'owned MySQL and actual local archive; 3175 items, bounded batches and 5001 item admission refusal'),
        ('V6-LIVE-EXPORT-CONTRACT','tests/check_live_export_contract.py','LiveExportContract',
         'owned MySQL and loopback HTTP; durable original export identities and exact terminal cleanup')):
        names=methods(file,klass)
        add(cases,'RM-'+prefix,names,file,scope,
            ['v6','observability','distributed_contract','acceptance_evidence'],'new')
        for case in cases[-len(names):]:
            case.update(fidelity='real_dependency_with_fault_injection',suite_args=[klass],
                        evidence_scope=scope+'; no production rows or cloud availability claim')
    # Keep delivery/progress additions reproducible without renumbering evidence.
    for spec in (
        {'id': 'RM-SANDBOX-FAILURE-SEMANTICS-001', 'title': 'sandbox original failure survives durable completion and cancellation', 'source': 'isolated MySQL with actual Media completion and injected sandbox failures', 'selector': 'test_original_failure_survives_persistence_cancellation_and_stale_completion', 'fidelity': 'real_dependency_with_fault_injection', 'suite_command': 'tests/check_sandbox_failure_semantics.py', 'impacts': ['sandbox', 'media', 'mysql', 'user_visible'], 'asserts': ['unknown_not_downgraded', 'cancellation_preserves_unknown', 'late_completion_fenced', 'original_identity_preserved'], 'suite_args': ['SandboxFailurePersistence.test_original_failure_survives_persistence_cancellation_and_stale_completion'], 'evidence_scope': 'real isolated MySQL persistence, events and director continuation; injected normalized failures; no paid requests'},
        {
            'id': 'RM-PROVIDER-PROGRESS-004',
            'title': 'partial provider failure survives progress and history reload',
            'source': 'actual desktop Chromium with bounded intercepted API fixtures',
            'selector': 'provider_partial_progress',
            'fidelity': 'browser_contract',
            'suite_command': 'tests/run_v6_browser_contracts.py',
            'impacts': ['provider', 'generation', 'browser', 'user_visible', 'observability'],
            'asserts': ['pending_and_failed_visible', 'public_reason_retained', 'history_reload', 'mobile_layout', 'process_log_review', 'tool_path_review', 'no_unexplained_errors', 'no_duplicate_side_effects'],
            'suite_args': ['provider_partial_progress'],
            'evidence_scope': 'real browser, original subprocess output and executed assertions; controlled API, no cloud availability claim',
        },
        {
            'id': 'RM-DELIVERY-LINKS-001',
            'title': 'saved video delivery remains clickable and downloadable after reload',
            'source': 'actual desktop Chromium with bounded intercepted API fixtures',
            'selector': 'delivery_links',
            'fidelity': 'browser_contract',
            'suite_command': 'tests/run_v6_browser_contracts.py',
            'impacts': ['director', 'delivery', 'browser', 'user_visible'],
            'asserts': ['saved_output_not_reference', 'clickable_response_link', 'actual_browser_download', 'original_conversation_asset', 'history_reload', 'mobile_layout', 'process_log_review', 'tool_path_review', 'no_unexplained_errors', 'no_duplicate_side_effects'],
            'suite_args': ['delivery_links'],
            'evidence_scope': 'real browser, original subprocess output and executed assertions; controlled API, no cloud availability claim',
        },
        {
            'id': 'RM-CHAT-FILE-PREVIEW-001',
            'title': 'chat attachments preview, playback, bounded text and reload recovery',
            'source': 'actual desktop Chromium with bounded intercepted API fixtures',
            'selector': 'chat_file_previews',
            'fidelity': 'browser_contract',
            'suite_command': 'tests/run_v6_browser_contracts.py',
            'impacts': ['director', 'delivery', 'browser', 'user_visible'],
            'asserts': ['real_video_audio_decode', 'image_preview', 'native_pdf_url', 'bounded_text_64k', 'html_escaped', 'close_aborts', 'unsupported_download', 'original_conversation_asset', 'history_reload', 'mobile_layout', 'process_log_review', 'tool_path_review', 'no_unexplained_errors', 'no_duplicate_side_effects'],
            'suite_args': ['chat_file_previews'],
            'evidence_scope': 'real browser, original subprocess output and executed assertions; controlled API, no cloud availability claim',
        },
        {
            'id': 'RM-DELIVERY-LINKS-002',
            'title': 'partial generation failure preserves saved output and explicit error',
            'source': 'isolated MySQL with actual Media result conversion and fenced DSH event',
            'selector': 'test_partial_generation_failure_delivers_saved_success_with_original_error',
            'fidelity': 'real_dependency_with_fault_injection',
            'suite_command': 'tests/check_delivery_links.py',
            'impacts': ['generation', 'director', 'delivery', 'mysql', 'user_visible'],
            'asserts': ['partial_success_delivery', 'explicit_error_retained', 'original_conversation_asset', 'one_delivery_per_input', 'process_log_review', 'tool_path_review', 'no_unexplained_errors', 'no_duplicate_side_effects'],
            'suite_args': ['DeliveryPersistence.test_partial_generation_failure_delivers_saved_success_with_original_error'],
            'evidence_scope': 'controlled completed and rejected outcomes; real isolated MySQL persistence and original output identity; no provider or model calls',
        },
    ):
        add(cases,spec['id'].rsplit('-',1)[0],[spec['selector']],spec['suite_command'],
            spec['source'],spec['impacts'],'new')
        cases[-1].update(spec)

    # Upload refusal recovery is a browser protocol case, not a paid import.
    spec = {
        'id': 'RM-UPLOAD-WAIT-001',
        'title': 'upload capacity shows exact refusal and resumes only unaccepted files',
        'source': 'actual desktop Chromium with bounded intercepted API fixtures',
        'selector': 'library_upload_wait',
        'fidelity': 'browser_contract',
        'suite_command': 'tests/run_v6_browser_contracts.py',
        'impacts': ['api', 'admission', 'materials', 'browser', 'user_visible'],
        'asserts': ['explicit_admission_error', 'selected_files_retained', 'manual_resume_unaccepted_only', 'unknown_not_retried', 'no_duplicate_accepted_files', 'process_log_review', 'tool_path_review', 'no_unexplained_errors', 'no_duplicate_side_effects'],
        'suite_args': ['library_upload_wait'],
        'evidence_scope': 'real browser, original subprocess output and executed assertions; controlled API, no cloud availability claim',
    }
    add(cases,'RM-UPLOAD-WAIT',[spec['selector']],spec['suite_command'],spec['source'],spec['impacts'],'new')
    cases[-1].update(spec)

    spec = {'id': 'RM-CHAT-VIDEO-DURATION-001', 'title': 'shared video player duration before playback and refresh recovery', 'source': 'actual Chromium with synthetic one-second MP4 and controlled API', 'selector': 'chat_video_duration', 'fidelity': 'browser_contract', 'suite_command': 'tests/run_v6_browser_contracts.py', 'impacts': ['browser', 'delivery', 'user_visible'], 'asserts': ['duration_before_play', 'shared_task_attachment_player', 'playback_position_preserved', 'no_refresh_media_requests', 'history_reload', 'process_log_review', 'tool_path_review', 'no_unexplained_errors', 'no_duplicate_side_effects'], 'suite_args': ['chat_video_duration'], 'evidence_scope': 'real browser decoding and original subprocess assertions; controlled API, no production storage or capacity certification'}
    add(cases,"RM-CHAT-VIDEO-DURATION",[spec["selector"]],spec["suite_command"],spec["source"],spec["impacts"],"new")
    cases[-1].update(spec)

    add(cases, 'RM-DIRECT-PROVIDER', ['test_same_model_provider_switch_and_original_recovery'],
        'tests/check_direct_provider_selection.py', 'Owned MySQL, authenticated settings API, director approval and direct dispatch',
        ['agent_settings','provider','admission','mysql','credit','recovery','user_visible'], 'new')
    cases[-1].update(requires_env=['MYSQL_ROOT_PASSWORD'], fidelity='real_dependency_with_fault_injection',
        evidence_scope='Real SQL, approval and dispatch. Two synthetic compatible routes with controlled HTTP, prices and files.')

    credit = 'tests/check_credit_machine.py'
    names = methods(credit, 'CreditMachine')
    add(cases, 'RM-CREDIT', names, credit, 'Isolated MySQL credit ledger',
        ['mysql', 'credit_ledger', 'provider_costs', 'media_scheduler'], 'new')
    for case in cases[-len(names):]:
        case['suite_args'] = ['-v']
        if case['selector'] in {'test_deadlock_after_delivery_before_commit', 'test_order_decision_disconnect', 'test_account_update_disconnect',
                                'test_ledger_insert_disconnect', 'test_delivery_binding_disconnect',
                                'test_commit_reply_lost_at_caller', 'test_freeze_rollback_and_replay', 'test_expiry_takeover_and_late_usage',
                                'test_expiry_then_supplier_charge_and_reversal', 'test_delivery_rollback_and_replay'}:
            case['fidelity'] = 'real_dependency_with_fault_injection'

    expiry = 'tests/check_credit_expiry.py'
    names = methods(expiry, 'Expiry')
    add(cases, 'RM-CREDIT-EXPIRY', names, expiry, 'Disposable MySQL, Redis and credit expiry scheduler',
        ['mysql','credit_ledger','provider','media_scheduler','deletion'], 'new')
    for case in cases[-len(names):]:
        case.update(suite_args=['-v'], fidelity='real_dependency_with_fault_injection',
                    evidence_scope='Isolated order locks, deadlines, recovery and balances. Synthetic provider observations.')
    network = 'tests/check_direct_network.py'
    names = methods(network, 'Loss')
    add(cases, 'RM-DIRECT-LOSS', names, network, 'MySQL, two workers, TLS relay and controlled provider',
        ['provider', 'mysql', 'media_scheduler', 'credit_ledger', 'provider_costs'], 'new')
    for case in cases[-len(names):]:
        case.update(suite_args=['-v'], fidelity='real_dependency_with_fault_injection',
                    evidence_scope='Real process loss and transport faults. Late receipts and costs are synthetic.')
        if case['selector'] == 'test_worker_killed_before_first_http_byte':
            case.update(title='提交意图已落库，首个 HTTP 字节写出前强杀并原单接管',
                        evidence_scope='Real MySQL, TLS handshake and SIGKILL before HTTP write. '
                                       'No relay or upstream POST. Original hold released once, cost unknown.')
    planning = 'test_two_transports_agree_and_leave_no_jobs'
    add(cases, 'RM-DIRECT-PLANNING', [planning], 'tests/check_media_planning.py',
        'Owned MySQL and five read-only APIs via HTTP TestClient and director MCP dispatcher',
        ['director', 'mysql', 'api', 'provider', 'credits'], 'new')
    cases[-1].update(suite_args=['PlanningEndpoints.' + planning, '-v'],
                     fidelity='real_dependency_with_fault_injection',
                     evidence_scope='Owned settings and isolated session cache, no provider requests.')
    for route, spec in (('openai-image', 'G1.1'), ('happywan', 'H1-T1'), ('ark-image', 'A1-T1'), ('ark-video', 'A2-T1')):
        key = route.replace('-', '_')
        gate = 'XIAOBAI_PAID_' + key.upper()
        add(cases, 'RM-DIRECT-' + route.upper(), ['managed_' + key], 'tests/run_real_direct_orders.py',
            'single authorized direct media order via real SQL, Redis, provider and BOSS',
            ['director', 'provider', 'storage', 'credits', 'delivery', 'user_visible'], 'new')
        cases[-1].update(title=f'Isolated managed order {route} {spec} and BOSS delivery',
            suite_args=[route], execution_class='exclusive',
            requires_env=['XIAOBAI_RUN_PAID_DIRECT_ORDER', 'XIAOBAI_DIRECT_PROBE_CONFIG_DATA',
                          gate + '_INTENT', gate + '_MAX_CREDITS'],
            requires_env_values={'XIAOBAI_RUN_PAID_DIRECT_ORDER':'1'},
            evidence_scope='Actual direct tool calls with isolated catalog approval, SQL, Redis, gateway and BOSS. No autonomous Agent, browser, remote cancellation or cost assurance.')

    add(cases, 'RM-BOSS-WORKSPACE', ['workspace_snapshot_lost_put_receipt'],
        'tests/run_real_workspace_objects.py', 'Isolated real BOSS snapshot, reconciliation, hydrate and exact cleanup',
        ['storage', 'workspace', 'observability', 'recovery', 'boss_workspace'], 'new')
    cases[-1].update(fidelity='real_dependency_with_fault_injection',
        asserts=['projection_or_external_state', 'diagnostic_trace'],
        requires_env=['XIAOBAI_RUN_REAL_WORKSPACE_OBJECTS'],
        requires_env_values={'XIAOBAI_RUN_REAL_WORKSPACE_OBJECTS':'1'},
        evidence_scope='Real BOSS, empty and nonempty content-addressed workspace. Drop one valid PUT response before return. No Agent, service or SQL.')

    # Apply the same acceptance contract to every historical and new identity.
    source_todos_cases(cases)
    fault_policies = register_credit_faults(cases)
    fence = 'tests/check_direct_send_fence.py'
    names = methods(fence, 'SendFence')
    if names != ['test_hold_released_after_tls_before_first_byte', 'test_lease_taken_after_tls_before_first_byte',
                 'test_renewal_stopped_after_tls_before_first_byte']:
        raise ValueError('Unexpected pre-send fault inventory')
    add(cases, 'RM-DIRECT-FENCE', names, fence, 'Committed intent and initial POST deadline',
        ['mysql', 'credit_ledger', 'provider_costs', 'provider', 'media_scheduler', 'direct_send_fence'], 'new')
    for case in cases[-len(names):]:
        selector = case['selector']
        case.update(suite_args=['SendFence.' + selector, '-v'], requires_env=['MYSQL_ROOT_PASSWORD'],
                    fidelity='real_dependency_with_fault_injection',
                    evidence_scope='Disposable SQL, TLS loopback, controlled pause before the first HTTP byte. No upstream calls.')
        fault_policies[(fence, selector)] = [
            dict(code='direct_send_fenced', phase='submission', injection_point=selector, min_count=1, max_count=1,
                 expected_data_by_event={'media.direct.submit_fenced': dict(actual_bytes=0)})]
    restart = 'tests/check_credit_mysql_restart.py'
    names = methods(restart, 'MySQLRestart')
    if names != ['test_stopped_across_deadline_then_late_success']:
        raise ValueError('Unexpected server outage test inventory')
    add(cases, 'RM-CREDIT-MYSQL', names, restart, 'Private MySQL restart and hold expiry',
        ['mysql','credit_ledger','media_scheduler'], 'new')
    cases[-1].update(suite_args=['MySQLRestart.' + names[0], '-v'], requires_env=['XIAOBAI_TEST_MYSQLD'],
                     execution_class='exclusive', fidelity='real_dependency_with_fault_injection',
                     evidence_scope='Private server outage and restart, real transactions and expiry page, synthetic provider receipts.')
    fault_policies[(restart, names[0])] = literal_policy(restart, 'EXPECTED_ERRORS')
    # No fault-injection label grants a blanket exemption for errors.
    for case in cases:
        if case['suite_command'] == 'tests/check_video_moderation.py':
            case.update(fidelity='real_dependency_with_fault_injection',
                        evidence_scope='owned SQL, archives and controlled provider replies, no upstream generation')
        if (case['suite_command']=='tests/check_external_reconciliation.py'
                and case['selector']!='test_wrong_nested_terminal_cannot_close_original'):
            case['suite_args'] = ['--ledger-only']
        if case['suite_command']=='tests/check_director_model_relay.py' and not isolated_extension(case):
            case['suite_args'] = ['--relay-only']
        if isolated := isolated_extension(case):
            case['suite_args'] = isolated
        if case['suite_command']=='tests/check_non_character_slots.py' or (
                case['suite_command'] in {'tests/check_director_model_relay.py','tests/check_external_reconciliation.py'}
                and isolated):
            case.update(fidelity='real_dependency_with_fault_injection',
                        evidence_scope='real compiler or SQL and HTTP as exercised, controlled local fixtures and replies')
        if (case['suite_command'],case['selector']) in SOURCE_TODOS_EXTENSIONS:
            case['impacts'] = list(dict.fromkeys([*case['impacts'],'source_todos']))
        case['acceptance_policy']={'schema_version':1,
            'log_phases':['submission','execution','delivery','cleanup'] if case['fidelity']=='end_to_end_no_mock' else ['execution'],
            'expected_errors':V6_EXPECTED_ERRORS.get(case['selector'], [])
                if case['id'].startswith('RM-V6-') else [], 'agent_required':False,
            'required_reviews':['process_logs','tool_routing'], 'missing_evidence':'needs_review'}
        case['asserts']=list(dict.fromkeys([*case['asserts'],'process_log_review','tool_path_review','no_unexplained_errors','no_duplicate_side_effects']))
        if case['suite_command'] == 'tests/run_real_workspace_objects.py':
            case['acceptance_policy']['expected_errors'] = [
                dict(code='storage_write_failed', phase='storage_write', injection_point=case['selector'],
                     min_count=1, max_count=1, expected_data_by_event={
                         'object.put.unknown':dict(http_status=200, object_bytes=43876)})]
        if case['suite_command'] == 'tests/check_direct_provider_selection.py':
            case['acceptance_policy']['expected_errors'] = [
                dict(code=code, phase=phase, injection_point=code, min_count=1, max_count=1,
                     expected_data={'status':status}) for code,phase,status in (
                         ('agent_settings_request_conflict','agent_settings',409),
                         ('agent_settings_revision_conflict','agent_settings',409),
                         ('generation_route_unavailable','authorization',422),
                         ('agent_provider_invalid','agent_settings',422))]
        if case['suite_command'] == 'tests/test_generation_quote.py':
            invalid = {'test_original_character_must_bind_design_before_image_quote':2,
                       'test_completed_image_repair_is_priced_as_a_new_image':1}.get(case['selector'])
            if invalid:
                case['acceptance_policy']['expected_errors'] = [
                    dict(code='invalid_input', phase='validation', injection_point='invalid_target',
                         min_count=invalid, max_count=invalid, expected_data={'failed_attempt':1})]
        if (case['suite_command'] == 'tests/check_direct_network.py'
                and case['selector'] == 'test_worker_killed_before_first_http_byte'):
            case['acceptance_policy']['expected_errors'] = [
                dict(code='prewrite_worker_killed', phase='execution', injection_point=case['selector'],
                     min_count=1, max_count=1, expected_data=dict(exit_code=-9, submit_count=0, actual_bytes=0))]
        if case['suite_command'] == 'tests/check_direct_network.py' and case['selector'] in {
                'test_connection_lost_before_receipt', 'test_timeout_after_receipt'}:
            kind = 'TimeoutError' if case['selector'] == 'test_timeout_after_receipt' else 'OSError'
            case['acceptance_policy']['expected_errors'] = [
                dict(code=code, phase='submission', injection_point=case['selector'], min_count=1,
                     max_count=1, expected_data={'submit_count': 1})
                for code in (kind, 'provider_submission_unknown')]
        if case['suite_command'] == 'tests/check_cache_side_effects.py':
            faults = {
                'test_cold_package_survives_downloading_and_ready_report_failures': 2,
                'test_integrity_error_is_preserved_when_error_reporting_also_fails': 2,
                'test_warm_package_survives_access_report_failure': 1,
            }.get(case['selector'], 0)
            if faults:
                case['acceptance_policy']['expected_errors'] = [
                    dict(code='cache_report_failed', phase='cache_report', injection_point='owned_cache_write',
                         min_count=faults, max_count=faults, expected_data={'revision': 1})]
        if (case['suite_command'] == 'tests/run_real_user_chaos_matrix.py'
                and case['selector'] in MESSAGE_REJECTIONS['CASES']):
            case['acceptance_policy']['expected_errors'] = MESSAGE_REJECTIONS['rules'](case['selector'])
        if case['id']=='RM-USER-CORRUPT-VIDEO-001':
            case['acceptance_policy'].update(agent_required=True, expected_errors=CORRUPT_VIDEO['RULES'])
        if case['id']=='RM-SANDBOX-FAILURE-SEMANTICS-001':
            case['acceptance_policy']['expected_errors']=[{
                'code':'model_outcome_unknown','phase':'model',
                'injection_point':'sandbox_unknown_cancel','min_count':1,'max_count':1,
                'expected_data':{'expected_count':1}}]
        if (case['suite_command'] == 'tests/run_real_machine_expansion.py'
                and case['selector'] == 'test_approval_active_limit_returns_actionable_error'):
            case['acceptance_policy']['expected_errors'] = [
                dict(code='approval_active_limit', phase='approval', injection_point='two_active_approvals',
                     min_count=1, max_count=1, expected_data={'result_count': 0})]
        if (case['suite_command'] == 'tests/run_real_machine_expansion.py'
                and case['selector'] == 'test_side_effect_free_parameter_error_corrects_in_same_turn'):
            case['acceptance_policy']['expected_errors'] = [
                dict(code='invalid_input', phase='input_validation', injection_point='invalid_repair_parameter',
                     min_count=2, max_count=2, expected_data_by_event={
                         'tool.correction.allowed': {'failed_attempt': 1}, 'tool.end': {'result_count': 0}})]
        if case['selector']=='ultimate_100k_arrival_turnover':
            case['acceptance_policy'].update(CAPACITY_POLICY)
        if case['suite_command']=='tests/run_material_incremental_check.py':
            rules = [dict(code='milvus_alias_absent',phase='milvus_lookup',injection_point=case['selector'],
                          min_count=3,max_count=3,expected_data={'result_count':0,'matched_count':1})]
            if case['selector']=='test_cursor_not_advanced_on_unknown_write_and_takeover_replays_idempotently':
                rules.append(dict(code='incremental_write_unknown',phase='index_apply',injection_point=case['selector'],
                                  min_count=1,max_count=1,expected_data={'result_count':0}))
            if case['selector'] in {'test_cursor_not_advanced_on_unknown_write_and_takeover_replays_idempotently',
                                    'test_lease_loss_after_remote_write_cannot_advance_shared_cursor'}:
                rules.append(dict(code='incremental_lease_lost',phase='index_apply',injection_point=case['selector'],
                                  min_count=1,max_count=1,expected_data={'result_count':0}))
            if case['selector']=='test_optional_embeddings_cross_instance_dedup_and_rebuild_identity':
                rules.append(dict(code='embedding_transport',phase='embedding',injection_point=case['selector'],
                                  min_count=1,max_count=1,expected_data={'result_count':0}))
            case['acceptance_policy']['expected_errors']=rules
        if case['suite_command']=='tests/run_real_machine_expansion.py' and case['selector'] in MILVUS_EXPECTED_ERRORS:
            case['acceptance_policy']['expected_errors']=MILVUS_EXPECTED_ERRORS[case['selector']]
        if case['suite_command']=='tests/check_sandbox_tools_native.py':
            case['acceptance_policy']['expected_errors']=[dict(code='script_arguments_invalid', phase='mcp',
                injection_point=case['selector'],min_count=1,max_count=1,expected_data=dict(exit_code=1))]
        if case['suite_command']=='tests/run_pagination_check.py':
            case['acceptance_policy']['expected_errors']=PAGINATION_EXPECTED_ERRORS[case['selector']]
        if case['suite_command']=='tests/run_real_v6_workflows.py':
            case['acceptance_policy'].update(V6_WORKFLOW_POLICY)
        if case['suite_command']=='tests/run_real_v6_video_acceptance.py':
            case['acceptance_policy'].update(V6_VIDEO_POLICY)
        if case['selector'] in ('adapter_agent_report_real','paid_edit_change_mind','paid_edit_restart_mid_execution'):
            case['acceptance_policy']['agent_required'] = True
        if case['selector']=='director_agent_custom_work_continuation':
            case['acceptance_policy']['agent_required'] = True
            case['acceptance_policy']['log_phases'].append('verification')
        if case['suite_command']=='tests/run_real_upload_edit.py':
            case['acceptance_policy'].update(REAL_EDIT_POLICY)
            if 'video' in case.get('suite_args',[]):
                case['impacts']=list(dict.fromkeys([*case['impacts'],'v6','tool_routing','observability']))
        if case['suite_command']=='tests/run_v6_browser_contracts.py':
            case['acceptance_policy'].update(V6_BROWSER_POLICIES[case['selector']])
        if case['suite_command']=='tests/test_v6_search_error_publication.py':
            case['acceptance_policy']['expected_errors']=V6_SEARCH_ERRORS[case['selector']]
        if case['suite_command']=='tests/check_media_plan_fencing.py':
            case['acceptance_policy']['expected_errors']=MEDIA_PLAN_FENCE_ERRORS[case['selector']]
        if case['suite_command'] in {'tests/check_director_model_relay.py','tests/check_external_reconciliation.py',
                                     'tests/check_non_character_slots.py','tests/check_source_plan_tools.py','tests/check_generation_settings_tools.py', 'tests/check_generation_batch.py',
                                     'tests/check_generation_settings.py', 'tests/check_provider_outcomes.py',
                                     'tests/check_generation_scope.py', 'tests/check_source_todos_migration.py',
                                     'tests/check_scriptwriter_lifecycle.py', 'tests/check_scriptwriter_tools.py',
                                     'tests/check_writer_confirmation.py', 'tests/check_script_handoff.py',
                                     'tests/check_catalog_encoder_cache.py', 'tests/test_catalog_training_process.py',
                                     'tests/test_template_clean_checkout.py', 'tests/check_working_memory_restore.py',
                                     'tests/check_director_permissions.py', 'tests/test_workspace_snapshot_bounds.py',
                                     'tests/test_child_stream_socket.py', 'tests/check_catalog_selection_tools.py',
                                     'tests/check_design_review_tools.py',
                                     'tests/check_writer_pages.py', 'tests/check_agent_settings.py',
                                     'tests/check_agent_settings_api.py',
                                     'tests/check_storyboard_settings_conversion.py', 'tests/check_media_workspace_conversion.py',
                                     'tests/check_media_workspace.py', 'tests/check_video_analysis_lifecycle.py', 'tests/check_video_analysis_worker.py',
                                     'tests/check_reference_progress.py', 'tests/check_child_progress.py',
                                     'tests/test_plan_uploads.py',
                                     'tests/check_catalog_selection.py', 'tests/check_design_reviews.py', 'tests/check_reference_dispatch.py',
                                     'tests/check_v4_script_tools.py',
                                     'tests/check_cli_contract.py',
                                     'tests/check_priority_dispatch.py',
                                     'tests/check_video_moderation.py',
                                     'tests/check_source_research.py', 'tests/test_video_analysis_preparation.py'}:
            case['acceptance_policy']['expected_errors']=V6_EXPECTED_ERRORS.get(case['selector'], [])
        if case['suite_command']=='tests/check_image_settings_tools.py':
            case['acceptance_policy']['expected_errors']=IMAGE_SETTINGS_ERRORS[case['selector']]
        if case['suite_command']=='tests/check_generation_input_history.py':
            case['acceptance_policy']['expected_errors']=GENERATION_INPUT_ERRORS[case['selector']]
        if (case['suite_command']=='tests/test_error_boundary_diagnostics.py'
                and case['selector']=='test_real_model_diagnostics_cross_process_boundary'):
            case['acceptance_policy']['expected_errors']=BOUNDARY_RESPONSE_ERRORS
        if case['suite_command']=='tests/test_provider_asset_diagnostics.py':
            case['acceptance_policy']['expected_errors']=ASSET_DIAGNOSTIC_ERRORS
        if case['suite_command']=='tests/test_v6_reference_response_diagnostics.py':
            case['acceptance_policy']['expected_errors']=REFERENCE_RESPONSE_ERRORS
        if case['suite_command']=='tests/check_claude_native_receipts.py':
            case['acceptance_policy'].update(CLAUDE_NATIVE_POLICY)
        if case['suite_command']=='tests/check_owned_case_cleanup.py':
            case['acceptance_policy'].update(OWNED_CLEANUP_POLICY)
        if case['suite_command']=='tests/check_sandbox_submission_contract.py':
            case['acceptance_policy'].update(SANDBOX_SUBMISSION_POLICY)
        if (case['suite_command']=='tests/check_remaining_db_risks.py' and
                case['selector']=='test_usage_reconciliation_keeps_a_persistent_bounded_cursor'):
            case['acceptance_policy']['expected_errors']=[dict(code='material_usage_audit_required',
                phase='maintenance',injection_point='usage_drift_page_'+str(i),min_count=1,max_count=1,
                expected_data={'result_count':n}) for i,n in enumerate((100,100,5),1)]
        if case['suite_command']=='tests/run_mysql_queue_checks.py':
            case['acceptance_policy'].update(QUEUE_POLICIES.get(case['selector'],QUEUE_DEFAULT_POLICY))
        if case['suite_command']=='tests/check_provider_deletion.py':
            case['acceptance_policy'].update(PROVIDER_DELETION_POLICIES[case['selector']])
        if case['suite_command']=='tests/check_v6_material_export_limit.py':
            case['suite_args'] = ['MaterialExportLimit.' + case['selector'], '-v']
            limits = {
                'test_6000_export_at_limit_and_6001_admission_rejection': (6000, CURRENT_EXPORT_LIMIT_POLICY),
                'test_10000_export_at_limit_and_10001_admission_rejection': (10000, EXPANDED_EXPORT_LIMIT_POLICY),
                'test_100000_export_at_limit_and_100001_admission_rejection': (100000, PRODUCTION_EXPORT_LIMIT_POLICY),
            }
            if case['selector'] in limits:
                count, policy = limits[case['selector']]
                case['acceptance_policy'].update(policy)
                case['source']=f'owned MySQL and actual local archive with {count} items, old cap and {count+1} item refusal'
                case['evidence_scope']=case['source']+'; no production rows or cloud availability claim'
                case['impacts'].append('source_todos')
            else:
                case['acceptance_policy'].update(EXPORT_LIMIT_POLICY)
            case['impacts']=list(dict.fromkeys([*case['impacts'],'materials','mysql','storage','capacity']))
        if case['suite_command']=='tests/run_real_v4_workflows.py':
            policies=runpy.run_path(str(ROOT/'scripts/v4_live_denials.py'))['POLICIES']
            case['acceptance_policy'].update(agent_required=True,expected_errors=[policies[case['selector']]])
        if case['suite_command']=='tests/run_real_material_exports.py':
            if case['selector']=='live_material_export_all':
                case.update(source='Owned small library, isolated API, export worker, browser and real BOSS',
                            evidence_scope='Full-library selection and verification on a generated library. No production volume claim.',
                            requires_env=['XIAOBAI_RUN_REAL_MATERIAL_EXPORT','MYSQL_ROOT_PASSWORD'])
            case['acceptance_policy']['expected_errors']=[dict(code='session_not_found',
                phase='authorization', injection_point='revoked_export_session',
                min_count=1, max_count=1, expected_data={'status':401})]
        if case['suite_command'] in {'tests/check_v4_discovery_queue.py','tests/check_v4_discovery_models.py',
                                     'tests/test_v4_discovery_staging.py'} and case['selector'] in DISCOVERY_FAULTS:
            for code, phase, count, result in DISCOVERY_FAULTS[case['selector']]:
                data = {'result_count':result}
                if case['selector']=='test_concurrent_jobs_obey_global_inflight_budget':
                    data['submit_count'] = 4
                case['acceptance_policy']['expected_errors'].append(dict(code=code, phase=phase,
                    min_count=count, max_count=count, injection_point=case['selector'], expected_data=data))
        if case['suite_command'] == 'tests/run_real_machine_expansion.py' and (
                case['source'] == 'DependencyFailureCases' or case['selector'] in {
                    'test_download_digest_mismatch_is_rejected',
                    'test_missing_object_does_not_create_partial_target',
                    'test_terminal_job_event_carries_structured_reference',
                    'test_workspace_authority_and_projection_switch_atomically',
                    'test_projection_missing_fails_closed_instead_of_recreating_online',
                    'test_expired_queue_never_waits_job_to_conversation_against_cancel',
                    'test_cache_state_corruption_is_quarantined_and_rebuilt',
                    'test_expired_crash_reservation_is_reaped_before_admission'}):
            case['fidelity'] = 'real_dependency_with_fault_injection'
        if case['suite_command'] == 'tests/run_real_machine_expansion.py' and case['selector'] in EXPANSION_FAULTS:
            code, phase, events, data = EXPANSION_FAULTS[case['selector']]
            case['acceptance_policy']['expected_errors'].append(dict(code=code, phase=phase,
                min_count=len(events), max_count=len(events), injection_point=case['selector'], expected_data=data))
        if case['suite_command'] == 'tests/test_material_sync_diagnostics.py' and case['selector'] == (
                'test_real_milvus_sdk_connection_failure_retains_original_rpc_evidence'):
            case['acceptance_policy']['expected_errors'].append(dict(code='material_search_unavailable',
                phase='search_health', min_count=1, max_count=1, injection_point=case['selector'],
                expected_data=dict(result_count=1)))
        if case['suite_command'].startswith('tests/check_'):
            case['acceptance_policy']['expected_errors'].extend(
                BACKGROUND_RULES(Path(case['suite_command']).stem, case['selector']))
        if case['suite_command'] == 'tests/check_external_reconciliation.py':
            case.update(source='Disposable MySQL and direct reconciliation with controlled original responses',
                evidence_scope='Real SQL deadlines and lease transitions. Controlled async reader responses and isolated migration.')
            case['acceptance_policy']['expected_errors'] = []
        if case['suite_command'] in ('tests/check_provider_outcomes.py', 'tests/check_video_moderation.py'):
            case.update(source='Isolated MySQL and direct provider adapters',
                        evidence_scope='Original request and ledger, controlled HTTP responses without paid submissions.')
            case['acceptance_policy']['expected_errors'] = DIRECT_EXPECTED_ERRORS[case['selector']]
        if case['suite_command'] == 'tests/check_v6_continuation_execution.py':
            case.update(source='Director tools, isolated SQL, workspace and controlled direct HTTP',
                evidence_scope='Reject unsupported continuation before quoting, preserve independently authorized originals during recovery.')
            case['acceptance_policy']['expected_errors'] = CONTINUATION_EXPECTED_ERRORS[case['selector']]
        if case['suite_command'] in ('tests/check_generation_batch.py', 'tests/check_generation_cancellation.py'):
            case.update(source='Disposable SQL, real direct worker leases and controlled HTTP and object responses',
                evidence_scope='Approved individual orders, cancellation and recovery. No implicit dependent paid orders.')
            case['acceptance_policy']['expected_errors'] = BATCH_EXPECTED_ERRORS[case['selector']]
        if case['suite_command'] == 'tests/check_image_dependencies.py':
            case.update(source='Owned MySQL, frozen design scope, concurrent intents and controlled provider results',
                evidence_scope='Direct orders require explicit delivered assets and separate child approval. No implicit DAG dispatch or legacy polling.')
            case['acceptance_policy']['expected_errors'] = []
        if case['suite_command'] == 'tests/test_real_video_edit.py' and case['selector'] in {
                'test_green_first_frame_is_rejected', 'test_green_frame_at_cut_is_rejected'}:
            case['fidelity'] = 'real_dependency_with_fault_injection'
            case['acceptance_policy']['expected_errors'].append(dict(code='video_color_mismatch',
                phase='verification', injection_point=case['selector'], min_count=1, max_count=1,
                expected_data=dict(result_count=0)))
        if case['selector'] in SQL_FAULTS:
            suite, code, phase, count, data = SQL_FAULTS[case['selector']]
            if case['suite_command'] == 'tests/' + suite + '.py':
                case['acceptance_policy']['expected_errors'].append(dict(code=code, phase=phase,
                    min_count=count, max_count=count, injection_point=case['selector'], expected_data=data))
        if case['suite_command']=='tests/check_live_export_contract.py':
            case['acceptance_policy'].update(LIVE_EXPORT_CONTRACT_POLICY)
            case['impacts']=list(dict.fromkeys([*case['impacts'],'materials','mysql','storage','deletion']))
        fault_key = (case['suite_command'], case['selector'])
        if fault_key in fault_policies:
            case['acceptance_policy']['expected_errors'] = fault_policies[fault_key]
    cases=preserve_case_ids(cases)
    original=sum(case['origin']=='existing' for case in cases);new=sum(case['origin']=='new' for case in cases)
    if original!=61:raise RuntimeError('Original case identities changed')
    if len({case['id'] for case in cases}) != len(cases):raise RuntimeError('Duplicate real-machine case IDs')
    return {'schema_version':1,'existing_cases':original,'new_cases':new,'total_cases':len(cases),'cases':cases}


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--output',type=Path,required=True);args=parser.parse_args()
    result=build();args.output.parent.mkdir(parents=True,exist_ok=True);args.output.write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps({key:result[key] for key in ('existing_cases','new_cases','total_cases')}))

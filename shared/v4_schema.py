"""Bounded startup checks for the V4 database producer/consumer contract."""
import re

from . import db
from .settings import ROOT


CATEGORY_EXPRESSION = (
    "CASE WHEN kind='run_generation' AND generation_domain='image' THEN 'image_generation' "
    "WHEN kind='run_generation' THEN 'generation' "
    "WHEN kind IN ('image_search','reference_discover') THEN 'discovery' ELSE 'editing' END"
)
MEDIA_TRIGGERS = tuple('queue_usage_media_jobs_' + event for event in ('insert', 'update', 'delete'))
TURN_TRIGGERS = tuple('queue_usage_turns_' + event for event in ('insert', 'update', 'delete'))
ALL_TRIGGERS = MEDIA_TRIGGERS + TURN_TRIGGERS
TRIGGER_READER = 'runtime_protocol_triggers'
TABLE_COLUMNS = {
    'design_review_states': {'id','conversation_id','run_id','target_id','base_hash','content_hash','object_ref','media_type','source_job_id',
        'state','confirmation_gate_id','confirmation_revision','confirmation_turn_id','is_deleted','ctime','mtime'},
    'reference_analysis_dispatches': {'id','conversation_id','ref_id','group_id','confirmation_gate_id',
        'confirmation_revision','state','first_job_id','is_deleted','ctime','mtime'},
    'director_context_state': {'id','conversation_id','writer_task_id','is_deleted','ctime','mtime'},
    'video_analysis_tasks': {'id','task_id','conversation_id','owner_id','revision','current_job_id','source',
        'observed_source','effective_settings','artifact_revision','artifact_ref','reserved_calls','model_budget',
        'revision_limit','is_deleted','ctime','mtime'},
    'video_analysis_operations': {'id','task_id','revision','conversation_id','job_id','action','artifact_ref',
        'result_ref','is_deleted','ctime','mtime'},
    'scriptwriter_tasks': {'id','task_id','conversation_id','status','revision','artifact_version','session_ref',
        'effective_settings','content_hash','confirmed_artifact_version','confirmed_hash','confirmation_gate_id',
        'request_count','reserved_tokens','reserved_seconds','is_deleted','ctime','mtime'},
    'scriptwriter_operations': {'id','task_id','revision','conversation_id','input_id','lease_token','call_key','action',
        'state','side_effect_state','model_request_id','input_ref','response_ref','result_ref','artifact_version',
        'error_code','failure','is_deleted','ctime','mtime'},
    'agent_model_policies': {'id','role','revision','default_model','allowed_models','profile_name',
                             'prompt_ref','updated_by','is_deleted','ctime','mtime'},
    'conversation_agent_settings': {'id','conversation_id','owner_id','role','revision','model','profile',
                                     'is_deleted','ctime','mtime'},
    'agent_prompt_profiles': {'id','profile_id','version','owner_id','role','name','body_ref','is_deleted','ctime','mtime'},
    'agent_settings_receipts': {'id','owner_id','conversation_id','request_id','request_hash','result',
                                'is_deleted','ctime','mtime'},
    'research_selection_groups': {'id','group_id','conversation_id','discovery_job_id','discovery_turn_id','modality','purpose','state','confirmation_gate_id','confirmation_revision','replaced_by','is_deleted','ctime','mtime'},
    'research_selection_candidates': {'id','conversation_id','group_id','ref_token','selected','usable','is_deleted','ctime','mtime'},
    'storyboard_tasks': {'id','task_id','conversation_id','status','revision','artifact_version','session_ref',
                         'effective_settings','request_count','reserved_tokens','reserved_seconds','is_deleted','ctime','mtime'},
    'storyboard_operations': {'id','task_id','revision','conversation_id','input_id','lease_token','call_key','action',
                              'state','side_effect_state','model_request_id','input_ref','response_ref','result_ref','error_code','failure','is_deleted','ctime','mtime'},
    'director_model_capacity': {'id','scope_key','is_deleted','ctime','mtime'},
    'director_model_requests': {'id','request_id','conversation_id','input_id','lease_token','request_hash','state',
                                'provider_request_id','unconfirmed_until','review_at','error_code','is_deleted','ctime','mtime'},
    'model_gateway_capacity': {'id','scope_key','is_deleted','ctime','mtime'},
    'model_gateway_requests': {'id','request_id','job_id','conversation_id','execution_id','harness','request_hash',
                               'state','reserved_tokens','actual_tokens','provider_request_id','unconfirmed_until',
                               'review_at','error_code','is_deleted','ctime','mtime'},
    'sandbox_allocation_attempts': {'cleanup_receipt','cleanup_token','unconfirmed_until','review_at','review_reason'},
    'approvals': {'id','conversation_id','run_id','scope','status','consumed_job_id'},
    'generation_plans': {'id','conversation_id','run_id','plan_version','targets','creative_hash','is_deleted','ctime','mtime'},
    'media_jobs': {'generation_domain', 'admission_category'},
    'provider_attempts': {'media_kind', 'state', 'created_at', 'pk_id','reconcile_at','reconcile_token',
                          'unconfirmed_until','review_at','review_reason'},
    'queue_admission_usage': {'id','category','owner_id','active_count','is_deleted','ctime','mtime'},
    'creative_plans': {'id','conversation_id','run_id','plan_version','content_hash','script_doc',
                       'confirmed_hash','confirmation_gate_id','is_deleted','ctime','mtime'},
    'interaction_gates': {'id','gate_id','conversation_id','turn_id','dedupe_key','revision','state','content','response',
                          'workspace_version','refresh_count','refresh_turn_id','refresh_job_id','refresh_selection',
                          'expires_at','is_deleted','ctime','mtime'},
    'interaction_receipts': {'id','conversation_id','gate_id','request_id','request_hash','result','is_deleted','ctime','mtime'},
    'runtime_protocol_state': {'id', 'protocol', 'state', 'is_deleted', 'ctime', 'mtime'},
    'discovery_model_attempts': {'id', 'conversation_id', 'job_id', 'call_key', 'request_key', 'kind', 'state',
                               'output_budget', 'response', 'error', 'is_deleted', 'ctime', 'mtime','unconfirmed_until'},
}
TABLE_INDEXES = {
    'design_review_states': {'uk_design_review': ('conversation_id','run_id','target_id'),
        'idx_design_review_pending': ('conversation_id','run_id','state','is_deleted','id'),
        'idx_design_review_run': ('conversation_id','run_id','is_deleted','id'),
        'idx_design_review_page': ('conversation_id','is_deleted','id')},
    'catalog_character_selections': {'uk_catalog_selection': ('conversation_id','pack_id'),
        'idx_catalog_selection_pending': ('conversation_id','state','is_deleted','id'),
        'idx_catalog_selection_page': ('conversation_id','is_deleted','id')},
    'reference_analysis_dispatches': {'uk_reference_dispatch': ('conversation_id','ref_id'),
        'idx_reference_dispatch_pending': ('conversation_id','state','is_deleted','id'),
        'idx_reference_dispatch_group': ('conversation_id','group_id','state','is_deleted','id'),
        'idx_reference_dispatch_page': ('conversation_id','is_deleted','id')},
    'director_context_state': {'uk_director_context_conversation': ('conversation_id',)},
    'video_analysis_tasks': {'uk_video_analysis_task': ('task_id',),
        'idx_video_analysis_conversation': ('conversation_id','is_deleted','id'),
        'idx_video_analysis_quota': ('conversation_id','id')},
    'video_analysis_operations': {'uk_video_analysis_operation': ('task_id','revision'),
        'uk_video_analysis_job': ('job_id',),
        'idx_video_analysis_operation_conversation': ('conversation_id','is_deleted','id')},
    'scriptwriter_tasks': {'uk_scriptwriter_task': ('task_id',),
        'idx_scriptwriter_conversation': ('conversation_id','is_deleted','id')},
    'scriptwriter_operations': {'uk_scriptwriter_operation': ('input_id','call_key'),
        'uk_scriptwriter_revision': ('task_id','revision'),
        'uk_scriptwriter_artifact': ('task_id','artifact_version'),
        'idx_scriptwriter_operation_conversation': ('conversation_id','is_deleted','id')},
    'agent_model_policies': {'uk_agent_policy_role': ('role',)},
    'conversation_agent_settings': {'uk_conversation_agent_role': ('conversation_id','role'),
        'idx_conversation_agent_page': ('conversation_id','is_deleted','id')},
    'agent_prompt_profiles': {'uk_agent_profile_version': ('profile_id','version'),
        'idx_agent_profile_owner': ('owner_id','is_deleted','id'),
        'idx_agent_profile_quota': ('owner_id','id'),
        'idx_agent_profile_latest': ('owner_id','profile_id','version','id')},
    'agent_settings_receipts': {'uk_agent_settings_request': ('owner_id','request_id'),
        'idx_agent_settings_receipt_page': ('conversation_id','is_deleted','id')},
    'research_selection_groups': {'uk_research_group':('group_id',),'uk_research_job_modality':('discovery_job_id','modality'),
        'idx_research_group_page':('conversation_id','is_deleted','id'),'idx_research_group_pending':('conversation_id','state','is_deleted','id'),
        'idx_research_group_purpose':('conversation_id','purpose','state','is_deleted','id')},
    'research_selection_candidates': {'uk_research_candidate':('group_id','ref_token'),
        'idx_research_candidate_token':('conversation_id','ref_token','usable','is_deleted','id'),
        'idx_research_candidate_group':('conversation_id','group_id','is_deleted','id'),
        'idx_research_candidate_page':('conversation_id','is_deleted','id')},
    'storyboard_tasks': {'uk_storyboard_task': ('task_id',),
                         'idx_storyboard_conversation': ('conversation_id','is_deleted','id')},
    'storyboard_operations': {'uk_storyboard_operation': ('input_id','call_key'),
                              'uk_storyboard_revision': ('task_id','revision'),
                              'idx_storyboard_operation_conversation': ('conversation_id','is_deleted','id')},
    'director_model_capacity': {'uk_director_model_capacity': ('scope_key',)},
    'director_model_requests': {
        'uk_director_model_request': ('request_id',), 'ix_director_model_input_state': ('input_id','state','id'),
        'ix_director_model_execution': ('conversation_id','lease_token','state','id'),
        'ix_director_model_input': ('input_id','id'), 'ix_director_model_hash': ('input_id','request_hash','id'),
        'ix_director_model_pending': ('state','id'), 'ix_director_model_expiry': ('state','unconfirmed_until','id'),
        'ix_director_model_review': ('review_at','id'), 'ix_director_model_delete': ('conversation_id','is_deleted','id'),
    },
    'model_gateway_capacity': {'uk_gateway_capacity': ('scope_key',)},
    'model_gateway_requests': {
        'uk_gateway_request': ('request_id',), 'ix_gateway_job_state': ('job_id','state','id'),
        'ix_gateway_execution_hash': ('execution_id','request_hash','id'), 'ix_gateway_pending': ('state','id'),
        'ix_gateway_expiry': ('state','unconfirmed_until','id'), 'ix_gateway_review': ('review_at','id'),
        'ix_gateway_delete': ('conversation_id','is_deleted','id'),
    },
    'sandbox_allocation_attempts': {'ix_allocation_review': ('review_at','id'),
                                    'ix_allocation_cleanup': ('state','next_cleanup_at','id')},
    'approvals': {'ix_approval_run_status': ('conversation_id','run_id','is_deleted','status','pk_id')},
    'generation_plans': {'uk_generation_plan': ('conversation_id','run_id'),
                         'idx_generation_plan_page': ('conversation_id','is_deleted','id')},
    'media_jobs': {},
    'provider_attempts': {
        'ix_provider_reconcile': ('state','reconcile_at','pk_id'),
        'ix_provider_review': ('review_at','pk_id'),
        'ix_provider_domain_state': ('media_kind','state','pk_id'),
        'ix_provider_domain_created': ('media_kind','created_at','pk_id'),
    },
    'queue_admission_usage': {'idx_queue_admission_nonzero': ('active_count','category','owner_id')},
    'creative_plans': {'uk_creative_plan': ('conversation_id','run_id'),
                       'idx_creative_plan_page': ('conversation_id','is_deleted','id')},
    'interaction_gates': {'uk_interaction_gate': ('gate_id',), 'uk_interaction_dedupe': ('conversation_id','dedupe_key'),
                          'idx_interaction_page': ('conversation_id','is_deleted','id'),
                          'idx_interaction_active': ('conversation_id','state','is_deleted','id'),
                          'idx_interaction_expiry': ('state','is_deleted','expires_at','id')},
    'interaction_receipts': {'uk_interaction_receipt': ('conversation_id','request_id'),
                             'idx_interaction_receipt_page': ('conversation_id','is_deleted','id')},
    'runtime_protocol_state': {'uk_runtime_protocol': ('protocol',)},
    'discovery_model_attempts': {
        'idx_discovery_expiry': ('state','unconfirmed_until','id'),
        'uk_discovery_call': ('job_id', 'call_key'), 'uk_discovery_request': ('job_id', 'request_key'),
        'idx_discovery_job': ('job_id', 'id'), 'idx_discovery_pending': ('state', 'id'),
        'idx_discovery_rate': ('ctime', 'id'),
        'idx_discovery_conversation': ('conversation_id', 'state', 'id'),
        'idx_discovery_delete': ('conversation_id', 'is_deleted', 'id'),
    },
}


# Frozen scope of the historical V4/V5 migration, not a runtime compatibility mode.
HISTORICAL_TABLES = (
    'director_model_capacity','director_model_requests','model_gateway_capacity','model_gateway_requests',
    'sandbox_allocation_attempts','approvals','generation_plans','media_jobs','provider_attempts',
    'queue_admission_usage','creative_plans','interaction_gates','interaction_receipts',
    'runtime_protocol_state','discovery_model_attempts',
)
V6_TABLES = ('storyboard_tasks','storyboard_operations','research_selection_groups','research_selection_candidates')


def normalized_expression(expression: str) -> str:
    # MySQL adds charset introducers, identifier quotes and redundant grouping
    # to this CASE/IN expression. There are no arithmetic precedence operators.
    expression = expression.replace("\\'", "'").lower()
    expression = re.sub(r"_utf8mb4(?=')", '', expression)
    return re.sub(r'[\s`()]+', '', expression)


def trigger_definitions() -> dict[str, str]:
    result = {}
    for statement in (ROOT / 'shared/schema.sql').read_text().split(';'):
        match = re.match(r'\s*CREATE TRIGGER IF NOT EXISTS (\w+) ', statement)
        if match and match[1] in ALL_TRIGGERS:
            result[match[1]] = statement.strip()
    if set(result) != set(ALL_TRIGGERS):
        raise RuntimeError('Committed V4 media trigger definitions are incomplete')
    return result


def category_expression(cur) -> str:
    cur.execute("SELECT GENERATION_EXPRESSION FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='media_jobs' "
                "AND COLUMN_NAME='admission_category' LIMIT 1")
    row = cur.fetchone()
    if not row:
        raise RuntimeError('V4 media category column is missing')
    return row['GENERATION_EXPRESSION']


def read_media_triggers(cur) -> dict:
    marks = ','.join(['%s'] * len(ALL_TRIGGERS))
    cur.execute('SELECT TRIGGER_NAME,ACTION_TIMING,EVENT_MANIPULATION,EVENT_OBJECT_TABLE,ACTION_STATEMENT '
                'FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=DATABASE() '
                'AND TRIGGER_NAME IN (' + marks + ') LIMIT 7', ALL_TRIGGERS)
    rows = cur.fetchall()
    if len(rows) != len(ALL_TRIGGERS):
        # Runtime accounts intentionally lack TRIGGER (which also grants DDL).
        # The migration-owned read-only routine exposes only this DB's six names.
        from pymysql.err import MySQLError
        try:
            cur.execute('CALL runtime_protocol_triggers()')
            rows = cur.fetchall()
            cur.nextset()
        except MySQLError as error:
            if error.args[0] == 1370:
                raise RuntimeError('V4 trigger migration or metadata reader EXECUTE grant required') from error
            if error.args[0] != 1305:
                raise
    return {row['TRIGGER_NAME']: row for row in rows}


def install_trigger_reader(cur, *, runtime_account=None) -> None:
    from .maintenance import require_offline
    require_offline()
    # A stored routine evaluates DATABASE() in its own schema, including calls
    # qualified from another schema. No arguments or dynamic SQL are exposed.
    cur.execute('DROP PROCEDURE IF EXISTS runtime_protocol_triggers')
    cur.execute('CREATE PROCEDURE runtime_protocol_triggers() SQL SECURITY DEFINER READS SQL DATA '
                'SELECT TRIGGER_NAME,ACTION_TIMING,EVENT_MANIPULATION,EVENT_OBJECT_TABLE,ACTION_STATEMENT '
                'FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA=DATABASE() AND TRIGGER_NAME IN (' +
                ','.join(['%s'] * len(ALL_TRIGGERS)) + ') LIMIT 7', ALL_TRIGGERS)
    if runtime_account is not None:
        cur.execute('GRANT EXECUTE ON PROCEDURE runtime_protocol_triggers TO %s@%s', runtime_account)


def trigger_matches(row: dict | None, name: str, definition: str) -> bool:
    def normalize(sql):
        return re.sub(r'\s+', ' ', sql.replace('`', '').strip()).lower()
    expected = definition.split('FOR EACH ROW', 1)[1]
    return bool(row and row['ACTION_TIMING'] == 'AFTER' and row['EVENT_OBJECT_TABLE'] == ('media_jobs' if name in MEDIA_TRIGGERS else 'turns')
                and row['EVENT_MANIPULATION'].lower() == name.rsplit('_', 1)[1]
                and normalize(row['ACTION_STATEMENT']) == normalize(expected))


def _verify_structure(cur, definitions, tables):
    if normalized_expression(category_expression(cur)) != normalized_expression(CATEGORY_EXPRESSION):
        raise RuntimeError('V4 media category migration required')
    rows = read_media_triggers(cur)
    for name, definition in definitions.items():
        if not trigger_matches(rows.get(name), name, definition):
            raise RuntimeError('V4 media trigger migration required: ' + name)
    cur.execute("SELECT category FROM media_queue_usage WHERE bucket=0 AND category IN ('image_generation','generation','editing','discovery') "
                "AND is_deleted=0 ORDER BY category LIMIT 5")
    if {row['category'] for row in cur.fetchall()} != {'image_generation', 'generation', 'editing', 'discovery'}:
        raise RuntimeError('V4 media usage categories are incomplete')
    for table in tables:
        columns = TABLE_COLUMNS[table]
        cur.execute('SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() '
                    'AND TABLE_NAME=%s ORDER BY ORDINAL_POSITION LIMIT 64', (table,))
        if not columns <= {row['COLUMN_NAME'] for row in cur.fetchall()}:
            raise RuntimeError('V4 table migration required: ' + table)
        cur.execute('SELECT INDEX_NAME,SEQ_IN_INDEX,COLUMN_NAME FROM information_schema.STATISTICS '
                    'WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s ORDER BY INDEX_NAME,SEQ_IN_INDEX LIMIT 64', (table,))
        indexes = {}
        for row in cur.fetchall():
            indexes.setdefault(row['INDEX_NAME'], []).append(row['COLUMN_NAME'])
        for name, expected in TABLE_INDEXES[table].items():
            if tuple(indexes.get(name, [])) != expected:
                raise RuntimeError('V4 index migration required: ' + table + '.' + name)


def verify(cur, definitions: dict[str, str]) -> None:
    """Current runtime structure: every current table is mandatory."""
    _verify_structure(cur, definitions, TABLE_COLUMNS)


def verify_offline_v4_stage(cur, definitions, *, completed=False):
    """Verify only the historical migration; never authorizes current startup."""
    from .maintenance import require_offline
    require_offline()
    _verify_structure(cur, definitions, HISTORICAL_TABLES)
    if completed:
        from .sql_bounds_schema import verify as verify_sql_bounds
        from .admission_audit_schema import verify as verify_admission_audit
        verify_admission_audit(cur)
        verify_sql_bounds(cur)
        cur.execute("SELECT state FROM runtime_protocol_state WHERE protocol='v4' AND is_deleted=0 LIMIT 1")
        row = cur.fetchone()
        if not row or row['state'] != 'ready':
            raise RuntimeError('Historical V4 migration is incomplete; keep services stopped')


def require_ready() -> None:
    from .sql_bounds_schema import verify as verify_sql_bounds
    from .admission_audit_schema import verify as verify_admission_audit
    definitions = trigger_definitions()
    with db.tx() as cur:
        verify_admission_audit(cur)
        verify_sql_bounds(cur)
        verify(cur, definitions)
        from .quota_buckets import verify as verify_buckets
        verify_buckets(cur)
        from .quota_buckets import media_counts
        media_counts(cur)
        cur.execute('SELECT execution_bucket,sandbox_bucket FROM media_jobs LIMIT 0')
        cur.execute("SELECT protocol,state FROM runtime_protocol_state WHERE protocol IN ('v4','research_selection_v1','reference_dispatch_v1','catalog_selection_v1','design_review_v1') AND is_deleted=0 LIMIT 5")
        states={row['protocol']:row['state'] for row in cur.fetchall()}
        if any(states.get(protocol)!='ready' for protocol in ('v4','research_selection_v1','reference_dispatch_v1','catalog_selection_v1','design_review_v1')):
            raise RuntimeError('Required V4, selection, dispatch or design-review offline migration is incomplete; keep services stopped')

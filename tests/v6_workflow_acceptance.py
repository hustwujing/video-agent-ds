"""Bounded read-only receipts and original service evidence for V6 live workflows."""
from collections import defaultdict
import json
import re

from live_generation_workflow import STAGES, paid_rows, inspect_paid, bind_stage
from live_analysis_workflow import FOLLOWUP, analysis_rows, inspect_analysis
from live_reference_workflow import JOB_FIELDS, inspect_reference, reference_rows
from live_writer_workflow import WRITER_ACTIONS, inspect_writer, bind_writer
from real_edit_acceptance import EditCapture, _save, runner_claim, log_argument
from scripts.real_machine_acceptance import evaluate_collected

POLICY = {'schema_version': 1, 'log_phases': ['execution', 'verification'],
          'expected_errors': [], 'agent_required': True}
ID = re.compile(r'[a-f0-9]{32}')
READ_TOOLS = {'catalog_search', 'catalog_get', 'asset_list', 'workspace_list', 'read_file',
              'run_get', 'run_list', 'job_status', 'ask_user'}
# This dedicated tool emits only an owned turn.progress; it cannot dispatch work.
ROUTES = {'storyboard': READ_TOOLS | {'director_storyboard_a2a', 'plan_init', 'report_progress'},
          'reference': READ_TOOLS | {'reference_discover', 'reference_analyze', 'report_progress'}}


for name in STAGES:
    ROUTES[name] = READ_TOOLS | {'media_list_models', 'media_get_capabilities', 'media_validate',
                                  'media_estimate_cost', 'media_recommend_models', 'plan_init','plan_patch','report_progress','request_approval','run_generation','extract_qc'}
ROUTES['delivery'].add('post_assemble')
for name in FOLLOWUP:
    ROUTES[name] = READ_TOOLS | {'reference_analyze', 'video_analysis_a2a', 'report_progress'}
for name in WRITER_ACTIONS:
    ROUTES[name] = READ_TOOLS | {'script_writer_a2a', 'report_progress'}
ROUTES['writer_storyboard'] |= ROUTES['storyboard']


def snapshot(cid, uid, kind):
    """One consistent read-only transaction; each query has an overflow sentinel.

    Owner uses conversations unique id. Child tables use their conversation-leading
    indices. Model lookups use at most four original request IDs per role.
    No content, response body, signed URL, lease token or credentials are projected.
    """
    from shared import db
    if not ID.fullmatch(cid or '') or not ID.fullmatch(uid or '') or kind not in ROUTES:
        raise ValueError('Invalid owned workflow scope')
    result = {'conversation_id': cid, 'kind': kind}
    with db.connect() as connection, connection.cursor() as cur:
        cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
        try:
            cur.execute('SELECT id FROM conversations WHERE id=%s AND owner_id=%s AND is_deleted=0', (cid, uid))
            if not cur.fetchone():
                raise ValueError('Owned conversation does not exist')
            def rows(key, query, args, limit):
                cur.execute(query, args)
                values = list(cur.fetchall())
                if len(values) > limit:
                    raise ValueError('Receipt limit exceeded: ' + key)
                result[key] = values
                return values
            rows('turns', 'SELECT id,conversation_id,status FROM turns FORCE INDEX(uk_turn_dedupe) WHERE conversation_id=%s '
                 'AND is_deleted=0 ORDER BY dedupe_key LIMIT 17', (cid,), 16)
            extra = JOB_FIELDS if kind == 'reference' else ''
            jobs = rows('jobs', 'SELECT id,conversation_id,turn_id,kind,status,phase,' + extra +
                 "JSON_UNQUOTE(JSON_EXTRACT(payload,'$.ref_id')) AS ref_id FROM media_jobs FORCE INDEX(uk_media_dedupe) "
                 'WHERE conversation_id=%s AND is_deleted=0 ORDER BY dedupe_key LIMIT 5', (cid,), 4)
            if kind in STAGES:
                paid_rows(rows, cid)
            else:
                rows('providers', 'SELECT pk_id,state FROM provider_attempts FORCE INDEX(ix_provider_conversation) WHERE conversation_id=%s LIMIT 1', (cid,), 1)
            if kind in WRITER_ACTIONS:
                rows('writers', 'SELECT task_id,conversation_id,status,revision,artifact_version,content_hash,'
                     'confirmed_artifact_version,confirmed_hash,confirmation_gate_id,request_count FROM scriptwriter_tasks '
                     'WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT 3', (cid,), 2)
                steps = rows('writer_operations', 'SELECT task_id,revision,conversation_id,input_id,action,state,'
                     'artifact_version,side_effect_state,model_request_id FROM scriptwriter_operations '
                     'WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT 5', (cid,), 4)
                rows('plans', 'SELECT conversation_id,run_id,plan_version,content_hash,confirmed_hash,confirmation_gate_id '
                     'FROM creative_plans WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT 3', (cid,), 2)
                mids = tuple(row['model_request_id'] for row in steps if row['model_request_id'])
                result['writer_models'] = []
                if mids:
                    marks = ','.join(['%s'] * len(mids))
                    rows('writer_models', 'SELECT request_id,conversation_id,input_id,state FROM director_model_requests '
                         'WHERE request_id IN (' + marks + ') AND is_deleted=0 LIMIT 5', mids, 4)
            if kind in FOLLOWUP:
                analysis_rows(rows, cid, uid)
            elif kind != 'reference' and kind not in STAGES:
                rows('tasks', 'SELECT task_id,conversation_id,status,revision,request_count FROM storyboard_tasks '
                     'WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT 3', (cid,), 2)
                operations = rows('operations', 'SELECT task_id,revision,conversation_id,input_id,action,state,'
                     'side_effect_state,model_request_id FROM storyboard_operations WHERE conversation_id=%s '
                     'AND is_deleted=0 ORDER BY id LIMIT 5', (cid,), 4)
                mids = tuple(row['model_request_id'] for row in operations if row['model_request_id'])
                result['models'] = []
                if mids:
                    marks = ','.join(['%s'] * len(mids))
                    rows('models', 'SELECT request_id,conversation_id,input_id,state FROM director_model_requests '
                         'WHERE request_id IN (' + marks + ') AND is_deleted=0 LIMIT 5', mids, 4)
            elif kind == 'reference':
                rows('candidates', 'SELECT conversation_id,ref_id,discovery_job_id,discovery_turn_id,state,'
                     'analysis_job_id,direct_confirmed FROM reference_candidates WHERE conversation_id=%s '
                     'AND is_deleted=0 ORDER BY ref_id LIMIT 5', (cid,), 4)
                rows('groups', 'SELECT group_id,conversation_id,discovery_job_id,modality,state,'
                     'confirmation_gate_id,confirmation_revision FROM research_selection_groups '
                     'WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT 3', (cid,), 2)
                rows('selected', 'SELECT conversation_id,group_id,ref_token,selected,usable FROM research_selection_candidates FORCE INDEX(idx_research_candidate_page) '
                     'WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT 5', (cid,), 4)
                reference_rows(rows, jobs, cid, uid)
            return result
        finally:
            connection.rollback()


def inspect_receipts(receipts, business, *, before_read=False):
    """Pure validation; final prose is never a substitute for task identity."""
    issues, missing = set(), set()
    cid, kind = receipts.get('conversation_id'), receipts.get('kind')
    turns = {row['id']: row for row in receipts.get('turns', [])}
    jobs = {row['id']: row for row in receipts.get('jobs', [])}
    for key in ('turns', 'jobs', 'tasks', 'operations', 'models', 'candidates', 'groups', 'selected',
                'writers', 'writer_operations', 'writer_models', 'plans', 'analyses', 'analysis_steps', 'dispatches'):
        if any(row.get('conversation_id') != cid for row in receipts.get(key, [])):
            issues.add('foreign_receipt_' + key)
    if not turns:
        missing.add('missing_original_turns')
    if any(row['status'] != 'completed' for row in [*turns.values(), *jobs.values()]):
        issues.add('original_work_not_completed')
    if any(row['turn_id'] not in turns for row in jobs.values()):
        issues.add('job_turn_identity_mismatch')
    if receipts.get('providers') and kind not in STAGES:
        issues.add('unexpected_paid_generation')
    if any(row.get('state') != 'completed' for row in receipts.get('models', [])):
        issues.add('original_model_not_completed')
    if not before_read and not business.get('business_passed'):
        missing.add('business_verification_incomplete')
    if kind in WRITER_ACTIONS:
        inspect_writer(receipts, business, turns, issues, missing)
    if kind in {'storyboard', 'writer_storyboard'}:
        tasks, operations = receipts.get('tasks', []), receipts.get('operations', [])
        models = {row['request_id']: row for row in receipts.get('models', [])}
        if len(tasks) != 1 or not operations or not models:
            missing.add('missing_unique_storyboard_receipts')
        elif (tasks[0]['status'] != 'completed' or tasks[0]['revision'] != len(operations)
              or tasks[0]['request_count'] != len(operations)
              or [row['revision'] for row in operations] != list(range(1, len(operations) + 1))):
            issues.add('storyboard_revision_chain_mismatch')
        for i, row in enumerate(operations):
            model = models.get(row['model_request_id'], {})
            if (len(tasks) != 1 or row['task_id'] != tasks[0]['task_id'] or row['input_id'] not in turns
                    or model.get('input_id') != row['input_id'] or row['state'] != 'completed'
                    or row['side_effect_state'] != 'completed' or row['action'] != ('create' if i == 0 else 'reply')):
                issues.add('storyboard_original_operation_mismatch')
        if len({row['model_request_id'] for row in operations}) != len(operations):
            issues.add('storyboard_model_identity_reused')
        if jobs:
            issues.add('unexpected_media_job')
    elif kind == 'reference':
        selected = business.get('selection', {})
        token = selected.get('ref_token', '')
        chosen = [r for r in receipts.get('candidates', []) if 'research_ref:' + r['ref_id'] == token]
        groups = [r for r in receipts.get('groups', []) if r['confirmation_gate_id'] == selected.get('gate_id')]
        picks = [r for r in receipts.get('selected', []) if r['selected']]
        if len(chosen) != 1 or len(groups) != 1 or len(picks) != 1:
            missing.add('missing_exact_selected_reference_receipts')
        else:
            candidate, group, pick = chosen[0], groups[0], picks[0]
            discover = jobs.get(candidate['discovery_job_id'], {})
            analyze = jobs.get(candidate['analysis_job_id'], {})
            if (len(receipts['candidates']) > 2
                    or group['confirmation_revision'] != selected.get('revision') or group['state'] != 'selected'
                    or group['modality'] != 'video' or pick['group_id'] != group['group_id']
                    or pick['ref_token'] != token or not pick['usable'] or candidate['direct_confirmed']
                    or candidate['state'] != 'analyzed' or group['discovery_job_id'] != candidate['discovery_job_id']
                    or discover.get('kind') != 'reference_discover' or analyze.get('kind') != 'reference_analyze'
                    or discover.get('turn_id') != candidate['discovery_turn_id']
                    or analyze.get('ref_id') != candidate['ref_id']):
                issues.add('selected_reference_identity_mismatch')
            dispatches = receipts.get('dispatches', [])
            if len(dispatches) != 1:
                missing.add('missing_reference_dispatch')
            else:
                dispatch = dispatches[0]
                if (dispatch['state'] != 'attempted' or dispatch['ref_id'] != candidate['ref_id']
                        or dispatch['first_job_id'] != candidate['analysis_job_id']
                        or any(dispatch[k] != group[k] for k in
                               ('group_id','confirmation_gate_id','confirmation_revision'))):
                    issues.add('reference_first_dispatch_mismatch')
            inspect_reference(receipts, candidate, analyze, business, issues, missing, before_read)
        if len(jobs) != 2 or sorted(row['kind'] for row in jobs.values()) != ['reference_analyze', 'reference_discover']:
            issues.add('unexpected_or_duplicate_reference_jobs')
        if any(row['phase'] != 'done' for row in jobs.values()):
            issues.add('media_cleanup_not_done')
        if not receipts.get('models') or any(row['job_id'] not in jobs for row in receipts.get('models', [])):
            missing.add('missing_original_discovery_requests')
    elif kind in FOLLOWUP:
        inspect_analysis(receipts, business, jobs, issues, missing)
    elif kind in STAGES:
        inspect_paid(receipts, business, turns, issues, missing)
    elif kind not in WRITER_ACTIONS:
        missing.add('missing_workflow_kind')
    return issues, missing


class WorkflowCapture(EditCapture):
    def preflight(self):
        super().preflight()
        if self.selector != 'live_v6_recovery':
            return
        from shared.runtime_config import value
        from shared.settings import DATA
        from v6_video_acceptance import MediaPoolProof
        try:
            logs = {key:path.resolve() for key,path,*_ in self.capture.files if self.roles[key] == 'media'}
            self.recovery_pool = MediaPoolProof(DATA, logs.values(), value('MEDIA_WORKER_COUNT'))
            self.media_source, = [key for key,path in logs.items() if path == self.recovery_pool.log.resolve()]
            _save(self.directory / 'media-pool-before.json', self.recovery_pool.before)
        except BaseException:
            self.capture.finish()
            raise

    def recovery_evidence(self, receipts, business):
        from media_restart_wire import replacement_query, restart_inventory
        if business['case'] != self.selector or receipts['kind'] != 'recovery':
            raise ValueError('Unexpected workflow identity during restart')
        stage, = [s for s in business['attempts'] if s['domain'] == 'video']
        intent, jid = stage['restart_intent'], stage['job_id']
        job, = [j for j in receipts['jobs'] if j['id'] == jid]
        receipt, = [r for r in receipts['providers'] if r['job_id'] == jid]
        inventory = restart_inventory(self.recovery_pool, intent)
        _save(self.directory / 'media-pool.json', inventory)
        proof = replacement_query(self.directory, self.collector, self.media_source, inventory, intent,
                                  cid=receipts['conversation_id'], tid=job['turn_id'], jid=jid,
                                  receipt=receipt, attempt_id=receipt['pk_id'])
        _save(self.directory / 'restart-wire.json', proof)
        return proof

    def finish(self, receipts, business, *, snapshot_error=None):
        if self.finished:
            raise RuntimeError('Process capture may be finalized only once')
        self.finished = True
        self.capture.finish(directory=self.directory)
        cid, kind = receipts.get('conversation_id', ''), receipts.get('kind')
        issues, missing = inspect_receipts(receipts, business)
        if snapshot_error:
            missing.add('sql_receipts_unavailable')
        _save(self.directory / 'sql-receipts.json', receipts)
        turns = {r['id'] for r in receipts.get('turns', [])}
        jobs = {r['id'] for r in receipts.get('jobs', [])}
        observations = []
        for row in self.collector.observations:
            ident = row['identities']
            if ident.get('conversation_id') != cid:
                continue
            if ('turn_id' in ident and ident['turn_id'] not in turns or
                    'job_id' in ident and ident['job_id'] not in jobs):
                issues.add('conflicting_original_log_identity')
                continue
            observations.append(row)
        coverage = {role: sum(self.roles.get(r['source_id']) == role for r in observations)
                    for role in ('api', 'dsh', 'media', 'gateway')}
        # Storyboard executes inside DSH, without a media job or local sandbox
        # gateway. All four sources are captured; idle roles are not fabricated.
        for role in (('api', 'dsh', 'media') if kind == 'reference' or kind in FOLLOWUP or kind in STAGES else ('api', 'dsh')):
            if not coverage[role]:
                missing.add('missing_' + role + '_observations')
        # Direct jobs have a per-request observation plus one finishing event.
        # bind_stage checks those, including request, role and original tool call.
        ordinary = {j['id'] for j in receipts.get('jobs', [])
                    if kind not in STAGES or j['kind'] != 'run_generation'}
        for identities, events in ((turns, ('turn.start', 'turn.end')), (ordinary, ('job.start', 'job.end'))):
            key = 'turn_id' if events[0] == 'turn.start' else 'job_id'
            for identity in identities:
                if any(not any(r['event'] == event and r['identities'].get(key) == identity for r in observations) for event in events):
                    missing.add('missing_original_lifecycle')
        grouped = defaultdict(list)
        for row in observations:
            if row['event'].startswith(('mcp.', 'tool.')):
                grouped[row['identities'].get('call_id', '')].append(row)
        calls = []
        if len(grouped) > 128:
            missing.add('tool_count_limit')
        for call_id, rows in list(grouped.items())[:128]:
            starts = [r for r in rows if r['event'] == 'mcp.start']
            ends = [r for r in rows if r['event'] == 'mcp.end']
            if not call_id or len(starts) != 1 or len(ends) != 1:
                missing.add('missing_unique_mcp_lifecycle')
                continue
            start, end = starts[0], ends[0]
            if (start['identities'] != end['identities'] or start.get('operation') != end.get('operation')
                    or start['source_id'] != end['source_id'] or start['line'] >= end['line']
                    or self.roles.get(end['source_id']) != 'dsh'):
                issues.add('mcp_identity_or_order_changed')
            if end.get('outcome') != 'completed':
                issues.add('tool_not_completed')
            if end.get('operation') not in ROUTES.get(kind, set()):
                missing.add('unexpected_tool_route')
            calls.append({'id': call_id, 'name': end.get('operation'), 'outcome': end.get('outcome'),
                          **end['identities'], 'observation_ref': end['sha256'],
                          'observation_refs': [r['sha256'] for r in rows]})
        required = set()
        if kind in STAGES:
            required.update({'ask_user','plan_init','request_approval','run_generation','extract_qc'})
            if kind == 'delivery':
                required.add('post_assemble')
        if kind in {'storyboard', 'writer_storyboard'}:
            required.update({'director_storyboard_a2a', 'plan_init'})
        if kind in WRITER_ACTIONS:
            required.update({'script_writer_a2a', 'ask_user'})
        if kind == 'reference':
            required.update({'reference_discover', 'ask_user', 'reference_analyze'})
        if not required <= {r['name'] for r in calls}:
            missing.add('missing_actual_dedicated_tool_calls')
        if kind == 'reference' and any(sum(c['name'] == name for c in calls) != 1
                                       for name in ('reference_discover','reference_analyze')):
            issues.add('unexpected_reference_dispatch_count')
        bindings = []
        if kind in WRITER_ACTIONS:
            bindings = bind_writer(receipts, calls, observations, missing)
        for operation in receipts.get('operations', []):
            found = [r for r in observations if r['identities'].get('model_request_id') == operation['model_request_id']
                     and r['identities'].get('turn_id') == operation['input_id'] and r.get('status') == 'completed']
            matching = [c for c in calls if c['name'] == 'director_storyboard_a2a'
                        and c.get('turn_id') == operation['input_id']
                        and any(r['identities'].get('call_id') == c['id'] for r in found)]
            if len(matching) != 1:
                missing.add('missing_task_revision_model_call_binding')
            else:
                bindings.append({**operation, 'call_id': matching[0]['id'], 'observation_refs': [r['sha256'] for r in found]})
        restart_proof = None
        if self.selector == 'live_v6_recovery':
            try:
                restart_proof = self.recovery_evidence(receipts, business)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
                missing.add('missing_original_replacement_query')
        for job in receipts.get('jobs', []):
            found = [r for r in observations if r['event'] == 'job.enqueued' and r['identities'].get('job_id') == job['id']]
            allowed = {job['kind']}
            step = next((r for r in receipts.get('analysis_steps', []) if r['job_id'] == job['id']), {})
            if kind in FOLLOWUP:
                allowed = {'video_analysis_a2a'}
                if step.get('action') == 'create':
                    allowed.add('reference_analyze')
            matching = [c for c in calls if c['name'] in allowed and c.get('turn_id') == job['turn_id']
                        and any(r['identities'].get('call_id') == c['id'] for r in found)]
            if len(matching) != 1 or kind == 'reference' and len(found) != 1:
                missing.add('missing_original_job_dispatch_call')
            elif kind in STAGES:
                bind_stage(job, business, found, matching[0], calls, observations, self.roles, bindings, missing,
                           restart_proof=restart_proof)
            elif kind in FOLLOWUP or kind == 'reference':
                commands = [r for r in observations if r['event'] in ('cli.start','cli.end')
                            and r['identities'].get('job_id') == job['id']]
                expected = (['video-analysis-query'] if step.get('action') == 'query' else ['reference-analyze'] * 2)
                if kind == 'reference' and job['kind'] == 'reference_discover':
                    expected = ['reference-discover']
                path = [(event, command) for command in expected for event in ('cli.start', 'cli.end')]
                if ([(r['event'], r.get('operation')) for r in commands] != path
                        or any(self.roles.get(r['source_id']) != 'media'
                               or r['identities'].get('turn_id') != job['turn_id']
                               or r['event'] == 'cli.end' and r['data'].get('exit_code') != 0 for r in commands)):
                    missing.add('missing_original_analysis_cli_path')
                bindings.append({'job_id': job['id'], 'call_id': matching[0]['id'], 'task_id': step.get('task_id'),
                                 'revision': step.get('revision'), 'action': step.get('action'),
                                 'observation_refs': [r['sha256'] for r in [*found, *commands]]})
        if any(row['signals'] for row in observations):
            issues.add('owned_process_error_observed')
        if any(row['signals'] and row not in observations for row in self.collector.observations):
            missing.add('unattributed_process_errors')
        complete = not issues and not missing
        checks = {}
        for name, phase in (('dedicated_tools_first', 'execution'), ('no_duplicate_side_effects', 'verification'),
                            ('original_identity_preserved', 'verification')):
            ref = self._emit(cid, 'case.assertion', operation=name, phase=phase,
                             outcome='passed' if complete else 'not_checked', matched_count=len(calls),
                             result_count=len(bindings), submit_count=len(jobs))
            checks[name] = {'passed': True if complete else None, 'evidence': 'original_sql_and_service_identities',
                            'observation_refs': [ref]}
        self.collector.finish_source('audit_assertions')
        collection = self.collector.report()
        sources = [{'source_id': r['source_id']} for r in collection['sources']]
        claim = {'schema_version': 1, 'collection_scope': 'distributed', 'identities': {'conversation_id': cid},
                 'process_logs': {'complete': complete, 'sources': sources, 'phases': POLICY['log_phases'],
                    'phase_refs': {phase: [r['sha256'] for r in collection['observations'] if r.get('phase') == phase
                         and r['identities'].get('conversation_id') == cid][:32] for phase in POLICY['log_phases']}, 'errors': []},
                 'tool_routing': {'complete': complete, 'sources': sources, 'mode': 'agent', 'calls': calls, 'checks': checks}}
        if len(json.dumps(claim).encode()) > 96 * 1024:
            missing.add('claim_byte_limit')
            claim['tool_routing'].update(complete=False, calls=[])
        gate = evaluate_collected({'selector': self.selector, 'acceptance_policy': POLICY}, claim, collection)
        reasons = sorted(set(gate['reasons']) | missing | issues)
        report = {**gate, 'status': 'failed' if issues or gate['status'] == 'failed' else 'needs_review' if reasons else 'passed',
                  'reasons': reasons, 'service_observation_counts': coverage, 'task_call_bindings': bindings,
                  'collection_sha256': _save(self.directory / 'collection.json', collection),
                  'claim_sha256': _save(self.directory / 'claim.json', claim)}
        _save(self.directory / 'review.json', report)
        return report, claim

"""Bounded, read-only process audit for owned real upload/edit cases.

No model calls or task retries. Raw service bytes are collected independently of
SQL receipts; receipts prove ownership, never synthesize a tool invocation.
"""
from collections import defaultdict
import hashlib
import json
from pathlib import Path
import re
import sys

from scripts.real_machine_acceptance import FileLogCapture, ProcessCollector, evaluate_collected
from shared import db, sandbox_issues

POLICY = {'schema_version': 1, 'log_phases': ['execution', 'verification'],
          'expected_errors': [], 'agent_required': True}
ROLES = frozenset({'api', 'dsh', 'media', 'gateway'})
DIRECTOR_TOOLS = frozenset({'asset_list', 'workspace_list', 'read_file', 'edit_context',
    'video_read', 'run_sandbox_task', 'job_status', 'run_get', 'run_list', 'report_progress'})
SANDBOX_TOOLS = frozenset({'execute_python', 'execute_bash', 'Bash', 'Read', 'Write',
    'Edit', 'Glob', 'Grep', 'command_execution', 'file_change', 'mcp_tool_call'})
ID = re.compile(r'[0-9a-f]{32}')


def log_argument(value):
    role, separator, path = value.partition('=')
    if not separator or role not in ROLES or not path:
        raise ValueError('process-log must be api|dsh|media|gateway=PATH')
    return role, Path(path).absolute()


def script_diagnostics(value):
    """Bounded private projection. A SQL issue alone cannot identify a tool call."""
    if not isinstance(value, dict):
        return []
    recent = value.get('recent_issues')
    rows = [value.get('first_issue'), *(recent[-8:] if isinstance(recent,list) else [])]
    result = {}
    for row in rows:
        detail = sandbox_issues.safe_failure(row)
        if not detail:
            continue
        seq, revision = row.get('sequence'), row.get('revision')
        if type(seq) is int and 0 < seq < 2**63 and type(revision) is int and 0 <= revision < 2**31:
            result[revision,seq] = dict(detail,sequence=seq,revision=revision)
    return list(result.values())


def sql_snapshot(cid):
    """Six indexed reads, one consistent read-only snapshot, no per-job query."""
    if not isinstance(cid, str) or not ID.fullmatch(cid):
        raise ValueError('Invalid owned conversation identity')
    with db.connect() as connection, connection.cursor() as cur:
        cur.execute('START TRANSACTION READ ONLY')
        try:
            cur.execute('SELECT id,conversation_id,trace_id,status FROM turns '
                        'WHERE conversation_id=%s AND is_deleted=0 ORDER BY sequence_id LIMIT 17', (cid,))
            turns = list(cur.fetchall())
            cur.execute('SELECT id,conversation_id,turn_id,kind,status,phase FROM media_jobs '
                        'WHERE conversation_id=%s AND is_deleted=0 ORDER BY pk_id LIMIT 9', (cid,))
            jobs = list(cur.fetchall())
            if len(turns) >= 17 or len(jobs) >= 9:
                raise ValueError('Owned task receipt limit exceeded')
            ids = tuple(row['id'] for row in jobs)
            result = {'conversation_id': cid, 'turns': turns, 'jobs': jobs,
                      'executions': [], 'models': [], 'allocations': [], 'providers': []}
            if not ids:
                return result
            marks = ','.join(['%s'] * len(ids))
            cur.execute('SELECT job_id,conversation_id,execution_id,execution_revision,event_cursor,last_issue '
                        'FROM sandbox_agent_jobs WHERE job_id IN (' + marks + ') AND is_deleted=0 LIMIT 9', ids)
            result['executions'] = list(cur.fetchall())
            for row in result['executions']:
                # Do not archive raw diagnostics, even in the SQL receipt.
                detail = script_diagnostics(db.decode(row.pop('last_issue',None)))
                if detail:
                    row['script_diagnostics'] = detail
            cur.execute('SELECT request_id,job_id,conversation_id,execution_id,state FROM model_gateway_requests '
                        'WHERE job_id IN (' + marks + ') ORDER BY id LIMIT 257', ids)
            result['models'] = list(cur.fetchall())
            cur.execute('SELECT job_id,attempt_no,state FROM sandbox_allocation_attempts '
                        'WHERE job_id IN (' + marks + ') ORDER BY id LIMIT 41', ids)
            result['allocations'] = list(cur.fetchall())
            cur.execute('SELECT pk_id,state FROM provider_attempts WHERE conversation_id=%s LIMIT 1', (cid,))
            result['providers'] = list(cur.fetchall())
            if (len(result['executions']) >= 9 or len(result['models']) >= 257
                    or len(result['allocations']) >= 41):
                raise ValueError('Owned execution receipt limit exceeded')
            return result
        finally:
            connection.rollback()


def _save(path, value, *, limit=4 * 1024**2):
    data = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode()
    if len(data) > limit:
        raise ValueError('Process audit artifact exceeds byte budget')
    with Path(path).open('xb') as stream:
        stream.write(data)
    return hashlib.sha256(data).hexdigest()


class EditCapture:
    policy = POLICY

    def __init__(self, logs, directory, selector, *, emit_stdout=True):
        if len(logs) > 24 or len({str(path) for _, path in logs}) != len(logs):
            raise ValueError('At most 24 distinct service logs are accepted')
        if any(role not in ROLES for role, _ in logs):
            raise ValueError('Unknown service role')
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        self.selector = selector
        self.emit_stdout = emit_stdout
        self.roles = {'service_log_' + str(i): role for i, (role, _) in enumerate(logs)}
        self.collector = ProcessCollector(observation_limit=16384)
        self.capture = FileLogCapture([path for _, path in logs], self.collector)
        self.collector.add_source('audit_assertions', 'sql_receipts')
        self.assertions = self.directory / 'assertions.ndjson'
        self.finished = False

    def preflight(self):
        missing = sorted(ROLES - set(self.roles.values()))
        unreadable = [key for key, value in self.collector.sources.items() if not value['complete']]
        if missing or unreadable:
            self.capture.finish()
            raise RuntimeError('Required service capture unavailable before task admission: ' +
                               ','.join(missing + unreadable))

    def _emit(self, cid, event, **fields):
        raw = (json.dumps({'event': event, 'case': self.selector, 'conversation_id': cid,
                           **fields}, sort_keys=True) + '\n').encode()
        with self.assertions.open('ab') as sink:
            sink.write(raw)
        self.collector.feed('audit_assertions', raw)
        if self.emit_stdout:
            sys.stdout.write(raw.decode())
            sys.stdout.flush()
        return hashlib.sha256(raw).hexdigest()

    def admission(self, snapshot, observations, coverage, missing):
        for role, refs in coverage.items():
            if not refs:
                missing.add('missing_' + role + '_process_logs')
        if not any(self.roles.get(row['source_id']) == 'api' and row['event'] == 'http.server.end'
                   and row['data'].get('status') == 202 for row in observations):
            missing.add('missing_original_http_admission')

    def finish(self, snapshot, business, *, snapshot_error=None):
        if self.finished:
            raise RuntimeError('Process capture may be finalized only once')
        self.finished = True
        self.capture.finish(directory=self.directory)
        cid = snapshot.get('conversation_id', '')
        missing, violations = set(), set()
        if snapshot_error:
            missing.add('sql_receipts_unavailable')
        if not ID.fullmatch(cid):
            missing.add('missing_original_conversation')
        _save(self.directory / 'sql-receipts.json', snapshot)
        turns = {row['id']: row for row in snapshot.get('turns', [])}
        jobs = {row['id']: row for row in snapshot.get('jobs', [])}
        executions = {row['execution_id']: row for row in snapshot.get('executions', []) if row.get('execution_id')}
        models = {row['request_id']: row for row in snapshot.get('models', [])}
        if (not turns or not jobs or not executions or not models
                or len(executions) != len(snapshot.get('executions', []))):
            missing.add('missing_original_execution_receipts')
        for key, unique in (('turns', turns), ('jobs', jobs), ('models', models)):
            if len(unique) != len(snapshot.get(key, [])):
                violations.add('duplicate_original_sql_identity')
        for row in [*turns.values(), *jobs.values(), *executions.values(), *models.values()]:
            if row.get('conversation_id') != cid:
                violations.add('cross_conversation_sql_receipt')
        for row in jobs.values():
            if row['turn_id'] not in turns:
                violations.add('unknown_original_job_turn')
        for row in executions.values():
            if row['job_id'] not in jobs:
                violations.add('unknown_original_execution_job')
        for row in models.values():
            if row['execution_id'] not in executions or executions[row['execution_id']]['job_id'] != row['job_id']:
                violations.add('unknown_original_model_execution')
        # Director relay requests and sandbox gateway requests use different
        # ledgers. Admit a director ID only through its complete original DSH
        # lifecycle, bound to an owned SQL turn; never widen the sandbox set.
        director_events = {'model.http.start', 'director.model_result', 'model.http.end'}
        candidates = defaultdict(list)
        for item in self.collector.observations:
            ident = item['identities']
            if item['event'] in director_events and ident.get('model_request_id'):
                candidates[ident['model_request_id']].append(item)
        director_models = {}
        for identity, events in candidates.items():
            if not any(row['identities'].get('conversation_id') == cid
                       or row['identities'].get('turn_id') in turns for row in events):
                continue
            if len(director_models) >= 256:
                missing.add('director_model_request_limit_exceeded')
                break
            by_event = {kind: [row for row in events if row['event'] == kind] for kind in director_events}
            if any(len(rows) != 1 for rows in by_event.values()):
                missing.add('incomplete_director_model_lifecycle')
                continue
            start, result, end = (by_event[kind][0] for kind in
                                 ('model.http.start', 'director.model_result', 'model.http.end'))
            turn = start['identities'].get('turn_id')
            if (not ID.fullmatch(identity) or identity in models or turn not in turns
                    or any(self.roles.get(row['source_id']) != 'dsh'
                           or row['source_id'] != start['source_id']
                           or row['identities'].get('conversation_id') != cid
                           or row['identities'].get('turn_id') != turn
                           or any(key in row['identities'] for key in
                                  ('job_id', 'execution_id', 'execution_revision')) for row in events)):
                violations.add('conflicting_director_model_identity')
                continue
            if not start['line'] < result['line'] < end['line']:
                missing.add('director_model_lifecycle_order_not_proven')
                continue
            state = result.get('status')
            if (state not in {'completed', 'rejected', 'unknown'} or end.get('outcome') != state
                    or result['data'].get('model_completed') is not (state == 'completed')):
                violations.add('director_model_outcome_mismatch')
                continue
            director_models[identity] = {'turn_id': turn, 'state': state,
                'source_id': start['source_id'], 'observation_refs': [row['sha256'] for row in events]}
            if state != 'completed':
                violations.add('noncompleted_original_director_model')
        # Every supplied identity must agree, not merely one matching field.
        def owned(item):
            ident = item['identities']
            known = {'conversation_id': {cid}, 'turn_id': set(turns), 'origin_turn_id': set(turns), 'job_id': set(jobs),
                     'execution_id': set(executions), 'model_request_id': set(models),
                     'trace_id': {row['trace_id'] for row in turns.values() if row.get('trace_id')}}
            director = director_models.get(ident.get('model_request_id'))
            if (director and item['event'] in director_events
                    and item['sha256'] in director['observation_refs']):
                known['model_request_id'] = {ident['model_request_id']}
            matches = any(ident.get(key) in values for key, values in known.items())
            if not matches:
                return False
            # HTTP/model traces may be different from the original director trace.
            conflicts = any(key in ident and ident[key] not in values
                            for key, values in known.items() if key != 'trace_id')
            job = jobs.get(ident.get('job_id'))
            execution = executions.get(ident.get('execution_id'))
            model = models.get(ident.get('model_request_id'))
            continuation = bool(job and item['event'] == 'turn.enqueued'
                and self.roles.get(item['source_id']) == 'media'
                and ident.get('conversation_id') == cid and ident.get('turn_id') in turns
                and ident.get('turn_id') != job['turn_id']
                and ident.get('origin_turn_id') == job['turn_id'])
            conflicts |= bool(job and 'turn_id' in ident and job['turn_id'] != ident['turn_id']
                              and not continuation)
            conflicts |= bool(execution and ('job_id' in ident and execution['job_id'] != ident['job_id']
                or 'execution_revision' in ident and str(execution['execution_revision']) != ident['execution_revision']))
            conflicts |= bool(model and ('job_id' in ident and model['job_id'] != ident['job_id']
                or 'execution_id' in ident and model['execution_id'] != ident['execution_id']))
            if conflicts:
                violations.add('conflicting_original_log_identity')
                return False
            return True

        observations = [row for row in self.collector.observations if owned(row)]
        owned_errors = [row for row in observations if row['signals']]
        if owned_errors:
            violations.add('owned_process_error_observed')
        coverage = {role: [] for role in ROLES}
        for row in observations:
            role = self.roles.get(row['source_id'])
            if role:
                coverage[role].append(row['sha256'])
        self.admission(snapshot, observations, coverage, missing)

        def seen(role, event, key, identity):
            return any(self.roles.get(row['source_id']) == role and row['event'] == event
                       and row['identities'].get(key) == identity for row in observations)
        for identity in turns:
            if not all(seen('dsh', event, 'turn_id', identity) for event in ('turn.start', 'turn.end')):
                missing.add('missing_director_turn_lifecycle')
        for identity in jobs:
            if not all(seen('media', event, 'job_id', identity) for event in ('job.start', 'job.end')):
                missing.add('missing_media_job_lifecycle')
        for identity in models:
            if not seen('gateway', 'sandbox.model_upstream', 'model_request_id', identity):
                missing.add('missing_original_gateway_request')
        grouped = defaultdict(list)
        for row in observations:
            if row['event'].startswith(('tool.', 'mcp.')):
                ident = row['identities']
                if not ident.get('call_id'):
                    missing.add('missing_original_tool_call_id')
                    continue
                grouped[ident['call_id']].append(row)
        calls, sandbox_calls, director_calls = [], defaultdict(list), []
        if len(grouped) > 512:
            missing.add('tool_call_limit_exceeded')
        for identity, events in list(grouped.items())[:512]:
            # Nested tool diagnostics retain the outer MCP call identity. Use its
            # actual terminal event and retain every inner event SHA as evidence.
            outer = [row for row in events if row['event'].startswith('mcp.')]
            lifecycle = outer if outer else events
            starts = [row for row in lifecycle if row['event'].endswith('.start')]
            ends = [row for row in lifecycle if row['event'].endswith('.end')]
            if len(starts) != 1 or len(ends) != 1:
                missing.add('unclosed_or_duplicate_tool_lifecycle')
                continue
            end, start = ends[0], starts[0]
            if start.get('operation') != end.get('operation') or start['identities'] != end['identities']:
                violations.add('tool_lifecycle_identity_changed')
                continue
            if outer:
                if start['source_id'] != end['source_id'] or start['line'] >= end['line']:
                    missing.add('tool_lifecycle_order_not_proven')
            else:
                begin_seq, end_seq = start['data'].get('sequence'), end['data'].get('sequence')
                execution = executions.get(end['identities'].get('execution_id'), {})
                if (type(begin_seq) is not int or type(end_seq) is not int
                        or not 0 < begin_seq < end_seq <= execution.get('event_cursor', 0)):
                    missing.add('sandbox_journal_order_not_proven')
            if end.get('outcome') not in {'completed', 'failed', 'unknown', 'cancelled', 'rejected'}:
                missing.add('missing_real_tool_outcome')
                continue
            if end.get('outcome') != 'completed':
                violations.add('noncompleted_real_tool_call')
            call = {'id': identity, 'name': end.get('operation'), 'outcome': end['outcome'],
                    'observation_ref': end['sha256'], 'observation_refs': [row['sha256'] for row in events],
                    **end['identities']}
            if not outer:
                call['journal_end_sequence'] = end['data'].get('sequence')
            calls.append(call)
            if outer:
                director_calls.append(call)
                if not all(key in end['identities'] for key in ('conversation_id', 'turn_id')):
                    missing.add('director_call_without_original_turn')
                if self.roles.get(end['source_id']) != 'dsh':
                    missing.add('director_call_not_in_director_log')
            else:
                ident = end['identities']
                if (not all(key in ident for key in ('conversation_id', 'turn_id', 'job_id',
                        'execution_id', 'execution_revision')) or self.roles.get(end['source_id']) != 'media'):
                    missing.add('sandbox_call_without_host_execution_identity')
                if not identity.startswith(str(ident.get('execution_id')) + ':'):
                    missing.add('sandbox_call_missing_original_execution_namespace')
                sandbox_calls[ident.get('execution_id')].append(call)
        if not director_calls:
            missing.add('missing_director_tool_path')
        summaries = defaultdict(list)
        for row in observations:
            if row['event'] == 'sandbox.tool_summary':
                summaries[row['identities'].get('execution_id')].append(row)
        for identity, execution in executions.items():
            actual = sandbox_calls.get(identity, [])
            summary = summaries.get(identity, [])
            if not actual or len(summary) != 1:
                missing.add('missing_unique_sandbox_tool_summary')
                continue
            entry = summary[0]
            final_seq = entry['data'].get('sequence')
            if (type(final_seq) is not int or not 0 < final_seq <= execution.get('event_cursor', 0)
                    or any(type(call.get('journal_end_sequence')) is not int
                           or call['journal_end_sequence'] >= final_seq for call in actual)):
                missing.add('sandbox_summary_journal_order_not_proven')
            expected = {'submit_count': len(actual),
                        'result_count': sum(call['outcome'] == 'completed' for call in actual),
                        'failed_attempt': sum(call['outcome'] == 'failed' for call in actual),
                        'used': sum(call['outcome'] in {'unknown', 'cancelled'} for call in actual),
                        'total': 0, 'requested': 0, 'expected_count': len(actual)}
            if (self.roles.get(entry['source_id']) != 'media' or entry.get('outcome') != 'completed' or any(entry['data'].get(key) != value for key, value in expected.items())
                    or entry['identities'].get('job_id') != execution['job_id']
                    or entry['identities'].get('execution_revision') != str(execution['execution_revision'])):
                missing.add('sandbox_tool_summary_incomplete_or_mismatch')
        if not business.get('business_passed'):
            violations.add('business_verification_failed')
        allocated = [row['job_id'] for row in snapshot.get('allocations', [])]
        if set(allocated) != set(execution['job_id'] for execution in executions.values()) or len(allocated) != len(set(allocated)):
            violations.add('duplicate_or_missing_original_sandbox_allocation')
        if snapshot.get('providers'):
            violations.add('unexpected_paid_generation')
        if (any(row['status'] != 'completed' for row in [*turns.values(), *jobs.values()])
                or any(row['state'] != 'completed' for row in models.values())
                or not snapshot.get('allocations')
                or any(row['state'] != 'retired' for row in snapshot.get('allocations', []))):
            violations.add('original_work_or_cleanup_not_completed')
        if not business.get('script_issue_counts') or any(business['script_issue_counts'].values()):
            violations.add('script_execution_issues_or_missing_receipt')
        if any(call['name'] not in DIRECTOR_TOOLS for call in director_calls):
            missing.add('director_tool_route_requires_review')
        if any(call['name'] not in SANDBOX_TOOLS for items in sandbox_calls.values() for call in items):
            missing.add('sandbox_tool_route_requires_review')
        if not any(call['name'] == 'run_sandbox_task' for call in director_calls):
            missing.add('missing_real_sandbox_dispatch')
        complete = not missing and not violations
        checks = {}
        for name, data in (
            ('dedicated_tools_first', {'matched_count': len(calls), 'expected_count': len(calls)}),
            ('no_duplicate_side_effects', {'submit_count': len(jobs), 'resource_count': len(snapshot.get('allocations', []))}),
            ('original_identity_preserved', {'matched_count': len(executions), 'expected_count': len(executions)})):
            ref = self._emit(cid, 'case.assertion', operation=name, phase='verification',
                             outcome='passed' if complete else 'not_checked', **data)
            checks[name] = {'passed': True if complete else None,
                           'evidence': 'bounded_original_sql_and_exact_service_tool_lifecycles', 'observation_refs': [ref]}
        self.collector.finish_source('audit_assertions')
        collection = self.collector.report()
        source_refs = [{'source_id': row['source_id']} for row in collection['sources']]
        claim = {'schema_version': 1, 'collection_scope': 'distributed', 'identities': {'conversation_id': cid},
            'process_logs': {'complete': complete, 'sources': source_refs,
                'phases': self.policy['log_phases'], 'phase_refs': {phase: [row['sha256'] for row in collection['observations']
                    if row.get('phase') == phase and row['identities'].get('conversation_id') == cid][:32]
                    for phase in self.policy['log_phases']}, 'errors': []},
            'tool_routing': {'complete': complete, 'sources': source_refs, 'mode': 'agent', 'calls': calls, 'checks': checks}}
        if len(json.dumps(claim).encode()) > 96 * 1024:
            missing.add('tool_claim_byte_limit')
            claim['process_logs']['complete'] = False
            claim['tool_routing'].update(complete=False, calls=[])
        gate = evaluate_collected({'selector': self.selector, 'acceptance_policy': self.policy}, claim, collection)
        reasons = sorted(set(gate['reasons']) | missing | violations)
        status = 'failed' if violations or gate['status'] == 'failed' else 'needs_review' if reasons else 'passed'
        report = {**gate, 'status': status, 'reasons': reasons,
                  'service_coverage': {role: refs[:16] for role, refs in coverage.items()},
                  'service_observation_counts': {role: len(refs) for role, refs in coverage.items()},
                  'service_roles': self.roles, 'policy': self.policy,
                  'sandbox_calls': sum(map(len, sandbox_calls.values())), 'director_calls': len(director_calls),
                  'director_model_requests': director_models,
                  'script_diagnostics': {row['job_id']:row['script_diagnostics']
                      for row in executions.values() if row.get('script_diagnostics')},
                  'failure_details': [{key:row[key] for key in ('sha256','identities','event','error_code',
                      'error_phase','script_failure','runner_failure','boundary','retryable') if key in row}
                      for row in owned_errors[:100]],
                  'owned_error_count': len(owned_errors), 'owned_error_refs': [row['sha256'] for row in owned_errors[:100]],
                  'collection_sha256': _save(self.directory / 'collection.json', collection, limit=16 * 1024**2),
                  'claim_sha256': _save(self.directory / 'claim.json', claim)}
        _save(self.directory / 'review.json', report)
        return report, claim


def runner_claim(claim):
    """Same emitted assertion line SHA, bound to the runner's actual stdout source.

    Service source IDs keep the original explicit log order. The outer runner
    must collect those paths itself; a claim never supplies its own source hash.
    """
    from copy import deepcopy
    result = deepcopy(claim)
    for part in ('process_logs', 'tool_routing'):
        for source in result[part]['sources']:
            if source['source_id'] == 'audit_assertions':
                source['source_id'] = 'process_output'
    return result

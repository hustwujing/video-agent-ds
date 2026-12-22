"""Real local log files and adversarial receipts; never submit cloud work."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from real_edit_acceptance import EditCapture, log_argument

CID, TID, JID, EID, MID = (character * 32 for character in 'abcde')


class EditProcessEvidence(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.paths = {role: self.root / (role + '.log') for role in ('api', 'dsh', 'media', 'gateway')}
        for path in self.paths.values():
            path.write_text('historical log is not this case\n')
        self.capture = EditCapture(list(self.paths.items()), self.root / 'audit', 'real_video_edit_codex', emit_stdout=False)
        self.snapshot = {'conversation_id': CID,
            'turns': [{'id': TID, 'conversation_id': CID, 'trace_id': TID, 'status': 'completed'}],
            'jobs': [{'id': JID, 'conversation_id': CID, 'turn_id': TID, 'kind': 'agent_edit', 'status': 'completed', 'phase': 'completed'}],
            'executions': [{'job_id': JID, 'conversation_id': CID, 'execution_id': EID, 'execution_revision': 0, 'event_cursor': 12}],
            'models': [{'request_id': MID, 'job_id': JID, 'conversation_id': CID, 'execution_id': EID, 'state': 'completed'}],
            'allocations': [{'job_id': JID, 'attempt_no': 1, 'state': 'retired'}], 'providers': []}
        self.business = {'business_passed': True, 'script_issue_counts': {JID: 0}}
        self.events = {
            'api': [{'event': 'http.server.end', 'conversation_id': CID, 'status': 202}],
            'dsh': [{'event': 'turn.start', 'conversation_id': CID, 'turn_id': TID},
                    *self.call('mcp', 'run_sandbox_task', 'director-call', conversation_id=CID, turn_id=TID),
                    {'event': 'turn.end', 'conversation_id': CID, 'turn_id': TID, 'status': 'completed'}],
            'media': [{'event': 'job.start', 'conversation_id': CID, 'turn_id': TID, 'job_id': JID},
                *self.call('tool', 'execute_python', 'sandbox-call', conversation_id=CID, turn_id=TID,
                           job_id=JID, execution_id=EID, execution_revision=0),
                {'event': 'sandbox.tool_summary', 'phase': 'execution', 'conversation_id': CID, 'turn_id': TID,
                 'job_id': JID, 'execution_id': EID, 'execution_revision': 0, 'outcome': 'completed', 'sequence': 3,
                 'submit_count': 1, 'result_count': 1, 'failed_attempt': 0, 'used': 0, 'total': 0, 'requested': 0, 'expected_count': 1},
                {'event': 'job.end', 'conversation_id': CID, 'turn_id': TID, 'job_id': JID, 'status': 'completed'}],
            # Real gateway log only knows job and model request; do not fabricate
            # conversation_id when binding this source through exact SQL receipts.
            'gateway': [{'event': 'sandbox.model_upstream', 'job_id': JID, 'model_request_id': MID, 'status': 200}]}

    @staticmethod
    def call(prefix, operation, identity, **identities):
        if identities.get('execution_id'):
            identity = identities['execution_id'] + ':' + identity
        base = {'operation': operation, 'call_id': identity, 'phase': 'execution', **identities}
        return [{**base, 'event': prefix + '.start', 'outcome': 'started', **({'sequence': 1} if prefix == 'tool' else {})},
                {**base, 'event': prefix + '.end', 'outcome': 'completed', **({'sequence': 2} if prefix == 'tool' else {})}]

    def finish(self):
        for role, events in self.events.items():
            with self.paths[role].open('a') as output:
                for event in events:
                    output.write(json.dumps(event) + '\n')
        return self.capture.finish(self.snapshot, self.business)

    def test_seeded_sandbox_needs_ordered_tools_and_gateway_sql_pair(self):
        from seeded_sandbox_receipts import verified_tools
        self.finish()
        rows = self.capture.collector.observations
        def verify(events):
            return verified_tools(events,self.snapshot,JID,'service_log_2','service_log_3')
        self.assertEqual([c['name'] for c in verify(rows)],['execute_python'])
        for event in ('job.start','job.end','tool.start','tool.end','sandbox.tool_summary','sandbox.model_upstream'):
            with self.subTest(event=event),self.assertRaises(ValueError):
                verify([r for r in rows if r['event']!=event])
        for event in ('tool.start','tool.end','sandbox.tool_summary','sandbox.model_upstream'):
            with self.subTest(event=event),self.assertRaises(ValueError):
                verify(rows+[r for r in rows if r['event']==event])

    def test_seeded_revisions_keep_their_own_tools_and_models(self):
        from seeded_sandbox_receipts import verified_tools
        self.finish()
        rows = self.capture.collector.observations
        eid,mid = '6'*32,'7'*32
        self.snapshot['executions'][0].update(execution_revision=1,execution_id=eid)
        self.snapshot['models'].append(dict(self.snapshot['models'][0],request_id=mid,execution_id=eid))
        later = deepcopy([r for r in rows if r['event'] in (
            'tool.start','tool.end','sandbox.tool_summary','sandbox.model_upstream')])
        for row in later:
            ids = row['identities']
            if row['event']=='sandbox.model_upstream':
                ids['model_request_id']=mid
                continue
            ids.update(execution_revision='1',execution_id=eid)
            if 'call_id' in ids:
                ids['call_id']=ids['call_id'].replace(EID,eid)
            row['data']['sequence']+=3
        def verify():
            return verified_tools(rows+later,self.snapshot,JID,'service_log_2','service_log_3')
        self.assertEqual([c['execution_id'] for c in verify()],[EID,eid])
        start = next(r for r in later if r['event']=='tool.start')
        for field,wrong in [('execution_revision','0'),('execution_id','unknown'),('turn_id','other')]:
            with patch.dict(start['identities'],{field:wrong}),self.assertRaises(ValueError):
                verify()
        with patch.dict(start['data'],sequence=3),self.assertRaises(ValueError):
            verify()

    def test_exact_real_sources_and_receipt_graph_pass_without_invented_gateway_identity(self):
        report, claim = self.finish()
        self.assertEqual(report['status'], 'passed', report)
        self.assertEqual((report['sandbox_calls'], report['director_calls']), (1, 1))
        collection = json.loads((self.root / 'audit/collection.json').read_text())
        gateway = next(row for row in collection['observations'] if row['event'] == 'sandbox.model_upstream')
        self.assertNotIn('conversation_id', gateway['identities'])
        self.assertEqual(claim['tool_routing']['mode'], 'agent')
        self.assertEqual(len(claim['tool_routing']['calls']), 2)
        self.assertTrue(all(row['start_offset'] > 0 for row in collection['sources'] if row['kind'] == 'journal'))
        self.assertEqual(collection['sources'][0]['sha256'], __import__('hashlib').sha256(
            b''.join((json.dumps(row) + '\n').encode() for row in self.events['api'])).hexdigest())
        with self.assertRaisesRegex(RuntimeError, 'once'):
            self.capture.finish(self.snapshot, self.business)

    def director_model(self, identity='1' * 32):
        ident = {'conversation_id': CID, 'turn_id': TID, 'model_request_id': identity}
        return [{'event': 'model.http.start', **ident},
                {'event': 'director.model_result', 'status': 'completed', 'model_completed': True, **ident},
                {'event': 'model.http.end', 'outcome': 'completed', **ident}]

    def test_director_model_namespace_and_progress_use_exact_original_lifecycle(self):
        self.events['dsh'].extend(self.director_model())
        self.events['dsh'].extend(self.call('mcp', 'report_progress', 'progress-call',
                                          conversation_id=CID, turn_id=TID))
        report, _ = self.finish()
        self.assertEqual(report['status'], 'passed', report)
        self.assertEqual(set(report['director_model_requests']), {'1' * 32})
        self.assertEqual(report['director_calls'], 2)

    def test_director_id_does_not_authorize_wrong_turn_result(self):
        events = self.director_model()
        events[1]['turn_id'] = 'f' * 32
        self.events['dsh'].extend(events)
        report, _ = self.finish()
        self.assertEqual(report['status'], 'failed')
        self.assertIn('conflicting_director_model_identity', report['reasons'])

    def test_director_id_does_not_authorize_foreign_conversation(self):
        events = self.director_model()
        events[1]['conversation_id'] = 'f' * 32
        self.events['dsh'].extend(events)
        report, _ = self.finish()
        self.assertIn('conflicting_director_model_identity', report['reasons'])
        self.assertEqual(report['status'], 'failed')

    def test_director_id_cannot_be_reused_as_sandbox_request(self):
        self.events['dsh'].extend(self.director_model(MID))
        report, _ = self.finish()
        self.assertIn('conflicting_director_model_identity', report['reasons'])
        self.assertEqual(report['status'], 'failed')

    def test_director_id_cannot_authorize_gateway_or_invented_event(self):
        self.events['dsh'].extend(self.director_model())
        self.events['gateway'].append({'event': 'sandbox.model_upstream', 'job_id': JID,
                                      'model_request_id': '1' * 32, 'status': 200})
        report, _ = self.finish()
        self.assertIn('conflicting_original_log_identity', report['reasons'])
        self.assertEqual(report['status'], 'failed')

    def test_director_missing_result_cannot_be_accepted_from_final_success(self):
        self.events['dsh'].extend(self.director_model()[::2])
        report, _ = self.finish()
        self.assertIn('incomplete_director_model_lifecycle', report['reasons'])
        self.assertNotEqual(report['status'], 'passed')

    def test_director_reordered_lifecycle_cannot_be_accepted(self):
        self.events['dsh'].extend(list(reversed(self.director_model())))
        report, _ = self.finish()
        self.assertIn('director_model_lifecycle_order_not_proven', report['reasons'])
        self.assertNotEqual(report['status'], 'passed')

    def test_director_unknown_receipt_remains_failure(self):
        events = self.director_model()
        events[1].update(status='unknown', model_completed=False)
        events[2]['outcome'] = 'unknown'
        self.events['dsh'].extend(events)
        report, _ = self.finish()
        self.assertIn('noncompleted_original_director_model', report['reasons'])
        self.assertEqual(report['status'], 'failed')

    def test_accurate_failed_summary_still_fails_without_false_count_mismatch(self):
        self.events['media'][2].update(outcome='failed', exit_code=1)
        self.events['media'][3].update(result_count=0, failed_attempt=1)
        self.business['script_issue_counts'][JID] = 1
        report, _ = self.finish()
        self.assertEqual(report['status'], 'failed')
        self.assertIn('noncompleted_real_tool_call', report['reasons'])
        self.assertIn('script_execution_issues_or_missing_receipt', report['reasons'])
        self.assertNotIn('sandbox_tool_summary_incomplete_or_mismatch', report['reasons'])

    def continuation(self):
        next_turn = '2' * 32
        self.snapshot['turns'].append({**self.snapshot['turns'][0], 'id': next_turn})
        self.events['dsh'].extend({'event': event, 'conversation_id': CID, 'turn_id': next_turn}
                                 for event in ('turn.start', 'turn.end'))
        event = {'event': 'turn.enqueued', 'conversation_id': CID, 'job_id': JID,
                 'turn_id': next_turn, 'origin_turn_id': TID}
        self.events['media'].append(event)
        return event

    def seeded(self):
        from seeded_edit_capture import SeededEditCapture, SELECTOR
        self.capture.capture.finish()
        self.capture = SeededEditCapture(list(self.paths.items()), self.root / 'seed', SELECTOR, emit_stdout=False)
        self.capture.preflight()
        self.events['api'] = []
        callback = self.continuation()
        self.capture.snapshot = self.snapshot
        self.snapshot['original_user'] = TID
        self.capture.record_phases(CID, TID, callback['turn_id'])
        self.capture._emit(CID, 'case.cleanup', phase='cleanup', outcome='completed')
        return callback

    def test_only_sql_seeded_case_uses_the_journal_instead_of_http(self):
        self.seeded()
        report, _ = self.finish()
        self.assertEqual(report['status'], 'passed', report['reasons'])
        self.assertEqual(report['service_observation_counts']['api'], 0)
        self.assertEqual(report['policy']['log_phases'], ['submission','execution','delivery','cleanup','verification'])

    def test_seeded_only_removes_the_exact_handed_off_fixture(self):
        from types import SimpleNamespace
        from seeded_edit_capture import check_handoff
        self.continuation()
        seed = '0' * 32
        ops = [dict(operation=name,state='received') for name in
               ('create_fixture','prepare_workspace','handoff_seed','enqueue_user')]
        ops[2]['receipt'] = dict(tid=seed,seed_released=True)
        ops[3].update(receipt={'turn_id':TID},arguments={'cid':CID,'source':'user'})
        journal = SimpleNamespace(verify=lambda case: None,blocked=False,state=dict(operations=ops))
        case = dict(cid=CID,tid=seed,_seed=journal)
        self.snapshot['turns'].insert(0, {**self.snapshot['turns'][0],'id':seed})
        turns = [dict(row,source=kind) for row,kind in zip(self.snapshot['turns'],('user','user','media'))]
        def check():
            return check_handoff(case,turns,self.snapshot['jobs'],self.snapshot)
        self.assertEqual(check(), TID)
        for item,field,value in [(journal.state,'operations',ops[:-1]),(ops[3],'state','unknown'),
                                  (ops[3]['receipt'],'turn_id',seed),(turns[2],'source','user'),
                                  (self.snapshot['jobs'][0],'turn_id',seed),(turns[0],'status','running')]:
            with patch.dict(item,{field:value}), self.assertRaises(ValueError):
                check()

    def test_reconnected_sandbox_error_cannot_pass_on_terminal_success(self):
        self.seeded()
        self.events['media'].append(dict(event='sandbox.step.failed', conversation_id=CID, job_id=JID,
                                         turn_id=TID, error_code='sandbox_connection_failed', error_type='WriteError'))
        report, _ = self.finish()
        self.assertIn('owned_process_error_observed', report['reasons'])
        self.assertNotIn('conflicting_original_log_identity', report['reasons'])
        self.assertEqual(report['status'], 'failed')

    def test_seeded_sandbox_rejects_missing_callback(self):
        callback = self.seeded()
        self.events['media'].remove(callback)
        self.assertIn('missing_original_sandbox_callback', self.finish()[0]['reasons'])

    def test_ordinary_upload_still_needs_http(self):
        self.events['api'] = []
        self.assertIn('missing_original_http_admission', self.finish()[0]['reasons'])

    def test_seeded_sandbox_rejects_duplicate_dispatch(self):
        self.seeded()
        self.events['dsh'].extend(self.call('mcp','run_sandbox_task','other',conversation_id=CID,turn_id=TID))
        self.assertIn('missing_unique_original_user_dispatch', self.finish()[0]['reasons'])

    def test_media_completion_enqueues_exact_owned_continuation(self):
        self.continuation()
        report, _ = self.finish()
        self.assertEqual(report['status'], 'passed', report)

    def test_continuation_wrong_origin_cannot_override_job_turn(self):
        self.continuation()['origin_turn_id'] = 'f' * 32
        report, _ = self.finish()
        self.assertIn('conflicting_original_log_identity', report['reasons'])
        self.assertEqual(report['status'], 'failed')

    def test_continuation_missing_original_origin_is_not_inferred(self):
        self.continuation().pop('origin_turn_id')
        report, _ = self.finish()
        self.assertIn('conflicting_original_log_identity', report['reasons'])
        self.assertEqual(report['status'], 'failed')

    def test_continuation_unknown_sql_turn_is_rejected(self):
        self.continuation()['turn_id'] = 'f' * 32
        report, _ = self.finish()
        self.assertIn('conflicting_original_log_identity', report['reasons'])
        self.assertEqual(report['status'], 'failed')

    def test_continuation_foreign_conversation_is_rejected(self):
        self.continuation()['conversation_id'] = 'f' * 32
        report, _ = self.finish()
        self.assertIn('conflicting_original_log_identity', report['reasons'])
        self.assertEqual(report['status'], 'failed')

    def test_continuation_exception_does_not_authorize_a_tool_event(self):
        self.continuation()['event'] = 'tool.start'
        report, _ = self.finish()
        self.assertIn('conflicting_original_log_identity', report['reasons'])
        self.assertEqual(report['status'], 'failed')

    def test_continuation_exception_requires_media_source(self):
        event = self.continuation()
        self.events['media'].remove(event)
        self.events['dsh'].append(event)
        report, _ = self.finish()
        self.assertIn('conflicting_original_log_identity', report['reasons'])
        self.assertEqual(report['status'], 'failed')

    def test_no_summary_cannot_use_final_success_or_zero_issues(self):
        self.events['media'] = [row for row in self.events['media'] if row['event'] != 'sandbox.tool_summary']
        report, _ = self.finish()
        self.assertEqual(report['status'], 'needs_review')
        self.assertIn('missing_unique_sandbox_tool_summary', report['reasons'])

    def test_aggregated_activity_cannot_substitute_for_calls(self):
        self.events['media'] = [row for row in self.events['media'] if not row['event'].startswith('tool.')]
        self.events['media'].append({'event': 'job.progress', 'conversation_id': CID,
                                     'operations': 20, 'activity': {'recent': ['finished']}})
        report, _ = self.finish()
        self.assertEqual(report['status'], 'needs_review')
        self.assertEqual(report['sandbox_calls'], 0)

    def test_absent_gateway_source_is_incomplete(self):
        self.events['gateway'] = []
        report, _ = self.finish()
        self.assertEqual(report['status'], 'needs_review')
        self.assertIn('missing_gateway_process_logs', report['reasons'])

    def test_gateway_each_original_request_needs_actual_observation(self):
        self.snapshot['models'].append({**self.snapshot['models'][0], 'request_id': 'f' * 32})
        report, _ = self.finish()
        self.assertEqual(report['status'], 'needs_review')
        self.assertIn('missing_original_gateway_request', report['reasons'])

    def test_cross_conversation_matching_call_id_does_not_authorize_evidence(self):
        self.events['media'][2]['conversation_id'] = 'f' * 32
        report, _ = self.finish()
        self.assertEqual(report['status'], 'failed')
        self.assertIn('conflicting_original_log_identity', report['reasons'])

    def test_same_conversation_wrong_job_execution_is_rejected(self):
        self.events['media'][2]['execution_id'] = 'f' * 32
        report, _ = self.finish()
        self.assertEqual(report['status'], 'failed')
        self.assertIn('conflicting_original_log_identity', report['reasons'])

    def test_late_old_revision_is_rejected(self):
        self.events['media'][2]['execution_revision'] = 1
        report, _ = self.finish()
        self.assertEqual(report['status'], 'failed')

    def test_unknown_result_and_retained_script_issue_fail(self):
        self.events['media'][2]['outcome'] = 'unknown'
        self.business['script_issue_counts'][JID] = 1
        report, _ = self.finish()
        self.assertEqual(report['status'], 'failed')
        self.assertIn('script_execution_issues_or_missing_receipt', report['reasons'])
        self.assertGreater(report['observed_errors'], 0)

    def test_injected_error_is_not_excused_by_final_success(self):
        self.events['dsh'].append({'event': 'mcp.error', 'conversation_id': CID,
                                   'error_code': 'unknown_failure', 'error_phase': 'execution'})
        report, _ = self.finish()
        self.assertEqual(report['status'], 'failed')
        self.assertIn('unexplained_collected_error', report['reasons'])

    def test_foreign_unscoped_error_is_not_silently_discarded(self):
        self.events['gateway'].append({'event': 'sandbox.model_transport_failed', 'job_id': 'f' * 32,
                                      'error_type': 'TimeoutError'})
        report, _ = self.finish()
        self.assertEqual(report['status'], 'needs_review')
        self.assertIn('unattributed_process_errors', report['reasons'])

    def test_duplicate_terminal_or_call_identity_cannot_be_merged_as_success(self):
        self.events['media'].insert(3, deepcopy(self.events['media'][2]))
        report, _ = self.finish()
        self.assertEqual(report['status'], 'needs_review')
        self.assertIn('unclosed_or_duplicate_tool_lifecycle', report['reasons'])

    def test_source_rotation_is_gap_not_empty_pass(self):
        original = self.paths['api']
        original.rename(original.with_suffix('.old'))
        original.write_text('')
        report, _ = self.finish()
        self.assertEqual(report['status'], 'needs_review')
        self.assertIn('service_log_gap_or_limit', report['reasons'])

    def test_summary_detects_dropped_operation(self):
        self.events['media'][3]['requested'] = 1
        report, _ = self.finish()
        self.assertEqual(report['status'], 'needs_review')
        self.assertIn('sandbox_tool_summary_incomplete_or_mismatch', report['reasons'])

    def test_missing_start_cannot_be_synthesized_from_end(self):
        self.events['media'].pop(1)
        report, _ = self.finish()
        self.assertEqual(report['status'], 'needs_review')

    def test_unreviewed_tool_route_not_automatically_allowed(self):
        for row in self.events['dsh']:
            if row.get('operation'):
                row['operation'] = 'run_generation'
        report, _ = self.finish()
        self.assertEqual(report['status'], 'needs_review')
        self.assertIn('director_tool_route_requires_review', report['reasons'])

    def test_duplicate_allocations_and_paid_provider_are_failures(self):
        self.snapshot['allocations'].append({**self.snapshot['allocations'][0], 'attempt_no': 2})
        self.snapshot['providers'] = [{'pk_id': 17, 'state': 'completed'}]
        report, _ = self.finish()
        self.assertEqual(report['status'], 'failed')
        self.assertIn('duplicate_or_missing_original_sandbox_allocation', report['reasons'])
        self.assertIn('unexpected_paid_generation', report['reasons'])

    def test_no_service_arguments_cannot_pass_and_bad_arguments_rejected(self):
        self.capture.capture.finish()
        self.capture = EditCapture([], self.root / 'empty-audit', 'real_video_edit_codex', emit_stdout=False)
        report, _ = self.capture.finish(self.snapshot, self.business)
        self.assertEqual(report['status'], 'needs_review')
        for role in ('api', 'dsh', 'media', 'gateway'):
            self.assertIn('missing_' + role + '_process_logs', report['reasons'])
        for value in ('nope=path', 'api', 'dsh='):
            with self.assertRaises(ValueError):
                log_argument(value)
        self.assertEqual(log_argument('api=/tmp/sample')[0], 'api')

    def test_resource_bounds_and_malformed_logs(self):
        self.events['api'].append({'event': 'http.server.end', 'conversation_id': CID,
                                   'payload': 'x' * (128 * 1024)})
        report, _ = self.finish()
        self.assertEqual(report['status'], 'needs_review')
        self.assertIn('oversized_log_record', report['reasons'])

    def test_cross_worker_order_uses_original_journal_sequence_not_file_order(self):
        self.capture.capture.finish()
        second = self.root / 'media-second.log'
        second.touch()
        self.capture = EditCapture([*self.paths.items(), ('media', second)],
                                   self.root/'multi-worker-audit', 'real_video_edit_codex', emit_stdout=False)
        self.paths['media-second'] = second
        self.events['media-second'] = [self.events['media'].pop(2)]
        report, _ = self.finish()
        self.assertEqual(report['status'], 'passed', report)
        self.assertEqual(report['sandbox_calls'], 1)

    def test_reversed_or_noninteger_journal_sequence_never_proves_completion(self):
        self.events['media'][2]['sequence'] = True
        report, _ = self.finish()
        self.assertEqual(report['status'], 'needs_review', report)
        self.assertIn('sandbox_journal_order_not_proven', report['reasons'])

    def test_preflight_refuses_missing_roles_before_side_effects(self):
        self.capture.capture.finish()
        missing = EditCapture([('api', self.paths['api'])], self.root/'preflight', 'case', emit_stdout=False)
        with self.assertRaisesRegex(RuntimeError, 'before task admission'):
            missing.preflight()
        self.assertFalse(missing.capture.files)

    def test_outer_collector_rereads_actual_service_bytes_and_stdout_assertions(self):
        import io
        from contextlib import redirect_stdout
        from scripts.real_machine_acceptance import FileLogCapture, ProcessCollector, evaluate_collected
        from real_edit_acceptance import POLICY, runner_claim
        outer = ProcessCollector()
        outer.add_source('process_output')
        files = FileLogCapture(list(self.paths.values()), outer)
        self.capture.emit_stdout = True
        output = io.StringIO()
        with redirect_stdout(output):
            inner, claim = self.finish()
        outer.feed('process_output', output.getvalue().encode())
        outer.finish_source('process_output')
        files.finish()
        collected = outer.report()
        public = runner_claim(claim)
        result = evaluate_collected({'selector': 'real_video_edit_codex', 'acceptance_policy': POLICY}, public, collected)
        self.assertEqual(inner['status'], 'passed', inner)
        self.assertEqual(result['status'], 'passed', result)
        original = json.loads((self.root / 'audit/collection.json').read_text())
        def identities(rows):
            return {(row['sha256'], json.dumps(row['identities'], sort_keys=True)) for row in rows}
        self.assertEqual(identities(original['observations']), identities(collected['observations']))
        self.assertEqual([row['sha256'] for row in original['sources'][:4]],
                         [row['sha256'] for row in collected['sources'][1:]])
        incomplete = deepcopy(collected)
        incomplete['sources'] = incomplete['sources'][1:]
        incomplete['observations'] = [row for row in incomplete['observations'] if row['source_id'] != 'process_output']
        missing = evaluate_collected({'selector': 'real_video_edit_codex', 'acceptance_policy': POLICY}, public, incomplete)
        self.assertEqual(missing['status'], 'needs_review', missing)
        self.assertIn('source_not_collected', missing['reasons'])

    def test_edit_review_requires_clean_delivery_and_independent_unscoped_error(self):
        from contextlib import redirect_stdout
        import io
        from scripts import real_machine_acceptance as audit
        from run_real_upload_edit import edit_verdict
        self.events['api'].append({'event': 'http.server.end', 'status': 404, 'request_id': 'other'})
        outer = audit.ProcessCollector()
        outer.add_source('process_output')
        logs = audit.FileLogCapture(list(self.paths.values()), outer)
        self.capture.emit_stdout = True
        output = io.StringIO()
        with redirect_stdout(output):
            review, claim = self.finish()
        logs.finish()
        report = dict(self.business, case=self.capture.selector, passed=False,
                      cleanup='owned_account_archived_and_conversation_deletion_accepted')
        proof, code = edit_verdict(report, review, claim)
        self.assertEqual(code, audit.REVIEW_REQUIRED_EXIT)
        self.assertNotIn('process_verdict', claim)
        for override in ({'cleanup':'deferred'}, {'business_passed':False}):
            self.assertEqual(edit_verdict(dict(report, **override), review, claim)[1], 1)
        for override in ({'status':'failed'}, {'owned_error_count':1}, {'reasons':['other']}):
            self.assertEqual(edit_verdict(report, dict(review, **override), claim)[1], 1)
        record = dict(case=report['case'], passed=True, acceptance=proof)
        outer.feed('process_output', (output.getvalue() + json.dumps(record) + '\n').encode())
        outer.finish_source('process_output')
        collected = outer.report()
        case = dict(selector=report['case'], suite_command='tests/run_real_upload_edit.py',
                    acceptance_policy=self.capture.policy)
        collected.update(process_exit_code=code, process_timed_out=False,
                         case_scopes={case['selector']:claim['identities']})
        def check(data, receipt=proof):
            return audit.evaluate_collected(case, receipt, data, single_selector=True)['status']
        self.assertEqual(check(collected), 'needs_review')
        self.assertEqual(check(collected, dict(proof, cleanup_complete=False)), 'failed')
        for override in ({'process_exit_code':1}, {'process_timed_out':True}, {'case_scopes':{}},
                         {'observations':[]}, {'missing':['log_gap']}):
            self.assertEqual(check(dict(collected, **override)), 'failed', override)
        owned = deepcopy(collected)
        next(o for o in owned['observations'] if o['signals'])['identities']['conversation_id'] = CID
        self.assertEqual(check(owned), 'failed')

    def test_bounded_sql_reads_and_no_per_job_query(self):
        from real_edit_acceptance import sql_snapshot
        class Cursor:
            def __init__(self): self.queries = []; self.index = 0
            def execute(self, query, params=()): self.queries.append((query, params))
            def fetchall(self):
                rows = [self_snapshot[name] for name in ('turns', 'jobs', 'executions', 'models', 'allocations', 'providers')][self.index]
                self.index += 1
                return rows
            def __enter__(self): return self
            def __exit__(self, *args): pass
        self_snapshot = self.snapshot
        cursor = Cursor()
        class Connection:
            rolled_back = False
            def cursor(self): return cursor
            def rollback(self): self.rolled_back = True
            def __enter__(self): return self
            def __exit__(self, *args): pass
        connection = Connection()
        with patch('real_edit_acceptance.db.connect', return_value=connection):
            actual = sql_snapshot(CID)
        self.assertEqual(actual, self.snapshot)
        self.assertEqual(len(cursor.queries), 7)  # BEGIN plus six bounded reads.
        self.assertTrue(connection.rolled_back)
        self.assertTrue(all(' LIMIT ' in query for query, _ in cursor.queries[1:]))
        self.assertTrue(all('JOIN' not in query and 'OFFSET' not in query for query, _ in cursor.queries))


def isolated_sql_probe(operation, *, sandbox=False):
    """Real direct calls, including original nested host events, never an Agent."""
    from functools import wraps
    def decorate(function):
        @wraps(function)
        def run(self):
            from scripts.real_machine_hooks import DirectToolEvidence
            self.audit_job = self.sql.owned()
            job, execution = self.audit_job
            identities = {'conversation_id': job['conversation_id'], 'turn_id': job['turn_id'],
                          'job_id': job['id'], 'execution_id': execution}
            with DirectToolEvidence(type(self).__name__ + '.' + function.__name__, identities) as evidence:
                result = evidence.call(operation, lambda: function(self), summarize=lambda value:
                    {'result_category': 'isolated_contract_probe', 'result_count': value['result_count']})
                # These are independently observed host events, not wrappers or
                # invented successful terminals. Their raw line hashes survive.
                existing = {call['id'] for call in evidence.calls}
                for terminal in evidence.collector.observations:
                    original = terminal['identities'].get('call_id')
                    if terminal['event'] != 'tool.end' or original in existing:
                        continue
                    self.assertEqual(terminal.get('result_category'), 'sandbox_tool_result')
                    related = [row for row in evidence.collector.observations
                               if row['identities'].get('call_id') == original and row['event'].startswith('tool.')]
                    self.assertEqual([row['event'] for row in related], ['tool.start', 'tool.end'])
                    evidence.calls.append({'id': original, 'name': terminal['operation'],
                        'outcome': terminal['outcome'], 'observation_ref': terminal['sha256'],
                        'observation_refs': [row['sha256'] for row in related], **terminal['identities']})
                    existing.add(original)
                def routes():
                    self.assertEqual([call['name'] for call in evidence.calls],
                                     [operation] + (['execute_python'] if sandbox else []))
                    return {'matched_count': len(evidence.calls), 'expected_count': 2 if sandbox else 1}
                def no_duplicates():
                    self.assertEqual(result['actual_effects'], result['expected_effects'])
                    self.assertEqual(len({call['id'] for call in evidence.calls}), len(evidence.calls))
                    return {'submit_count': result['actual_effects'], 'expected_count': result['expected_effects']}
                def original_identity():
                    self.assertEqual(result['conversation_id'], identities['conversation_id'])
                    self.assertEqual(result['execution_id'], identities['execution_id'])
                    for call in evidence.calls:
                        for key, value in identities.items(): self.assertEqual(call[key], value)
                    return {'matched_count': len(evidence.calls), 'expected_count': len(evidence.calls)}
                evidence.assertion('dedicated_tools_first', routes)
                evidence.assertion('no_duplicate_side_effects', no_duplicates)
                evidence.assertion('original_identity_preserved', original_identity)
        return run
    return decorate


class EditProcessSQL(unittest.TestCase):
    def setUp(self):
        import check_v6_sandbox_tool_events as fixtures
        fixtures.SandboxToolSQL.setUpClass()
        self.addCleanup(fixtures.SandboxToolSQL.tearDownClass)
        self.sql = fixtures.SandboxToolSQL()
        self.addCleanup(self.sql.doCleanups)
        self.sql.setUp()
        self.addCleanup(self.sql.tearDown)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    @isolated_sql_probe('acceptance.local_mcp_journal_sql', sandbox=True)
    def test_actual_mcp_journal_committed_sql_and_host_evidence(self):
        import logging
        import os
        import subprocess
        import sys
        from shared import db, sandbox_agents, telemetry
        from test_task_activity import runner
        from real_edit_acceptance import sql_snapshot
        job, execution = self.audit_job
        cid, tid, jid = (job[key] for key in ('conversation_id', 'turn_id', 'id'))
        model_id = db.ident()
        paths = {role: self.root / (role + '.log') for role in ('api', 'dsh', 'media', 'gateway')}
        for path in paths.values(): path.touch()
        capture = EditCapture(list(paths.items()), self.root / 'audit', 'local_journal_contract', emit_stdout=False)
        sink = logging.FileHandler(paths['media'])
        telemetry.log.addHandler(sink)
        self.addCleanup(telemetry.log.removeHandler, sink)
        self.addCleanup(sink.close)
        bootstrap = ('import sys,code_tool\noriginal=code_tool.subprocess.Popen\n'
                     'def local(*a,**k):\n k["cwd"]=sys.argv[1]\n return original(*a,**k)\n'
                     'code_tool.subprocess.Popen=local\ncode_tool.main()')
        request = {'id': 'real-original', 'method': 'tools/call',
                   'params': {'name': 'execute_python', 'arguments': {'code': 'print(7)'}}}
        project = Path(__file__).resolve().parents[1]
        actual = subprocess.run([sys.executable, '-c', bootstrap, str(self.root)],
            input=json.dumps(request) + '\n', text=True, capture_output=True, timeout=10,
            env={**os.environ, 'PYTHONPATH': str(project/'sandbox-runtime') + ':' + str(project/'shared'),
                 'XIAOBAI_TASK_ACTIVITY': str(self.root/'activity')})
        self.assertEqual(actual.returncode, 0, actual.stderr)
        journal = runner.Journal(self.root/'journal', 0, 0, execution_id=execution)
        notices = [json.loads(line) for line in (self.root/'activity').read_text().splitlines()]
        self.assertEqual(len(notices), 2)
        for notice in notices:
            journal.tool(notice['id'], notice['operation'], notice['outcome'],
                         exit_code=notice.get('exit_code'), native_call_id=notice.get('native_call_id'))
        journal.tool_summary()
        events = [json.loads(line) for line in (self.root/'journal').read_text().splitlines()]
        sandbox_agents.commit_events(job, events)
        sandbox_agents.commit_events(job, events)  # Replay must emit nothing extra.
        sink.flush()
        for event in self.sql.logs:
            self.assertEqual(event['execution_id'], execution)
        self.assertEqual(len(self.sql.logs), 3)
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET status='completed',phase='completed' WHERE id=%s", (jid,))
            cur.execute("INSERT INTO sandbox_allocation_attempts(job_id,attempt_no,allocation_token,state,expires_at) "
                        "VALUES(%s,1,%s,'retired',1)", (jid, db.ident()))
            cur.execute("INSERT INTO model_gateway_requests(request_id,job_id,conversation_id,execution_id,harness,"
                        "request_hash,state,reserved_tokens,unconfirmed_until,review_at) "
                        "VALUES(%s,%s,%s,%s,'deepseek',%s,'completed',1,NOW(6),NOW(6))",
                        (model_id, jid, cid, execution, '0'*64))
        # Other services are explicit local fixtures; this case proves actual
        # MCP -> journal -> SQL fencing -> host logs -> independent audit only.
        def append(role, rows):
            with paths[role].open('a') as output:
                for row in rows: output.write(json.dumps(row) + '\n')
        append('api', [{'event': 'http.server.end', 'conversation_id': cid, 'status': 202}])
        append('dsh', [{'event': 'turn.start', 'conversation_id': cid, 'turn_id': tid},
            *EditProcessEvidence.call('mcp', 'run_sandbox_task', 'fixture-dispatch', conversation_id=cid, turn_id=tid),
            {'event': 'turn.end', 'conversation_id': cid, 'turn_id': tid, 'status': 'completed'}])
        append('media', [{'event': 'job.' + suffix, 'conversation_id': cid, 'turn_id': tid, 'job_id': jid}
                         for suffix in ('start', 'end')])
        append('gateway', [{'event': 'sandbox.model_upstream', 'job_id': jid, 'model_request_id': model_id, 'status': 200}])
        snapshot = sql_snapshot(cid)
        report, claim = capture.finish(snapshot, {'business_passed': True, 'script_issue_counts': {jid: 0}})
        self.assertEqual(report['status'], 'passed', report)
        call = next(row for row in claim['tool_routing']['calls'] if row['name'] == 'execute_python')
        self.assertEqual(call['execution_id'], execution)
        self.assertTrue(call['id'].startswith(execution + ':'))
        self.assertEqual(snapshot['executions'][0]['event_cursor'], 3)
        return {'result_count': len(self.sql.logs), 'actual_effects': sum(row['event'] == 'tool.start' for row in self.sql.logs),
                'expected_effects': 1, 'conversation_id': cid, 'execution_id': execution}

    @isolated_sql_probe('acceptance.sql_snapshot_and_explain')
    def test_exact_read_queries_explain_and_foreign_conversation_isolation(self):
        from contextlib import contextmanager
        from shared import db
        from real_edit_acceptance import sql_snapshot
        job, execution = self.audit_job
        foreign, _ = self.sql.owned()
        original_connect = db.connect
        queries = []
        class Cursor:
            def __init__(self, cursor): self.cursor = cursor
            def execute(self, sql, args=()):
                queries.append((sql, args))
                return self.cursor.execute(sql, args)
            def __getattr__(self, name): return getattr(self.cursor, name)
            def __enter__(self): return self
            def __exit__(self, *args): self.cursor.close()
        class Connection:
            def __init__(self, connection): self.connection = connection
            def cursor(self): return Cursor(self.connection.cursor())
            def rollback(self): return self.connection.rollback()
        @contextmanager
        def measured():
            with original_connect() as connection: yield Connection(connection)
        with patch('real_edit_acceptance.db.connect', measured):
            snapshot = sql_snapshot(job['conversation_id'])
        self.assertEqual([row['id'] for row in snapshot['jobs']], [job['id']])
        self.assertEqual([row['execution_id'] for row in snapshot['executions']], [execution])
        self.assertNotIn(foreign['conversation_id'], json.dumps(snapshot))
        self.assertEqual(len(queries), 7)
        plans = []
        with original_connect() as connection, connection.cursor() as cur:
            for query, params in queries[1:]:
                cur.execute('EXPLAIN ' + query, params)
                plan = cur.fetchone()
                self.assertIn(plan['type'], ('const', 'ref', 'range'), plan)
                self.assertIsNotNone(plan['key'], plan)
                self.assertLessEqual(plan['rows'], 2)
                plans.append({key: plan[key] for key in ('table', 'type', 'key', 'rows', 'Extra')})
            connection.rollback()
        print(json.dumps({'event': 'real_edit.query_plans', 'plans': plans}), flush=True)
        return {'result_count': len(plans), 'actual_effects': sum(not query.startswith(('SELECT ', 'START '))
                for query, _ in queries), 'expected_effects': 0,
                'conversation_id': snapshot['conversation_id'], 'execution_id': snapshot['executions'][0]['execution_id']}


if __name__ == '__main__':
    unittest.main()

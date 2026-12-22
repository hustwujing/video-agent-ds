"""Offline contracts: local log fixtures are not cloud/agent acceptance."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from v6_workflow_acceptance import WorkflowCapture, inspect_receipts, snapshot
from run_real_v6_workflows import Workflow, atomic_save

CID, UID, TID, TASK, MID, JID, AID, GID, GROUP = (c * 32 for c in 'abcdef012')


def storyboard_receipts():
    return {'conversation_id': CID, 'kind': 'storyboard',
        'turns': [{'id': TID, 'conversation_id': CID, 'status': 'completed'}], 'jobs': [], 'providers': [],
        'tasks': [{'task_id': TASK, 'conversation_id': CID, 'status': 'completed', 'revision': 1, 'request_count': 1}],
        'operations': [{'task_id': TASK, 'revision': 1, 'conversation_id': CID, 'input_id': TID,
                        'action': 'create', 'state': 'completed', 'side_effect_state': 'completed', 'model_request_id': MID}],
        'models': [{'request_id': MID, 'conversation_id': CID, 'input_id': TID, 'state': 'completed'}]}


def reference_input(task, *, sprite=False):
    source = {'ref_id':'ref_bv_BV1000000001', 'record_path':'runs/_research/ref_bv_BV1000000001.json',
              'record_ref':{'sha256':'1'*64,'size':123}}
    visual = {'sha256':'2'*64,'size':456}
    window = None if sprite else [0,8]
    path = 'runs/_research/cache/BV1000000001/BV1000000001_' + (
        'c27_videoshot.jpg' if sprite else 'p1_c27_preview.mp4')
    observed = None if sprite else {'object_ref':visual,'window':window}
    prepared = {'files':{path:visual}, 'metadata':{
        'research_ref_id':'analysis_'+task+'_r1','platform':'bilibili','media_ownership':'external_reference_only',
        'status':'prepared','sprite_path' if sprite else 'video_path':path,'analyzed_window':window,
        'source_url':'https://www.bilibili.com/video/BV1000000001/'}}
    return {'task_id':task,'revision':1,'action':'create','slots':{'0':'f'*64},'model_call_limit':4,
            'source':source,'observed_source':observed,'prepared':prepared,
            'operation':{'ref_id':source['ref_id'],'action':'create','user_confirmed':True,'max_shots':4}}


def reference_business(receipts):
    from shared import db
    return {'business_passed': True, 'selection': {'gate_id': GID, 'revision': 1, 'ref_token': 'research_ref:ref_bv_BV1000000001'},
            'verified_reference':{'snapshot':db.fingerprint(receipts),'shots':1,
                                  'visual':'video' if receipts['jobs'][1]['video'] else 'keyframes'}}


def reference_receipts(*, sprite=False):
    result = {'conversation_id': CID, 'kind': 'reference',
        'turns': [{'id': TID, 'conversation_id': CID, 'status': 'completed'}], 'providers': [],
        'jobs': [{'id': jid, 'conversation_id': CID, 'turn_id': TID, 'kind': kind, 'phase': 'done',
                  'status': 'completed', 'ref_id': 'ref_bv_BV1000000001' if kind == 'reference_analyze' else None}
                 for jid, kind in ((JID, 'reference_discover'), (AID, 'reference_analyze'))],
        'candidates': [{'conversation_id': CID, 'ref_id': 'ref_bv_BV1000000001', 'discovery_job_id': JID,
                       'discovery_turn_id': TID, 'analysis_job_id': AID, 'state': 'analyzed', 'direct_confirmed': 0}],
        'groups': [{'conversation_id': CID, 'group_id': GROUP, 'discovery_job_id': JID, 'modality': 'video',
                    'state': 'selected', 'confirmation_gate_id': GID, 'confirmation_revision': 1}],
        'selected': [{'conversation_id': CID, 'group_id': GROUP, 'ref_token': 'research_ref:ref_bv_BV1000000001', 'selected': 1, 'usable': 1}],
        'models': [{'conversation_id': CID, 'job_id': AID, 'request_key': MID, 'kind': 'reference_analysis', 'state': 'completed',
                    'call_key':'f'*64,'received':1,'shots':1},
                   dict(conversation_id=CID,job_id=JID,request_key='9'*32,call_key='7'*64,
                        kind='responses',state='completed',received=1,shots=0)],
        'dispatches':[dict(conversation_id=CID, ref_id='ref_bv_BV1000000001', group_id=GROUP,
                           confirmation_gate_id=GID,confirmation_revision=1,state='attempted',first_job_id=AID)]}
    from live_reference_workflow import _job, _source
    source = reference_input(TASK, sprite=sprite)
    job = result['jobs'][1]
    job.update(task_id=TASK, revision='1', action='create', operation=source['operation'], model_limit='4',
               slots=source['slots'], original=source['source'], observed=source['observed_source'],
               prepared=source['prepared'], outcome='completed')
    _job(job)
    task = dict(task_id=TASK, conversation_id=CID, revision=1, current_job_id=AID, artifact_revision=1,
                original=source['source'], observed=source['observed_source'], artifact={'sha256':'3'*64,'size':456})
    _source(task)
    result.update(analyses=[task], analysis_steps=[dict(task_id=TASK, conversation_id=CID, revision=1,
        action='create', job_id=AID, artifact=task['artifact'], result={'sha256':'4'*64,'size':123})])
    return result


def analysis_business():
    return {'business_passed':True, 'requests':[{'turn_id':TID}], 'verified_results':['c'*64],
            'upload':{'asset_id':UID, 'sha256':'a'*64, 'phase':'verified', 'size':123,
                      'object_id':'d'*32, 'confirmed_parts':1, 'part_count':1}}


def analysis_receipts():
    return {'conversation_id':CID,'kind':'analysis',
            'turns':[{'id':TID,'conversation_id':CID,'status':'completed'}],
            'jobs':[{'id':JID,'conversation_id':CID,'turn_id':TID,'kind':'reference_analyze','phase':'done','status':'completed'}],
            'analyses':[{'conversation_id':CID,'task_id':TASK,'asset_id':UID,'original_store':'bos','source_hash':'a'*64,
                         'original_id':'d'*32,'original_bytes':'123','original_etag':'tag',
                         'revision':1,'artifact_revision':1,'current_job_id':JID,'artifact_hash':'b'*64}],
            'analysis_steps':[{'conversation_id':CID,'task_id':TASK,'job_task':TASK,'job_id':JID,'action':'create',
                   'job_action':'create','revision':1,'job_revision':'1','result_hash':'c'*64,'artifact_hash':'b'*64,
                   'source_hash':'a'*64,'outcome':'completed','slots':{'0':'f'*64},'prepared':1}],
            'models':[{'conversation_id':CID,'request_key':MID,'call_key':'f'*64,'job_id':JID,
                       'kind':'reference_analysis','state':'completed','received':1}]}


class WorkflowContracts(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.paths = {role: self.root / (role + '.log') for role in ('api', 'dsh', 'media', 'gateway')}
        for path in self.paths.values():
            path.write_text('previous bytes\n')
        self.capture = WorkflowCapture(list(self.paths.items()), self.root / 'process', 'live_v6_storyboard', emit_stdout=False)
        self.addCleanup(lambda: self.capture.capture.finish() if not self.capture.finished else None)
        self.capture.preflight()
        self.receipts = storyboard_receipts()
        self.business = {'business_passed': True}
        def call(name, identity):
            return [{'event': 'mcp.' + suffix, 'operation': name, 'call_id': identity,
                     'conversation_id': CID, 'turn_id': TID, 'outcome': outcome}
                    for suffix, outcome in (('start', 'started'), ('end', 'completed'))]
        self.events = {'api': [{'event': 'http.server.end', 'status': 202, 'conversation_id': CID}],
            'dsh': [{'event': 'turn.start', 'conversation_id': CID, 'turn_id': TID},
                    *call('director_storyboard_a2a', 'actual-call'),
                    {'event': 'director.model_result', 'conversation_id': CID, 'turn_id': TID,
                     'call_id': 'actual-call', 'model_request_id': MID, 'status': 'completed'},
                    *call('plan_init', 'plan-call'),
                    {'event': 'turn.end', 'conversation_id': CID, 'turn_id': TID}], 'media': [], 'gateway': []}

    def finish(self):
        for role, events in self.events.items():
            with self.paths[role].open('a') as stream:
                for event in events:
                    stream.write(json.dumps(event) + '\n')
        return self.capture.finish(self.receipts, self.business)

    def writer_fixture(self):
        self.capture.selector = 'live_v6_writer'
        self.receipts['kind'] = 'writer'
        task = self.receipts.pop('tasks')[0]
        task.update(artifact_version=1, content_hash='a'*64, confirmed_artifact_version=0,
                    confirmed_hash=None, confirmation_gate_id=None)
        self.receipts.update(writers=[task], writer_models=self.receipts.pop('models'),
                             writer_operations=self.receipts.pop('operations'), plans=[])
        self.receipts['writer_operations'][0].update(artifact_version=1)
        self.business.update(drafts=[{'id':GID, 'script_task_id':TASK, 'script_revision':1,
            'script_version':1, 'script_hash':'a'*64}], requests=[{'turn_id':TID}])
        events = self.events['dsh']
        for row in events:
            if row.get('operation'):
                row['operation'] = 'script_writer_a2a' if row['call_id'] == 'actual-call' else 'ask_user'
        events[2], events[3] = events[3], events[2]
        events[2]['event'] = 'script_writer.request_result'
        events.insert(3, {**events[2], 'event':'script_writer.published', 'task_id':TASK, 'revision':1,
                          'result_revision':1, 'operation':'create', 'result_category':'script'})

    def test_analysis_dispatch_allows_only_original_media_call_with_matching_receipts(self):
        self.capture.selector = 'live_v6_analysis'
        self.receipts = analysis_receipts()
        self.business = analysis_business()
        events = self.events['dsh']
        events[1]['operation'] = events[2]['operation'] = 'video_analysis_a2a'
        events[2:6] = [{'event':'job.enqueued','conversation_id':CID,'turn_id':TID,
                        'job_id':JID, 'call_id':'actual-call'}, events[2]]
        self.events['media'] = [{'event':event, 'conversation_id':CID,'turn_id':TID,'job_id':JID}
                                for event in ('job.start','job.end')]
        self.events['media'][1:1] = [{'event':event,'conversation_id':CID,'turn_id':TID,'job_id':JID,
                                    'operation':'reference-analyze','exit_code':0}
                                   for event in ('cli.start','cli.end') * 2]
        report, _ = self.finish()
        self.assertEqual(report['status'], 'passed', report)
        self.assertEqual(report['task_call_bindings'][0]['job_id'], JID)
        self.receipts['analysis_steps'][0]['slots'] = {'0':'wrong'}
        self.assertIn('missing_bound_analysis_model_receipts', inspect_receipts(self.receipts,self.business)[1])

    def test_query_cannot_replace_archive_and_refinement_must_match_exact_window(self):
        r, b = analysis_receipts(), analysis_business()
        r['kind'] = 'analysis_query'
        r['jobs'].append({**r['jobs'][0], 'id':AID, 'turn_id':GROUP})
        r['turns'].append({**r['turns'][0], 'id':GROUP})
        r['models'].append({**r['models'][0], 'job_id':AID, 'request_key':GID})
        r['analyses'][0].update(revision=2, current_job_id=AID)
        step = {**r['analysis_steps'][0], 'revision':2, 'job_revision':'2', 'job_id':AID, 'action':'query',
                'job_action':'query', 'result_hash':'d'*64, 'prepared':0, 'parent_hash':'b'*64}
        r['analysis_steps'].append(step)
        b['requests'].append({'turn_id':GROUP})
        b['verified_results'].append('d'*64)
        self.assertEqual(inspect_receipts(r,b), (set(),set()))
        step.update(artifact_hash='e'*64)
        self.assertIn('wrong_analysis_parent_or_replaced_archive', inspect_receipts(r,b)[0])
        r['kind'] = 'analysis_refine'
        r['analyses'][0].update(artifact_revision=2,artifact_hash='e'*64)
        step.update(action='refine',job_action='refine',prepared=1,start_sec='2.0',end_sec='6')
        self.assertEqual(inspect_receipts(r,b), (set(),set()))
        step['start_sec'] = '0'
        self.assertIn('unexpected_original_time_window', inspect_receipts(r,b)[0])

    def test_analysis_fixture_and_original_timeline(self):
        from live_analysis_workflow import clip, verify_object
        body = clip(self.root)
        result = subprocess.run(['ffmpeg','-loglevel','error','-i','pipe:0','-vf',
            'fps=1,crop=2:2:160:180,format=rgb24','-threads','1','-f','rawvideo','pipe:1'],
            input=body, capture_output=True, timeout=10, check=True)
        self.assertEqual(len(result.stdout), 8*12)
        for second in range(8):
            r,g,b = result.stdout[second*12:second*12+3]
            self.assertGreater(r, 225)
            self.assertEqual(g < 30 and b < 30, second < 4)
        step={'action':'refine','task_id':TASK,'job_id':JID,'revision':2}
        obj={'analysis_task_id':TASK,'analysis_revision':2,'analysis_job_id':JID,'shots':[{}],
             'analyzed_window':[2,6], 'observed_shots':[
                 {'start_sec':2,'end_sec':4,'action':'左侧红方块'},
                 {'start_sec':4,'end_sec':6,'action':'右边蓝方块'}]}
        verify_object(step,'artifact',obj)
        obj['observed_shots'][0]['start_sec']=0
        with self.assertRaises(AssertionError):
            verify_object(step,'artifact',obj)

    def test_script_only_original_publication_is_required(self):
        self.writer_fixture()
        report, _ = self.finish()
        self.assertEqual(report['status'], 'passed', report)
        self.assertEqual(report['task_call_bindings'][0]['call_id'], 'actual-call')
        self.receipts['plans'] = [{'conversation_id':CID, 'run_id':'wrong'}]
        self.assertIn('unexpected_script_only_plan', inspect_receipts(self.receipts, self.business)[0])

    def test_script_wrong_published_version_does_not_pass(self):
        self.writer_fixture()
        self.events['dsh'][3]['result_revision'] = 2
        report, _ = self.finish()
        self.assertNotEqual(report['status'], 'passed')
        self.assertIn('missing_exact_writer_publication', report['reasons'])

    def test_to_video_sql_and_compiled_lineage_must_match_the_confirmed_draft(self):
        self.writer_fixture()
        r, b = self.receipts, self.business
        r.update(kind='writer_storyboard')
        r['turns'].extend({'conversation_id':CID, 'id':tid, 'status':'completed'} for tid in (JID, AID))
        b['requests'].extend([{'turn_id':JID}, {'turn_id':AID}])
        b['drafts'].append({'id':GROUP,'script_task_id':TASK,'script_hash':'b'*64,
                            'script_version':2,'script_revision':2})
        b.update(lineage={'conversation_id':CID, 'content_sha256':'b'*64, 'script_version':2, 'script_task_id':TASK},
                 run_id='plan-1', state_sha256='c'*64)
        r['writers'][0].update(content_hash='b'*64, confirmed_hash='b'*64, confirmation_gate_id=GROUP,
                               revision=2, artifact_version=2, confirmed_artifact_version=2)
        r['writer_operations'].append({**r['writer_operations'][0], 'input_id':JID, 'action':'to_video',
            'revision':2, 'artifact_version':2, 'side_effect_state':'none', 'model_request_id':None})
        r['plans'] = [{'conversation_id':CID, 'run_id':'plan-1', 'confirmed_hash':None}]
        board = storyboard_receipts()
        r.update(tasks=board['tasks'], operations=board['operations'], models=board['models'])
        r['tasks'][0].update(task_id='3'*32)
        r['operations'][0].update(task_id='3'*32, input_id=AID, model_request_id='4'*32)
        r['models'][0].update(input_id=AID, request_id='4'*32)
        self.assertEqual(inspect_receipts(r,b), (set(),set()))
        b['lineage']['script_version'] = 1
        self.assertIn('unconfirmed_or_wrong_writer_handoff', inspect_receipts(r,b)[0])
        r['writer_operations'][1]['model_request_id'] = MID
        self.assertIn('writer_original_operation_mismatch', inspect_receipts(r,b)[0])

    def test_revision_cannot_change_second_line_or_speaker(self):
        from live_writer_workflow import verify_revision
        before = {'scenes':[{'dialogue_lines':[{'line_id':'l1','text':'好','slot_id':'A','emotion':'calm'},
                                               {'line_id':'l2','text':'再见','slot_id':'B'}]}]}
        after = deepcopy(before)
        lines = after['scenes'][0]['dialogue_lines']
        lines[0].pop('emotion')
        lines[0]['text'] = '好啊'
        self.assertEqual(verify_revision(before, after), 'l1')
        for row, key, value in [(lines[1], 'text', '误改'), (lines[0], 'slot_id', 'B')]:
            old, row[key] = row[key], value
            with self.assertRaisesRegex(AssertionError, 'Unrequested'):
                verify_revision(before, after)
            row[key] = old

    def test_original_task_revision_binds_actual_model_and_mcp_call(self):
        report, claim = self.finish()
        self.assertEqual(report['status'], 'passed', report)
        self.assertEqual(report['task_call_bindings'][0]['call_id'], 'actual-call')
        self.assertEqual(report['task_call_bindings'][0]['revision'], 1)
        self.assertEqual(claim['tool_routing']['mode'], 'agent')
        self.assertEqual(report['service_observation_counts']['media'], 0)
        self.assertNotIn('reply_coverage', report)

    def test_owned_progress_is_allowed_without_authorizing_an_unknown_route(self):
        self.events['dsh'].extend({'event': 'mcp.' + suffix, 'operation': 'report_progress',
            'call_id': 'owned-progress', 'conversation_id': CID, 'turn_id': TID, 'outcome': outcome}
            for suffix, outcome in (('start', 'started'), ('end', 'completed')))
        report, claim = self.finish()
        self.assertEqual(report['status'], 'passed', report)
        self.assertIn('report_progress', {row['name'] for row in claim['tool_routing']['calls']})

    def test_outer_collector_independently_reads_service_bytes_and_assertions(self):
        from scripts.real_machine_acceptance import FileLogCapture, ProcessCollector, evaluate_collected
        from v6_workflow_acceptance import POLICY, runner_claim
        outer = ProcessCollector()
        files = FileLogCapture(list(self.paths.values()), outer)
        report, claim = self.finish()
        files.finish()
        outer.add_source('process_output', 'process_output')
        outer.feed('process_output', (self.root / 'process/assertions.ndjson').read_bytes())
        outer.finish_source('process_output')
        review = evaluate_collected({'selector':'live_v6_storyboard','acceptance_policy':POLICY}, runner_claim(claim), outer.report())
        self.assertEqual(review['status'], 'passed', review)
        collection = json.loads((self.root / 'process/collection.json').read_text())
        self.assertEqual([r['sha256'] for r in collection['sources'][:4]], [r['sha256'] for r in outer.report()['sources'][:4]])

    def test_final_success_without_original_model_call_cannot_pass(self):
        self.events['dsh'][3]['call_id'] = 'other-call'
        report, _ = self.finish()
        self.assertEqual(report['status'], 'needs_review')
        self.assertIn('missing_task_revision_model_call_binding', report['reasons'])

    def test_foreign_turn_even_matching_conversation_fails(self):
        self.events['dsh'][2]['turn_id'] = 'f' * 32
        report, _ = self.finish()
        self.assertEqual(report['status'], 'failed')

    def test_unknown_original_model_and_error_are_not_erased(self):
        self.receipts['models'][0]['state'] = 'unknown'
        self.events['dsh'].append({'event': 'storyboard.request_failed', 'conversation_id': CID,
            'model_request_id': MID, 'error_code': 'model_timeout', 'error_phase': 'model_request'})
        report, claim = self.finish()
        self.assertEqual(report['status'], 'failed')
        self.assertGreater(report['observed_errors'], 0)
        self.assertIsNone(claim['tool_routing']['checks']['no_duplicate_side_effects']['passed'])

    def test_unscoped_http_error_keeps_review_without_masking_process_failure(self):
        from scripts import real_machine_acceptance as audit
        from run_real_v6_workflows import workflow_verdict
        from v6_workflow_acceptance import POLICY

        self.events['api'].append({'event': 'http.server.end', 'status': 401, 'request_id': 'other'})
        review, claim = self.finish()
        self.assertEqual(review['status'], 'needs_review')
        business = dict(self.business, passed=False)
        receipt, code = workflow_verdict(business, review, claim)
        self.assertEqual(code, audit.REVIEW_REQUIRED_EXIT)
        self.assertNotIn('process_verdict', claim)
        self.assertEqual(workflow_verdict(dict(business, business_passed=False), review, claim)[1], 1)
        self.assertEqual(workflow_verdict(business, dict(review, status='failed'), claim)[1], 1)
        self.assertEqual(workflow_verdict(dict(business, passed=True), dict(review, status='passed'), claim)[1], 0)

        case = dict(selector=self.capture.selector, acceptance_policy=POLICY,
                    suite_command='tests/run_real_v6_workflows.py')
        collector = audit.ProcessCollector()
        collector.add_source('process_output')
        collector.finish_source('process_output')
        collection = collector.report()
        collection.update(process_exit_code=code, process_timed_out=False,
                          case_scopes={case['selector']: claim['identities']})
        for source in self.capture.collector.report()['sources']:
            if source['source_id'].startswith('service_log_'):
                collection['sources'].append(source)
        collection['observations'] = list(self.capture.collector.observations)
        def check(data, proof=receipt, single=True, definition=case):
            return audit.evaluate_collected(definition, proof, data, single_selector=single)['status']
        self.assertEqual(check(collection), 'needs_review')
        self.assertEqual(check(collection, claim), 'failed')
        self.assertEqual(check(collection, dict(receipt, business_passed=False)), 'failed')
        self.assertEqual(check(dict(collection, process_exit_code=0)), 'needs_review')
        self.assertEqual(check(collection, single=False), 'failed')
        self.assertEqual(check(collection, definition=dict(case, suite_command='other.py')), 'failed')
        for override in ({'process_exit_code': 1}, {'process_exit_code': -9}, {'process_timed_out': True},
                         {'case_scopes': {}}, {'missing': ['log_gap']}, {'observations': []}):
            self.assertEqual(check(dict(collection, **override)), 'failed', override)
        owned = deepcopy(collection)
        failure = next(o for o in owned['observations'] if o['signals'])
        failure['identities']['conversation_id'] = CID
        self.assertEqual(check(owned), 'failed')

    def test_wrong_tool_route_and_unscoped_error_are_reviewable(self):
        self.events['dsh'][4]['operation'] = 'run_sandbox_task'
        self.events['dsh'][5]['operation'] = 'run_sandbox_task'
        self.events['gateway'].append({'event': 'upstream.failed', 'error_code': 'unknown_gateway_error'})
        report, _ = self.finish()
        self.assertIn('unexpected_tool_route', report['reasons'])
        self.assertIn('unattributed_process_errors', report['reasons'])

    def test_missing_role_rejected_before_network(self):
        with tempfile.TemporaryDirectory() as directory:
            capture = WorkflowCapture(list(self.paths.items())[:3], Path(directory) / 'process', 'live_v6_reference', emit_stdout=False)
            with self.assertRaisesRegex(RuntimeError, 'gateway'):
                capture.preflight()

    def test_reference_exact_selection_and_wrong_version(self):
        receipts = reference_receipts()
        business = reference_business(receipts)
        self.assertEqual(inspect_receipts(receipts, business), (set(), set()))
        business['selection']['revision'] = 2
        self.assertIn('selected_reference_identity_mismatch', inspect_receipts(receipts, business)[0])

    def test_reference_foreign_receipt_and_unselected_analysis_fail(self):
        receipts = reference_receipts()
        business = reference_business(receipts)
        receipts['jobs'][1]['ref_id'] = 'not_selected'
        receipts['selected'][0]['conversation_id'] = 'f' * 32
        issues, _ = inspect_receipts(receipts, business)
        self.assertIn('selected_reference_identity_mismatch', issues)
        self.assertIn('foreign_receipt_selected', issues)

    def test_reference_actual_dispatch_calls_and_original_jobs(self):
        self.receipts = reference_receipts()
        self.business = reference_business(self.receipts)
        self.events['dsh'] = [{'event': 'turn.start', 'conversation_id': CID, 'turn_id': TID}]
        for name, jid in (('reference_discover', JID), ('ask_user', None), ('reference_analyze', AID)):
            base = {'conversation_id': CID, 'turn_id': TID, 'call_id': name + '-original', 'operation': name}
            self.events['dsh'].append({**base, 'event': 'mcp.start', 'outcome': 'started'})
            if jid:
                self.events['dsh'].append({**base, 'event': 'job.enqueued', 'job_id': jid})
            self.events['dsh'].append({**base, 'event': 'mcp.end', 'outcome': 'completed'})
        self.events['dsh'].append({'event':'turn.end','conversation_id':CID,'turn_id':TID})
        self.events['media'] = [{'event':'job.' + suffix,'conversation_id':CID,'turn_id':TID,'job_id':jid}
                               for jid in (JID,AID) for suffix in ('start','end')]
        for jid, operation, count in [(AID,'reference-analyze',2), (JID,'reference-discover',1)]:
            index = 3 if jid == AID else 1
            self.events['media'][index:index] = [
                {'event':event,'conversation_id':CID,'turn_id':TID,'job_id':jid,'operation':operation,'exit_code':0}
                for event in ('cli.start','cli.end') * count]
        report, _ = self.finish()
        self.assertEqual(report['status'], 'passed', report)

    def test_interrupted_post_has_durable_original_identity_and_no_retry(self):
        flow = Workflow('reference', self.root / 'interrupted', 'http://127.0.0.1:1', 60)
        class InterruptedTransport:
            attempts = 0
            def open(self, request, timeout):
                self.attempts += 1
                raise TimeoutError('Controlled offline transport fixture')
        transport = InterruptedTransport()
        flow.opener = transport
        with self.assertRaises(TimeoutError):
            flow.submit('/api/conversations/' + CID + '/messages', {'text':'fixed acceptance input'})
        self.assertEqual(transport.attempts, 1)
        durable = json.loads((self.root / 'interrupted/report.json').read_text())
        original = durable['requests'][0]['request_id']
        body = json.loads((self.root / ('interrupted/' + original + '.request.json')).read_text())
        self.assertEqual(body['body']['request_id'], original)
        self.assertNotIn('turn_id', durable['requests'][0])
        self.assertFalse(durable['passed'])

    def test_output_is_exclusive_and_private_before_submission(self):
        flow = Workflow('storyboard', self.root / 'run', 'http://127.0.0.1:1', 60)
        self.assertEqual(flow.report['requests'], [])
        self.assertEqual((self.root / 'run/report.json').stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            Workflow('storyboard', self.root / 'run', 'http://127.0.0.1:1', 60)
        self.assertFalse(flow.report['business_passed'])

    def test_default_preflight_does_not_create_output_or_call_api(self):
        result = subprocess.run([sys.executable, 'tests/run_real_v6_workflows.py', '--case', 'reference',
            '--output', str(self.root / 'unused'), '--api', 'http://127.0.0.1:1'], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['network_calls'], 0)
        self.assertFalse((self.root / 'unused').exists())




# This class creates/drops only RealMySQL's random xiaobai_claim_check_* DB.
from check_real_machine_expansion import RealMySQL


class WorkflowReceiptSQL(RealMySQL):
    def seed(self, kind):
        from shared import db
        uid, cid, tid, _ = self.conversation()
        self.raw_turn(uid, cid, tid)
        task, mid, jid, aid, group, gate = [db.ident() for _ in range(6)]
        with db.tx() as cur:
            if kind == 'analysis':
                source = db.encode({'asset_id':UID,'object_ref':{'storage':'bos','object_id':'d'*32,
                                                                    'size':123,'etag':'tag'}})
                observed = {'object_ref':{'sha256':'a'*64}}
                payload = db.encode({'_analysis':{'task_id':task,'revision':1,'action':'create','observed_source':observed,
                                                  'slots':{'0':'f'*64},'prepared':{'metadata':{}}}})
                artifact = db.encode({'sha256':'b'*64})
                cur.execute("INSERT INTO video_analysis_tasks(task_id,conversation_id,owner_id,revision,current_job_id,"
                            "source,observed_source,effective_settings,artifact_revision,artifact_ref,model_budget,revision_limit)"
                            " VALUES(%s,%s,%s,1,%s,%s,%s,'{}',1,%s,4,3)",
                            (task,cid,uid,jid,source,db.encode(observed),artifact))
                cur.execute("INSERT INTO video_analysis_operations(task_id,revision,conversation_id,job_id,action,"
                            "artifact_ref,result_ref) VALUES(%s,1,%s,%s,'create',%s,%s)",
                            (task,cid,jid,artifact,db.encode({'sha256':'c'*64})))
                cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,"
                            "status,phase,result) VALUES(%s,%s,%s,%s,'','reference_analyze',%s,%s,'completed','done',%s)",
                            (jid,cid,uid,tid,jid,payload,db.encode({'a2a_state':'completed'})))
                cur.execute("INSERT INTO discovery_model_attempts(conversation_id,job_id,call_key,request_key,kind,state,"
                            "output_budget,response) VALUES(%s,%s,%s,%s,'reference_analysis','completed',1,'{}')",
                            (cid,jid,'f'*64,mid))
            elif kind == 'writer':
                cur.execute("INSERT INTO scriptwriter_tasks(task_id,conversation_id,status,revision,artifact_version,"
                            "effective_settings,content_hash,request_count) VALUES(%s,%s,'completed',1,1,'{}',%s,1)",
                            (task, cid, 'a'*64))
                cur.execute("INSERT INTO scriptwriter_operations(task_id,revision,conversation_id,input_id,lease_token,call_key,"
                            "action,state,side_effect_state,model_request_id,input_ref,artifact_version) "
                            "VALUES(%s,1,%s,%s,%s,%s,'create','completed','completed',%s,'{}',1)",
                            (task, cid, tid, db.ident(), '0'*64, mid))
                cur.execute("INSERT INTO director_model_requests(request_id,conversation_id,input_id,lease_token,request_hash,"
                            "state,unconfirmed_until) VALUES(%s,%s,%s,%s,%s,'completed',NOW(6))",
                            (mid, cid, tid, db.ident(), '0'*64))
            elif kind == 'storyboard':
                cur.execute("INSERT INTO storyboard_tasks(task_id,conversation_id,status,revision,request_count) "
                            "VALUES(%s,%s,'completed',1,1)", (task, cid))
                cur.execute("INSERT INTO storyboard_operations(task_id,revision,conversation_id,input_id,lease_token,call_key,"
                            "action,state,side_effect_state,model_request_id,input_ref) "
                            "VALUES(%s,1,%s,%s,%s,%s,'create','completed','completed',%s,'{}')",
                            (task, cid, tid, db.ident(), '0'*64, mid))
                cur.execute("INSERT INTO director_model_requests(request_id,conversation_id,input_id,lease_token,request_hash,"
                            "state,unconfirmed_until) VALUES(%s,%s,%s,%s,%s,'completed',NOW(6))",
                            (mid, cid, tid, db.ident(), '0'*64))
            else:
                frozen = reference_input(task)
                artifact = db.encode({'sha256':'3'*64,'size':456})
                cur.execute("INSERT INTO video_analysis_tasks(task_id,conversation_id,owner_id,revision,current_job_id,"
                            "source,observed_source,effective_settings,artifact_revision,artifact_ref,model_budget,revision_limit)"
                            " VALUES(%s,%s,%s,1,%s,%s,%s,'{}',1,%s,4,3)",
                            (task,cid,uid,aid,db.encode(frozen['source']),db.encode(frozen['observed_source']),artifact))
                cur.execute("INSERT INTO video_analysis_operations(task_id,revision,conversation_id,job_id,action,"
                            "artifact_ref,result_ref) VALUES(%s,1,%s,%s,'create',%s,%s)",
                            (task,cid,aid,artifact,db.encode({'sha256':'4'*64,'size':123})))
                for job, job_kind in ((jid, 'reference_discover'), (aid, 'reference_analyze')):
                    payload = {'ref_id':frozen['source']['ref_id'],'_analysis':frozen} if job == aid else {}
                    cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,result) "
                                "VALUES(%s,%s,%s,%s,'',%s,%s,%s,'completed','done',%s)",
                                (job,cid,uid,tid,job_kind,job,db.encode(payload),db.encode({'a2a_state':'completed'})))
                cur.execute("INSERT INTO reference_candidates(conversation_id,ref_id,discovery_job_id,discovery_turn_id,state,analysis_job_id) "
                            "VALUES(%s,'ref_bv_BV1000000001',%s,%s,'analyzed',%s)", (cid, jid, tid, aid))
                cur.execute("INSERT INTO research_selection_groups(group_id,conversation_id,discovery_job_id,discovery_turn_id,"
                            "modality,state,confirmation_gate_id,confirmation_revision) VALUES(%s,%s,%s,%s,'video','selected',%s,1)",
                            (group, cid, jid, tid, gate))
                cur.execute("INSERT INTO research_selection_candidates(conversation_id,group_id,ref_token,selected) "
                            "VALUES(%s,%s,'research_ref:ref_bv_BV1000000001',1)", (cid, group))
                cur.execute("INSERT INTO reference_analysis_dispatches(conversation_id,ref_id,group_id,confirmation_gate_id,"
                            "confirmation_revision,state,first_job_id) VALUES(%s,%s,%s,%s,1,'attempted',%s)",
                            (cid,frozen['source']['ref_id'],group,gate,aid))
                cur.execute("INSERT INTO discovery_model_attempts(conversation_id,job_id,call_key,request_key,kind,state,output_budget,response) "
                            "VALUES(%s,%s,%s,%s,'responses','completed',1,'{}')", (cid,jid,'7'*64,db.ident()))
                cur.execute("INSERT INTO discovery_model_attempts(conversation_id,job_id,call_key,request_key,kind,state,output_budget,response) "
                            "VALUES(%s,%s,%s,%s,'reference_analysis','completed',1,%s)",
                            (cid,aid,'f'*64,mid,db.encode({'shots':[{'title':'fixture'}]})))
        return uid, cid, tid, gate

    def test_actual_bounded_queries_and_explain_for_all_workflows(self):
        from contextlib import contextmanager
        import hashlib
        import os
        from unittest.mock import patch
        from shared import db
        from run_real_v6_workflows import owner_id
        original = db.connect
        queries = []
        class Cursor:
            def __init__(self, cursor): self.cursor = cursor
            def execute(self, query, args=()):
                queries.append((query, args))
                return self.cursor.execute(query, args)
            def __getattr__(self, name): return getattr(self.cursor, name)
            def __enter__(self): return self
            def __exit__(self, *args): self.cursor.close()
        class Connection:
            def __init__(self, connection): self.connection = connection
            def cursor(self): return Cursor(self.connection.cursor())
            def commit(self): return self.connection.commit()
            def rollback(self): return self.connection.rollback()
        @contextmanager
        def measured(*args, **kwargs):
            with original(*args, **kwargs) as connection:
                yield Connection(connection)
        uid, cid, tid, _ = self.conversation()
        with patch.object(db, 'connect', measured):
            empty = snapshot(cid, uid, 'design')
            self.assertFalse(any(empty[k] for k in ('providers','approvals','quotes','links','decisions','reviews','creative')))
        from types import SimpleNamespace
        from shared import objects
        from live_generation_workflow import artifact, job_for
        from shared.direct_takes import asset_id
        with tempfile.TemporaryDirectory() as folder, patch.object(objects,'DATA',Path(folder)), \
                patch.dict(os.environ, {'XIAOBAI_BOS_BUCKET':''}):
            flow = SimpleNamespace(cid=cid, kind='design', directory=Path(folder), report={'run_id':'fixture'})
            path = Path(folder)/'robot.png'
            subprocess.run(['ffmpeg','-v','error','-nostdin','-f','lavfi','-i','color=cyan:s=64x64',
                            '-frames:v','1','-threads','1',str(path)],timeout=10,check=True)
            ref = objects.ObjectStore.attachments().put(path)
            aid, jid = db.ident(), db.ident()
            with db.tx() as cur:
                cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,consumed_job_id,dedupe_key,"
                            "status,summary,scope) VALUES(%s,%s,'fixture','design',%s,%s,'consumed','test','{}')",
                            (aid,cid,jid,aid))
                cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) "
                            "VALUES(%s,%s,%s,'image/png',%s)", (asset_id(jid,'robot'),cid,asset_id(jid,'robot')+'-robot.png',db.encode(ref)))
            with patch.object(db,'connect',measured):
                self.assertEqual(job_for(flow,aid),jid)
                detail = artifact(flow,{'job_id':jid,'domain':'image','target':'robot'},'robot.png')
                self.assertEqual(detail['sha256'],ref['sha256'])
                self.assertTrue(detail['full_decode'])
            with self.assertRaisesRegex(ValueError,'delivered artifact'):
                artifact(flow,{'job_id':jid,'domain':'image','target':'robot'},'other.png')
        for kind in ('storyboard', 'reference', 'writer', 'analysis'):
            uid, cid, tid, gate = self.seed(kind)
            foreign, foreign_cid, _, _ = self.conversation()
            with patch.object(db, 'connect', measured):
                result = snapshot(cid, uid, kind)
                self.assertEqual(owner_id('expand-' + uid), uid)
            self.assertNotIn(foreign_cid, json.dumps(result))
            business = {'business_passed': True, 'selection': {'gate_id':gate,'revision':1,'ref_token':'research_ref:ref_bv_BV1000000001'}}
            if kind == 'analysis':
                business = analysis_business()
                business['requests'][0]['turn_id'] = tid
            if kind == 'writer':
                business.update(requests=[{'turn_id': tid}], drafts=[{'script_hash':'a'*64, 'script_version':1,
                    'script_revision':1, 'script_task_id':result['writers'][0]['task_id'], 'id':gate}])
            self.assertEqual(inspect_receipts(result, business, before_read=kind=='reference'), (set(), set()))
            with self.assertRaisesRegex(ValueError, 'Owned conversation'):
                snapshot(cid, foreign, kind)
        plans = []
        with original() as connection, connection.cursor() as cur:
            for query, args in queries:
                if not query.startswith('SELECT '):
                    continue
                cur.execute('EXPLAIN ' + query, args)
                plan = list(cur.fetchall())
                self.assertTrue(all(row['type'] in ('const', 'ref', 'range', 'eq_ref') for row in plan), plan)
                self.assertTrue(all(row['key'] for row in plan), plan)
                plans.append({'query_sha256':hashlib.sha256(query.encode()).hexdigest(), 'query':query,
                              'plan':[{k:r[k] for k in ('table','type','key','rows','Extra')} for r in plan]})
            connection.rollback()
        root = Path(os.environ.get('XIAOBAI_DATA', '.data/source-migration')) / 'v6-live-workflows-local'
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_save(root / 'sql-plans.json', {'scope':'isolated_actual_mysql_no_cloud', 'plans':plans})
        self.assertEqual(len(plans), 51)

    def test_overflow_sentinel_rejects_without_mutating_business_rows(self):
        from shared import db
        uid, cid, _, _ = self.seed('storyboard')
        for _ in range(16):
            self.raw_turn(uid, cid, db.ident())
        with self.assertRaisesRegex(ValueError, 'turns'):
            snapshot(cid, uid, 'storyboard')
        with db.tx() as cur:
            cur.execute('SELECT id FROM turns WHERE conversation_id=%s LIMIT 18', (cid,))
            self.assertEqual(len(cur.fetchall()), 17)


if __name__ == '__main__':
    unittest.main(verbosity=2)

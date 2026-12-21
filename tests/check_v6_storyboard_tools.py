"""Real MySQL, owner-isolated CLI and object files; model transport is explicitly injected."""
import json
from unittest.mock import patch
import unittest

import check_real_machine_expansion as lab
import check_source_plan_tools as fixtures
from shared import db, director_model_requests as ledger, library_paths
from shared.errors import Cancelled, OperationError
from v6_process_hooks import storyboard_success


class StoryboardTools(lab.RealMySQL):
    def setUp(self):
        fixtures.SourcePlanTools.setUp(self)
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET director_turn_id=%s WHERE id=%s', (self.tid, self.cid))
        owned = patch('storyboard.ObjectStore.attachments', return_value=self.store)
        owned.start(); self.addCleanup(owned.stop)
        settings = patch('storyboard.transport.settings', return_value=('test-storyboard', None, 'injected'))
        settings.start(); self.addCleanup(settings.stop)

    tool = fixtures.SourcePlanTools.tool
    workspace = fixtures.SourcePlanTools.workspace

    def response(self, *, action='进门后抬头'):
        return {'a2a_state': 'completed', 'artifact': {
            'staging_bible': {'setting': '固定教室', 'layout_axes': '窗在画左'},
            'script_doc': {'title': '教室短片', 'concept_direction': '清晨进入教室', 'highlights': ['空间稳定']},
            'script_shots': [{'shot_id': 'shot_01', 'duration_sec': 5, 'visual_action': action,
                              'blocking': '桌前站立', 'beats': [{'t': '0-5s', 'action': action}]}]}}

    def model(self, response, *, output_progress=False):
        def complete(messages, *, request_id, configuration, check, observation, progress=None):
            if check:
                check()
            if output_progress:
                self.assertTrue(callable(progress))
                progress(128)
            ledger.finish(request_id, 'completed')
            observation.update(side_effect_state='completed')
            return json.dumps(response, ensure_ascii=False)
        return patch('storyboard.transport.complete', side_effect=complete)

    @storyboard_success(operations=('director_storyboard_a2a','director_storyboard_a2a','plan_init'),
                        requests=2,injection_point='segment_revision_during_compile')
    def test_segment_revision_changed_during_compilation_cannot_publish(self):
        with library_paths.bound(self.folder / 'templates'), self.model(self.response()) as model:
            first = self.tool('initial-board').call('director_storyboard_a2a',
                {'action':'create','brief':'老师走进教室'})
            before = self.workspace()
            plan = self.tool('compile-segment')
            original = plan.wrapped.cli
            def concurrent_revision(command, *args, **kwargs):
                result = original(command,*args,**kwargs)
                if command[0] == 'plan-init':
                    changed = self.tool('concurrent-revision').call('director_storyboard_a2a',
                        {'action':'revise','task_id':first['task_id'],'expected_revision':first['revision'],
                         'message':'替换原分镜'})
                    self.assertEqual(changed['revision'],first['revision']+1)
                return result
            with patch.object(plan.wrapped,'cli',side_effect=concurrent_revision):
                with self.assertRaisesRegex(ValueError,'版本已变化'):
                    plan.call('plan_init',{'topic':'教室','segments':[{
                        'storyboard_task_id':first['task_id'],'storyboard_revision':first['revision']}]})
            self.assertEqual(self.workspace(),before)
            self.assertEqual(model.call_count,2)
            self.assertFalse(list(plan.root.glob('segment-storyboards-*')))

    @storyboard_success(operations=('director_storyboard_a2a','plan_init','plan_init'), requests=1)
    def test_segment_storyboard_rebases_exact_revision_and_replays_without_new_request(self):
        with library_paths.bound(self.folder / 'templates'), self.model(self.response()) as model:
            result = self.tool('create-segment').call('director_storyboard_a2a',
                {'action':'create','brief':'清晨进入教室','context':{'topic':'清晨'}})
            ref = {'storyboard_task_id':result['task_id'],'storyboard_revision':result['revision']}
            args = {'topic':'教室','segments':[dict(ref,topic='第一节课'),dict(ref,topic='第二节课')]}
            plan = self.tool('segments').call('plan_init',args)
            self.assertEqual(plan,self.tool('repeat-segments').call('plan_init',args))
            rid = plan.get('run_id') or plan['view']['run_id']
            restored = self.folder / 'verified'
            self.store.hydrate(self.workspace(),restored,portable=True)
            state = json.loads((restored / 'runs' / rid / 'run_state.json').read_text())
            self.assertEqual(model.call_count,1)
            self.assertEqual([s['shot_id'] for s in state['video_shots']],['seg1_shot_01','seg2_shot_01'])
            self.assertEqual([r['shot_id'] for r in state['script_output']],['seg1_shot_01','seg2_shot_01'])
            self.assertEqual(state['script_stage']['status'],'completed')
            for segment in state['segments']:
                self.assertEqual({key:segment[key] for key in ref},ref)
            for shot in state['video_shots']:
                self.assertEqual(shot['blocking'],'桌前站立')
                self.assertEqual(shot['beats'][0]['action'],'进门后抬头')

    @storyboard_success(operations=('director_storyboard_a2a','director_storyboard_a2a','plan_init'), requests=1)
    def test_create_replay_and_direct_injection_preserve_exact_artifact(self):
        args = {'action': 'create', 'brief': '清晨进入教室', 'context': {'topic': '清晨'}}
        with library_paths.bound(self.folder / 'templates'), self.model(self.response(), output_progress=True) as model:
            result = self.tool('create').call('director_storyboard_a2a', args)
            repeated = self.tool('repeat').call('director_storyboard_a2a', args)
            self.assertEqual(repeated, result)
            self.assertEqual(model.call_count, 1)
            with db.tx() as cur:
                cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s "
                            "AND kind='turn.progress' ORDER BY seq LIMIT 16", (self.cid,))
                events = [db.decode(row['payload']) for row in cur.fetchall()]
            events = [row for row in events if row.get('stage') == 'storyboard_responding']
            self.assertEqual(len(events), 1)
            self.assertEqual((events[0]['child_task_id'], events[0]['child_revision'], events[0]['output_bytes']),
                             (result['task_id'], result['revision'], 128))
            self.assertNotIn('content', events[0])
            self.assertNotIn('artifact', result)
            plan = self.tool('inject').call('plan_init', {'blueprint': 'free_create', 'topic': '教室',
                'storyboard_task_id': result['task_id'], 'storyboard_revision': result['revision']})
            rid = plan.get('run_id') or plan['view']['run_id']
            restored = self.folder / 'verified'
            self.store.hydrate(self.workspace(), restored, portable=True)
            state = json.loads((restored / 'runs' / rid / 'run_state.json').read_text())
            self.assertEqual(state['staging_bible']['setting'], '固定教室')
            self.assertEqual((state['storyboard_task_id'],state['storyboard_revision']),
                             (result['task_id'],result['revision']))
            shot = state['video_shots'][0]
            self.assertEqual(shot['blocking'], '桌前站立')
            self.assertEqual(shot['beats'][0]['action'], '进门后抬头')
            with db.tx() as cur:
                cur.execute('SELECT state FROM director_model_requests WHERE input_id=%s', (self.tid,))
                self.assertEqual(cur.fetchall(), [{'state': 'completed'}])

    @storyboard_success(operations=('director_storyboard_a2a','plan_init','director_storyboard_a2a','plan_patch','plan_patch'), requests=2)
    def test_complete_revision_replaces_shot_set_and_replays_without_second_archive(self):
        first=self.response()
        first['artifact']['script_shots'].append({**first['artifact']['script_shots'][0],
                                                'shot_id':'shot_02','visual_action':'走到窗边'})
        with library_paths.bound(self.folder / 'templates'):
            with self.model(first):
                task=self.tool('revision-create').call('director_storyboard_a2a',
                    {'action':'create','brief':'整批分镜修改'})
            plan=self.tool('revision-init').call('plan_init',{'blueprint':'free_create','topic':'教室',
                'storyboard_task_id':task['task_id'],'storyboard_revision':task['revision']})
            rid=plan.get('run_id') or plan['view']['run_id']
            revised=self.response(action='先走到窗前再转身')
            revised['artifact']['script_shots']=[
                {**revised['artifact']['script_shots'][0],'shot_id':sid} for sid in ('shot_03','shot_01','shot_04')]
            with self.model(revised):
                task=self.tool('revision-model').call('director_storyboard_a2a',{'action':'revise',
                    'task_id':task['task_id'],'expected_revision':task['revision'],'message':'替换为三个镜头'})
            args={'run_id':rid,'stage':'script','payload':{},'storyboard_task_id':task['task_id'],
                  'storyboard_revision':task['revision']}
            result=self.tool('revision-apply').call('plan_patch',args)
            published=self.workspace()
            self.assertEqual(self.tool('revision-replay').call('plan_patch',args),result)
            self.assertEqual(self.workspace(),published)
            restored=self.folder/'revised'
            self.store.hydrate(published,restored,portable=True)
            state=json.loads((restored/'runs'/rid/'run_state.json').read_text())
            self.assertEqual([s['shot_id'] for s in state['video_shots']],['shot_03','shot_01','shot_04'])
            self.assertEqual(state['storyboard_history']['count'],1)
            history=list((restored/'runs'/rid/'history'/'storyboard').iterdir())
            self.assertEqual(len(history),1)
            archived=json.loads(history[0].read_text())
            self.assertEqual([s['shot_id'] for s in archived['video_shots']],['shot_01','shot_02'])
            with db.tx() as cur:
                cur.execute('SELECT plan_version FROM creative_plans WHERE conversation_id=%s AND run_id=%s',
                            (self.cid,rid))
                self.assertEqual(cur.fetchone()['plan_version'],state['plan_version'])

    @storyboard_success(operations=('director_storyboard_a2a','director_storyboard_a2a','plan_init'), requests=2, injection_point='stale_storyboard_revision')
    def test_clarification_then_reply_and_revision_reject_stale_injection(self):
        with library_paths.bound(self.folder / 'templates'):
            with self.model({'a2a_state': 'input-required', 'questions': ['角色当老师还是学生？']}):
                first = self.tool('question').call('director_storyboard_a2a', {'action': 'create', 'brief': '校园片'})
            self.assertEqual(first['a2a_state'], 'input-required')
            with self.model(self.response()):
                second = self.tool('reply').call('director_storyboard_a2a', {'action': 'reply',
                    'task_id': first['task_id'], 'expected_revision': first['revision'], 'message': '老师'})
            self.assertEqual(second['revision'], 2)
            before = self.workspace()
            with self.assertRaisesRegex(ValueError, '分镜修订已变化'):
                self.tool('stale').call('plan_init', {'blueprint': 'free_create', 'topic': '校园片',
                    'storyboard_task_id': first['task_id'], 'storyboard_revision': first['revision']})
            self.assertEqual(self.workspace(), before)

    @storyboard_success(operations=('director_storyboard_a2a',)*3,requests=1,injection_point='invalid_storyboard_protocol',operation_states=('failed',))
    def test_completed_model_with_invalid_json_is_not_replayed(self):
        args = {'action': 'create', 'brief': '错误输出保留原请求'}
        with self.model({'wrong_protocol': True}) as model:
            with self.assertRaises(OperationError) as error:
                self.tool('invalid').call('director_storyboard_a2a', args)
            self.assertEqual(error.exception.failure.code, 'storyboard_response_invalid')
            self.assertEqual(error.exception.failure.phase, 'response_validation')
            self.assertFalse(error.exception.failure.retryable)
            self.assertEqual(error.exception.failure.side_effect_state, 'completed')
            with self.assertRaises(OperationError) as repeated:
                self.tool('invalid-repeat').call('director_storyboard_a2a', args)
            self.assertEqual(repeated.exception.failure, error.exception.failure)
            self.assertNotEqual(error.exception.failure.message, '步骤失败')
            with db.tx() as cur:
                cur.execute('SELECT task_id,side_effect_state,failure FROM storyboard_operations WHERE input_id=%s', (self.tid,))
                original = cur.fetchone()
            self.assertEqual(original['side_effect_state'], 'completed')
            self.assertEqual(db.decode(original['failure'])['phase'], 'response_validation')
            viewed = self.tool('invalid-get').call('director_storyboard_a2a', {'action': 'get', 'task_id': original['task_id']})
            self.assertEqual(viewed['side_effect_state'], 'completed')
            self.assertEqual(viewed['message'], error.exception.failure.message)
            self.assertEqual(model.call_count, 1)

    @storyboard_success(operations=('director_storyboard_a2a',)*2,requests=1,injection_point='incomplete_model_response',operation_states=('failed',))
    def test_completed_transport_failure_keeps_original_error_after_replay(self):
        from shared import storyboards
        args = {'action': 'create', 'brief': '模型输出超限'}
        def incomplete(messages, *, request_id, configuration, check, observation, progress=None):
            ledger.finish(request_id, 'completed', 'storyboard_output_incomplete')
            observation.update(side_effect_state='completed', http_status=200, response_bytes=78)
            raise storyboards.failed('storyboard_output_incomplete',
                                     '分镜模型已结束但方案不完整：finish_reason=length；响应 78 字节', side_effect='completed')
        with patch('storyboard.transport.complete', side_effect=incomplete) as model:
            for step in ('incomplete', 'repeat'):
                with self.assertRaises(OperationError) as error:
                    self.tool(step).call('director_storyboard_a2a', args)
                self.assertEqual(error.exception.failure.side_effect_state, 'completed')
                self.assertIn('length', error.exception.failure.message)
                self.assertIn('78', error.exception.failure.message)
                with db.tx() as cur:
                    cur.execute('SELECT task_id, revision FROM storyboard_operations WHERE input_id=%s LIMIT 2', (self.tid,))
                    original, = cur.fetchall()
                self.assertIn('task_id=' + original['task_id'], error.exception.failure.guidance)
                self.assertIn('revision=' + str(original['revision']), error.exception.failure.guidance)
                self.assertIn('不要重发', error.exception.failure.guidance)
            self.assertEqual(model.call_count, 1)

    @storyboard_success(operations=('director_storyboard_a2a',)*2,requests=1,injection_point='result_storage_timeout')
    def test_original_response_recovers_result_storage_failure_without_second_model(self):
        from storyboard import Runtime
        from shared import storyboards
        original_put = Runtime.put
        def fail_result(runtime, data):
            if data.get('status') == 'completed':
                raise storyboards.failed('storyboard_storage_timeout', '原方案归档超过 30 秒，已接收响应 512 字节')
            return original_put(runtime, data)
        with self.model(self.response()) as model:
            with patch.object(Runtime, 'put', fail_result), self.assertRaises(OperationError) as caught:
                self.tool('store-failure').call('director_storyboard_a2a',
                    {'action': 'create', 'brief': '存储故障恢复原响应'})
            self.assertEqual(caught.exception.failure.side_effect_state, 'completed')
            with db.tx() as cur:
                cur.execute('SELECT task_id,response_ref,result_ref,model_request_id FROM storyboard_operations '
                            'WHERE input_id=%s', (self.tid,))
                original = cur.fetchone()
            self.assertIsNotNone(original['response_ref'])
            self.assertIsNone(original['result_ref'])
            result = self.tool('recover-response').call('director_storyboard_a2a',
                {'action': 'get', 'task_id': original['task_id']})
            self.assertEqual(result['a2a_state'], 'completed')
            self.assertEqual(model.call_count, 1)
            with db.tx() as cur:
                cur.execute('SELECT request_count FROM storyboard_tasks WHERE task_id=%s', (original['task_id'],))
                self.assertEqual(cur.fetchone()['request_count'], 1)

    @storyboard_success(operations=('director_storyboard_a2a',)*2,requests=1,injection_point='original_response_unreadable',operation_states=('failed',))
    def test_response_read_failure_retains_completed_fact_and_original_reference(self):
        from storyboard import Runtime
        from shared import storyboards
        original_put = Runtime.put
        def fail_result(runtime, data):
            if data.get('status') == 'completed':
                raise storyboards.failed('storyboard_storage_timeout', '结果归档超过 30 秒')
            return original_put(runtime, data)
        with self.model(self.response()) as model:
            with patch.object(Runtime, 'put', fail_result), self.assertRaises(OperationError):
                self.tool('response-kept').call('director_storyboard_a2a', {'action': 'create', 'brief': '原对象不可读'})
            with db.tx() as cur:
                cur.execute('SELECT task_id,response_ref FROM storyboard_operations WHERE input_id=%s', (self.tid,))
                original = cur.fetchone()
            with patch.object(Runtime, 'get', side_effect=storyboards.failed('storyboard_storage_timeout',
                    '读取原响应超过 30 秒')), self.assertRaises(OperationError) as caught:
                self.tool('failed-read').call('director_storyboard_a2a', {'action': 'get', 'task_id': original['task_id']})
            self.assertEqual(caught.exception.failure.side_effect_state, 'completed')
            self.assertIn('30', caught.exception.failure.message)
            with db.tx() as cur:
                cur.execute('SELECT response_ref FROM storyboard_operations WHERE task_id=%s AND revision=1',
                            (original['task_id'],))
                self.assertEqual(cur.fetchone()['response_ref'], original['response_ref'])
            self.assertEqual(model.call_count, 1)

    @storyboard_success(operations=('director_storyboard_a2a',)*4,requests=2,injection_point='model_transport_cancel',task_count=2,operation_states=('failed','unknown'),model_states=('rejected','unknown'))
    def test_cancel_before_and_after_send_preserves_original_outcome(self):
        for sent in (False, True):
            args = {'action': 'create', 'brief': '取消边界' + str(sent)}
            def cancelled(messages, *, request_id, configuration, check, observation, progress=None):
                outcome = 'unknown' if sent else 'none'
                observation.update(side_effect_state=outcome, request_sent=sent)
                ledger.finish(request_id, 'unknown' if sent else 'rejected', 'cancelled')
                raise Cancelled()
            with patch('storyboard.transport.complete', side_effect=cancelled) as model:
                with self.assertRaises(Cancelled):
                    self.tool('cancel-' + str(sent)).call('director_storyboard_a2a', args)
                with self.assertRaises(OperationError) as replay:
                    self.tool('cancel-repeat-' + str(sent)).call('director_storyboard_a2a', args)
                self.assertEqual(replay.exception.failure.side_effect_state, 'unknown' if sent else 'none')
                self.assertIn('停止', replay.exception.failure.message)
                self.assertFalse(replay.exception.failure.retryable)
                self.assertEqual(model.call_count, 1)

    @storyboard_success(operations=('director_storyboard_a2a',)*3, requests=1, injection_point='unowned_storyboard_reference')
    def test_get_and_reference_permissions_never_trigger_model(self):
        args = {'action': 'create', 'brief': '有权限的上下文'}
        with self.model(self.response()) as model:
            result = self.tool('create-get').call('director_storyboard_a2a', args)
            view = self.tool('get').call('director_storyboard_a2a', {'action': 'get', 'task_id': result['task_id']})
            self.assertEqual(view, result)
            with self.assertRaisesRegex(ValueError, '当前对话没有'):
                self.tool('unauthorized').call('director_storyboard_a2a', {**args,
                    'reference_images': [{'asset_id': db.ident()}]})
            self.assertEqual(model.call_count, 1)


if __name__ == '__main__':
    unittest.main()

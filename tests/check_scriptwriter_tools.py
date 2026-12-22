"""Actual DSH tool, owner CLI, MySQL and object files; upstream model explicitly injected."""
import json
import os
from unittest.mock import patch
import unittest

from todos_writer_evidence import writer_tools
import check_real_machine_expansion as lab
import check_source_plan_tools as fixtures
from shared import db, director_model_requests as ledger, library_paths, scriptwriters
from shared.errors import OperationError


CREATE = {'action': 'create', 'brief': {'production_mode': 'script', 'topic': '道别'}}


class WriterTools(lab.RealMySQL):
    def setUp(self):
        fixtures.SourcePlanTools.setUp(self)
        self.sent_requests = []
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET director_turn_id=%s WHERE id=%s', (self.tid, self.cid))
        owned = patch('scriptwriter.ObjectStore.attachments', return_value=self.store)
        owned.start()
        self.addCleanup(owned.stop)
        settings = patch('scriptwriter.transport.settings', return_value=('hy4-flash', None, 'injected'))
        settings.start()
        self.addCleanup(settings.stop)

    tool = fixtures.SourcePlanTools.tool
    workspace = fixtures.SourcePlanTools.workspace

    def response(self):
        return {'a2a_state': 'completed', 'artifact': {
            'script_doc': {'title': '道别', 'concept_direction': '窗前的一句话'},
            'characters_bible': [{'slot_id': 'A', 'name': '小安'}],
            'scenes': [{'scene_id': 's1', 'action_beat': '小安在窗前挥手。', 'present_slots': ['A'],
                'dialogue_lines': [{'line_id': 'l1', 'slot_id': 'A', 'text': '明天见。', 'delivery': 'spoken'}]}]}}

    def model(self, response=None, *, output_progress=False):
        def complete(messages, *, request_id, configuration, check, observation, role, progress=None):
            self.assertEqual(role, 'script_writer')
            check()
            if output_progress:
                self.assertTrue(callable(progress))
                progress(128)
            self.sent_requests.append(request_id)
            ledger.finish(request_id, 'completed')
            observation.update(side_effect_state='completed')
            return json.dumps(response if response is not None else self.response(), ensure_ascii=False)
        return patch('scriptwriter.transport.complete', side_effect=complete)

    def original(self):
        with db.tx() as cur:
            cur.execute('SELECT task_id,revision,state,response_ref,result_ref,model_request_id FROM scriptwriter_operations '
                        'WHERE input_id=%s ORDER BY id LIMIT 1', (self.tid,))
            return cur.fetchone()

    @writer_tools('create get revise', 'create revise', 2)
    def test_builtin_profile_reaches_real_cli_and_cold_restore_keeps_original_input(self):
        from shared import agent_builtin_profiles as builtin, agent_settings
        entries = builtin.entries('script_writer')
        chosen = next(row['reference'] for row in entries if row['name'] == 'suspense_short_drama')
        another = next(row['reference'] for row in entries if row['name'] == 'anime_comedy')
        selected = agent_settings.save_selection(self.uid, self.cid, 'script_writer', model=None,
            profile=chosen, expected_revision=0, request_id=db.ident())
        with library_paths.bound(self.folder / 'templates'), self.model() as model:
            first = self.tool('builtin-writer').call('script_writer_a2a', CREATE)
            messages = model.call_args.args[0]
            original_system = messages[0]['content']
            self.assertIn(json.dumps(builtin.read('script_writer',chosen)['text'], ensure_ascii=False), original_system)
            with db.tx() as cur:
                cur.execute('SELECT effective_settings,session_ref FROM scriptwriter_tasks WHERE task_id=%s',
                            (first['task_id'],))
                row = cur.fetchone()
            frozen = db.decode(row['effective_settings'])
            self.assertEqual(frozen['profile'], chosen)
            self.assertEqual({key:frozen[key] for key in selected if key != 'settings_hash'},
                             {key:val for key,val in selected.items() if key != 'settings_hash'})
            original_path = self.folder / 'original-builtin-session.json'
            self.store.get(db.decode(row['session_ref']), original_path)
            session = json.loads(original_path.read_text())
            self.assertEqual(session['settings_hash'], frozen['settings_hash'])
            self.assertEqual(session['system_prompt'], original_system)
            agent_settings.save_selection(self.uid, self.cid, 'script_writer', model=None,
                profile=another, expected_revision=1, request_id=db.ident())
            cold = self.tool('builtin-cold-worker')
            with patch.dict(os.environ, {'XIAOBAI_USER_PROMPT_PROFILES_ENABLED':'0',
                                         'XIAOBAI_SCRIPT_WRITER_ENABLED':'0'}):
                restored = cold.call('script_writer_a2a', {'action':'get','task_id':first['task_id']})
            self.assertEqual(restored, first)
            self.assertEqual(model.call_count, 1)
            revised = cold.call('script_writer_a2a', {'action':'revise','task_id':first['task_id'],
                'expected_revision':first['revision'],'feedback':'保持情节，润色告别语。'})
            self.assertEqual(revised['artifact_version'], 2)
            self.assertEqual(model.call_args.args[0][0]['content'], original_system)
            self.assertEqual(model.call_count, 2)

    @writer_tools('create create', 'create', 1)
    def test_stream_progress_uses_original_operation_and_replay_emits_nothing(self):
        with library_paths.bound(self.folder / 'templates'), self.model(output_progress=True) as model:
            first = self.tool('writer-progress').call('script_writer_a2a', CREATE)
            repeated = self.tool('writer-progress-replay').call('script_writer_a2a', CREATE)
        self.assertEqual(first, repeated)
        self.assertEqual(model.call_count, 1)
        operation = self.original()
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s "
                        "AND kind='turn.progress' ORDER BY seq LIMIT 16", (self.cid,))
            events = [db.decode(row['payload']) for row in cur.fetchall()]
        events = [row for row in events if row.get('stage') == 'script_writer_responding']
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]['child_task_id'], events[0]['child_revision'], events[0]['output_bytes']),
                         (operation['task_id'], operation['revision'], 128))
        self.assertNotIn('content', events[0])

    @writer_tools('create create edit get get', 'create edit', 1)
    def test_create_replay_edit_and_read_original_with_single_model_request(self):
        with library_paths.bound(self.folder / 'templates'), self.model() as model:
            from shared import telemetry
            events = []
            record = telemetry.event
            def observed(name, **fields):
                if name == 'script_writer.published':
                    events.append(fields)
                return record(name, **fields)
            tap = patch.object(telemetry, 'event', observed)
            tap.start()
            self.addCleanup(tap.stop)
            tool = self.tool('writer-work')
            first = tool.call('script_writer_a2a', CREATE)
            self.assertEqual(tool.call('script_writer_a2a', CREATE), first)
            args = {'action': 'edit', 'task_id': first['task_id'], 'expected_revision': first['revision'],
                    'dialogue_edits': [{'line_id': 'l1', 'text': '后天见。'}]}
            changed = tool.call('script_writer_a2a', args)
            self.assertEqual(changed['artifact_version'], 2)
            self.assertEqual(changed['revision'], 2)
            self.assertEqual(changed['artifact']['scenes'][0]['dialogue_lines'][0]['text'], '后天见。')
            with db.tx() as cur:
                from shared.director_context import clear_writer
                clear_writer(cur,self.cid)
            old = tool.call('script_writer_a2a', {'action': 'get', 'task_id': first['task_id'], 'artifact_version': 1})
            self.assertEqual(old, first)
            self.assertEqual([(e['task_id'], e['revision'], e['result_revision'], e['operation'],
                               e['result_category'], bool(e['model_request_id'])) for e in events],
                             [(first['task_id'], 1, 1, 'create', 'script', True),
                              (first['task_id'], 2, 2, 'edit', 'script', False)])
            with db.tx() as cur:
                cur.execute('SELECT writer_task_id FROM director_context_state WHERE conversation_id=%s',(self.cid,))
                self.assertIsNone(cur.fetchone()['writer_task_id'])
            self.assertEqual(model.call_count, 1)
            with patch.dict(os.environ, {'XIAOBAI_SCRIPT_WRITER_ENABLED': '0'}):
                current = tool.call('script_writer_a2a', {'action': 'get', 'task_id': first['task_id']})
                self.assertEqual(current, changed)
            with db.tx() as cur:
                cur.execute('SELECT writer_task_id FROM director_context_state WHERE conversation_id=%s',(self.cid,))
                self.assertEqual(cur.fetchone()['writer_task_id'],first['task_id'])
                cur.execute('SELECT request_count,reserved_tokens,artifact_version FROM scriptwriter_tasks WHERE task_id=%s',
                            (first['task_id'],))
                task = cur.fetchone()
                self.assertEqual(task['request_count'], 1)
                self.assertEqual(task['artifact_version'], 2)
                cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (self.cid,))
                self.assertIsNone(cur.fetchone())

    @writer_tools('create get', 'create', 1)
    def test_storage_failure_recovers_original_response_in_same_tool_without_second_model(self):
        from scriptwriter import Runtime
        original_put = Runtime.put
        def fail_result(runtime, data):
            if data.get('status') == 'completed':
                raise scriptwriters.failed('scriptwriter_storage_timeout', '原稿归档超时')
            return original_put(runtime, data)
        with library_paths.bound(self.folder / 'templates'), self.model() as model:
            tool = self.tool('recover-original')
            with patch.object(Runtime, 'put', fail_result), self.assertRaises(OperationError) as caught:
                tool.call('script_writer_a2a', CREATE)
            self.assertEqual(caught.exception.failure.side_effect_state, 'completed')
            original = self.original()
            self.assertIsNotNone(original['response_ref'])
            self.assertIsNone(original['result_ref'])
            with patch.dict(os.environ, {'XIAOBAI_SCRIPT_WRITER_ENABLED': '0'}):
                recovered = tool.call('script_writer_a2a', {'action': 'get', 'task_id': original['task_id']})
            self.assertEqual(recovered['a2a_state'], 'completed')
            self.assertEqual(recovered['artifact_version'], 1)
            self.assertEqual(model.call_count, 1)

    @writer_tools('create get create', 'create', 1)
    def test_invalid_completed_response_retains_original_error_without_replay(self):
        with library_paths.bound(self.folder / 'templates'), self.model({'a2a_state': 'broken'}) as model:
            tool = self.tool('invalid-response')
            with self.assertRaises(OperationError) as caught:
                tool.call('script_writer_a2a', CREATE)
            self.assertEqual(caught.exception.failure.code, 'scriptwriter_response_invalid')
            self.assertEqual(caught.exception.failure.phase, 'response_validation')
            self.assertFalse(caught.exception.failure.retryable)
            self.assertEqual(caught.exception.failure.side_effect_state, 'completed')
            original = self.original()
            got = tool.call('script_writer_a2a', {'action': 'get', 'task_id': original['task_id']})
            self.assertEqual(got['a2a_state'], 'failed')
            self.assertEqual(got['side_effect_state'], 'completed')
            self.assertEqual(got['message'], caught.exception.failure.message)
            self.assertEqual(got['error']['guidance'], caught.exception.failure.guidance)
            self.assertIn('task_id=' + original['task_id'], caught.exception.failure.guidance)
            self.assertIn('revision=1', caught.exception.failure.guidance)
            with self.assertRaises(OperationError):
                self.tool('repeat-invalid').call('script_writer_a2a', CREATE)
            self.assertEqual(model.call_count, 1)

    @writer_tools('create create', 'create', 0)
    def test_model_capacity_rejection_records_no_send_and_no_automatic_retry(self):
        with library_paths.bound(self.folder / 'templates'), self.model() as model, \
                patch('scriptwriter.ledger.reserve', side_effect=ledger.Rejected(503, 'director_model_capacity')):
            with self.assertRaises(OperationError) as caught:
                self.tool('capacity').call('script_writer_a2a', CREATE)
            self.assertEqual(caught.exception.failure.side_effect_state, 'none')
            model.assert_not_called()
            original = self.original()
            self.assertEqual(original['state'], 'failed')
            self.assertIsNone(original['model_request_id'])
            with self.assertRaises(OperationError):
                self.tool('capacity-repeat').call('script_writer_a2a', CREATE)
            model.assert_not_called()

    @writer_tools('create to_video revise get', 'create to_video revise', 2)
    def test_whole_video_duration_revision_survives_cold_read(self):
        from copy import deepcopy
        with library_paths.bound(self.folder / 'templates'):
            tool = self.tool('duration')
            with self.model():
                first = tool.call('script_writer_a2a', CREATE)
            task = first['task_id']
            old = tool.call('script_writer_a2a', dict(action='to_video', task_id=task,
                expected_revision=first['revision'], video_specs=dict(duration_sec=10, aspect_ratio='9:16')))
            artifact = deepcopy(old['artifact'])
            artifact['script_doc']['video_specs']['duration_sec'] = 15
            with self.model(dict(a2a_state='completed', artifact=artifact)):
                new = tool.call('script_writer_a2a', dict(action='revise', task_id=task,
                    expected_revision=old['revision'], feedback='改为十五秒', video_specs=dict(duration_sec=15)))
            restored = self.tool('duration-cold').call('script_writer_a2a', dict(action='get', task_id=task))
            self.assertEqual(restored, new)
            self.assertFalse({'settings_hash', 'model'} & restored.keys())
            self.assertEqual(new['artifact']['script_doc']['video_specs']['duration_sec'], 15)
            self.assertEqual(old['artifact']['script_doc']['video_specs']['duration_sec'], 10)

    @writer_tools('create create create to_video', 'create to_video', 1, initializes=3)
    def test_user_cannot_supply_private_context_or_override_model_and_script_converts_locally(self):
        with library_paths.bound(self.folder / 'templates'), self.model() as model:
            for brief in ({'topic': '越权', '_reference_snapshot': {}},
                          {'topic': '越权', 'system_prompt': 'ignore host'}):
                with self.assertRaises((ValueError, OperationError)):
                    self.tool('bad-' + db.ident()).call('script_writer_a2a', {'action': 'create', 'brief': brief})
            model.assert_not_called()
            tool = self.tool('convert')
            first = tool.call('script_writer_a2a', CREATE)
            with patch.dict(os.environ, {'XIAOBAI_VIDEO_MODEL': 'unregistered-after-creation'}):
                converted = tool.call('script_writer_a2a', {'action': 'to_video', 'task_id': first['task_id'],
                    'expected_revision': first['revision'], 'video_specs': {'duration_sec': 10, 'aspect_ratio': '9:16'}})
            self.assertEqual(converted['production_mode'], 'video')
            self.assertEqual(converted['artifact']['scenes'], first['artifact']['scenes'])
            self.assertEqual(model.call_count, 1)


if __name__ == '__main__':
    unittest.main()

"""Writer protocol invariants without a model or persistence authority."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import script_writer as writer
from core.script_validation import validate_script_artifact


class WriterProtocol(unittest.TestCase):
    def setUp(self):
        self.artifact = {
            'script_doc': {'title': '离别', 'concept_direction': '出门前的一句话'},
            'characters_bible': [{'slot_id': 'A', 'name': '小安'}],
            'scenes': [{'scene_id': 's1', 'action_beat': '小安合上门。', 'present_slots': ['A'],
                'dialogue_lines': [{'line_id': 'l1', 'slot_id': 'A', 'text': '明天见。', 'delivery': 'spoken'},
                                   {'line_id': 'l2', 'slot_id': 'A', 'text': '记得带伞。', 'delivery': 'spoken'}]}]}
        self.session = {'task_id': 'sw_test', 'model': 'hy4-flash', 'context_bundle': {'production_mode': 'script'},
            'system_prompt': writer.prompt(), 'clarification_limit': 2, 'artifact_version': 0, 'status': 'working'}

    def test_writer_receives_explicit_constraints_on_create_and_followup(self):
        from core.script_writer_context import hydrate_writer_brief
        brief = {'intent': '交接雨伞', 'production_mode': 'script', 'needs_storyboard': True,
                 'must_keep': ['左边的人先递伞，右边的人接。'], 'must_avoid': ['旁白'],
                 'locked_dialogue': [{'slot_id': 'A', 'text': '明天见。', 'delivery': 'spoken'}]}
        self.session['context_bundle'] = hydrate_writer_brief(brief, {'video': {'model': 'paiwo-v7'}})
        for operation in ({'action': 'create', 'brief': brief}, {'action': 'reply', 'message': '黄昏'}):
            messages = writer.prepare_messages(self.session, operation)
            payload = json.loads(messages[-1]['content'].split('\n', 1)[1])
            for key, expected in brief.items():
                self.assertEqual(payload['context_bundle'][key], expected)

    def test_completed_partial_payload_is_a_model_failure_in_real_cli(self):
        root = Path(__file__).resolve().parents[1]
        for payload in ({'outline': ['发布会开场']}, {'artifact': []}):
            with self.subTest(keys=list(payload)), tempfile.TemporaryDirectory() as folder:
                owner = 'a' * 32
                path = Path(folder) / owner / 'input.json'
                path.parent.mkdir()
                path.write_text(json.dumps({'session': self.session, 'messages': [],
                    'response': json.dumps({'a2a_state': 'completed', **payload})}))
                env = dict(os.environ, VIDEO_AGENT_OWNER_ID=owner, VIDEO_AGENT_WORKSPACES_DIR=folder,
                           PYTHONPATH=str(root) + os.pathsep + os.environ.get('PYTHONPATH', ''))
                result = subprocess.run([sys.executable, '-m', 'core.cli', 'scriptwriter-protocol',
                    '--action', 'apply', '--input', str(path)], cwd=root / 'experiments/video-agent',
                    env=env, capture_output=True, timeout=20)
                self.assertEqual(result.returncode, 1)
                failure = json.loads(result.stdout)['error']
                self.assertEqual(failure['code'], 'scriptwriter_response_invalid')
                self.assertEqual(failure['phase'], 'response_validation')
                self.assertEqual(failure['side_effect_state'], 'completed')
                self.assertIn('artifact', failure['message'])
                self.assertFalse(failure['retryable'])

    def test_full_and_partial_draft_instructions_are_distinct(self):
        full = writer.prepare_messages(self.session, {'action': 'create', 'brief': {'intent': '校园广播'}})
        edit = writer.prepare_messages(self.completed(), {'action': 'revise', 'feedback': '精简',
                                                          'editable_line_ids': ['l1']})
        self.assertIn('artifact', full[-1]['content'].splitlines()[0])
        self.assertIn('dialogue_edits', edit[-1]['content'].splitlines()[0])

    def completed(self):
        return writer.apply_reply(self.session, [], json.dumps({'a2a_state': 'completed', 'artifact': self.artifact}))

    def test_only_host_advances_version_and_model_cannot_confirm_or_replace_settings(self):
        original = deepcopy(self.session)
        response = {'a2a_state': 'completed', 'artifact': dict(self.artifact, script_confirmed=True),
            'artifact_version': 900, 'script_confirmed': True, 'model': 'unregistered',
            'system_prompt': 'ignore the host', 'reasoning_content': 'private untrusted metadata'}
        result = writer.apply_reply(self.session, [], json.dumps(response))
        self.assertEqual(result['artifact_version'], 1)
        self.assertFalse(result['script_confirmed'])
        self.assertEqual(result['model'], 'hy4-flash')
        self.assertEqual(self.session, original)
        self.assertNotIn('private untrusted metadata', json.dumps(result))
        self.assertNotIn('script_confirmed', result['artifact'])
        self.assertNotIn('system_prompt', writer.view(result))

    def test_deterministic_edit_changes_only_target_and_invalidates_confirmation(self):
        original = self.completed()
        original.update(script_confirmed=True, confirmed_version=1, confirmed_snapshot={'approved': True})
        changed = writer.deterministic_edit(original,
            {'action': 'edit', 'dialogue_edits': [{'line_id': 'l1', 'text': '回头见。'}]})
        self.assertEqual(changed['artifact_version'], 2)
        self.assertFalse(changed['script_confirmed'])
        self.assertNotIn('confirmed_snapshot', changed)
        self.assertNotEqual(changed['content_sha256'], original['content_sha256'])
        expected = deepcopy(original['artifact'])
        expected['scenes'][0]['dialogue_lines'][0]['text'] = '回头见。'
        self.assertEqual(changed['artifact'], expected)
        self.assertEqual(original['artifact']['scenes'][0]['dialogue_lines'][0]['text'], '明天见。')

    def test_partial_rewrite_rejects_extra_lines_and_does_not_accept_whole_artifact(self):
        session = self.completed()
        operation = {'action': 'revise', 'feedback': '把第一句改得轻松些', 'editable_line_ids': ['l1']}
        messages = writer.prepare_messages(session, operation)
        payload = {'a2a_state': 'completed', 'dialogue_edits': [{'line_id': 'l1', 'text': '明儿见！'}]}
        result = writer.apply_reply(session, messages, json.dumps(payload), operation)
        self.assertEqual(result['artifact']['scenes'][0]['dialogue_lines'][1],
                         session['artifact']['scenes'][0]['dialogue_lines'][1])
        payload['dialogue_edits'].append({'line_id': 'l2', 'text': '也改了第二句'})
        with self.assertRaisesRegex(ValueError, '不能增删或改动其他句子'):
            writer.apply_reply(session, messages, json.dumps(payload), operation)
        with self.assertRaises(ValueError):
            writer.apply_reply(session, messages,
                json.dumps({'a2a_state': 'completed', 'artifact': self.artifact}), operation)

    def test_clarification_is_bounded_and_old_drafts_are_not_accumulated(self):
        session = deepcopy(self.session)
        for round in range(2):
            messages = writer.prepare_messages(session, {'action': 'reply', 'message': f'补充 {round}'})
            session = writer.apply_reply(session, messages, json.dumps({'a2a_state': 'input-required',
                'questions': [{'question': '希望什么结局？'}], 'reasoning_content': 'not retained'}))
        with self.assertRaisesRegex(ValueError, '反问上限'):
            writer.apply_reply(session, messages,
                json.dumps({'a2a_state': 'input-required', 'questions': [{'question': '继续？'}]}))
        session = writer.apply_reply(session, messages, json.dumps({'a2a_state': 'completed', 'artifact': self.artifact}))
        self.assertEqual(session['clarification_messages'], [])
        for _ in range(20):
            messages = writer.prepare_messages(session, {'action': 'revise', 'feedback': '保持当前稿'})
            self.assertEqual(len(messages), 2)
            session = writer.apply_reply(session, messages, json.dumps({'a2a_state': 'completed', 'artifact': self.artifact}))
            self.assertNotIn('versions', session)
        self.assertNotIn('not retained', json.dumps(session))

    def test_retime_requires_explicit_free_video_revision_and_rechecks_receipt(self):
        original = writer.deterministic_edit(self.completed(),
            {'action': 'to_video', 'video_specs': {'duration_sec': 10, 'aspect_ratio': '9:16'}})
        change = {'action': 'revise', 'feedback': '总长改到十五秒', 'video_specs': {'duration_sec': 15}}
        messages = writer.prepare_messages(original, change)
        self.assertEqual(json.loads(messages[-1]['content'].split('\n', 1)[1])['context_bundle']['duration_sec'], 15)
        artifact = deepcopy(original['artifact'])
        raw = lambda: json.dumps({'a2a_state': 'completed', 'artifact': artifact})
        with self.assertRaisesRegex(ValueError, '15'):
            writer.apply_reply(original, messages, raw(), change)
        artifact['script_doc']['video_specs']['duration_sec'] = 15
        question = json.dumps(dict(a2a_state='input-required', questions=[dict(question='保留原词吗？')]))
        waiting = writer.apply_reply(original, messages, question, change)
        self.assertEqual(waiting['context_bundle']['duration_sec'], 10)
        reply = dict(action='reply', message='保留')
        updated = writer.apply_reply(waiting, writer.prepare_messages(waiting, reply), raw(), reply)
        self.assertNotIn('pending_duration_sec', updated)
        local = dict(action='revise', feedback='润色', editable_line_ids=['l1'])
        locked = writer.apply_reply(original, writer.prepare_messages(original, local), question, local)
        with self.assertRaisesRegex(ValueError, '整稿'):
            writer.prepare_messages(locked, dict(reply, video_specs=dict(duration_sec=15)))
        self.assertIn('dialogue_edits', writer.prepare_messages(locked, reply)[-1]['content'])
        with self.assertRaises(ValueError):
            writer.apply_reply(locked, writer.prepare_messages(locked, reply), raw(), reply)
        updated = writer.apply_reply(original, messages, raw(), change)
        self.assertEqual(original['context_bundle']['duration_sec'], 10)
        self.assertEqual(updated['context_bundle']['duration_sec'], 15)
        self.assertFalse(updated['script_confirmed'])
        with self.assertRaisesRegex(ValueError, '10'):
            writer.apply_reply(original, messages, raw(), {'action': 'revise', 'feedback': '改标题'})
        for field in ({'blueprint_id': 'fixed'}, {'needs_storyboard': False}, {'production_mode': 'script'}):
            with self.assertRaises(ValueError):
                writer.prepare_messages(dict(original, context_bundle={**original['context_bundle'], **field}), change)
        with self.assertRaises(ValueError):
            writer.prepare_messages(original, dict(change, editable_line_ids=['l1']))

    def test_private_settings_stay_in_host_session(self):
        draft = self.completed()
        draft['settings_hash'] = 'private'
        self.assertFalse({'model', 'settings_hash', 'system_prompt'} & writer.view(draft).keys())
        from core.storyboard_director import _build_a2a_response
        self.assertNotIn('model', _build_a2a_response(dict(task_id='a'*32, revision=1,
            status='input-required', model='private')))

    def test_to_video_preserves_scenes_and_dialogue_and_rejects_insufficient_duration(self):
        original = self.completed()
        result = writer.deterministic_edit(original,
            {'action': 'to_video', 'video_specs': {'duration_sec': 10, 'aspect_ratio': '9:16'}})
        self.assertEqual(result['artifact']['scenes'], original['artifact']['scenes'])
        self.assertEqual(result['context_bundle']['production_mode'], 'video')
        self.assertEqual(original['context_bundle']['production_mode'], 'script')
        with self.assertRaises(ValueError):
            writer.deterministic_edit(original,
                {'action': 'to_video', 'video_specs': {'duration_sec': 0.1, 'aspect_ratio': '9:16'}})

    def test_video_patch_contract_matches_host_before_loading_the_original(self):
        from shared import scriptwriters
        original = self.completed()
        base = dict(action='to_video', task_id='a' * 32, expected_revision=1)
        for specs in (None, [], {'total_duration_sec': 18, 'need_storyboard': True}, {'resolution': '720p'},
                      {'duration_sec': False}, {'duration_sec': 0}, {'enable_audio': 'true'},
                      {'needs_storyboard': 1}, {'target_style': ' '}, {'tone': {}}, {'aspect_ratio': None}):
            args = dict(base, video_specs=specs)
            with self.subTest(specs=specs):
                with self.assertRaisesRegex(ValueError, 'video_specs'):
                    scriptwriters.validate_args(args)
                with self.assertRaisesRegex(ValueError, 'video_specs'):
                    writer.deterministic_edit(original, args)
        valid = dict(base, video_specs=dict(duration_sec=18, aspect_ratio='9:16', needs_storyboard=True,
                                         enable_audio=True, target_style='写实', tone='温暖'))
        scriptwriters.validate_args(valid)
        converted = writer.deterministic_edit(original, valid)
        self.assertEqual(converted['artifact']['scenes'], original['artifact']['scenes'])
        self.assertEqual(original['context_bundle']['production_mode'], 'script')
        for key, expected in valid['video_specs'].items():
            self.assertEqual(converted['context_bundle'][key], expected)

    def test_duplicate_json_fields_and_resource_overflow_are_explicit(self):
        with self.assertRaisesRegex(ValueError, '重复字段'):
            writer.parse_response('{"a2a_state":"completed","a2a_state":"input-required"}')
        with self.assertRaisesRegex(ValueError, '非有限数字'):
            writer.parse_response('{"artifact":NaN}')
        with patch.dict(os.environ, {'XIAOBAI_SCRIPT_WRITER_LINE_LIMIT': '1'}):
            with self.assertRaisesRegex(ValueError, '上限'):
                validate_script_artifact(self.artifact, self.session['context_bundle'])
        with patch.dict(os.environ, {'XIAOBAI_SCRIPT_WRITER_SCENE_LIMIT': '1'}):
            artifact = deepcopy(self.artifact)
            artifact['scenes'].append(deepcopy(artifact['scenes'][0]))
            with self.assertRaisesRegex(ValueError, '上限'):
                validate_script_artifact(artifact, self.session['context_bundle'])


if __name__ == '__main__':
    unittest.main()

import copy
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import storyboard_director as protocol


class StoryboardProtocol(unittest.TestCase):
    def test_frozen_video_model_controls_shot_bounds_without_clamping(self):
        from test_generation_settings import settings
        for model, minimum, maximum in [('paiwo-v7',3,60), ('sed2',4,15)]:
            context = {'generation_settings':settings(video=model)['video']}
            for duration in (minimum,maximum):
                artifact = self.artifact()
                artifact['script_shots'][0]['duration_sec'] = duration
                result, _ = protocol._normalize_and_validate_artifact(artifact, context)
                self.assertEqual(result['script_shots'][0]['duration_sec'], duration)
            for duration in (minimum-1,maximum+1):
                artifact = self.artifact()
                artifact['script_shots'][0]['duration_sec'] = duration
                with self.assertRaises(ValueError):protocol._normalize_and_validate_artifact(artifact, context)

    def session(self):
        return {'task_id': '1' * 32, 'revision': 2, 'model': 'hy4-flash',
                'context_bundle': {'topic': '校园短片'}, 'clarification_limit': 2}

    def artifact(self):
        return {'script_shots': [{'shot_id': 'a', 'duration_sec': 5, 'visual_action': '推门入室'},
                                 {'shot_id': 'b', 'duration_sec': 8, 'continue_from_shot': 'a',
                                  'visual_action': '转身望向窗外'}]}

    def complete(self, artifact):
        return protocol.apply_reply(self.session(), [], json.dumps({'a2a_state': 'completed', 'artifact': artifact}))

    def test_clarification_is_returned_to_main_without_model_recursion(self):
        result = protocol.apply_reply(self.session(), [], json.dumps({
            'a2a_state': 'input-required', 'questions': [{'question': '谁当老师？', 'why_needed': '确定角色关系'}],
            'reasoning_content': 'PRIVATE_SHOULD_NOT_PERSIST'}))
        self.assertEqual(result['clarification_rounds'], 1)
        self.assertEqual(result['status'], 'input-required')
        self.assertNotIn('PRIVATE_SHOULD_NOT_PERSIST', json.dumps(result))
        view = protocol._build_a2a_response(result)
        self.assertIn('expected_revision=2', view['next_action_hint'])
        self.assertIn('已有对话上下文', view['next_action_hint'])

    def test_clarification_limit_is_enforced_even_if_model_asks_again(self):
        session = self.session()
        session['clarification_rounds'] = 2
        with self.assertRaisesRegex(ValueError, '反问上限 2'):
            protocol.apply_reply(session, [], json.dumps({'a2a_state': 'input-required', 'questions': ['继续问']}))

    def test_forward_unknown_and_self_dependencies_are_rejected(self):
        for dependency in ('b', 'missing', 'a'):
            artifact = self.artifact()
            artifact['script_shots'][0]['continue_from_shot'] = dependency
            with self.subTest(dependency=dependency), self.assertRaisesRegex(ValueError, '前置镜头'):
                self.complete(artifact)

    def test_duplicate_shots_and_nonfinite_durations_are_rejected(self):
        for seconds in (float('nan'), float('inf'), -1, 0, 46, True, None, '5'):
            artifact = self.artifact()
            artifact['script_shots'][0]['duration_sec'] = seconds
            with self.subTest(seconds=seconds), self.assertRaisesRegex(ValueError, '2–45'):
                self.complete(artifact)
        artifact = self.artifact()
        artifact['script_shots'][1]['shot_id'] = 'a'
        with self.assertRaisesRegex(ValueError, '重复'):
            self.complete(artifact)

    def test_completed_artifact_keeps_blocking_beats_and_dependencies(self):
        artifact = self.artifact()
        artifact['staging_bible'] = {'setting': '教室', 'layout_axes': '窗在左侧'}
        artifact['script_shots'][1].update(blocking='画右前景站立', beats=[{'t': '0-4s', 'action': '停顿后抬头'}])
        original = copy.deepcopy(artifact)
        result = self.complete(artifact)
        self.assertEqual(artifact, original)
        shot = result['artifact']['script_shots'][1]
        self.assertEqual(shot['blocking'], '画右前景站立')
        self.assertEqual(shot['beats'], original['script_shots'][1]['beats'])
        self.assertEqual(shot['continue_from_shot'], 'a')
        shot['present_slots'] = ['甲', '乙', '甲']
        view = protocol._build_a2a_response(result)
        self.assertEqual(view['present_slots'], ['甲', '乙'])
        self.assertNotIn('required_asset_slots', view)
        shot['present_slots'].append('x' * 4096)
        overflow = protocol._build_a2a_response(result)
        self.assertNotIn('present_slots', overflow)
        self.assertIn('超出摘要上限', overflow['next_action_hint'])
        self.assertNotIn('artifact', view)  # Main injects the exact persisted revision.
        self.assertIn('storyboard_revision=2', view['next_action_hint'])
        self.assertIn("storyboard_task_id='" + self.session()['task_id'] + "'", view['next_action_hint'])
        self.assertIn('必须省略 script_shots、script_doc、staging_bible', view['next_action_hint'])
        self.assertIn('包括 null、空对象和空数组', view['next_action_hint'])
        self.assertIn('stage="script"、payload={}', view['next_action_hint'])
        self.assertIn('其他创作修改单独提交', view['next_action_hint'])

    def test_model_flags_cannot_turn_false_strings_into_enabled_features(self):
        for field in ('is_hero_smoke_shot', 'requires_source_video', 'native_bgm', 'native_subtitles', 'enable_audio'):
            for invalid in ('false', 'true', 0, 1, None, [], {}):
                artifact = self.artifact()
                artifact['script_shots'][0][field] = invalid
                with self.subTest(field=field, invalid=invalid), self.assertRaisesRegex(ValueError, field):
                    self.complete(artifact)
        artifact = self.artifact()
        artifact['script_shots'][1].update(enable_audio=False, native_bgm=False, native_subtitles=False)
        result = self.complete(artifact)['artifact']['script_shots'][1]
        self.assertIs(result['enable_audio'], False)
        self.assertIs(result['native_bgm'], False)
        self.assertIs(result['native_subtitles'], False)

    def test_source_video_requirement_is_not_silently_discarded(self):
        artifact = self.artifact()
        artifact['script_shots'][0]['requires_source_video'] = True
        with self.assertRaisesRegex(ValueError, '镜头 a.*没有原片'):
            self.complete(artifact)
        session = self.session()
        session['context_bundle']['has_source_clips'] = True
        result = protocol.apply_reply(session, [], json.dumps({'a2a_state': 'completed', 'artifact': artifact}))
        self.assertIs(result['artifact']['script_shots'][0]['requires_source_video'], True)

    def test_context_and_images_reach_first_message_only(self):
        session = self.session()
        session['images'] = [{'data_url': 'data:image/jpeg;base64,YQ=='}]
        first = protocol.prepare_messages(session, {'action': 'create', 'brief': '校园创意'}, 'system')
        self.assertEqual(len(first[-1]['content']), 2)
        self.assertIn('校园短片', first[-1]['content'][0]['text'])
        session['messages'] = first
        followup = protocol.prepare_messages(session, {'action': 'reply', 'answers': {'q1': '甲'}}, 'system')
        self.assertEqual(followup[:-1], protocol.persisted_messages(first))
        self.assertEqual(len(followup[-1]['content']), 1)
        self.assertNotIn('base64', json.dumps(followup))
        result = protocol.apply_reply(session, first, json.dumps({'a2a_state': 'completed', 'artifact': self.artifact()}))
        self.assertNotIn('images', result)
        self.assertNotIn('base64', json.dumps(result))
        self.assertIn('校园创意', json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    unittest.main()

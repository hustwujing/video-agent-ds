"""Exact consent for dependency waves, before any provider submission."""
from copy import deepcopy
import unittest

from shared import generation_scope as scope


class ContinuationScope(unittest.TestCase):
    def state(self):
        return {'run_id': 'relay', 'plan_version': 1, 'video_shots': [
            {'shot_id': 'shot_01', 'shot_state': 'generate', 'prompt': '进入教室'},
            {'shot_id': 'shot_02', 'shot_state': 'generate', 'prompt': '接续转身', 'continue_from_shot': 'shot_01'},
            {'shot_id': 'shot_03', 'shot_state': 'generate', 'prompt': '独立外景'}]}

    def completed(self, state, *, task='original', index=0):
        shot = state['video_shots'][0]
        shot.update(status='completed', active_take_index=index, takes=[
            {'take_id': 'shot_01_v1', 'task_id': task, 'media_job_id': 'parent_job',
             'local_path': 'runs/relay/generated/shot_01_v1.mp4', 'version': 1},
            {'take_id': 'shot_01_v2', 'task_id': 'another', 'media_job_id': 'other_job',
             'local_path': 'runs/relay/generated/shot_01_v2.mp4', 'version': 2}])

    def test_selected_source_progress_preserves_consent_but_input_change_does_not(self):
        state = self.state()
        frozen = scope.freeze(scope.prepare(state, {}), 'video', 'batch', ['shot_01', 'shot_02'])
        self.completed(state)
        self.assertTrue(scope.matches(scope.prepare(state, {}), frozen))
        state['video_shots'][0]['prompt'] = '未经授权的新动作'
        self.assertFalse(scope.matches(scope.prepare(state, {}), frozen))

    def test_external_source_requires_exact_completed_take(self):
        state = self.state()
        with self.assertRaisesRegex(ValueError, 'Take'):
            scope.freeze(scope.prepare(state, {}), 'video', 'smoke', ['shot_02'])
        self.completed(state)
        frozen = scope.freeze(scope.prepare(state, {}), 'video', 'smoke', ['shot_02'])
        state['video_shots'][2]['prompt'] = '不相关修改'
        self.assertTrue(scope.matches(scope.prepare(state, {}), frozen))
        state['video_shots'][0]['active_take_index'] = 1
        self.assertFalse(scope.matches(scope.prepare(state, {}), frozen))

    def test_exact_source_object_change_invalidates_consent(self):
        state = self.state(); self.completed(state)
        name = state['video_shots'][0]['takes'][0]['local_path']
        manifest = {name: {'sha256': 'a' * 64, 'size': 123}}
        frozen = scope.freeze(scope.prepare(state, manifest), 'video', 'smoke', ['shot_02'])
        manifest[name]['sha256'] = 'b' * 64
        self.assertFalse(scope.matches(scope.prepare(state, manifest), frozen))

    def test_missing_cyclic_self_and_invalid_dependency_fail_before_preparation(self):
        for first, second in [(None, 'absent'), ('shot_02', 'shot_01'), (None, 'shot_02'), (None, True)]:
            with self.subTest(first=first, second=second):
                state = self.state()
                if first:
                    state['video_shots'][0]['continue_from_shot'] = first
                state['video_shots'][1]['continue_from_shot'] = second
                with self.assertRaises(ValueError):
                    scope.prepare(state, {})

    def test_recursive_selected_chain_and_external_take_are_both_bound(self):
        state = self.state(); self.completed(state)
        state['video_shots'][2]['continue_from_shot'] = 'shot_02'
        frozen = scope.freeze(scope.prepare(state, {}), 'video', 'batch', ['shot_02', 'shot_03'])
        modified = deepcopy(state)
        modified['video_shots'][1].update(status='completed', active_take_index=0,
            takes=[{'task_id': 'chain', 'take_id': 'shot_02_v1', 'version': 1, 'local_path': 'chain.mp4'}])
        self.assertTrue(scope.matches(scope.prepare(modified, {}), frozen))
        modified['video_shots'][0]['active_take_index'] = 1
        self.assertFalse(scope.matches(scope.prepare(modified, {}), frozen))


if __name__ == '__main__':
    unittest.main()

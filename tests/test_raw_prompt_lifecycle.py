"""Actual compiler and final submission text; no model/provider network calls."""
from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import executor, orchestrator
from core.confirmed_dialogue import freeze_confirmed_shot, rewrite_dialogue
from test_generation_settings import settings


class RawPromptLifecycle(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_LIBRARY_SYNC_ENABLED':'0'}))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(orchestrator, 'RUNS_ROOT', self.root))

    def init(self):
        return orchestrator.init_run_plan(blueprint_id='free_create', generation_settings=settings(),
            script_shots=[{'duration_sec':5, 'raw_prompt':'0-5s：中景，一朵花缓缓开放。',
                'visual_action':'一朵花缓缓开放。', 'dialogue':'', 'dialogue_mode':'none', 'enable_audio':False}])

    def test_action_edit_cannot_keep_stale_raw_and_new_raw_replaces_manual_override(self):
        state = self.init()
        shot = state['video_shots'][0]
        self.assertIn('一朵花缓缓开放', shot['prompt'])
        state = orchestrator.patch_run_stage(state['run_id'], 'script', {'items':[
            {'shot_id':shot['shot_id'], 'visual_action':'一只蝴蝶掠过湖面。'}]})
        shot = state['video_shots'][0]
        self.assertNotIn('raw_prompt', shot)
        self.assertNotIn('raw_prompt', shot['shot_spec'])
        self.assertNotIn('一朵花缓缓开放', shot['prompt'])
        self.assertIn('一只蝴蝶掠过湖面', shot['prompt'])
        state = orchestrator.patch_run_stage(state['run_id'], 'script', {'items':[
            {'shot_id':shot['shot_id'], 'prompt':'手工镜头，月光照向窗户。'}]})
        self.assertTrue(state['video_shots'][0]['custom_prompt_override'])
        state = orchestrator.patch_run_stage(state['run_id'], 'script', {'items':[
            {'shot_id':shot['shot_id'], 'raw_prompt':'0-5s：全景，日光照向森林。'}]})
        shot = state['video_shots'][0]
        self.assertFalse(shot['custom_prompt_override'])
        self.assertEqual(shot['raw_prompt'], shot['shot_spec']['raw_prompt'])
        self.assertIn('日光照向森林', shot['prompt'])
        self.assertNotIn('月光', shot['prompt'])

    def test_unbound_reference_rejection_preserves_saved_plan_bytes(self):
        state = self.init()
        path = self.root / state['run_id'] / 'run_state.json'
        original = path.read_bytes()
        with self.assertRaisesRegex(ValueError, '无法绑定'):
            orchestrator.patch_run_stage(state['run_id'], 'script', {'items':[
                {'shot_id':state['video_shots'][0]['shot_id'], 'raw_prompt':'@img{不存在}走进花园。'}]})
        self.assertEqual(path.read_bytes(), original)

    def test_complete_writer_cues_are_replaced_or_deleted_and_ambiguous_copy_rejected(self):
        shot = {'shot_id':'shot_01', 'speakers':['小安'], 'dialogue_mode':'spoken',
                'confirmed_dialogue':['小安说「明天见。」']}
        source = '小安挥手，小安说「明天见。」门关上。'
        self.assertEqual(rewrite_dialogue(shot, source, '小安：明天见。', ''), '小安挥手，门关上。')
        self.assertEqual(rewrite_dialogue(shot, source, '小安：明天见。', '小安：下周见。'),
                         '小安挥手，小安说「下周见。」门关上。')
        with self.assertRaises(ValueError):
            rewrite_dialogue(shot, '小安说「未经确认的话」。', '小安：明天见。', '小安：下周见。')

    def test_final_wire_rechecks_frozen_raw_and_silent_dialogue_after_defaults(self):
        state = self.init()
        shot = state['video_shots'][0]
        freeze_confirmed_shot(shot, [], raw=shot['raw_prompt'], body=shot['prompt'], style_name=None)
        result = executor._submission_prompt(shot, [], [], state, has_ref_video=False)
        self.assertIn('一朵花缓缓开放', result)
        changed = deepcopy(shot)
        changed['shot_spec']['raw_prompt'] = '窗户关上了。'
        with self.assertRaises(ValueError):executor._submission_prompt(changed, [], [], state, has_ref_video=False)
        # The provider-specific transformation is the fault boundary under test.
        with patch.object(executor, 'apply_submission_defaults', return_value=result+'陌生人说「多出来的话」。'):
            with self.assertRaises(ValueError):executor._submission_prompt(shot, [], [], state, has_ref_video=False)

    def test_real_patch_clears_only_changed_local_confirmation_and_keeps_original_take(self):
        state = self.init()
        shot = state['video_shots'][0]
        freeze_confirmed_shot(shot, [], raw=shot['raw_prompt'], body=shot['prompt'], style_name=None)
        shot['takes'] = [{'task_id':'original-paid-task'}]
        orchestrator.save_run_state(state)
        updated = orchestrator.patch_run_stage(state['run_id'], 'script', {'items':[
            {'shot_id':shot['shot_id'], 'raw_prompt':'0-5s：全景，一朵花在风中摇摆。'}]})
        self.assertNotIn('confirmed_raw_prompt', updated['video_shots'][0])
        self.assertNotIn('confirmed_dialogue', updated['video_shots'][0])
        self.assertEqual(updated['video_shots'][0]['takes'], shot['takes'])


if __name__ == '__main__':unittest.main()

"""Actual pure compiler paths, frozen selections and paid-scope separation; no provider calls."""
from copy import deepcopy
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import generation_models, loader, orchestrator
from shared import agent_policy, generation_scope, generation_settings


def settings(image='seedream-5.0-pro', video='paiwo-v7'):
    with patch.dict(os.environ, {'XIAOBAI_IMAGE_MODEL':image, 'XIAOBAI_IMAGE_ALLOWED_MODELS':image,
                                'XIAOBAI_VIDEO_MODEL':video, 'XIAOBAI_VIDEO_ALLOWED_MODELS':video}):
        return {role:agent_policy.effective(role, None) for role in ('image', 'video')}


class GenerationSettings(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_LIBRARY_SYNC_ENABLED':'0'}))

    def test_estimate_uses_frozen_model_without_mutating_other_routes(self):
        base = loader.load_adapter_policy()
        original = deepcopy(base)
        dedicated = generation_models.apply(base, settings())
        other = generation_models.apply(base, settings(image='gpt-image-2-6-sunburst'))
        self.assertEqual(dedicated['credit_estimates']['image_per_task'], 60)
        self.assertEqual(other['credit_estimates']['image_per_task'], 25)
        self.assertEqual(dedicated['credit_estimates']['video_per_sec_by_resolution'],
                         {'480p':40, '720p':60, '1080p':120})
        alternate = generation_models.apply(base, settings(video='wan-3.0'))
        self.assertEqual(alternate['credit_estimates']['video_per_sec_by_resolution']['720p'], 75)
        self.assertEqual(base, original)
        for invalid in ({'720p':False}, {'720p':0}, {'bad':60}, []):
            changed = deepcopy(base)
            changed['credit_estimates']['video_per_sec_by_model']['paiwo-v7'] = invalid
            with self.assertRaisesRegex(ValueError, '视频'):
                generation_models.apply(changed, settings())
        self.assertEqual(dedicated['credit_estimates']['image_per_task_by_resolution'], {'1K':30, '2K':60})
        self.assertEqual(other['credit_estimates']['image_per_task_by_resolution'], {})
        for invalid in ({'1K':False}, {'1K':0}, {'2K':'30'}, {'3K':45}, []):
            changed = deepcopy(base)
            changed['credit_estimates']['image_per_task_by_model_and_resolution']['seedream-5.0-pro'] = invalid
            with self.assertRaisesRegex(ValueError, '生图'):
                generation_models.apply(changed, settings())
        for invalid in (0, -2, True, '60'):
            base['credit_estimates']['image_per_task_by_model']['seedream-5.0-pro'] = invalid
            with self.assertRaisesRegex(ValueError, '积分估算'):
                generation_models.apply(base, settings())

    def test_mixed_resolution_estimates_do_not_override_direct_pricing(self):
        from core import design_settings
        from test_direct_story import build

        with tempfile.TemporaryDirectory() as directory, patch.object(orchestrator, 'RUNS_ROOT', Path(directory)):
            frozen = settings()
            policy = loader.load_adapter_policy(frozen)
            state = orchestrator.init_run_plan(blueprint_id='free_create', max_shots=1, generation_settings=frozen)
            run = state['run_id']
            for name, size in [('first','1K'), ('second','2K'), ('third','4K')]:
                state = orchestrator.patch_run_stage(run, 'add_ref_image',
                    {'design_id':name, 'prompt':'blue vase', 'image_resolution':size, 'aspect_ratio':'1:1'})
            tasks = state['design_image_stage']
            self.assertEqual(orchestrator.estimate_plan_credits(state)['design_image_credits'], 150)
            default = deepcopy(state)
            default['design_image_stage'][0]['uses_default_image_resolution'] = True
            self.assertEqual(orchestrator.estimate_plan_credits(default)['design_image_credits'], 180)
            self.assertEqual([design_settings.estimated_credits(task, policy, 60) for task in tasks], [30, 60, 60])
            # A compiler estimate cannot authorize unsupported profiles or omit a target.
            policy_for = Mock()
            with self.assertRaisesRegex(ValueError, '分辨率'):
                build(state, run_id=run, policy_for=policy_for)
            policy_for.assert_not_called()
            self.assertEqual(orchestrator.load_run_state(run), state)

    def test_direct_batch_prices_each_profile_once_and_replays_settled_takes(self):
        from shared.credit_pricing import credit_units
        from shared.direct_batch import compile_batch
        from test_direct_story import build
        from test_direct_takes import fixture, update

        state = orchestrator.init_run_plan(blueprint_id='free_create', generation_settings=settings(),
                                           run_id='run', max_shots=1, _persist=False)
        for name in ('first', 'second', 'third'):
            orchestrator._apply_patch_stage_in_memory(state, {}, stage='add_ref_image', payload=dict(
                design_id=name, prompt='blue vase', image_resolution='2K', aspect_ratio='1:1'))
        state['design_image_stage'][1]['image_resolution'] = '960x960'
        plans = build(state).plans
        self.assertEqual([p.intent.resolution for p in plans], ['2048x2048', '960x960', '2048x2048'])
        batch = compile_batch(plans)
        self.assertEqual(batch.targets, ('first', 'second', 'third'))
        self.assertEqual(batch.amounts, (credit_units(2),) * 3)
        self.assertEqual(batch.units, credit_units(6))
        job, assets = fixture(state)
        updated, files = update(state, job, assets)
        self.assertEqual(orchestrator.estimate_plan_credits(updated)['design_image_credits'], 0)
        self.assertEqual([len(item['takes']) for item in updated['design_image_stage']], [1, 1, 1])
        self.assertEqual(updated.get('credits_spent'), state.get('credits_spent'))
        self.assertEqual((updated, files), update(updated, job, assets, files))

    def test_supported_routes_do_not_fall_back_to_unselected_models(self):
        frozen = settings()
        policy = loader.load_adapter_policy(frozen)
        for bucket in policy['image_routes'].values():
            self.assertEqual({bucket[tier]['model'] for tier in generation_models.TIERS}, {'seedream-5.0-pro'})
        for mode in ('原片视觉换角', '多图配干声重拍', '定妆图生视频', '文生视频'):
            routes = orchestrator._resolve_video_routes(policy, mode, 'standard', 6, '720p', '16:9', '原生配音')
            self.assertEqual({route['model'] for route in routes.values()}, {'paiwo-v7'})
        with self.assertRaises(ValueError):
            orchestrator._resolve_video_routes(policy, '文生视频', 'standard', 61, '720p', '16:9', '原生配音')
        altered = deepcopy(frozen)
        altered['video']['model'] = 'wan-3.0'
        with self.assertRaises(ValueError):generation_settings.validate(altered)

    def test_frozen_options_intersect_selected_modes_and_reject_duration_injection(self):
        snapshot = settings(video='kling-v3-omni')['video']
        modes = ['原片视觉换角', '定妆图生视频']
        self.assertEqual(generation_settings.video_options(snapshot, modes)['duration_sec'], [5, 10])
        scope = {'generation_settings': snapshot, 'phase': 'batch', 'domain': 'video', 'shot_ids': ['a','b']}
        with self.assertRaises(ValueError):
            generation_settings.video_settings_patch(scope, {'duration_sec':15}, modes)
        self.assertEqual(generation_settings.video_options(settings(video='sed2-5')['video'], modes)['duration_sec'], [])

    def test_explicit_silence_survives_budget_duration_and_model_rebinding(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(orchestrator, 'RUNS_ROOT', Path(directory)):
            state = orchestrator.init_run_plan(blueprint_id='free_create', generation_settings=settings(),
                script_shots=[{'shot_id':'one', 'duration_sec':5, 'visual_action':'转身', 'enable_audio':False}])
            shot = state['video_shots'][0]
            shot['generation_mode'] = '原片视觉换角'
            shot['shot_spec']['audio_enabled'] = False
            state['sound_mode'] = '原生配音'
            orchestrator.save_run_state(state)
            for stage, payload in [('budget', {'resolution':'720p'}),
                                   ('shot_refs', {'duration_sec':10,'shot_ids':[shot['shot_id']]}),
                                   ('generation_models', settings(video='wan-3.0'))]:
                state = orchestrator.patch_run_stage(state['run_id'], stage, payload)
                route = state['video_shots'][0]['adapter_routes']['primary']
                self.assertFalse(route['params'].get('sound'), stage)

    def test_new_plan_patch_and_restart_keep_frozen_models(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(orchestrator, 'RUNS_ROOT', Path(directory)):
            frozen = settings(video='sed2')
            state = orchestrator.init_run_plan(blueprint_id='free_create', max_shots=1, generation_settings=frozen)
            original = deepcopy(state['generation_settings'])
            with patch.dict(os.environ, {'XIAOBAI_VIDEO_MODEL':'paiwo-v7'}):
                state = orchestrator.patch_run_stage(state['run_id'], 'add_ref_image', {'title':'道具', 'prompt':'blue vase'})
            self.assertEqual(state['generation_settings'], original)
            self.assertEqual(state['design_image_stage'][-1]['adapter_routes']['primary']['model'], 'seedream-5.0-pro')
            self.assertEqual({route['model'] for shot in state['video_shots'] for route in shot['adapter_routes'].values()}, {'sed2'})
            state['video_shots'][0]['takes'] = [{'task_id':'original-paid-task', 'local_path':'original.mp4'}]
            orchestrator.save_run_state(state)
            updated = orchestrator.patch_run_stage(state['run_id'], 'generation_models', settings())
            self.assertEqual(updated['video_shots'][0]['takes'], state['video_shots'][0]['takes'])
            self.assertEqual(updated['video_shots'][0]['adapter_routes']['primary']['model'], 'paiwo-v7')

    def test_only_same_domain_setting_changes_invalidate_paid_scope(self):
        state = {'run_id':'frozen', 'plan_version':1, 'aspect_ratio':'16:9', 'resolution':'720p',
                 'generation_settings':settings(), 'design_image_stage':[{'design_id':'image', 'prompt':'room'}],
                 'video_shots':[{'shot_id':'video', 'shot_state':'generate', 'prompt':'walk', 'duration_sec':6}]}
        before = generation_scope.prepare(state, {})
        image = generation_scope.freeze(before, 'image', 'design', ['image'])
        video = generation_scope.freeze(before, 'video', 'smoke', ['video'])
        state['generation_settings'] = settings(video='sed2')
        updated = generation_scope.prepare(state, {})
        self.assertTrue(generation_scope.matches(updated, image))
        self.assertFalse(generation_scope.matches(updated, video))

    def test_model_change_that_would_truncate_shot_does_not_save(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(orchestrator, 'RUNS_ROOT', Path(directory)):
            state = orchestrator.init_run_plan(blueprint_id='free_create', max_shots=1, generation_settings=settings())
            state['video_shots'][0]['duration_sec'] = 20
            orchestrator.save_run_state(state)
            path = Path(directory) / state['run_id'] / 'run_state.json'
            original = path.read_bytes()
            with self.assertRaises(ValueError):
                orchestrator.patch_run_stage(state['run_id'], 'generation_models', settings(video='sed2'))
            self.assertEqual(path.read_bytes(), original)


if __name__ == '__main__':unittest.main()

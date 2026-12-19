"""Source image behavior through the real compiler and executor, controlled provider."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import design_settings as images, executor, orchestrator
from shared.generation_settings import needs_image_settings
from test_generation_settings import settings


class DesignSettings(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_LIBRARY_SYNC_ENABLED': '0'}))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(orchestrator, 'RUNS_ROOT', self.root))
        self.state = orchestrator.init_run_plan(blueprint_id='free_create', max_shots=1,
                                                 generation_settings=settings())
        self.run = self.state['run_id']

    def add(self, **extra):
        self.state = orchestrator.patch_run_stage(self.run, 'add_ref_image', {
            'design_id': 'portrait', 'title': '人物定妆', 'layer_role': 'lead',
            'prompt': '灯塔守望人穿着雨衣，背景为远处的码头，手拿望远镜。', **extra})
        return self.state['design_image_stage'][-1]

    def test_character_defaults_remove_scenic_background_preserve_identity_and_are_idempotent(self):
        design = self.add()
        self.assertEqual(design['aspect_ratio'], '3:4')
        self.assertTrue(design['uses_default_aspect_ratio'])
        self.assertNotIn('背景为远处的码头', design['prompt'])
        self.assertIn('灯塔守望人穿着雨衣', design['prompt'])
        self.assertIn('手拿望远镜', design['prompt'])
        self.assertEqual(design['prompt'].count(images.CHARACTER_BACKDROP), 1)
        self.assertFalse(needs_image_settings(self.state))
        before = deepcopy(self.state)
        self.assertFalse(images.normalize_pending(self.state))
        self.assertEqual(self.state, before)

    def test_explicit_clean_background_and_group_scene_exemptions(self):
        for background in ('暗色背景', '暗底', '深暗背景', '透明背景', '背景为纯白色', 'Studio backdrop'):
            with self.subTest(background=background):
                clean, warning = images.pure_backdrop('蓝衣，背景为港口，' + background)
                self.assertEqual(clean, '蓝衣，' + background)
                self.assertTrue(warning)
                clean, _ = images.pure_backdrop('蓝衣，' + background + '\n' + images.CHARACTER_BACKDROP)
                self.assertEqual(clean, '蓝衣，' + background)
        for role, title in (('lead', '场景空镜'), ('supporting', '群像'), ('scene', '海岸'),
                            ('prop', '灯'), ('style', '水彩画风'), (None, '日落')):
            design = {'layer_role': role, 'title': title, 'prompt': '背景为海岸，金色夕阳。'}
            images.apply(design, {}, {'aspect_ratio': '9:16'})
            self.assertEqual(design['prompt'], '背景为海岸，金色夕阳。')
            self.assertEqual(design['aspect_ratio'], '9:16')

    def test_sheet_defaults_explicit_settings_and_route_defaults(self):
        design = self.add(title='人物三视图', aspect_ratio='portrait', image_resolution='4k', image_quality='medium')
        self.assertEqual((design['aspect_ratio'], design['image_resolution'], design['image_quality']),
                         ('3:4', '4K', 'medium'))
        self.assertNotIn('uses_default_aspect_ratio', design)
        sheet = {'title': '人物多视角', 'layer_role': 'lead', 'prompt': '红围巾，纯黑色背景。'}
        images.apply(sheet, {}, self.state)
        self.assertEqual(sheet['aspect_ratio'], '16:9')
        route = {'model': 'owned', 'params': {'size': '1K', 'quality': 'medium'},
                 'updream_field_map': {'aspect_ratio_field': 'shape', 'resolution_field': 'size',
                                      'quality_field': 'quality', 'ref_images_field': 'images'}}
        _, actual = images.route_params(sheet, route, {}, '9:16', ['https://example.invalid/owned'])
        self.assertEqual(actual, {'shape': '16:9', 'size': '1K', 'quality': 'medium',
                                  'images': ['https://example.invalid/owned']})
        _, actual = images.route_params(design, route, {}, '9:16', [])
        self.assertEqual(actual, {'shape': '3:4', 'size': '4K', 'quality': 'medium'})

    def test_invalid_or_completed_batch_target_leaves_exact_saved_bytes_unchanged(self):
        self.add()
        saved = orchestrator.run_dir_of(self.run) / 'run_state.json'
        for payload in ({'image_resolution': '8K'}, {'image_quality': True}, {'aspect_ratio': '4:5'},
                        {'image_resolution': '2K', 'design_ids': ['missing']},
                        {'image_resolution': '2K', 'design_ids': ['portrait', 'portrait']}, {}):
            before = saved.read_bytes()
            with self.assertRaises(ValueError):
                orchestrator.patch_run_stage(self.run, 'image_settings', payload)
            self.assertEqual(saved.read_bytes(), before)
        for fields in ({'status': 'completed'}, {'enabled': False}, {'active_task_id': 'original-unknown'}):
            state = deepcopy(self.state)
            state['design_image_stage'][-1].update(fields)
            orchestrator.save_run_state(state)
            before = saved.read_bytes()
            with self.assertRaises(ValueError):
                orchestrator.patch_run_stage(self.run, 'image_settings',
                                            {'design_ids': ['portrait'], 'image_resolution': '4K'})
            self.assertEqual(saved.read_bytes(), before)

    def test_ratio_change_preserves_explicit_character_completed_and_original_task(self):
        self.add()
        original = {'design_id': 'old', 'status': 'completed', 'prompt': 'old',
                    'takes': [{'task_id': 'original', 'prompt': 'original body'}]}
        inflight = {'design_id': 'unknown', 'active_task_id': 'original-unknown', 'prompt': 'original body'}
        explicit = {'design_id': 'explicit', 'aspect_ratio': '4:3', 'prompt': 'empty scene'}
        scene = {'design_id': 'scene', 'prompt': 'empty room'}
        self.state['design_image_stage'].extend([deepcopy(original), deepcopy(inflight), explicit, scene])
        images.normalize_pending(self.state)
        self.state['aspect_ratio'] = '9:16'
        images.normalize_pending(self.state)
        designs = {item['design_id']: item for item in self.state['design_image_stage']}
        self.assertEqual(designs['portrait']['aspect_ratio'], '3:4')
        self.assertEqual(designs['scene']['aspect_ratio'], '9:16')
        self.assertEqual(designs['explicit']['aspect_ratio'], '4:3')
        self.assertEqual(designs['old'], original)
        self.assertEqual(designs['unknown'], inflight)

    def test_self_edit_pins_selected_take_and_preserves_real_dependency_cycles(self):
        from shared import generation_scope
        design = self.add()
        takes = [dict(take_id=f'portrait_v{i}',version=i,media_job_id=f'old-job-{i}',task_id=f'old-task-{i}',
                      local_path=str(orchestrator.run_dir_of(self.run)/'generated'/f'portrait_v{i}.png'),
                      result_url=f'https://example.invalid/v{i}.png') for i in (1,2)]
        design.update(takes=takes,active_take_index=0,status='completed',
                      local_path=takes[0]['local_path'],result_url=takes[0]['result_url'])
        orchestrator.save_run_state(self.state)
        for stage,token in [('qc_repair','design:portrait'),('update_ref_image',{'ref_token':'ref:portrait'})]:
            orchestrator.save_run_state(self.state)
            state = orchestrator.patch_run_stage(self.run, stage, dict(design_id='portrait',
                source_refs=[token],issue='眼镜反光',prompt='镜片清晰'))
            current = state['design_image_stage'][0]
            self.assertEqual(generation_scope.dependencies(current),[])
            ref, = current['ref_images']
            self.assertEqual(ref['source_take']['task_id'],'old-task-1')
            self.assertEqual(ref['local_path'], takes[0]['local_path'])
            self.assertEqual(executor._resolve_ref_https_url(ref),takes[0]['result_url'])
            prepared = generation_scope.prepare(state,{})
            frozen = generation_scope.freeze(prepared,'image','repair',['portrait'])
            ref['source_take']['task_id'] = 'changed'
            self.assertFalse(generation_scope.matches(generation_scope.prepare(state,{}),frozen))
            ref['stage_ref'] = 'design:portrait'
            with self.assertRaisesRegex(ValueError,'循环'):
                generation_scope.prepare(state,{})

    def test_self_edit_without_original_identity_preserves_state(self):
        self.add()
        path = orchestrator.run_dir_of(self.run)/'run_state.json'
        original = path.read_bytes()
        with self.assertRaisesRegex(ValueError,'原版本'):
            orchestrator.patch_run_stage(self.run,'qc_repair',dict(design_id='portrait',
                source_refs=['design:portrait'],issue='调整衣领'))
        self.assertEqual(path.read_bytes(),original)

    def test_actual_executor_uses_compiled_body_and_per_design_parameters(self):
        design = self.add(aspect_ratio='4:3', image_resolution='4K', image_quality='medium')
        # This route explicitly supports all three knobs; the provider is a controlled callable.
        design['adapter_routes'] = {'primary': {'model': 'owned-image',
            'params': {'image_quality': 'high', 'image_resolution': '2K'},
            'updream_field_map': {'aspect_ratio': 'ratio', 'resolution': 'image_resolution', 'quality': 'image_quality'}}}
        orchestrator.save_run_state(self.state)
        submissions = []
        def runner(command):
            self.assertIn('generate', command)
            submissions.append((command[command.index('--prompt') + 1],
                json.loads(Path(command[command.index('--params-json') + 1]).read_text())))
            return {'ok': True, 'data': {'task_id': 'owned-task', 'result_url': 'https://example.invalid/owned.png'}}
        def download(url, path):
            self.assertEqual(url, 'https://example.invalid/owned.png')
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'owned controlled result')
            return path
        with patch.object(executor, '_download_url', side_effect=download):
            result = executor._execute_single_design_image(self.run, orchestrator.run_dir_of(self.run),
                design, '16:9', executor.load_adapter_policy(), None, False, runner)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(submissions, [(design['prompt'], {
            'ratio': '4:3', 'image_resolution': '4K', 'image_quality': 'medium'})])
        self.assertEqual(design['prompt'], self.state['design_image_stage'][-1]['prompt'])


if __name__ == '__main__':
    unittest.main()

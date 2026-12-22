"""Source image behavior through the real compiler and local provider request builder."""
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import design_settings as images, orchestrator
from shared.generation_settings import needs_image_settings
from test_generation_settings import settings


class DesignSettings(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_LIBRARY_SYNC_ENABLED': '0'}))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(orchestrator, 'RUNS_ROOT', self.root/'runs'))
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
        from shared import direct_takes, objects
        takes = []
        for i in (1,2):
            folder = orchestrator.run_dir_of(self.run)/'generated'
            folder.mkdir(exist_ok=True)
            path = folder/f'portrait_v{i}.png'
            path.write_bytes(f'platform-image-{i}'.encode())
            _, take = direct_takes._record(self.run,'portrait',i,'png',str(i)*32,
                                          'seedream-5.0-pro','ark-image',design['prompt'],objects.digest(path))
            takes.append(dict(take,local_path=str(path)))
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
            self.assertEqual(ref['source_take']['task_id'],takes[0]['task_id'])
            self.assertEqual(ref['local_path'], takes[0]['local_path'])
            self.assertEqual(ref['source_take']['sha256'],takes[0]['sha256'])
            self.assertNotIn('uploaded_url',ref)
            self.assertNotIn('cloud_asset_id',ref)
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

    def test_actual_adapter_uses_compiled_body_and_per_design_parameters(self):
        from shared import direct_story
        from test_direct_media_adapters import adapter
        api = adapter('ark-image')
        design = self.add(aspect_ratio='1:1', image_resolution='2K')
        intent = direct_story._image(design, api.route, design['prompt'], None)
        body = json.loads(api.prepare(intent).body)
        self.assertEqual((body['prompt'],body['size']), (design['prompt'],'2048x2048'))
        self.assertNotIn('quality',body)
        for change in (dict(aspect_ratio='4:3'),dict(image_resolution='4K'),
                       dict(uses_default_image_quality=False,image_quality='medium')):
            with self.assertRaises(ValueError):
                api.prepare(direct_story._image(dict(design,**change),api.route,design['prompt'],None))

    def test_external_links_never_authorize_reference_download(self):
        url = 'https://private-invalid.example/object'
        with patch('urllib.request.urlopen',side_effect=AssertionError):
            for spec in (url,dict(uploaded_url=url),dict(image_url=url)):
                with self.assertRaisesRegex(ValueError,'原件') as caught:
                    orchestrator._resolve_source_ref_specs(self.state,[spec])
                self.assertNotIn(url,str(caught.exception))


if __name__ == '__main__':
    unittest.main()

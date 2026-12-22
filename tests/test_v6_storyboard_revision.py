"""Actual compiler revision, immutable history and failure boundaries; no providers."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import orchestrator
from shared import db, generation_scope, runtime_config


class StoryboardRevision(unittest.TestCase):
    def test_raw_prompt_revision_is_compiled_instead_of_prior_action_or_confirmation(self):
        from core.confirmed_dialogue import freeze_confirmed_shot
        for blueprint in ('free_create', 'owned-template'):
            with self.subTest(blueprint=blueprint):
                original = deepcopy(self.state)
                original['blueprint_id'] = blueprint
                shot = original['video_shots'][0]
                shot['raw_prompt'] = shot['shot_spec']['raw_prompt'] = '旧动作，窗户关上了。'
                freeze_confirmed_shot(shot, [], raw=shot['raw_prompt'], body=shot['prompt'], style_name=None)
                orchestrator.save_run_state(original)
                row = self.shot('a', raw_prompt='0-8s：全景，日光照向森林。',
                    source_scene_ids=['scene_1'], dialogue_refs=[], action_refs=[],
                    allowed_visual_texts=[], script_review_required=True)
                result = orchestrator.replace_storyboard_revision('film', self.envelope([row], original))
                updated = result['video_shots'][0]
                self.assertIn('日光照向森林', updated['prompt'])
                self.assertNotIn('窗户关上', updated['prompt'])
                self.assertEqual(updated['raw_prompt'], updated['shot_spec']['raw_prompt'])
                self.assertNotIn('confirmed_dialogue', updated)

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.runs = patch.object(orchestrator, 'RUNS_ROOT', self.root / 'runs')
        self.runs.start()
        self.addCleanup(self.runs.stop)
        self.state = orchestrator.init_run_plan(blueprint_id='free_create',run_id='film',
            script_shots=[self.shot('a'),self.shot('removed')],_persist=False)
        self.state['generation_auth'] = {'scope':'batch','scopes':{'video':{'approved':True},'image':{'approved':True}}}
        self.state['cancel_requested'] = True
        self.state['material_version_pins'] = {'platform':'original-version','character':'original-version'}
        self.path = self.root / 'runs/film/run_state.json'
        self.movie = self.path.parent / 'generated/a_v7.mp4'
        self.movie.parent.mkdir(parents=True)
        self.movie.write_bytes(b'original paid movie')
        self.state['video_shots'][0].update(status='completed',active_take_index=0,takes=[{
            'take_id':'a_v7','version':7,'task_id':'paid-original','media_job_id':'job-original',
            'local_path':str(self.movie),'result_url':'https://original.invalid/movie'}])
        self.state['video_shots'][1]['takes'] = [{'take_id':'removed_v9','version':9,'task_id':'paid-removed',
                                                'media_job_id':'job-removed','local_path':'original-removed.mp4'}]
        orchestrator.save_run_state(self.state)

    def shot(self, identifier, **extra):
        return {'shot_id':identifier,'duration_sec':8,'visual_action':'沿着窗边向前走',
                'dialogue_mode':'none','enable_audio':False,**extra}

    def envelope(self, rows=None, state=None, revision=2):
        state = state or orchestrator.load_run_state('film')
        return {'task_id':'storyboard-task','revision':revision,'expected_plan_version':state['plan_version'],
                'expected_state_hash':db.fingerprint(state),'artifact':{
                    'script_shots':rows or [self.shot('new'),self.shot('a',continue_from_shot='new',
                        beats=[{'t':'0-8s','action':'转身看向门外'}],blocking='站在画面右侧')],
                    'script_doc':{'title':'修订后的故事','concept_direction':'保持空间一致','highlights':['连续动作']},
                    'staging_bible':{'setting':'室内','layout_axes':'窗在左，门在右'}}}

    def test_replace_exact_order_count_archive_all_original_identity_and_recompile(self):
        before = self.path.read_bytes()
        request = self.envelope([self.shot('new'),self.shot('a',continue_from_shot='new',
            beats=[{'t':'0-8s','action':'转身看向门外'}],blocking='站在画面右侧'),self.shot('third')])
        frozen = generation_scope.freeze(generation_scope.prepare(self.state,{}),'video','batch',['a'])
        result = orchestrator.replace_storyboard_revision('film',request)
        self.assertEqual([shot['shot_id'] for shot in result['video_shots']],['new','a','third'])
        self.assertEqual([shot['shot_id'] for shot in result['post_assembly']['video_sequence']],['new','a','third'])
        self.assertEqual([shot['shot_id'] for shot in result['script_doc']['shots_outline']],['new','a','third'])
        shot = result['video_shots'][1]
        self.assertEqual(shot['continue_from_shot'],'new')
        self.assertIn('0-8s',shot['prompt'])
        self.assertIn('窗在左',shot['prompt'])
        self.assertEqual(shot['takes'],[])
        self.assertIsNone(shot['active_take_index'])
        self.assertEqual(shot['take_version_floor'],7)
        self.assertTrue(result['generation_auth']['stale'])
        self.assertTrue(result['generation_auth']['scopes']['image']['stale'])
        self.assertFalse(generation_scope.matches(generation_scope.prepare(result,{}),frozen))
        self.assertTrue(result['cancel_requested'])
        self.assertEqual(result['material_version_pins'],self.state['material_version_pins'])
        archived = result['storyboard_history']['latest']
        self.assertEqual(archived['removed_shot_ids'],['removed'])
        self.assertEqual((self.root / archived['path']).read_bytes(),before)
        self.assertEqual(archived['sha256'],hashlib.sha256(before).hexdigest())
        self.assertEqual(self.movie.read_bytes(),b'original paid movie')
        self.assertEqual(orchestrator.replace_storyboard_revision('film',request),result)
        self.assertEqual(len(list(self.path.parent.glob('history/storyboard/*.snapshot'))),1)

    def test_global_design_survives_single_bound_shot_and_revision_without_local_leak(self):
        state = deepcopy(self.state)
        binding = {'pack_id':'pinned-char','name':'角色甲','anchor':'主角','features':'蓝衣','proportions':'正常'}
        original = {'pack_id':'pinned-char','cloud_asset_id':'asset://original-version','view_id':'locked-v1'}
        for shot in state['video_shots']:
            shot['shot_spec']['slot_bindings'] = {'hero':[binding]}
        state['video_shots'][0]['superseded_ref_images'] = [original]
        state['video_shots'][0]['ref_images'] = [{'stage_ref':'design:private','replaces_pack_id':'pinned-char'}]
        state['design_image_stage'] = [
            dict(design_id='private',shot_id='a',bind_to_shots_all=False,bind_to_shots=['a'],replaces_pack_id='pinned-char'),
            dict(design_id='scene',shot_id='removed',bind_to_shots_all=True,bind_to_shots=['removed'],layer_role='scene')]
        orchestrator.save_run_state(state)
        with patch.object(orchestrator,'load_all_characters',side_effect=AssertionError('No current catalog lookup')):
            result = orchestrator.replace_storyboard_revision('film', self.envelope([
                self.shot('new',present_slots=['hero']),self.shot('empty',present_slots=[])]))
        self.assertEqual([d['design_id'] for d in result['design_image_stage']],['scene'])
        self.assertEqual(result['design_image_stage'][0]['bind_to_shots'],['new','empty'])
        for shot in result['video_shots']:
            self.assertEqual(shot['depends_on_design_ids'],['scene'])
            self.assertEqual([r for r in shot['ref_images'] if r.get('pack_id')],[original] if shot['shot_id']=='new' else [])
            self.assertEqual(shot['generation_mode'],'定妆图生视频')

    def test_removed_then_restored_id_keeps_version_floor_without_growing_take_history(self):
        first = orchestrator.replace_storyboard_revision('film',self.envelope([self.shot('a')]))
        second = orchestrator.replace_storyboard_revision('film',self.envelope([self.shot('removed')],first,3))
        self.assertEqual(second['video_shots'][0]['take_version_floor'],9)
        self.assertEqual(second['video_shots'][0]['takes'],[])
        self.assertEqual(second['storyboard_history']['count'],2)
        latest = json.loads((self.root / second['storyboard_history']['latest']['path']).read_text())
        previous = json.loads((self.root / latest['storyboard_history']['latest']['path']).read_text())
        self.assertEqual(previous['video_shots'][1]['takes'][0]['media_job_id'],'job-removed')
        self.assertNotIn('history',second['storyboard_history'])

    def test_invalid_graph_slot_shape_and_unsupported_blueprint_leave_bytes_intact(self):
        original = self.path.read_bytes()
        variants = [[self.shot('a',continue_from_shot='absent')],
                    [self.shot('a',continue_from_shot='b'),self.shot('b',continue_from_shot='a')],
                    [self.shot('a'),self.shot('a')], [self.shot('a',present_slots=[1])],
                    [self.shot('a',present_slots=['abstract'] * 25)],
                    [self.shot('a',requires_source_video=True)], [self.shot('a',duration_sec=float('inf'))]]
        for rows in variants:
            with self.subTest(rows=rows),self.assertRaises(ValueError):
                orchestrator.replace_storyboard_revision('film',self.envelope(rows))
            self.assertEqual(self.path.read_bytes(),original)
        changed = deepcopy(self.state)
        changed['blueprint_id'] = 'pinned-template'
        orchestrator.save_run_state(changed)
        original = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError,'允许 shot_id'):
            orchestrator.replace_storyboard_revision('film',self.envelope())
        self.assertEqual(self.path.read_bytes(),original)
        self.assertFalse((self.path.parent / 'history').exists())

    def test_template_and_blend_patch_only_exact_existing_shots_keep_original_sources(self):
        for blueprint in ('pinned-template', 'blended_plan'):
            with self.subTest(blueprint=blueprint):
                state = deepcopy(self.state)
                state['blueprint_id'] = blueprint
                state['segments'] = [{'segment_id':'original-segment','blueprint_id':'pinned-template'}]
                target = state['video_shots'][0]
                target.update(source_clip_local='original-source.mp4', source_clip_asset_id='original-asset',
                              uploaded_clip_url='https://original.invalid/source', requires_source_video=True,
                              generated_local_path=str(self.movie), result_url='https://original.invalid/old-take')
                target['shot_spec']['mode'] = target['generation_mode'] = '原片视觉换角'
                orchestrator.save_run_state(state)
                original = self.path.read_bytes()
                request = self.envelope([self.shot('a', requires_source_video=True,
                    visual_action='走到门边并转身', blocking='门边', beats=[{'t':'0-8s','action':'转身'}])])
                with patch.object(orchestrator, 'load_blueprint', side_effect=AssertionError('No catalog refresh')):
                    result = orchestrator.replace_storyboard_revision('film', request)
                self.assertEqual([row['shot_id'] for row in result['video_shots']], ['a','removed'])
                self.assertEqual(result['video_shots'][1], state['video_shots'][1])
                self.assertEqual(result['segments'], state['segments'])
                revised = result['video_shots'][0]
                for field in ('source_clip_local','source_clip_asset_id','uploaded_clip_url','ref_images'):
                    self.assertEqual(revised[field],target[field])
                self.assertIn('门边',revised['prompt'])
                self.assertIn('参考视频1',revised['prompt'])
                self.assertEqual(revised['takes'],[])
                self.assertNotIn('generated_local_path', revised)
                self.assertEqual(revised['take_version_floor'],7)
                self.assertEqual(result['storyboard_revision_scope'], {'semantics':'patch_existing','shot_ids':['a']})
                self.assertEqual(result['storyboard_history']['latest']['removed_shot_ids'],[])
                self.assertEqual((self.root/result['storyboard_history']['latest']['path']).read_bytes(), original)
                self.assertEqual(orchestrator.replace_storyboard_revision('film',request),result)
                self.assertTrue(result['generation_auth']['stale'])
                self.assertEqual(self.movie.read_bytes(),b'original paid movie')

    def test_existing_patch_unknown_source_mapping_slot_change_and_graph_reject_atomically(self):
        state = deepcopy(self.state)
        state['blueprint_id'] = 'pinned-template'
        state['video_shots'][0]['source_clip_asset_id'] = 'original-asset'
        state['video_shots'][0]['requires_source_video'] = True
        orchestrator.save_run_state(state)
        original = self.path.read_bytes()
        invalid = [self.shot('unknown'), self.shot('a',requires_source_video=False),
                   self.shot('removed',requires_source_video=True),
                   self.shot('a',requires_source_video=True,present_slots=['new-slot']),
                   self.shot('a',requires_source_video=True,continue_from_shot='unknown')]
        for row in invalid:
            with self.subTest(row=row),self.assertRaises(ValueError):
                orchestrator.replace_storyboard_revision('film',self.envelope([row]))
            self.assertEqual(self.path.read_bytes(),original)
        self.assertFalse((self.path.parent/'history').exists())

    def test_abstract_cast_matches_initial_free_creation_without_fabricating_bindings(self):
        slots = ['Slot_Lead_A', 'Slot_Support_B']
        row = self.shot('ticket_closeup', present_slots=slots)
        initial = orchestrator.init_run_plan(blueprint_id='free_create',run_id='initial',
                                             script_shots=[row],_persist=False)
        original = self.path.read_bytes()
        with patch.object(orchestrator,'load_all_characters',side_effect=AssertionError('No catalog lookup')):
            result = orchestrator.replace_storyboard_revision('film',self.envelope([row]))
        shot = result['video_shots'][0]
        for field in ('present_slots','present_pack_ids'):
            self.assertEqual(shot[field], initial['video_shots'][0][field])
        self.assertEqual(shot['present_slots'], slots)
        self.assertEqual(shot['present_pack_ids'], [])
        self.assertEqual(shot['shot_spec']['slot_bindings'], {})
        self.assertEqual(shot['shot_spec']['present_slots'], [])
        self.assertEqual(result['storyboard_slot_bindings'], {})
        self.assertEqual(shot['ref_images'], [])
        self.assertEqual((self.root / result['storyboard_history']['latest']['path']).read_bytes(), original)

    def test_model_patch_boolean_and_stale_envelope_cannot_replace(self):
        original = self.path.read_bytes()
        with self.assertRaises((ValueError,KeyError)):
            orchestrator.patch_run_stage('film','script',{'replace_all':True,'items':[self.shot('new')]})
        with self.assertRaises(ValueError):
            orchestrator.patch_run_stage('film','storyboard_replace',self.envelope())
        for field, value in [('expected_plan_version',0),('expected_state_hash','bad')]:
            request = self.envelope()
            request[field] = value
            with self.assertRaisesRegex(ValueError,'原计划已更新'):
                orchestrator.replace_storyboard_revision('film',request)
        self.assertEqual(self.path.read_bytes(),original)

    def test_write_failure_and_conflicting_archive_preserve_plan_and_original_media(self):
        original = self.path.read_bytes()
        request = self.envelope()
        with patch.object(orchestrator,'save_run_state',side_effect=OSError('injected disk failure')):
            with self.assertRaises(OSError):orchestrator.replace_storyboard_revision('film',request)
        self.assertEqual(self.path.read_bytes(),original)
        archives = list(self.path.parent.glob('history/storyboard/*.snapshot'))
        self.assertEqual(len(archives),1)
        self.assertEqual(archives[0].read_bytes(),original)
        archives[0].write_bytes(b'conflicting archive')
        with self.assertRaisesRegex(ValueError,'历史文件冲突'):
            orchestrator.replace_storyboard_revision('film',request)
        self.assertEqual(self.path.read_bytes(),original)
        archives[0].write_bytes(original)
        result = orchestrator.replace_storyboard_revision('film',request)
        self.assertEqual(result['storyboard_history']['count'],1)
        self.assertEqual(self.movie.read_bytes(),b'original paid movie')

    def test_history_count_and_state_byte_limits_reject_without_mutation(self):
        first = orchestrator.replace_storyboard_revision('film',self.envelope())
        original = self.path.read_bytes()
        read_value = runtime_config.value
        for key, limit in [('STORYBOARD_REVISION_HISTORY_LIMIT',1),('STORYBOARD_REVISION_STATE_BYTES',32),
                           ('STORYBOARD_REVISION_HISTORY_BYTES',1)]:
            with self.subTest(key=key),patch.object(runtime_config,'value',side_effect=lambda name: limit if name == key else read_value(name)):
                with self.assertRaises(ValueError):
                    orchestrator.replace_storyboard_revision('film',self.envelope([self.shot('a')],first,3))
            self.assertEqual(self.path.read_bytes(),original)

    def test_exact_bound_character_refs_survive_without_catalog_lookup(self):
        state = deepcopy(self.state)
        binding = {'pack_id':'pinned-char','name':'角色甲','anchor':'主角','features':'蓝衣','proportions':'正常'}
        ref = {'pack_id':'pinned-char','cloud_asset_id':'asset://original-version','view_id':'locked-v1','owner_name':'角色甲'}
        for shot in state['video_shots']:
            shot['shot_spec']['slot_bindings'] = {'hero':[binding]}
            shot['ref_images'] = [ref]
        state['bound_characters'] = [{'pack_id':'pinned-char','canonical_name':'角色甲','selected_view_id':'locked-v1'}]
        orchestrator.save_run_state(state)
        original = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError,'未绑定的角色槽位'):
            orchestrator.replace_storyboard_revision('film',self.envelope([self.shot('new',present_slots=['abstract'])]))
        self.assertEqual(self.path.read_bytes(), original)
        with patch.object(orchestrator,'load_all_characters',side_effect=AssertionError('No latest character lookup')):
            result = orchestrator.replace_storyboard_revision('film',self.envelope([self.shot('new',present_slots=['hero'])]))
        self.assertEqual(result['bound_characters'],state['bound_characters'])
        self.assertEqual(result['video_shots'][0]['shot_spec']['slot_bindings'],{'hero':[binding]})
        self.assertEqual(result['video_shots'][0]['present_slots'], ['hero'])
        self.assertEqual(result['video_shots'][0]['present_pack_ids'], ['pinned-char'])
        self.assertEqual(result['video_shots'][0]['ref_images'],[ref])
        empty = orchestrator.replace_storyboard_revision('film',self.envelope([self.shot('empty',present_slots=[])],result,3))
        with patch.object(orchestrator,'load_all_characters',side_effect=AssertionError('No latest character lookup')):
            restored = orchestrator.replace_storyboard_revision('film',self.envelope([self.shot('restored',present_slots=['hero'])],empty,4))
        self.assertEqual(restored['video_shots'][0]['ref_images'],[ref])

    def test_concurrent_revisions_only_publish_one_original_plan(self):
        requests = [self.envelope([self.shot('one')]),self.envelope([self.shot('two')],revision=3)]
        def apply(request):
            try:
                return orchestrator.replace_storyboard_revision('film',request)
            except ValueError as exc:
                return str(exc)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(apply,requests))
        self.assertEqual(sum(isinstance(result,dict) for result in results),1)
        self.assertEqual(sum('原计划已更新' in result for result in results if isinstance(result,str)),1)
        self.assertEqual(orchestrator.load_run_state('film')['storyboard_history']['count'],1)

    def test_archive_publish_failure_cleans_partial_candidate_without_changing_state(self):
        original = self.path.read_bytes()
        with patch.object(orchestrator.os,'link',side_effect=OSError('injected archive publish failure')):
            with self.assertRaises(OSError):
                orchestrator.replace_storyboard_revision('film',self.envelope())
        self.assertEqual(self.path.read_bytes(),original)
        self.assertEqual(list(self.path.parent.glob('history/storyboard/*')),[])

    def test_new_take_version_starts_after_archived_original_and_history_is_in_view(self):
        from core import executor
        result = orchestrator.replace_storyboard_revision('film',self.envelope([self.shot('a')]))
        shot = result['video_shots'][0]
        self.assertEqual(executor._next_take_version(shot['takes'],floor=shot['take_version_floor']),8)
        self.assertEqual(orchestrator.build_ui_view(result)['storyboard_history'],result['storyboard_history'])

    def test_portable_snapshot_keeps_archive_bytes_and_lazy_original_media_manifest_refs(self):
        from shared.objects import ObjectStore, portable_json
        with tempfile.TemporaryDirectory() as objects,patch.dict(os.environ,{'XIAOBAI_BOS_BUCKET':''}):
            store = ObjectStore()
            store.local = Path(objects)
            original_manifest = store.snapshot(self.root,portable=True)
            original_state = self.path.read_bytes()
            original_movie = original_manifest['runs/film/generated/a_v7.mp4']
            self.movie.unlink()  # A restored worker may have only metadata locally.
            result = orchestrator.replace_storyboard_revision('film',self.envelope([self.shot('new')]))
            published = original_manifest | store.snapshot(self.root,portable=True,previous=original_manifest)
            history = result['storyboard_history']['latest']
            self.assertFalse(portable_json(history['path']))
            self.assertEqual(published[history['path']]['sha256'],history['sha256'])
            self.assertEqual(published['runs/film/generated/a_v7.mp4'],original_movie)
            store.get(published[history['path']],self.root / 'verified.snapshot')
            self.assertEqual((self.root / 'verified.snapshot').read_bytes(),original_state)


if __name__ == '__main__':
    unittest.main()

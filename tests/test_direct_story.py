"""Host-only V6 plan compilation. No provider, CLI, SQL, or storage request."""
from copy import deepcopy
import os
import sys
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from shared import agent_policy, direct_design, direct_story, generation_scope
from shared.credit_pricing import CreditPolicy
from shared.direct_batch import compile_batch
from test_direct_media_adapters import adapter, PROMPT, URL


ROOT = Path('/private/fixture')
POLICY = CreditPolicy(unit_weight=2, reference_weight=0, minimum=0)


def state(image='seedream-5.0-pro', video='sed2'):
    with patch.dict(os.environ, dict(XIAOBAI_IMAGE_MODEL=image, XIAOBAI_IMAGE_ALLOWED_MODELS=image,
                                    XIAOBAI_VIDEO_MODEL=video, XIAOBAI_VIDEO_ALLOWED_MODELS=video)):
        settings = {role: agent_policy.effective(role, None, {'revision': 3}) for role in ('image', 'video')}
    design = dict(design_id='d', status='pending', enabled=True, prompt=PROMPT,
                  image_settings_version=1, aspect_ratio='1:1', image_resolution='2K',
                  image_quality='high', uses_default_image_quality=True, ref_images=[],
                  require_source_refs=False, source_ref_specs=[])
    shot = dict(shot_id='s', shot_state='generate', generation_mode='文生视频', status='pending',
                duration_sec=4.0, ref_images=[], ref_audios=[], prompt=PROMPT, source_clip_local=None,
                shot_spec=dict(mode='文生视频', audio_enabled=False, slot_bindings={}),
                adapter_routes=dict(primary=dict(model=video, params=dict(generate_type='t2v', sound=False,
                    duration=4, resolution='480p', aspect_ratio='16:9'), updream_field_map={'ref_images':'ref_images'})))
    return dict(schema_version=generation_scope.RUN_STATE_SCHEMA, shooting_ruleset=generation_scope.SHOOTING_RULESET,
                run_id='run', plan_version=2, generation_settings=settings, aspect_ratio='16:9', resolution='480p',
                enable_audio=False, design_image_stage=[design], video_shots=[shot])


def build(data, name='ark-image', **changes):
    route = adapter(name).route
    values = dict(run_id='run', phase='design' if route.adapter.role == 'image' else 'batch',
                  shot_ids=None, owner_id='a'*32, conversation_id='b'*32, route=route,
                  policy_for=Mock(return_value=POLICY), ttl_seconds=120)
    values.update(changes)
    return direct_story.build(data, {}, ROOT, **values)


class Story(unittest.TestCase):
    def test_deny_stale_or_mixed_before_pricing(self):
        for ids in ([], ['s'], ['d','s'], ['d','d'], ['absent'], ['d']*101, 'd', [False]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                build(state(), shot_ids=ids)
        for change in (dict(enabled=False), dict(active_task_id='old'), dict(status='completed'),
                       dict(status='unknown'), dict(image_settings_version=True), dict(prompt=URL),
                       dict(prompt='[参考图1]'), dict(prompt='@img{素材}'), dict(prompt='x'*4097), dict(image_resolution='1K'),
                       dict(image_quality='medium', uses_default_image_quality=False)):
            data = state()
            data['design_image_stage'][0].update(change)
            policy = Mock(return_value=POLICY)
            with self.subTest(change=list(change)), self.assertRaises(ValueError) as error:
                build(data, policy_for=policy)
            self.assertNotIn(URL, str(error.exception))
            policy.assert_not_called()
        for change in (dict(schema_version='v5'), dict(run_id='other'), dict(plan_version=True),
                       dict(generation_settings=None), dict(conversation_id='a'*32), dict(owner_id='b'*32)):
            with self.assertRaises(ValueError):
                build(dict(state(), **change))
        with self.assertRaises(ValueError):
            build(state(), 'openai-image')
        data = state()
        data['generation_settings']['image']['selection_revision'] += 1
        with self.assertRaises(ValueError):
            build(data)

    def test_never_drop_inputs(self):
        for change in (dict(ref_images=[{'upload_id':'upl_123'}]), dict(ref_images=[{'uploaded_url':URL}]),
                       dict(ref_images=[{'asset_id':'a'*32, 'local_path':'path'}]),
                       dict(ref_images=[{'asset_id':'a'*32}]*2), dict(source_ref_specs=['frame:x']),
                       dict(require_source_refs=True), dict(ref_audios=[{}]), dict(ref_videos=[{}]),
                       dict(depends_on_design_id='d2'), dict(source_clip_local='path')):
            data = state()
            data['design_image_stage'][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                build(data)
        for change in (dict(ref_images=[{'asset_id':'a'*32}]), dict(source_clip_asset_id='id'),
                       dict(uploaded_clip_url=URL), dict(ref_audios=[{}]), dict(ref_videos=[{}]),
                       dict(shot_spec={'audio_enabled':False,'slot_bindings':{'x':[{}]}}),
                       dict(continue_from_shot='s'), dict(explicit_ref_audios=True),
                       dict(adapter_routes={'primary':{'params':{'audio_urls':[URL]}}}),
                       dict(prompt='沿用原片', custom_prompt_override=True), dict(prompt='[参考视频1]'),
                       dict(requires_source_video=True), dict(source_segment_sec=[1,3]),
                       dict(generation_mode='原片视觉换角'), dict(shot_state='reuse_clean')):
            data = state()
            data['video_shots'][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                build(data,'ark-video')

    def test_no_rounding_no_audio_fallback(self):
        for change in (dict(duration_sec=4.1), dict(duration_sec='4'), dict(duration_sec=True),
                       dict(duration_sec=5), dict(enable_audio=True), dict(shot_spec={'audio_enabled':'false'}),
                       dict(shot_spec={'audio_enabled':True}), dict(shot_spec={'mode':'定妆图生视频'}),
                       dict(adapter_routes={'primary':{'params':{'duration':5}}})):
            data = state()
            data['video_shots'][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                build(data,'ark-video')
        for change in (dict(resolution='720p'),dict(aspect_ratio='1:1'),
                       dict(summary={'missing_reference_video_shot_ids':['s']})):
            with self.assertRaises(ValueError):
                build(dict(state(), **change),'ark-video')

    def test_identity_order_scope_and_authority(self):
        data = state()
        data['budget'] = {'image_per_task': 0}
        data['design_image_stage'].append(dict(data['design_image_stage'][0],design_id='b',prompt='second'))
        before = deepcopy(data)
        policy = Mock(return_value=POLICY)
        with patch('shared.business.run_cli', side_effect=AssertionError):
            story = build(data, policy_for=policy, shot_ids=['d','b'])
            batch = compile_batch(story.plans)
        self.assertEqual(data,before)
        self.assertEqual(batch.targets, ('b','d'))
        self.assertEqual(batch.units, 40000)
        self.assertEqual(batch.revision, 2)
        self.assertEqual(batch.selection_revision, 3)
        self.assertEqual(policy.call_count, 2)
        policy.assert_called_with(story.plans[1].intent, reference_images=0)
        self.assertEqual(story.plans[1].intent.resolution, '2048x2048')
        self.assertEqual(story.plans[1].intent.prompt, PROMPT)
        self.assertNotIn(PROMPT, repr(story))
        self.assertEqual(story.asset_ids,{})
        self.assertEqual(story.frozen, generation_scope.freeze(
            generation_scope.prepare(data, {}, ROOT), 'image', 'design', ['b','d']))
        changed = deepcopy(data)
        changed['design_image_stage'][0]['prompt'] = 'changed'
        self.assertNotEqual(story.frozen, build(changed).frozen)
        self.assertNotEqual(batch.quote_digest, compile_batch(build(changed).plans).quote_digest)

    def test_edit_requires_original(self):
        data = state()
        policy = Mock(return_value=POLICY)
        data['design_image_stage'][0].update(ref_images=[{'asset_id':'e'*32}],require_source_refs=True)
        story = build(data, policy_for=policy)
        self.assertEqual(story.asset_ids, {'d':'e'*32})
        self.assertEqual(story.plans[0].intent.mode, 'edit_image')
        policy.assert_called_once_with(story.plans[0].intent, reference_images=1)
        with self.assertRaises(ValueError):
            compile_batch(story.plans)

    def test_only_exact_profiles(self):
        for name,model,seconds in (('ark-video','sed2',4), ('happywan','happywan',2), ('pixverse-v7','paiwo-v7',3)):
            data = state(video=model)
            shot = data['video_shots'][0]
            shot['duration_sec'] = float(seconds)
            shot['adapter_routes']['primary']['params']['duration'] = seconds
            story = build(data,name,phase='smoke')
            self.assertEqual(story.frozen['shot_ids'], ['s'])
            self.assertIs(type(story.plans[0].intent.duration_sec), int)
            self.assertEqual(compile_batch(story.plans).units, 20000*seconds)
        data = state(image='gpt-image-2')
        design = data['design_image_stage'][0]
        design.update(image_resolution='1K')
        with self.assertRaises(ValueError):
            build(data,'openai-image')
        design.update(image_quality='low',uses_default_image_quality=False)
        self.assertEqual(build(data,'openai-image').plans[0].intent.resolution,'1024x1024')

    def test_v6_in_memory_recipe(self):
        with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'experiments/video-agent'), *sys.path]):
            from core.orchestrator import init_run_plan, _apply_patch_stage_in_memory
            data = init_run_plan(blueprint_id='free_create', max_shots=1, _persist=False, resolution='480p',
                                 run_id='run', aspect_ratio='16:9', enable_audio=False, conversation_id='b'*32,
                                 generation_settings=state()['generation_settings'],
                                 script_shots=[dict(duration_sec=4,visual_action='圆球滚动',dialogue_mode='none')])
            self.assertEqual(build(data,'ark-video').plans[0].intent.prompt, data['video_shots'][0]['prompt'])
            _apply_patch_stage_in_memory(data, {}, stage='add_ref_image', payload=dict(
                prompt='圆球',aspect_ratio='1:1',image_resolution='2K'))
            self.assertEqual(build(data).plans[0].intent.resolution, '2048x2048')

    def test_design_asset_protocol(self):
        for specs in (None, [], ['upload:upl_deadbeef'], [{'stage_ref':'design:d'}]):
            self.assertIsNone(direct_design.attachment(specs))
        for specs in (1, False, 'foo', {'asset_id':'a'*32}, [None,{'asset_id':'a'*32}], [1]*65):
            with self.assertRaises(ValueError):
                direct_design.attachment(specs)
        for args in (None, [], {'stage':'add_ref_image','payload':None}, {'stage':'batch','payload':{'ops':[None]}}):
            with self.assertRaises(ValueError):
                direct_design.declared(args)
        source = [{'asset_id':'a'*32}]
        operation = dict(stage='add_ref_image',payload=dict(source_refs=source))
        self.assertEqual(direct_design.declared(operation), ['a'*32])
        batch = dict(stage='batch',payload={'operations':[operation,operation]})
        self.assertEqual(direct_design.declared(batch), ['a'*32])
        for data in (dict(source_refs=source*2), dict(source_refs=source+['upload:upl_deadbeef']),
                     dict(source_refs=[{'asset_id':'a'*32,'url':URL}]), dict(source_refs=[{'asset_id':False}]),
                     dict(ref_images=source),dict(source_refs=source,ref_images=[]),
                     dict(source_refs=source,require_source_refs=False)):
            with self.assertRaises(ValueError):
                direct_design.declared(dict(operation,payload=data))
        with self.assertRaises(ValueError):
            direct_design.declared(dict(operation,stage='shot_refs'))
        with self.assertRaises(ValueError):
            direct_design.declared(dict(stage='batch',payload={'operations':[operation]*65}))
        data = state()
        data['design_image_stage'][0].update(ref_images=source,prompt='原图'+'a'*32)
        with self.assertRaises(ValueError):
            build(data)

    def test_v6_design_asset_resolves_without_index(self):
        with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'experiments/video-agent'), *sys.path]):
            from core.orchestrator import init_run_plan, _apply_patch_stage_in_memory
            data = init_run_plan(blueprint_id='free_create', max_shots=1, _persist=False, resolution='480p',
                                 run_id='run', aspect_ratio='16:9', enable_audio=False, conversation_id='b'*32,
                                 generation_settings=state()['generation_settings'],
                                 script_shots=[dict(duration_sec=4,visual_action='圆球滚动',dialogue_mode='none')])
            with patch('core.orchestrator._resolve_source_ref_specs',side_effect=AssertionError):
                for stage, aid in (('add_ref_image','a'*32),('update_ref_image','d'*32),('qc_repair','e'*32)):
                    _apply_patch_stage_in_memory(data, {}, stage=stage, payload=dict(
                        design_id='d',issue='变更',prompt='[参考图1] 圆球',aspect_ratio='1:1',image_resolution='2K',
                        source_refs=[{'asset_id':aid}]))
                    story = build(data)
                    self.assertEqual(story.asset_ids, {'d':aid})
                    self.assertEqual(story.plans[0].intent.prompt, '[参考图1] 圆球')
                    self.assertNotIn(aid, story.plans[0].intent.prompt)
                with self.assertRaises(ValueError):
                    _apply_patch_stage_in_memory(data, {}, stage='update_ref_image', payload=dict(
                        design_id='d',prompt='[参考图2] 圆球',source_refs=[{'asset_id':'e'*32}]))

    def test_retained_projection_survives_reduced_limit(self):
        data = state()
        data['design_image_stage'].append(dict(data['design_image_stage'][0],design_id='b'))
        with patch.dict(os.environ, XIAOBAI_GENERATION_SCOPE_TARGET_LIMIT='1'):
            with self.assertRaises(ValueError):
                direct_story._index(data)
            self.assertEqual(set(direct_story._index(data, retained=True)), {'b','d','s'})
            data['summary'] = {'missing_reference_video_shot_ids':['other','older']}
            row = data['video_shots'][0]
            with self.assertRaises(ValueError):
                direct_story._video(data,row,PROMPT)
            self.assertEqual(direct_story._video(data,row,PROMPT,retained=True).duration_sec, 4)

    def test_phase_scope(self):
        data = state()
        data['video_shots'].append(dict(data['video_shots'][0], shot_id='b', status='pending_repair'))
        data['summary'] = {'hero_smoke_shot_id':'b'}
        self.assertEqual(direct_story.select(data,'smoke',None),('video',('b',)))
        self.assertEqual(direct_story.select(data,'repair',None),('video',('b',)))
        with self.assertRaises(ValueError):
            direct_story.select(data,'smoke',['s','b'])
        data['design_image_stage'][0]['status'] = 'pending_repair'
        with self.assertRaises(ValueError):
            direct_story.select(data,'repair',None)
        data['video_shots'].append(data['video_shots'][0])
        with self.assertRaises(ValueError):
            direct_story.select(data,'batch',None)

"""Offline V6 asset, approval and presentation contracts. Never invoke a CLI."""
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from shared import (db, direct_snapshot, direct_takes, generation_scope, run_state,
                    script_confirmation, video_continuation, workspace)
from shared.direct_inputs import InputScope
from shared.errors import OperationError
from shared.objects import WORKSPACE, public
from test_direct_story import ROOT, build, state


def fixture(data, route='ark-image', jid='3'*32, *, reference=None):
    story = build(data, route)
    source = direct_snapshot.encode([replace(p, reference=reference) for p in story.plans])
    role = story.frozen['domain']
    args = dict(shot_ids=story.frozen['shot_ids'], phase=story.frozen['phase'],
                _generation_settings=data['generation_settings'][role], _direct_snapshot=source,
                quote_digest=source['quote_digest'], approval_id='4'*32, _direct_order='direct.'+'4'*32)
    job = dict(id=jid, owner_id='a'*32, conversation_id='b'*32, kind='run_generation',
               run_id='run', generation_domain=role, payload=db.encode(args))
    mime, ext = {'ark-image':('image/jpeg','jpg'), 'openai-image':('image/png','png'),
                 'ark-video':('video/mp4','mp4')}[route]
    assets = {}
    for target in args['shot_ids']:
        aid = db.fingerprint(['direct-asset-v1', jid, target])[:32]
        assets[target] = dict(id=aid, name=f'{aid}-{target}.{ext}', media_type=mime,
                              object_ref=dict(size=17, sha256=db.fingerprint(target)))
    return job, assets


def update(data, job, items, files=None):
    return direct_takes.apply(data, files or {}, ROOT, job, items)


class Takes(unittest.TestCase):
    def test_publication_uses_original_batch_when_optional_template_identity_is_null(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'edit-worker'))
        try:
            import direct_publication as publication
        finally:
            sys.path.pop(0)
        data = state()
        job, assets = fixture(data, 'ark-video')
        scope = dict(build(data, 'ark-video').frozen, direct_plan_version=data['plan_version'], direct_batch={})
        source = publication.Source('runs/run/run_state.json', {}, scope, assets, {})
        for optional in ({}, dict(conversation_id=None, owner_id=None), dict(conversation_id=''),
                         dict(conversation_id=job['conversation_id'], owner_id=job['owner_id'])):
            with self.subTest(optional=optional):
                updated, files = publication._apply(job, source, dict(data, **optional), ROOT)
                take, = updated['video_shots'][0]['takes']
                self.assertEqual(take['asset_id'], assets['s']['id'])
                self.assertEqual(len(files), 1)
        for mismatch in (dict(owner_id='f'*32), dict(conversation_id='e'*32), dict(run_id='wrong'),
                         dict(conversation_id=False), dict(plan_version=data['plan_version'] + 1)):
            with self.subTest(mismatch=mismatch), self.assertRaises(ValueError):
                publication._apply(job, source, dict(data, **mismatch), ROOT)
        for mismatch in (dict(owner_id='e'*32), dict(conversation_id='e'*32), dict(run_id='wrong')):
            with self.subTest(job=mismatch), self.assertRaises(ValueError):
                publication._apply(dict(job, **mismatch), source, dict(data, conversation_id=None), ROOT)

    def test_no_partial_mutation_or_cross_scope(self):
        data = state()
        data['design_image_stage'].append(dict(data['design_image_stage'][0], design_id='e'))
        job, assets = fixture(data)
        original = deepcopy(data)
        for change in (dict(id='1'*32), dict(run_id='elsewhere'), dict(generation_domain='video'),
                       dict(owner_id='c'*32), dict(conversation_id='a'*32), dict(kind='post_assemble')):
            with self.assertRaises(ValueError):
                update(data, dict(job, **change), assets)
        for bad in (dict(id='c'*32), dict(name='bad.jpg'), dict(media_type='video/mp4'),
                    dict(object_ref=dict(size=True, sha256='d'*64)),
                    dict(object_ref=dict(size=17, sha256='x'*64)),
                    dict(object_ref=dict(size=17, sha256='d'*64, url='https://hidden.invalid/'))):
            with self.assertRaises(ValueError) as caught:
                update(data, job, dict(assets, e=dict(assets['e'], **bad)))
            self.assertNotIn('hidden.invalid', str(caught.exception))
        with self.assertRaises(ValueError):
            update(data, job, {'absent':assets['d']})
        self.assertEqual(data, original)
        for bad in (dict(plan_version=3), dict(schema_version='v5')):
            with self.assertRaises(ValueError):
                update(dict(data, **bad), job, assets)
        for change in (dict(status='completed'), dict(active_task_id='pending'), dict(prompt='different'),
                       dict(take_version_floor=True), dict(take_version_floor=2**31-1)):
            current = deepcopy(data)
            current['design_image_stage'][1].update(change)
            with self.assertRaises(ValueError):
                update(current, job, assets)
        args = db.decode(job['payload'])
        args['_direct_snapshot']['profiles'][0]['intent']['prompt'] = 'different'
        with self.assertRaises(ValueError):
            update(data, dict(job, payload=db.encode(args)), assets)

    def test_replay_verifies_immutable_binding_and_never_selects_old_take(self):
        data = state()
        job, assets = fixture(data)
        result, files = update(data, job, assets)
        self.assertEqual((result, files), update(result, job, assets, files))
        self.assertEqual(result, public(result, ROOT))
        path = next(iter(files))
        with self.assertRaises(ValueError):
            update(result, job, assets, {path:dict(files[path], size=18)})
        with self.assertRaises(ValueError):
            update(result, job, assets)
        row = result['design_image_stage'][0]
        row.update(status='pending_repair')
        job2, assets2 = fixture(result, jid='5'*32)
        next_state, next_files = update(result, job2, assets2, files)
        self.assertEqual(next_state['design_image_stage'][0]['active_take_index'], 1)
        self.assertEqual((next_state, next_files), update(next_state, job, assets, next_files))
        for change in (dict(local_path=WORKSPACE+'/other'), dict(task_id='another'), dict(version=True)):
            bad = deepcopy(next_state)
            bad['design_image_stage'][0]['takes'][0].update(change)
            with self.assertRaises(ValueError):
                update(bad, job, assets, next_files)

    def test_audio_prompt_expansion_reserved_before_approval(self):
        data = state()
        target = data['video_shots'][0]
        target.update(voice_direction='轻声' * 350, native_subtitles=True, dialogue_text='日出。')
        ids = (target['shot_id'],)
        with patch.object(direct_takes, '_check_limits') as bounds:
            direct_takes.reserve(data, {}, ids)
            single = bounds.call_args.kwargs['reserve_bytes']
            data['video_shots'].append(dict(target, shot_id='s2'))
            ids += ('s2',)
            direct_takes.reserve(data, {}, ids)
            double = bounds.call_args.kwargs['reserve_bytes']
        self.assertGreater(double - single, len(target['voice_direction'].encode()))
        limit = run_state.measure(data, run_state.HARD_BYTES)[0] + double - 1
        prior = direct_takes.value
        with patch.object(direct_takes, 'value', side_effect=lambda k:
                          limit if k == 'STORYBOARD_REVISION_STATE_BYTES' else prior(k)):
            with self.assertRaises(ValueError):
                direct_takes.reserve(data, {}, ids)

    def test_capacity_before_payment(self):
        data = state()
        files = {'runs/run/run_state.json':dict(size=1024,sha256='1'*64)}
        targets = ('d',)
        direct_takes.reserve(data, files, targets)
        for key, low in (('CONVERSATION_WORKSPACE_MAX_FILES',1), ('MEDIA_WORKSPACE_MANIFEST_BYTES',176),
                         ('STORYBOARD_REVISION_STATE_BYTES',run_state.measure(data,run_state.HARD_BYTES)[0]+1)):
            prior = direct_takes.value
            with patch.object(direct_takes,'value',side_effect=lambda k: low if k==key else prior(k)):
                with self.assertRaises(ValueError):
                    direct_takes.reserve(data, files, targets)
        with patch.object(run_state,'MAX_MARKERS',run_state.measure(data,run_state.HARD_BYTES)[1]+1):
            with self.assertRaises(ValueError):
                direct_takes.reserve(data, files, targets)
        for bad in ((),('d','d'),('d','s'),('ghost',),('d',)*101):
            with self.assertRaises(ValueError):
                direct_takes.reserve(data, files, bad)
        self.assertNotIn('takes', data['design_image_stage'][0])
        self.assertEqual(len(files),1)

    def test_v6_partial_delivery_updates_dependents_without_changing_script(self):
        data = state()
        data.update(script_doc={'title':'原剧本'}, script_lineage={'version':3}, credits_spent=42,
                    summary={'hero_smoke_shot_id':'s'})
        data['design_image_stage'].append(dict(data['design_image_stage'][0], design_id='d2'))
        data['video_shots'][0]['ref_images'] = [
            dict(stage_ref='design:d', uploaded_url='https://old.invalid/', local_path=WORKSPACE+'/old')]
        before = generation_scope.prepare(data, {})
        job, assets = fixture(data)
        direct_takes.reserve(data, {}, ('d','d2'))
        result, files = update(data, job, {'d':assets['d']})
        self.assertEqual(script_confirmation.prepare(result), script_confirmation.prepare(data))
        self.assertEqual(result['credits_spent'], 42)
        self.assertEqual(result['design_image_stage'][1], data['design_image_stage'][1])
        row = result['design_image_stage'][0]
        path = 'runs/run/generated/d_v1.jpg'
        self.assertEqual(row['local_path'], WORKSPACE+'/'+path)
        self.assertEqual(result['video_shots'][0]['ref_images'], [dict(stage_ref='design:d',local_path=row['local_path'])])
        self.assertEqual(files, {path:assets['d']['object_ref']})
        after = generation_scope.prepare(result, files)
        self.assertEqual(before['creative_hash'], after['creative_hash'])
        self.assertEqual(before['targets']['image'], after['targets']['image'])
        self.assertNotEqual(before['targets']['video'], after['targets']['video'])
        self.assertEqual(after['design_reviews']['d']['object_ref'], assets['d']['object_ref'])
        self.assertEqual(after['design_reviews']['d']['media_type'], 'image/jpeg')
        self.assertNotIn('d2', after['design_reviews'])
        self.assertEqual(row['takes'][0]['asset_id'], assets['d']['id'])
        self.assertNotIn('https://', str(result))
        self.assertNotIn('account_scope', str(result))
        with self.assertRaises(OperationError):
            self.bind(result, files, 'image', 'd')

    def bind(self, data, files, kind, target, version=1):
        scope = InputScope.from_parent(dict(id='b'*32, owner_id='a'*32, workspace=files),
                                       owner_id='a'*32, conversation_id='b'*32)
        return scope.take(data,kind=kind,run_id='run',item_id=target,take_id=f'{target}_v{version}',
                          version=version).identity()

    def test_only_original_edit_attachment_without_reloading_bytes(self):
        from test_direct_snapshot import loaded
        data = state()
        reference = loaded(build(data).plans[0])
        design = data['design_image_stage'][0]
        design.update(ref_images=[dict(asset_id=reference.identity()['asset_id'])], require_source_refs=True)
        job, assets = fixture(data, reference=reference)
        direct_takes.reserve(data, {}, ('d',))
        result, _ = update(data, job, assets)
        self.assertEqual(result['design_image_stage'][0]['ref_images'], design['ref_images'])
        design['ref_images'][0]['asset_id'] = '7'*32
        with self.assertRaises(ValueError):
            update(data, job, assets)

    def test_png_can_be_bound_as_exact_input(self):
        data = state(image='gpt-image-2')
        data['design_image_stage'][0].update(image_resolution='1K', image_quality='low',
                                             uses_default_image_quality=False)
        job, assets = fixture(data, 'openai-image')
        result, files = update(data, job, assets)
        self.assertEqual(self.bind(result, files, 'image', 'd')['sha256'], assets['d']['object_ref']['sha256'])

    def test_original_take_and_manifest_floor_survive_real_v6_view(self):
        data = state()
        data.update(script_doc={'title':'原剧本'},take_version_floors={'s':4})
        original = dict(take_id='orig',is_original_source=True,version=0,local_path=WORKSPACE+'/runs/run/orig.mp4')
        row = data['video_shots'][0]
        row.update(status='pending_repair', takes=[original], active_take_index=0, take_version_floor=5,
                   duration_actual_sec=8, needs_regen=True, latest_qc_report={'summary':'旧版'}, tech_ok=True)
        files = {'runs/run/generated/s_v6.mp4':dict(sha256='c'*64,size=99),
                 'runs/run/orig.mp4':dict(sha256='c'*64,size=99)}
        job, assets = fixture(data, 'ark-video')
        direct_takes.reserve(data, files, ('s',))
        result, merged = update(data, job, assets, files)
        self.assertEqual(merged, {**files, 'runs/run/generated/s_v7.mp4':assets['s']['object_ref']})
        shot = result['video_shots'][0]
        self.assertEqual(shot['takes'][0], original)
        self.assertEqual(shot['status'],'completed')
        self.assertEqual(shot['active_take_index'],1)
        self.assertEqual(result['summary']['completed_generate_shots'],1)
        self.assertEqual(video_continuation.selected_take(shot)['take_id'], 's_v7')
        self.assertEqual(workspace.video_names(ROOT, merged, result, 's'), {'runs/run/generated/s_v7.mp4'})
        self.assertEqual(self.bind(result, merged, 'video', 's', 7)['sha256'], assets['s']['object_ref']['sha256'])
        for key in ('needs_regen', 'duration_actual_sec', 'latest_qc_report', 'tech_ok'):
            self.assertNotIn(key, shot)
        with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'experiments/video-agent'), *sys.path]):
            from core.orchestrator import build_ui_view
            view = build_ui_view(result, available=lambda path: bool(path and path.removeprefix(WORKSPACE+'/') in merged))
        artifacts = {row['id']:row for row in view['artifacts']}
        self.assertEqual(artifacts['take:s:orig']['local_path'],original['local_path'])
        self.assertEqual(artifacts['shot:s']['local_path'],shot['generated_local_path'])
        self.assertIsNone(artifacts['shot:s']['url'])
        self.assertNotIn('ep-private-example',str(view))

    def test_whole_batch_with_real_projection(self):
        data = state()
        data['design_image_stage'] = [dict(data['design_image_stage'][0], design_id=f'd{i}') for i in range(100)]
        job, assets = fixture(data)
        direct_takes.reserve(data, {}, tuple(assets))
        prior = direct_takes.value
        with patch.object(direct_takes.direct_story, 'value',
                          side_effect=lambda k: 1 if k == 'GENERATION_SCOPE_TARGET_LIMIT' else prior(k)):
            with self.assertRaises(ValueError):
                direct_takes.reserve(data, {}, tuple(assets))
            result, files = update(data, job, assets)
        self.assertEqual(len(files),100)
        self.assertEqual(len(generation_scope.prepare(result,files)['design_reviews']),100)
        self.assertEqual((result,files), update(result,job,dict(reversed(tuple(assets.items()))), files))

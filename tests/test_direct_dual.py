"""Dual visual reference negative controls, exact prices and original-only recovery."""
import base64
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

from shared import db, direct_admission, direct_clips, direct_snapshot, direct_video_refs as refs
from shared.direct_inputs import InputScope, LoadedInput
from shared.direct_outputs import _spec
from shared.errors import OperationError
from shared.media_routes import RouteChoice
from test_direct_media_adapters import adapter
from test_direct_offers import make_offers
from test_direct_story import build, state

IMAGE, VIDEO = 'c' * 32, 'd' * 32
BOTH = {refs.IMAGE: IMAGE, refs.VIDEO: VIDEO}
MODE = 'dual_reference_to_video'


def plan_data(seconds):
    data = state(video='happywan')
    shot = data['video_shots'][0]
    shot.update(duration_sec=seconds, prompt='[参考图1]的主体按[参考视频1]的动作挥手',
                direct_video_refs=dict(shot_id='s', **BOTH))
    shot['adapter_routes']['primary']['params'].update(duration=seconds, mode='standard')
    return data


def load_for_test(intent):
    # Structural wire fixtures. Full media decoding is exercised separately.
    width, height = (864, 496) if intent.duration_sec == 2 else (1200, 800)
    png = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + width.to_bytes(4, 'big')
           + height.to_bytes(4, 'big') + bytes(16))
    video = b'0000ftypisom' + bytes(42)
    owner, cid = 'a' * 32, 'b' * 32
    scope = InputScope.from_parent(dict(id=cid, owner_id=owner), owner_id=owner, conversation_id=cid)

    def load(aid, mime, raw):
        sha = hashlib.sha256(raw).hexdigest()
        row = dict(id=aid, media_type=mime, conversation_id=cid, object_ref=dict(size=len(raw), sha256=sha))
        return LoadedInput(scope.asset(row, kind=mime.split('/')[0]), raw, sha, mime,
                           direct_clips.decoder('happywan', intent))

    return load(IMAGE, 'image/png', png), load(VIDEO, 'video/mp4', video)


class Dual(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('offline')))
        self.enterContext(patch('shared.db.connect', side_effect=AssertionError('offline')))
        self.offers = make_offers('happywan')
        self.offer = self.offers.resolve('video', 'happywan')

    def story(self, data):
        return build(data, 'happywan', route=self.offer.route, policy_for=self.offer.policy_for)

    def test_reject_mixed_authority_audio_and_unobserved_pairs(self):
        for changed in ({refs.AUDIO: 'e'*32}, {refs.IMAGE: VIDEO}, {refs.VIDEO: ''}):
            with self.assertRaises(ValueError):
                refs.request(dict(shot_ids=['s'], **(BOTH | changed)), limit=1)
        for delta in (dict(source_clip_local='other'), dict(prompt='[参考音频1]'), dict(prompt='[参考图2]'),
                      dict(enable_audio=True), dict(ref_images=[{}]), dict(generation_mode='原片视觉换角')):
            data = plan_data(2)
            data['video_shots'][0].update(delta)
            with self.assertRaises(ValueError):
                self.story(data)
        for delta in (dict(mode='prime'), dict(output_format='mov'), dict(generate_type='video_edit')):
            data = plan_data(2)
            data['video_shots'][0]['adapter_routes']['primary']['params'].update(delta)
            with self.assertRaises(ValueError):
                self.story(data)
        for n in (3, 4, 22, 45):
            with self.assertRaises(ValueError):
                self.story(plan_data(n))

    def test_audio_disclosure_does_not_override_strip_or_leak_to_silent_profiles(self):
        from shared import media_quote
        for delta in (dict(strip_source_audio=True),dict(preprocess_actions=dict(strip_source_audio=True)),
                      dict(preprocess_actions='bad')):
            data = plan_data(5)
            data['video_shots'][0].update(delta)
            with self.assertRaisesRegex(ValueError, '完整原片'):
                self.story(data)
        for seconds in (2,5):
            row = dict(mode=MODE,duration_sec=seconds)
            result = media_quote.preview('video','happywan',row,offer=self.offer)
            self.assertTrue(result['available'])
            combinations = direct_clips.profiles('happywan',self.offer.samples)[MODE]['combinations']
            entry, = [c for c in combinations if c['duration_sec']==seconds]
            for obj in (entry, result):
                self.assertIs(obj.get('original_audio_consent_required'),True if seconds == 5 else None)
            self.assertIs(result.get('original_audio_sent'),True if seconds == 5 else None)
            self.assertIs(result.get('preserve_original'),False if seconds == 5 else None)
        self.assertFalse(direct_clips.dual_original_audio('ark-video',row))
        self.assertFalse(direct_clips.dual_original_audio('happywan',dict(row, resolution='720p',
                         enable_audio=False,aspect_ratio='9:16')))

    def test_reshoot_authorization_is_for_the_two_originals_only(self):
        import material_shoot_direct as shoot
        self.enterContext(patch.object(shoot.direct_channel,'current',return_value=self.offers))
        authorization = shoot.reshoot_boundary(consent_original_audio=True)
        budget = Mock(report=dict(original_audio_authorization=authorization))
        fixture = dict(original_audio_consent=True, uploads=dict(image_id=IMAGE, video_id=VIDEO))
        budget.fixture.return_value = fixture
        def check():
            shoot.check_reshoot_authorization(budget, {}, plan_data(5), ['s'])
        check()
        for changes in (dict(original_audio_consent=False),dict(uploads=dict(image_id=VIDEO,video_id=IMAGE))):
            with patch.dict(fixture,changes), self.assertRaises(ValueError):
                check()
        with patch.dict(authorization['originals']['video'],sha256='0'*64), self.assertRaises(ValueError):
            check()

    def test_ordered_profile_quote_and_recovery(self):
        api = adapter('happywan')
        for n in (2, 5):
            data = plan_data(n)
            story = self.story(data)
            self.assertEqual(story.asset_ids, {'s': (IMAGE, VIDEO)})
            plan, = story.plans
            intent = plan.intent
            self.assertEqual(intent.mode, MODE)
            loaded = load_for_test(intent)
            plan = replace(plan, reference=loaded)
            selection = RouteChoice(role='video', explicit=self.offer.route.ref, selection_revision=3)
            sale = direct_admission.Sale.from_plans((plan,), self.offers.registry, selection)
            quote = direct_admission.public_quote(sale, None, 'batch')
            item, = quote['items']
            self.assertEqual(item['references'], [dict(kind='image',asset_id=IMAGE), dict(kind='video',asset_id=VIDEO)])
            self.assertIs(item['enable_audio'], False)
            self.assertIs(item.get('original_audio_sent'),True if n == 5 else None)
            self.assertIs(item.get('preserve_original'),False if n == 5 else None)
            self.assertNotIn('template_id',item)
            summary = direct_admission.approval_summary(dict(quote,items=[item,item]))
            self.assertEqual(summary.count('含音轨的完整原片发送给 HappyWan'),int(n == 5))
            self.assertNotIn('手势控舞',summary)
            self.assertNotIn('sha256', str(quote))
            saved = db.decode(sale.snapshot)
            key = dict(target='s', expected_quote_digest=sale.batch.quote_digest)
            recovered, compiled = direct_snapshot.recover_one(saved, **key)
            self.assertEqual(compiled, plan.compile())
            self.assertIsNone(recovered.reference)
            with self.assertRaises(ValueError):
                recovered.compile()
            self.assertEqual(direct_snapshot.decode_one(saved, **key, reference=loaded), plan)
            self.assertEqual(_spec(api, recovered.intent).seconds, n)
            for bad in (loaded[::-1], loaded[:1], load_for_test(replace(intent, duration_sec=7-n)),
                        (loaded[0], replace(loaded[1],data=bytes(54)))):
                with self.assertRaises(ValueError):
                    direct_snapshot.decode_one(saved, **key, reference=bad)
            swapped = deepcopy(saved)
            swapped['plans'][0]['reference'].reverse()
            del swapped['sha256']
            swapped['sha256'] = db.fingerprint(swapped)
            with self.assertRaises(ValueError):
                direct_snapshot.recover_one(swapped, **key)
            clips = tuple(r.data for r in loaded)
            payload = json.loads(api.prepare(intent, clips=clips).body)
            self.assertEqual(payload['parameters'], dict(audio=False, duration=n, output_format='mp4',
                ratio='16:9', reference_task_type='reference', resolution='480P', watermark=False))
            self.assertEqual(payload['input']['media'], [
                dict(type='reference_'+r.identity()['kind'], url='data:'+r.media_type+';base64,'+
                     base64.b64encode(r.data).decode()) for r in loaded])
            for bad in (clips[::-1], (), clips[:1], clips+clips):
                with self.assertRaises(ValueError):
                    api.prepare(intent, clips=bad)
            with self.assertRaises(ValueError):
                api.prepare(replace(intent, enable_audio=True), clips=clips)
            with self.assertRaises(ValueError):
                adapter('ark-video').prepare(intent, clips=clips)
            with self.assertRaises(OperationError):
                make_offers('happywan', cases=['H1-D2']).resolve('video','happywan').policy_for(
                    intent, reference_images=1)

    def test_reshoot_binds_actual_recipe_after_original_v6_plan(self):
        import material_shoot_direct as shoot
        import run_real_upload_reshoot as reshoot
        from shared import direct_channel, generation_scope, script_confirmation
        root = Path(__file__).resolve().parents[1]
        self.enterContext(patch.object(sys, 'path', [str(root/'dsh-worker'), str(root/'experiments/video-agent'), *sys.path]))
        self.enterContext(patch.object(direct_channel,'current',return_value=self.offers))
        from core.orchestrator import init_run_plan
        from plan_uploads import _bind_video_refs
        from tools import Tools, validate, validate_plan_data
        for consent in (False, None, 1, 'yes'):
            with self.assertRaises(shoot.Unsupported) as caught:
                shoot.reshoot_boundary(consent_original_audio=consent)
            self.assertEqual(caught.exception.record['code'], 'original_audio_consent_required')
        approval = shoot.reshoot_boundary(consent_original_audio=True)
        self.assertEqual(approval['originals'],shoot.ORIGINALS)
        self.assertEqual((approval['case'],approval['credits']),('H1-D4',300))
        recipe = reshoot.recipe()
        validate('plan_init', recipe)
        validate_plan_data(recipe)
        raw = init_run_plan(blueprint_id=recipe.pop('blueprint'), run_id='run', _persist=False,
                            conversation_id='b'*32, generation_settings=state(video='happywan')['generation_settings'],
                            **recipe)
        shot, = raw['video_shots']
        target = shot['shot_id']
        payload = dict(shot_ids=[target],**BOTH)
        patch_args = dict(run_id='run',stage='bind_uploads',payload=payload)
        validate('plan_patch', patch_args)
        validate_plan_data(patch_args, reference_payload=payload)
        result = _bind_video_refs(raw,'run','b'*32,'a'*32,payload,refs.request(payload,limit=1))
        Tools.require_filled_script(result,dict(phase='batch',shot_ids=[target]))
        self.assertEqual(refs.attachments(shot), ())
        self.assertEqual(refs.attachments(result['video_shots'][0]), (IMAGE,VIDEO))
        self.assertTrue(script_confirmation.prepare(result)['content_hash'])
        self.assertTrue(generation_scope.prepare(result, {}, root))
        prompt = result['video_shots'][0]['prompt']
        for marker in ('[参考图1]', '[参考视频1]'):
            self.assertIn(marker, prompt)
        plan, = self.story(result).plans
        self.assertEqual((plan.target,plan.intent.mode,plan.intent.duration_sec), (target,MODE,5))
        self.assertIs(plan.intent.enable_audio, False)
        self.assertIn(target, result['summary']['missing_reference_video_shot_ids'])
        for changed in ({}, {refs.IMAGE:IMAGE}):
            copy = deepcopy(result)
            row, = copy['video_shots']
            if changed:
                row[refs.FIELD] = dict(shot_id=target, **changed)
            else:
                del row[refs.FIELD]
            with self.assertRaises(ValueError):
                self.story(copy)
        no_tag = deepcopy(result)
        no_tag['video_shots'][0]['prompt'] = '仅描述动作'
        with self.assertRaises(ValueError):
            self.story(no_tag)

    def test_order_evidence_cannot_swap_the_two_approved_originals(self):
        from shared.credit_pricing import CreditPolicy
        import material_shoot_direct as shoot
        self.enterContext(patch.object(shoot.direct_channel,'current',return_value=self.offers))
        data = plan_data(5)
        plan, = self.story(data).plans
        loaded = load_for_test(plan.intent)
        selection = RouteChoice(role='video', explicit=self.offer.route.ref, selection_revision=3)
        sale = direct_admission.Sale.from_plans((replace(plan, reference=loaded, policy=CreditPolicy(unit_weight=60,reference_weight=0,minimum=0)),),
                                               self.offers.registry, selection)
        quote = direct_admission.public_quote(sale, None, 'smoke')
        shoot.validate_quote(quote, data, ['s'])
        item, = quote['items']
        for change in (dict(references=item['references'][::-1]),dict(credits='120'),dict(references=[]),
                       dict(original_audio_sent=False),dict(preserve_original=True),dict(template_id='other')):
            with self.assertRaises(ValueError):
                shoot.validate_quote(dict(quote,items=[item|change]), data, ['s'])
        cur = Mock()
        aid,jid = 'e'*32,'f'*32
        case = dict(uid='a'*32,cid='b'*32)
        args = dict(approval_id=aid,phase='smoke',shot_ids=['s'])
        attempt = dict(args,job_id=jid,run_id='run',quote=quote,args=args,
                       dedupe_key=db.fingerprint(['direct-admission-v1',case['uid'],case['cid'],'run',
                                                  args,sale.batch.quote_digest]))
        execution = sale.batch.execution('s',approval_id=aid,job_id=jid,order_key='direct.'+aid,lease='0'*32)
        originals = {r.identity()['kind']:{k:r.identity()[k] for k in ('size','media_type','sha256')} for r in loaded}
        self.enterContext(patch.object(shoot,'ORIGINALS',originals))
        def check(image=IMAGE, video=VIDEO, binding=execution.binding()):
            cur.fetchone.side_effect = [dict(original=sale.snapshot,digest=sale.batch.quote_digest),dict(binding=db.encode(binding))]
            shoot._check_reshoot(cur,case,attempt,dict(attempt_id=2),dict(image_id=image,video_id=video))
        check()
        self.assertEqual(attempt['reference_sha256'], [r.sha256 for r in loaded])
        for change in (dict(image=VIDEO,video=IMAGE),dict(binding={}),dict(video='2'*32)):
            with self.assertRaises(RuntimeError):
                check(**change)
        with patch.dict(originals['image'],sha256='0'*64), self.assertRaises(RuntimeError):
            check()

    def test_original_aac_and_each_timestamp_are_required(self):
        video = dict(codec_name='h264',width=540,height=960,nb_frames='150',avg_frame_rate='30',duration='5')
        audio = dict(codec_name='aac',channels=2,sample_rate='44100',duration='5')
        frames = [dict(width=540,height=960,best_effort_timestamp_time=f'{i/30:.6f}') for i in range(150)]
        route = direct_clips.DUAL_FIVE
        direct_clips.check_streams([video,audio],'video',route,frames)
        for bad in ([video], [video,dict(audio,channels=1)], [video,dict(audio,sample_rate='48000')],
                    [video,dict(audio,duration='4.999')], [dict(video,avg_frame_rate='24'),audio]):
            with self.assertRaises(OperationError):
                direct_clips.check_streams(bad,'video',route,frames)
        for bad in (frames[1:],frames[:99]+frames[98:99]+frames[100:]):
            with self.assertRaises(OperationError):
                direct_clips.check_streams([video,audio],'video',route,bad)

    def test_full_original_decode_including_aac(self):
        import asyncio
        import subprocess
        import tempfile
        import time
        from shared.direct_inputs import _async_decode
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'.data') as tmp:
            path = Path(tmp)/'sample.mp4'
            subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','color=size=540x960:r=30:d=5',
                            '-f','lavfi','-i','sine=440:sample_rate=44100:d=5','-ac','2','-c:a','aac',
                            '-c:v','libx264','-threads','1','-preset','ultrafast',str(path)],
                           check=True,timeout=20,capture_output=True)
            with path.open('rb') as f:
                raw = f.read()
                async def check():
                    self.assertEqual(await _async_decode(f.fileno(),raw,'video',time.monotonic()+20,None,
                                                         direct_clips.DUAL_FIVE), 'video/mp4')
                    with self.assertRaises(OperationError):
                        await _async_decode(f.fileno(),raw,'video',time.monotonic()+20,None,'happywan')
                asyncio.run(check())

"""Pure contract tests. Structural byte doubles are not a template or provider acceptance."""
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from shared import (db, direct_admission, direct_channel, direct_gesture as g, direct_offers,
                    direct_runtime, direct_snapshot, direct_takes, direct_video_refs as refs, media_quote)
from shared.direct_inputs import InputScope, LoadedInput
from shared.media_routes import RouteAccess, RouteChoice
from shared.objects import REPOSITORY
from test_direct_dual import BOTH, IMAGE, VIDEO
from test_direct_media_adapters import adapter
from test_direct_offers import offer_pair
from test_direct_story import ROOT, build, state


def catalog(policy):
    row, sale = offer_pair('happywan', cases=['H1-G1'])
    sale['prices']['H1-G1'] = policy
    terms = {k:sale[k] for k in ('prices','ttl_seconds','valid_seconds')}
    row['price_version'] = sale['price_version'] = direct_offers.price_version('happywan', **terms)
    access = RouteAccess(direct_runtime._route(row), sale['evidence_id'], True, True, True)
    sale['binding'] = direct_offers.binding_digest(access)
    rows = {'direct-catalog.json': [row], 'direct-offers.json': [sale]}
    with patch.object(direct_runtime, '_read', side_effect=rows.__getitem__):
        return direct_offers.load_offers(direct_runtime.load_catalog())


def assets(png, mp4, *, cid='b'*32):
    owner = 'a'*32
    scope = InputScope.from_parent(dict(id=cid, owner_id=owner), owner_id=owner, conversation_id=cid)
    def material(aid, mime, raw):
        sha = hashlib.sha256(raw).hexdigest()
        row = dict(id=aid, media_type=mime, conversation_id=cid, object_ref=dict(size=len(raw), sha256=sha))
        return LoadedInput(scope.asset(row, kind=mime.split('/')[0]), raw, sha, mime, g.MODE)
    return material(IMAGE, 'image/png', png), material(VIDEO, 'video/mp4', mp4)


def bind(data):
    from plan_uploads import _bind_video_refs
    payload = dict(shot_ids=[g.TARGET], **BOTH)
    return _bind_video_refs(data, 'run', 'b'*32, 'a'*32, payload, refs.request(payload, limit=1))


def plan_for(offers, data):
    offer = offers.resolve('video','happywan')
    plan, = build(data, 'happywan', route=offer.route, policy_for=offer.policy_for,
                  phase='smoke', shot_ids=[g.TARGET]).plans
    return plan


def order(offers, plan):
    offer = offers.resolve('video','happywan')
    selection = RouteChoice(role='video', explicit=offer.route.ref, selection_revision=3)
    sale = direct_admission.Sale.from_plans((plan,), offers.registry, selection)
    return sale, direct_admission.public_quote(sale, None, 'smoke')


def publish(data, sale, digest, size):
    direct_takes.reserve(data, {}, [g.TARGET])
    jid = '3'*32
    args = dict(shot_ids=[g.TARGET], phase='smoke', _generation_settings=data['generation_settings']['video'],
                _direct_snapshot=db.decode(sale.snapshot), quote_digest=sale.batch.quote_digest,
                approval_id='4'*32, _direct_order='direct.'+'4'*32)
    job = dict(id=jid, owner_id='a'*32, conversation_id='b'*32, kind='run_generation',
               run_id='run', generation_domain='video', payload=db.encode(args))
    aid = db.fingerprint(['direct-asset-v1', jid, g.TARGET])[:32]
    asset = dict(id=aid, name=f'{aid}-{g.TARGET}.mp4', media_type='video/mp4',
                 object_ref=dict(size=size, sha256=digest))
    return direct_takes.apply(data, {}, ROOT, job, {g.TARGET:asset})


def recipe():
    data = state(video='happywan')
    data.update(blueprint_id=g.BLUEPRINT, variant_id=g.VARIANT, sound_mode='纯音乐后期贴回',
                aspect_ratio='9:16', resolution='720p', summary={})
    row = data['video_shots'][0]
    root = REPOSITORY + '/templates/'
    row.update(shot_id=g.TARGET, generation_mode='原片视觉换角', duration_sec=5.,
               original_clip_audio_requested=True,
               preprocess_actions=dict(strip_source_audio=False, trim_source_ms=None, min_ref_image_side_px=320),
               source_clip_asset_id='local_asset://bp_gesture_control_dance/clips/shot_01.mp4',
               source_clip_local=root+g.CLIP, ref_images=[dict(pack_id=g.CHARACTER, path='views/front.png',
                   local_path=root+g.IMAGE, cloud_asset_id='local_asset://char_dafeiyu/views/front.png')],
               prompt='【当前实绑参考索引】[参考视频1][参考图1]大肥鱼前景手',
               shot_spec=dict(blueprint_id=g.BLUEPRINT, shot_id=g.TARGET, mode='原片视觉换角',
                              audio_enabled=False, slot_bindings={'Slot_Dancer':[dict(pack_id=g.CHARACTER)]}))
    row['adapter_routes']['primary']['params'] = dict(mode='standard', generate_type='ref2v', resolution='720P',
                                                      aspect_ratio='9:16', duration=5, sound=False, output_format='mp4')
    return data


class Gesture(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('offline')))
        self.enterContext(patch('shared.db.connect', side_effect=AssertionError('offline')))
        self.enterContext(patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/folder)
                                                    for folder in ('dsh-worker', 'experiments/video-agent')] + sys.path))
        self.offers = catalog(dict(unit_weight=120, reference_weight=0, minimum=0))
        self.enterContext(patch.object(direct_channel, 'current', return_value=self.offers))

    def test_host_stages_originals_only_after_explicit_option(self):
        import tempfile
        import template_binding as binding
        from unittest.mock import MagicMock
        from types import SimpleNamespace
        from shared import run_state
        host = MagicMock(cid='b'*32)
        host.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        data = recipe()
        original = deepcopy(data)
        row = data['video_shots'][0]
        row.pop(g.TRANSFER)
        self.assertEqual(binding.stage(host, data, 'run', lambda: None), ())
        host.store.put.assert_not_called()
        row[g.TRANSFER] = True
        (host.root/'runs/run').mkdir(parents=True)
        sources = tuple(SimpleNamespace(kind=k,size=n,sha256=d,package_ref={'sha256':'f'*64},
            item_id=i+1,item_version=1,relative_path=k,path=Path(k),package_sha256='f'*64)
            for i,(k,n,d) in enumerate(g.ORIGINALS))
        host.store.put.side_effect = lambda path,expected: expected
        with patch.object(binding.template_sources, 'prepare', return_value=sources), \
             patch.object(binding.template_sources, 'resolve', return_value=sources), \
             patch.object(db, 'tx'), patch.object(binding.turns, 'assert_running'):
            self.assertEqual(binding.stage(host, data, 'run', lambda: None), sources)
        self.assertEqual(host.store.put.call_count, 2)
        self.assertEqual(len(refs.attachments(row)), 2)
        self.assertEqual(run_state.read(host.root/'runs/run/run_state.json'), data)
        del row[refs.FIELD]
        self.assertEqual(data, original)

    def test_compiler_marker_is_not_a_user_patch(self):
        from tools import validate, validate_plan_data
        from core.orchestrator import init_run_plan
        args = dict(blueprint=g.BLUEPRINT, variant=g.VARIANT, aspect_ratio='9:16',
                    resolution='720p', enable_audio=False, send_original_clip_audio=True)
        validate('plan_init', args)
        validate_plan_data(args)
        with self.assertRaises(ValueError):
            validate('plan_init', dict(args, send_original_clip_audio='true'))
        with self.assertRaises(ValueError):
            validate_plan_data(dict(payload={'items': [{g.TRANSFER: True}]}))
        for bad in ('free_create', 'other'):
            with self.assertRaisesRegex(ValueError, '完整原片'):
                init_run_plan(blueprint_id=bad, send_original_clip_audio=True, _persist=False)

    def test_no_implied_consent_or_other_template(self):
        import material_shoot_direct as shoot
        from run_real_v3_template_shoots import SCENARIOS
        for consent in (None, False, 1):
            with self.assertRaises(shoot.Unsupported):
                shoot.template_boundary(SCENARIOS[0], consent_original_audio=consent)
        shoot.template_boundary(SCENARIOS[0], consent_original_audio=True)
        for delta in ({g.TRANSFER:False}, {g.TRANSFER:1}, dict(preprocess_actions=dict(strip_source_audio=True)),
                      dict(strip_source_audio=True), dict(trim_source_ms=[0, 1000]),
                      dict(source_trim_start_ms=0), dict(source_clip_local='other'), dict(enable_audio=True),
                      dict(ref_audios=[{}]), dict(custom_prompt_override=True), dict(prompt='[参考图1]'),
                      dict(duration_sec=6), dict(ref_images=[])):
            data = recipe()
            data['video_shots'][0].update(delta)
            with self.assertRaises(ValueError):
                plan_for(self.offers, bind(data))
        data = recipe()
        del data['video_shots'][0][g.TRANSFER]
        with self.assertRaises(ValueError):
            bind(data)
        for delta in (dict(blueprint_id='other'), dict(variant_id='other'), dict(summary=None),
                      dict(aspect_ratio='16:9'), dict(resolution='480p')):
            with self.assertRaises(ValueError):
                plan_for(self.offers, bind(dict(recipe(), **delta)))
        data = bind(recipe())
        data['video_shots'][0]['adapter_routes']['primary']['params']['generate_type'] = 'video_edit'
        with self.assertRaises(ValueError):
            plan_for(self.offers, data)

    def test_estimate_discloses_audio_and_requires_explicit_mode(self):
        offer = self.offers.resolve('video','happywan')
        partial = media_quote.preview('video', 'happywan', {'resolution':'720p'}, offer=offer)
        self.assertFalse(partial['available'])
        self.assertEqual(partial['required'], ['mode'])
        result = media_quote.preview('video', 'happywan', {'mode':g.MODE}, offer=offer)
        self.assertTrue(result['available'])
        self.assertEqual(result['estimated_credits'], '600.0000')
        self.assertIs(result['original_audio_consent_required'], True)
        self.assertIs(result['original_audio_sent'], True)
        self.assertIs(result['preserve_original'], False)
        self.assertEqual(result['template_id'], g.BLUEPRINT)

    def test_ordered_transfer_recovery_and_delivery(self):
        from material_shoot_direct import validate_quote
        api = adapter('happywan')
        data = bind(recipe())
        plan = plan_for(self.offers, data)
        self.assertEqual(plan.intent.mode, g.MODE)
        png = (b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR' + (1200).to_bytes(4, 'big')
               + (675).to_bytes(4, 'big') + bytes(16))
        clips = png, b'0000ftypisom' + bytes(42)
        with self.assertRaises(ValueError):
            api.prepare(plan.intent, clips=clips)
        materials = assets(*clips)
        with self.assertRaises(ValueError):
            order(self.offers, replace(plan, reference=materials))
        fake_hashes = tuple((kind, len(blob), hashlib.sha256(blob).hexdigest())
                            for kind, blob in zip(('image','video'), clips, strict=True))
        self.enterContext(patch.object(g, 'ORIGINALS', fake_hashes))
        plan = replace(plan, reference=materials)
        sale, quote = order(self.offers, plan)
        validate_quote(quote, data, [g.TARGET])
        summary = direct_admission.approval_summary(quote)
        self.assertIn('含音轨的完整原片发送给 HappyWan', summary)
        self.assertIn('生成视频静音', summary)
        self.assertLessEqual(len(summary), 500)
        for key in ('original_audio_sent', 'preserve_original', 'template_id'):
            bad = deepcopy(quote)
            del bad['items'][0][key]
            with self.assertRaises(ValueError):
                validate_quote(bad, data, [g.TARGET])
        payload = json.loads(api.prepare(plan.intent, clips=clips).body)
        self.assertEqual(payload['parameters'], dict(audio=False, duration=5, output_format='mp4', ratio='9:16',
                          reference_task_type='reference', resolution='720P', watermark=False))
        self.assertEqual([r['type'] for r in payload['input']['media']], ['reference_image', 'reference_video'])
        for bad in (clips[::-1], clips[:1], (png, clips[1][:-1]+b'1')):
            with self.assertRaises(ValueError):
                api.prepare(plan.intent, clips=bad)
        saved = db.decode(sale.snapshot)
        key = dict(target=g.TARGET, expected_quote_digest=sale.batch.quote_digest)
        recovered, _ = direct_snapshot.recover_one(saved, **key)
        self.assertIsNone(recovered.reference)
        with self.assertRaises(ValueError):
            recovered.compile()
        self.assertEqual(direct_snapshot.decode_one(saved, **key, reference=materials), plan)
        for bad in (materials[::-1], assets(*clips, cid='f'*32)):
            with self.assertRaises(ValueError):
                direct_snapshot.decode_one(saved, **key, reference=bad)
        updated, _ = publish(data, sale, db.fingerprint(g.TARGET), 17)
        self.assertEqual(updated['video_shots'][0]['status'], 'completed')
        changed = deepcopy(data)
        changed['video_shots'][0]['preprocess_actions']['strip_source_audio'] = True
        with self.assertRaises(ValueError):
            publish(changed, sale, db.fingerprint(g.TARGET), 17)

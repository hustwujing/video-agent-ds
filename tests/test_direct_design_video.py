"""No database or provider. Exercise the V6 projection and authenticated consent boundary."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

from shared import db, direct_design, direct_story, direct_takes
from shared.direct_inputs import InputScope
from test_direct_media_adapters import adapter
from test_direct_story import ROOT, POLICY, state
from test_direct_takes import fixture, update


CID, OWNER = 'b'*32, 'a'*32


def source():
    data = state()
    data['design_image_stage'][0].update(title='花瓶', role_tag='参考图', bind_to_shots=['s'])
    shot = data['video_shots'][0]
    shot.update(generation_mode='定妆图生视频', depends_on_design_ids=['d'], depends_on_design_id='d',
                ref_images=[dict(stage_ref='design:d', role_tag='参考图', owner_name='花瓶', desc='花瓶')],
                prompt='【当前实绑参考索引】\n- 参考图（按提交顺序严格对应）：[参考图1]（花瓶·参考图）\n陶瓷花瓶')
    shot['shot_spec']['mode'] = '定妆图生视频'
    shot['adapter_routes']['primary']['params']['generate_type'] = 'ref2v'
    return data


def delivered():
    data = source()
    job, assets = fixture(data)
    assets['d']['object_ref']['size'] = 1024
    return update(data, job, assets)


def build(data, files, policy=None):
    return direct_story.build(data, files, ROOT, run_id='run', phase='smoke', shot_ids=['s'],
                              owner_id=OWNER, conversation_id=CID, route=adapter('ark-video').route,
                              policy_for=policy or Mock(return_value=POLICY), ttl_seconds=120)


class DesignVideo(TestCase):
    def test_multiple_refs_are_preserved_and_reported_before_payment(self):
        from shared import direct_admission
        data = source()
        row = data['video_shots'][0]
        row['ref_images'].insert(0, dict(pack_id='char_doubao'))
        before = deepcopy(data)
        notice = direct_design.plan_notice(data)
        self.assertIn('多张参考图', notice)
        self.assertEqual(direct_design.plan_notice(data, ('d',)), notice)
        self.assertFalse(direct_design.plan_notice(data, ('different',)))
        with self.assertRaisesRegex(direct_design.ReferenceCombinationError, '多张参考图'):
            direct_design.linked(row, direct_story._index(data))
        quote = dict(domain='image', estimated_credits=10, items=[])
        summary = direct_admission.approval_summary(quote, video_notice=notice)
        self.assertIn(notice, summary)
        self.assertIn('冻结 10 积分', summary)
        self.assertEqual(data, before)
        self.assertFalse(direct_design.plan_notice(source()))
        row['original_clip_audio_requested'] = True
        self.assertFalse(direct_design.plan_notice(data))

    def test_catalog_image_is_not_reported_as_lost_confirmation(self):
        row = dict(ref_images=[dict(pack_id='char_doubao')])
        with self.assertRaisesRegex(direct_design.ReferenceCombinationError, '角色或模板原图'):
            direct_design.linked(row, {})
        self.assertFalse(direct_design.reference_notice(dict(row, continue_from_shot='s')))
        row.update(source_clip_local='template/clip.mp4', generation_mode='原片视觉换角')
        self.assertNotIn('模板原片', direct_design.reference_notice(row))
        row['source_clip_asset_id'] = 'local_asset://bp_dance/clips/shot_01.mp4'
        self.assertIn('无需上传视频', direct_design.reference_notice(row))

    def test_direct_sales_reports_input_phase(self):
        import direct_sales
        from shared.errors import OperationError
        async def rejected(*args):
            raise direct_design.ReferenceCombinationError('多张参考图')
        with patch.object(direct_sales, '_source', return_value=({},None)), \
             patch.object(direct_sales.direct_channel, 'current'), patch.object(direct_sales, '_load', rejected), \
             patch.object(direct_sales.direct_admission, 'request') as request:
            with self.assertRaises(OperationError) as failure:
                direct_sales.prepare(Mock(), 'run', dict(phase='smoke'))
            self.assertEqual(failure.exception.failure.code, 'video_reference_combination')
            self.assertEqual(failure.exception.failure.side_effect_state, 'none')
            request.assert_not_called()

    def test_static_dependency_cannot_create_asset_or_order(self):
        data = source()
        shot = data['video_shots'][0]
        parent = direct_design.linked(shot, direct_story._index(data))
        self.assertIs(parent, data['design_image_stage'][0])
        intent = direct_story.design_intent(data, shot, adapter('ark-video').route, ROOT)
        self.assertEqual((intent.mode, intent.duration_sec, intent.enable_audio), ('design_to_video', 4, False))
        policy = Mock()
        with self.assertRaises(ValueError):
            build(data, {}, policy)
        policy.assert_not_called()

    def test_text_only_cast_can_describe_but_never_replace_design_media(self):
        data, files = delivered()
        shot = data['video_shots'][0]
        design = data['design_image_stage'][0]
        pack = 'adhoc_0123abcd'
        design['replaces_pack_id'] = shot['ref_images'][0]['replaces_pack_id'] = pack
        shot['present_pack_ids'] = [pack]
        entry = dict(pack_id=pack, name='小青', anchor='', features='青色玩具', proportions='等比')
        shot['shot_spec'].update(present_slots=['主角'], slot_bindings={'主角':[entry]})
        person = dict(pack_id=pack, slot_ids=['主角'], canonical_name='小青',
                      appearance_features='青色玩具', absolute_proportions='等比')
        data['bound_characters'] = [person]
        original = deepcopy(data)
        batch = build(data, files)
        self.assertEqual(batch.asset_ids, {'s': (direct_takes.asset_id('3'*32, 'd'),)})
        self.assertEqual(data, original)
        for target, change in (
            (entry, dict(asset_id='c'*32)), (entry, dict(name='其他')), (entry, dict(pack_id='adhoc_00000000')),
            (person, dict(available_views=[{}])), (person, dict(selected_view_url='https://invalid.example')),
            (person, dict(slot_ids=['其他'])), (person, dict(has_local_media=True)),
            (design, dict(replaces_pack_id=None)), (design, dict(replaces_pack_ids=[pack])),
            (shot['ref_images'][0], dict(replaces_pack_id='adhoc_00000000')),
            (shot, dict(present_pack_ids=[])), (data, dict(bound_characters=[person, person])),
            (shot['shot_spec'], dict(slot_bindings={})), (shot['shot_spec'], dict(ref_audios=['extra'])),
        ):
            policy = Mock(return_value=POLICY)
            with self.subTest(keys=list(change)), patch.dict(target, change), self.assertRaises(ValueError):
                build(data, files, policy)
            policy.assert_not_called()

    def test_design_profile_and_no_price(self):
        data, files = delivered()
        policy = Mock(return_value=POLICY)
        # This test isolates the story layer, never assumes provider eligibility.
        with patch.object(direct_story.DirectMediaAdapter, 'validate_profile') as validated:
            result = build(data, files, policy)
            plan, = result.plans
            validated.assert_called_once_with(plan.intent, reference_images=1)
            policy.assert_called_once_with(plan.intent, reference_images=1)
            self.assertEqual(result.asset_ids, {'s': (direct_takes.asset_id('3'*32, 'd'),)})
            self.assertEqual(result.design.sha256, files['runs/run/generated/d_v1.jpg']['sha256'])
            self.assertEqual(plan.intent.mode, 'design_to_video')
            with self.assertRaises(ValueError):
                build(data, files, Mock(return_value=None))

    def test_authenticated_decision_and_identity(self):
        data, files = delivered()
        with patch.object(direct_story.DirectMediaAdapter, 'validate_profile'):
            design = build(data, files).design
        original = files['runs/run/generated/d_v1.jpg']
        scope = InputScope.from_parent(dict(id=CID, owner_id=OWNER), owner_id=OWNER, conversation_id=CID)
        identity = scope.asset(dict(id=design.asset, conversation_id=CID,
                                    object_ref=original, media_type='image/jpeg'), kind='image').identity()
        answer = dict(state='confirmed', base_hash=design.base_hash, content_hash=db.fingerprint(
            [design.base_hash, design.job]), source_job_id=design.job, object_ref=db.encode(original),
            media_type='image/jpeg', confirmation_gate_id='c'*32, confirmation_revision=1,
            confirmation_turn_id=None)
        cur = Mock()
        cur.fetchone.return_value = answer
        design.verify(cur, OWNER, CID, 'run', identity)
        self.assertEqual(cur.execute.call_args.args[1], (CID, 'run', 'd'))
        text = dict(answer, confirmation_gate_id=None, confirmation_revision=None, confirmation_turn_id='d'*32)
        cur.fetchone.return_value = text
        design.verify(cur, OWNER, CID, 'run', identity)
        for fields in [dict(source='take'),dict(owner_id='c'*32),dict(version='d'*64), dict(conversation_id='f'*32), dict(asset_id='a'*32),
                       dict(media_type='image/png'), dict(size=1025), dict(sha256='0'*64), dict(ref_digest='0'*64)]:
            with self.subTest(identity=list(fields)), self.assertRaises(ValueError):
                design.verify(cur, OWNER, CID, 'run', dict(identity, **fields))
        for change in [dict(state='skipped'), dict(state='pending'), dict(confirmation_gate_id=None),
                       dict(confirmation_turn_id='e'*32), dict(confirmation_revision=True), dict(confirmation_revision=0),
                       dict(base_hash='e'*64), dict(source_job_id='f'*32), dict(content_hash='e'*64),
                       dict(object_ref=db.encode(dict(original, size=1025))), dict(media_type='image/png')]:
            cur.fetchone.return_value = dict(answer, **change)
            with self.subTest(fields=list(change)), self.assertRaises(ValueError):
                design.verify(cur, OWNER, CID, 'run', identity)
        cur.fetchone.return_value = None
        with self.assertRaises(ValueError):
            design.verify(cur, OWNER, CID, 'run', identity)

    def test_reject_ambiguous_or_changed_reference_before_price(self):
        state, files = delivered()
        ref = state['video_shots'][0]['ref_images'][0]
        for level, changes in {
            'shot': [dict(depends_on_design_ids=[]), dict(depends_on_design_id='other'),
                     dict(ref_images=[ref,ref]), dict(ref_images=[]), dict(ref_images=[dict(ref, asset_id='c'*32)]),
                     dict(ref_images=[dict(ref, uploaded_url='https://invalid.example')]),
                     dict(ref_images=[dict(ref, local_path='/tmp/example')]), dict(prompt='花瓶'),
                     dict(prompt=state['video_shots'][0]['prompt']+'[参考图2]'), dict(ref_audios=[{}]),
                     dict(duration_sec=5), dict(generation_mode='文生视频'), dict(enable_audio=True)],
            'design': [dict(active_take_index=False), dict(selected_take_version=2), dict(status='pending'), dict(bind_to_shots=[]),
                       dict(needs_regen=True), dict(title='其他'), dict(task_id='stale')],
            'take': [dict(asset_id='b'*32), dict(sha256='f'*64), dict(size=12), dict(model='other'),
                     dict(route_used='other'), dict(media_job_id='1'*32), dict(version=2)],
        }.items():
            for fields in changes:
                data = deepcopy(state)
                design = data['design_image_stage'][0]
                row = dict(shot=data['video_shots'][0], design=design, take=design['takes'][0])[level]
                row.update(fields)
                policy = Mock(return_value=POLICY)
                with self.subTest(level=level, fields=list(fields)), self.assertRaises(ValueError):
                    build(data, files, policy)
                policy.assert_not_called()

    def test_no_evidence_or_disabled_offer_block_both_before_launch(self):
        from live_generation_workflow import blocker
        from generation_domain_direct import unsupported_goal
        from test_direct_offers import make_offers
        with patch('shared.media_capabilities.capabilities', return_value={}):
            self.assertEqual(blocker('delivery')['code'], 'incompatible_original_design')
            self.assertEqual(unsupported_goal('image_then_video')['code'], 'incompatible_original_design')
        visual = dict(width=2048, height=2048, media_type='image/jpeg', max_bytes=8*1024**2)
        disabled = make_offers(allowed=False)
        with patch('shared.media_capabilities.capabilities', return_value=dict(
                reference_profiles=dict(design_to_video=dict(visual=visual)))), \
                patch('shared.direct_channel.current', return_value=disabled):
            self.assertEqual(blocker('recovery')['code'], 'unavailable_design_profile')
            self.assertEqual(unsupported_goal('image_then_video')['code'], 'unavailable_design_profile')

    def test_decoded_original_quote_recovery_submission_and_projection(self):
        import asyncio
        import base64
        from dataclasses import replace
        import hashlib
        from time import monotonic
        from shared import direct_admission, direct_inputs, direct_references, direct_snapshot
        from shared.errors import OperationError
        from shared.media_routes import RouteChoice
        from test_direct_offers import make_offers
        from test_direct_outputs import generated
        from generation_domain_direct import unsupported_goal, verify_quote

        offers = make_offers()
        with patch('shared.direct_channel.current', return_value=offers):
            self.assertIsNone(unsupported_goal('image_then_video'))
        raw = generated('mjpeg', '2048x2048')
        obj = dict(sha256=hashlib.sha256(raw).hexdigest(), size=len(raw))
        data = source()
        job, assets = fixture(data)
        assets['d']['object_ref'] = obj
        data, files = update(data, job, assets)
        offer = offers.resolve('video','sed2')
        story = direct_story.build(data, files, ROOT, run_id='run', phase='smoke', shot_ids=['s'],
                                   owner_id=OWNER, conversation_id=CID, route=offer.route,
                                   policy_for=offer.policy_for, ttl_seconds=offer.ttl_seconds)
        design = story.design
        cur = Mock()
        cur.fetchall.return_value = [dict(assets['d'], conversation_id=CID)]
        scope, bound = direct_references.sources(cur, OWNER, CID, [design.asset], design_id=design.asset)

        async def fetch(store, ref, path, deadline):
            self.assertEqual(ref, obj)
            path.write_bytes(raw)

        with patch.object(direct_inputs, '_fetch_input', side_effect=fetch) as fetched:
            loaded = asyncio.run(scope.async_load(bound[design.asset], max_bytes=8*1024**2,
                                 clip_route='ark-video', deadline=monotonic()+15, expected_sha256=obj['sha256']))
            fetched.assert_awaited_once()
        from shared import direct_clips
        # Same JPEG, with valid empty comment segments before the SOF.
        oversized = raw[:2] + b'\xff\xfe\x00\x02' * 128 + raw[2:]
        sha = hashlib.sha256(oversized).hexdigest()
        row = dict(id=design.asset, conversation_id=CID, media_type='image/jpeg',
                   object_ref=dict(size=len(oversized), sha256=sha))
        rejected = replace(loaded, bound=scope.asset(row, kind='image'), data=oversized, sha256=sha)
        with self.assertRaisesRegex(ValueError, '格式或尺寸'):
            direct_clips.identities(story.plans[0].intent, (rejected,), OWNER, CID, 'ark-video')
        plan = replace(story.plans[0], reference=(loaded,))
        choice = RouteChoice(role='video', selection_revision=plan.selection_revision, explicit=offer.route.ref)
        with self.assertRaises(OperationError):
            direct_admission.Sale.from_plans([plan], offers.registry, choice)
        sale = direct_admission.Sale.from_plans([plan], offers.registry, choice, design=design)
        quote = direct_admission.public_quote(sale, 10000000, 'smoke')
        profile = dict(domain='video', targets=['s'], mode='design_to_video', parent='d', model=offer.route.model,
                       provider=offer.route.provider, price_version=offer.route.price_version)
        verify_quote(quote, [profile], 'video', 'smoke', ['s'], original=dict(target='d',asset_id=design.asset))
        with self.assertRaises(RuntimeError):
            verify_quote(quote, [profile], 'video', 'smoke', ['s'], original=dict(target='d',asset_id='4'*32))
        snapshot = db.decode(sale.snapshot)
        self.assertNotIn(base64.b64encode(raw).decode(), sale.snapshot)
        restored = direct_snapshot.decode_one(snapshot, reference=(loaded,), target='s',
                                              expected_quote_digest=sale.batch.quote_digest)
        request = adapter('ark-video').prepare(restored.intent, clips=(loaded.data,))
        text, media = db.decode(request.body)['content']
        self.assertNotIn(design.asset, text['text'])
        self.assertEqual(media, dict(type='image_url', role='reference_image', image_url=dict(
            url='data:image/jpeg;base64,'+base64.b64encode(raw).decode())))
        jid = '6'*32
        args = dict(shot_ids=['s'], phase='smoke', _generation_settings=data['generation_settings']['video'],
                    _direct_snapshot=snapshot, quote_digest=sale.batch.quote_digest,
                    approval_id='4'*32, _direct_order='direct.'+'4'*32)
        video = dict(job, id=jid, generation_domain='video', payload=db.encode(args))
        aid = direct_takes.asset_id(jid, 's')
        output = dict(s=dict(id=aid, name=f'{aid}-s.mp4', media_type='video/mp4',
                             object_ref=dict(size=233, sha256='a'*64)))
        result, manifest = update(data, video, output, files)
        self.assertEqual(result['video_shots'][0]['takes'][0]['asset_id'], aid)
        self.assertEqual((result,manifest), update(result, video, output, manifest))
        changed = deepcopy(data)
        changed['design_image_stage'][0]['takes'][0]['sha256'] = 'e'*64
        with self.assertRaises(ValueError):
            update(changed, video, output, files)

        from generation_domain_direct import verify_design_reference
        execution = sale.batch.execution('s', approval_id='4'*32, job_id=jid, order_key='direct.'+'4'*32,
                                         lease='0'*32)
        attempt = dict(domain='video', selected=['s'], job_id=jid, approval_id='4'*32, quote=quote,
                       quote_digest=sale.batch.quote_digest, provider_receipts=[dict(attempt_id=1)])
        image = dict(domain='image', selected=['d'], job_id=design.job, state='completed',
                     budget_verified_completed=True, provider_receipts=[dict(delivery_digest=design.sha256)],
                     artifacts=[dict(id=design.asset, sha256=design.sha256, width=2048, height=2048, bytes=len(raw))])
        review = dict(target='d', job_id=design.job, turn_id='9'*32, read_by_stage_fixture=True)
        report = dict(run_id='run', jobs=[image,attempt], design_receipt=review)
        cur.fetchone.side_effect = [dict(original=sale.snapshot), dict(binding=db.encode(execution.binding()))]
        verify_design_reference(cur, dict(uid=OWNER, cid=CID), report, attempt)
        self.assertEqual(attempt['reference_sha256'], design.sha256)
        review['read_by_stage_fixture'] = False
        with self.assertRaises(RuntimeError):
            verify_design_reference(cur, dict(uid=OWNER, cid=CID), report, attempt)

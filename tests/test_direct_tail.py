"""Offline V6 two-shot fixture with real bounded MP4 decoding and tail extraction."""
import asyncio
import base64
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from time import monotonic
import unittest
from unittest.mock import Mock, patch

from shared import db, direct_inputs, direct_snapshot, direct_story, direct_tail, direct_takes
from shared.errors import OperationError
from test_direct_media_adapters import adapter
from test_direct_outputs import generated
from test_direct_story import POLICY, ROOT, state
from test_direct_takes import fixture, update

OWNER, CID = 'a'*32, 'b'*32


def child(data, files, policy=None):
    return direct_story.build(data, files, ROOT, run_id='run', phase='smoke', shot_ids=['child'],
                              owner_id=OWNER, conversation_id=CID, route=adapter('ark-video').route,
                              policy_for=policy or Mock(return_value=POLICY), ttl_seconds=120)


def delivered(raw):
    data = state()
    shot, = data['video_shots']
    shot['duration_sec'] = 5
    shot['adapter_routes']['primary']['params']['duration'] = 5
    job, assets = fixture(data, 'ark-video')
    obj = dict(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    assets['s']['object_ref'] = obj
    data['video_shots'].append(dict(deepcopy(shot), shot_id='child', continue_from_shot='s'))
    data, files = update(data, job, assets)
    scope = direct_inputs.InputScope.from_parent(dict(id=CID, owner_id=OWNER), owner_id=OWNER, conversation_id=CID)
    bound = scope.asset(dict(assets['s'], conversation_id=CID), kind='video')
    return data, files, job, scope, bound


class Tail(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = generated('mp4', '864x496', frames=121)

    def setUp(self):
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError))
        self.enterContext(patch('shared.db.connect', side_effect=AssertionError))
        self.data, self.files, self.job, self.scope, self.bound = delivered(self.raw)
        self.story = child(self.data, self.files)

    def load(self, *, expected=None, raw=None):
        async def fetch(store, ref, path, deadline):
            path.write_bytes(raw if raw is not None else self.raw)
            path.chmod(0o600)

        with patch.object(direct_inputs, '_fetch_input', fetch):
            return asyncio.run(direct_tail.load(self.scope, self.bound, self.story.continuation,
                                               store=None, deadline=monotonic()+20, expected=expected))

    def test_two_approvals_freeze_source_and_actual_wire(self):
        parent = self.story.continuation
        cur = Mock()
        cur.fetchone.return_value = self.job
        parent.verify(cur, OWNER, CID, 'run', self.bound.identity())
        self.assertEqual(cur.execute.call_count, 1)
        sql, params = cur.execute.call_args.args
        self.assertIn('b.job_id=%s', sql)
        self.assertEqual(params[0], params[3])
        direct_takes.reserve(self.data, self.files, ['child'])
        clip = self.load()
        plan = replace(self.story.plans[0], reference=(clip,))
        snapshot = direct_snapshot.encode([plan])
        args = dict(target='child', expected_quote_digest=snapshot['quote_digest'])
        ref, = direct_snapshot.reference_identities(snapshot, expected_quote_digest=snapshot['quote_digest'])['child']
        self.assertEqual(direct_tail.validate(ref, 'child'), parent)
        self.assertEqual(ref['continuation']['tail_sha256'], hashlib.sha256(clip.data).hexdigest())
        self.assertNotIn('base64', db.encode(snapshot))
        recovered, compiled = direct_snapshot.recover_one(snapshot, **args)
        self.assertIsNone(recovered.reference)
        self.assertEqual(compiled, plan.compile())
        rebuilt = direct_snapshot.decode_one(snapshot, reference=(self.load(expected=ref),), **args)
        self.assertEqual(rebuilt.compile(), compiled)
        body = json.loads(adapter('ark-video').prepare(plan.intent, clips=(clip.data,)).body)
        self.assertEqual(body['content'][1], {'type':'image_url', 'role':'first_frame', 'image_url':{
            'url':'data:image/png;base64,' + base64.b64encode(clip.data).decode('ascii')}})
        self.assertEqual((body['duration'], body['generate_audio'], body['watermark']), (5, False, False))
        with self.assertRaises(ValueError):
            adapter('ark-video').prepare(plan.intent, clips=())
        for change in (dict(duration_sec=4), dict(enable_audio=True), dict(mode='image_to_video')):
            with self.assertRaises(ValueError):
                adapter('ark-video').prepare(replace(plan.intent, **change), clips=(clip.data,))
        old = db.decode(self.job['payload'])
        job = dict(self.job, id='7'*32, payload=db.encode(dict(old, shot_ids=['child'], _direct_snapshot=snapshot,
                                                              quote_digest=snapshot['quote_digest'])))
        aid = direct_takes.asset_id(job['id'], 'child')
        asset = dict(id=aid, name=f'{aid}-child.mp4', media_type='video/mp4', object_ref=dict(size=101, sha256='1'*64))
        state2, files2 = update(self.data, job, {'child': asset}, self.files)
        self.assertEqual(state2['video_shots'][1]['continuation_binding'], direct_tail.binding(ref, job['id']))
        self.assertEqual(update(state2, job, {'child': asset}, files2), (state2, files2))

    def test_stale_or_foreign_sources_fail_before_price(self):
        for index, changes in ((0, dict(active_take_index=-1)), (0, dict(generated_local_path='http://other')),
                               (0, dict(needs_regen=True)), (0, dict(route_used='other')),
                               (0, dict(continue_from_shot='child')), (1, dict(continue_from_shot='child')),
                               (1, dict(ref_images=[{'asset_id':'2'*32}])), (1, dict(duration_sec=4)),
                               (1, dict(enable_audio=True)), (1, dict(continuation_binding={'old':True}))):
            data = deepcopy(self.data)
            data['video_shots'][index].update(changes)
            pricing = Mock(return_value=POLICY)
            with self.subTest(index=index, changes=changes), self.assertRaises(ValueError):
                child(data, self.files, pricing)
            pricing.assert_not_called()
        with self.assertRaises(ValueError):
            child(self.data, {})
        cur = Mock()
        cur.fetchone.return_value = None
        for identity in (self.bound.identity(), dict(self.bound.identity(), owner_id='f'*32)):
            with self.assertRaises(ValueError):
                self.story.continuation.verify(cur, OWNER, CID, 'run', identity)

    def test_changed_bytes_cancellation_and_corrupt_binding(self):
        ref = self.load().identity()
        altered = dict(ref, continuation=dict(ref['continuation'], tail_sha256='0'*64))
        with self.assertRaises(OperationError) as caught:
            self.load(expected=altered)
        self.assertEqual(caught.exception.failure.code, 'direct_input_changed')
        with self.assertRaises(OperationError):
            self.load(raw=self.raw[:-2])
        with patch.object(direct_tail.outputs, '_probe', side_effect=asyncio.CancelledError), self.assertRaises(asyncio.CancelledError):
            self.load()
        for changes in (dict(version=True), dict(media_job_id='c'*32), dict(tail_offset_ms=90),
                        dict(take_id='fake'), dict(tail_size=0), dict(url='hidden')):
            with self.assertRaises(ValueError):
                direct_tail.validate(dict(ref, continuation=dict(ref['continuation'], **changes)), 'child')

    def test_recovery_reads_metadata_only_and_never_posts_a_second_time(self):
        import direct_generation
        from shared.direct_batch import compile_batch
        plan = replace(self.story.plans[0], reference=(self.load(),))
        batch = compile_batch([plan])
        execution = batch.execution('child', approval_id='3'*32, job_id='4'*32,
                                    order_key='direct.'+'3'*32, lease='7'*32)
        snapshot = direct_snapshot.encode([plan])
        with patch.object(direct_generation, '_input_source', return_value=None), \
                patch.object(direct_tail, 'load', side_effect=AssertionError), \
                patch.object(direct_generation, '_advance') as advance:
            asyncio.run(direct_generation.advance_original(execution, snapshot, authority=None,
                                                           store=None, deadline=monotonic()+5))
            advance.assert_awaited_once()
            self.assertTrue(advance.await_args.kwargs['recovery_only'])
            self.assertIsNone(advance.await_args.args[1].reference)
            self.assertEqual(advance.await_args.kwargs['recovered'], plan.compile())

    def test_quote_is_single_exact_mode_and_parent_authority(self):
        from shared import direct_admission, direct_channel, direct_references
        from shared.media_routes import RouteChoice
        from test_direct_offers import make_offers
        from generation_continuation import before_consent, prices
        from run_real_v6_video_acceptance import UnavailableProfile, direct_preflight
        for cases in (['A2-T5'], ['A2-C5'], ['A2-T1', 'A2-I']):
            with patch.object(direct_channel, '_current', make_offers('ark-video', cases=cases)):
                with self.assertRaises(UnavailableProfile):
                    direct_preflight('continuation')
        offers = make_offers('ark-video')
        offer, amounts = prices(offers)
        self.assertEqual(amounts, {'text_to_video':50000, 'continuation_to_video':50000})
        base, = self.story.plans
        clip = self.load()
        plan = replace(base, reference=(clip,), route=offer.route, ttl_seconds=offer.ttl_seconds,
                       policy=offer.policy_for(base.intent, reference_images=1))
        choice = RouteChoice(role='video', selection_revision=plan.selection_revision, explicit=offer.route.ref)
        with self.assertRaises(OperationError):
            direct_admission.Sale.from_plans([plan], offers.registry, choice)
        sale = direct_admission.Sale.from_plans([plan], offers.registry, choice, continuation=self.story.continuation)
        quote = direct_admission.public_quote(sale, 1000000, 'smoke')
        self.assertNotIn(clip.sha256, db.encode(quote))
        parent = dict(verified=True, wire_expected=dict(mode='text_to_video'), selected=['s'], state='completed',
                      job_id=self.story.continuation.job)
        report = dict(parent_shot_id='s', child_shot_id='child', jobs=[parent, dict(selected=['child'], quote=quote)])
        with patch.object(direct_channel, '_current', offers):
            before_consent(report, self.data)
            quote['items'][0]['references'][0]['asset_id'] = 'c'*32
            with self.assertRaises(ValueError):
                before_consent(report, self.data)
        cur = Mock()
        identity = self.bound.identity()
        row = dict(id=identity['asset_id'], media_type='video/mp4', conversation_id=CID,
                   object_ref=dict(size=identity['size'], sha256=identity['sha256']))
        cur.fetchall.return_value = [row]
        direct_references.verify(cur, OWNER, CID, sale.references())
        cur.fetchall.return_value = [dict(row, object_ref=dict(row['object_ref'], size=identity['size']+1))]
        with self.assertRaises(OperationError):
            direct_references.verify(cur, OWNER, CID, sale.references())

    def test_evidence_requires_ordered_jobs_matching_both_posts_and_ledger(self):
        from generation_continuation import transactions
        from v6_video_acceptance import continuation_wire
        records, expected, jobs = [], [], []
        ledger = [dict(account_version=1, kind='grant', units=100000, available_after=100000, frozen_after=0)]
        for i, mode in enumerate(('text_to_video', 'continuation_to_video')):
            key = str(i+1)
            req = dict(conversation_id=CID, turn_id='turn', job_id=key, request_key=key, attempt=key, route='ark-video',
                       upstream_id_sha256=key*64, duration=5, direct=True, body_sha256=str(i+3)*64, body_bytes=500,
                       mode=mode, _line_sha256='1'*64)
            expected.append(req)
            records.extend([dict(req, event='media.direct.observed', operation='submit', state='accepted'),
                            dict(req, event='media.direct.observed', operation='query', state='completed'),
                            dict(req, event='media.direct.finishing', status='completed', committed=True, asset_count=1)])
            jobs.append(dict(approval_id=key, job_id=key, selected=[key], quote=dict(estimated_credits=5)))
            ledger.extend(dict(account_version=len(ledger)+1, kind=kind, units=50000, available_after=50000*(1-i),
                               frozen_after=50000 if kind == 'freeze' else 0, order_key='direct.'+key, target=key)
                          for kind in ('freeze', 'settle'))
        transactions(ledger, jobs, 10)
        with self.assertRaises(ValueError):
            transactions(ledger+[ledger[-1]], jobs, 10)
        self.assertTrue(continuation_wire(records, expected)['complete'])
        self.assertFalse(continuation_wire(records[3:], expected[1:])['complete'])
        with self.assertRaises(ValueError):
            continuation_wire(records, expected[::-1])
        with self.assertRaises(ValueError):
            continuation_wire(records+[records[3]], expected)
        with self.assertRaises(ValueError):
            continuation_wire(records+[dict(records[3], job_id='other')], expected)

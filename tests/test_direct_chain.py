"""No database, server or real provider. Exercise the NEXT-007 host and wire boundaries."""
import asyncio
import base64
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import direct_dispatch
import direct_generation
import generation_chain
from generation_domain_direct import preflight, unsupported_goal, verify_quote, verify_takes
from shared import (db, direct_admission, direct_chain as chain, direct_channel, direct_execution, direct_snapshot,
                    direct_takes)
from shared.direct_inputs import InputScope, LoadedInput
from shared.direct_media import DirectMediaAdapter, Response
from shared.direct_outputs import verify_output
from shared.errors import OperationError
from shared.media_routes import RouteChoice
from test_direct_media_adapters import adapter, fake, URL
from test_direct_offers import make_offers
from test_direct_outputs import generated
from test_direct_story import ROOT, build, state


OWNER, CID, JOB, APPROVAL = ('a'*32, 'b'*32, 'c'*32, 'd'*32)
CASE = dict(uid=OWNER, cid=CID, tid='1'*32)


def design():
    data = state()
    default = data['design_image_stage'][0]
    child = dict(default, design_id='child', require_source_refs=True, source_ref_specs=['design:parent'],
                 ref_images=[dict(stage_ref='design:parent', owner_name='parent', desc='parent', role_tag='参考图')],
                 prompt='【当前实绑参考索引】\n- 参考图（按提交顺序严格对应）：[参考图1]（parent·参考图）\n花瓶侧面')
    data['design_image_stage'] = [dict(default, design_id='parent'), dict(default, design_id='sibling'), child]
    return data


class BatchEdit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jpeg = generated('mjpeg', '2048x2048')
        cls.png = generated('png', '2048x2048')

    def setUp(self):
        self.enterContext(patch.object(db, 'tx', side_effect=AssertionError('no SQL')))
        self.data = design()
        offers = make_offers('ark-image')
        self.enterContext(patch.object(direct_channel, 'current', return_value=offers))
        offer = offers.resolve('image', 'seedream-5.0-pro')
        self.story = build(self.data, route=offer.route, policy_for=offer.policy_for, ttl_seconds=offer.ttl_seconds)
        self.plans = self.story.plans
        choice = RouteChoice(role='image', explicit=offer.route.ref, selection_revision=self.plans[0].selection_revision)
        self.sale = direct_admission.Sale.from_plans(self.plans, offers.registry, choice)
        self.snapshot = db.decode(self.sale.snapshot)
        self.digest = self.sale.batch.quote_digest
        self.e = self.sale.batch.execution('child', approval_id=APPROVAL, job_id=JOB,
                                           order_key='direct.' + APPROVAL, lease='e'*32)
        self.aid = direct_takes.asset_id(JOB, 'parent')
        self.ref = dict(size=len(self.jpeg), sha256=hashlib.sha256(self.jpeg).hexdigest())
        self.asset = dict(id=self.aid, conversation_id=CID, media_type='image/jpeg', object_ref=self.ref)
        scope = InputScope.from_parent(dict(owner_id=OWNER, id=CID), owner_id=OWNER, conversation_id=CID)
        self.parent = chain.Parent('parent', LoadedInput(scope.asset(self.asset,kind='image'), self.jpeg,
                                                         self.ref['sha256'], 'image/jpeg'))

    def test_approval_scope_and_pricing(self):
        profiles = preflight('image_parallel_chain', self.data, {}, ROOT, CASE)
        quote = direct_admission.public_quote(self.sale, 0, 'design')
        verify_quote(quote, profiles, 'image', 'design', list(self.sale.batch.targets))
        self.assertEqual(self.sale.references(), {'child':{'source':'batch_design','target':'parent'}})
        self.assertEqual([i.reference_images for i in self.sale.batch.items], [1, 0, 0])
        self.assertNotIn('sha256', db.encode(quote))
        self.assertEqual(profiles[0]['quote_digest'], self.digest)
        self.assertEqual(profiles[0]['target_units'], {'child': 10000, 'parent': 10000, 'sibling': 10000})
        self.assertEqual(quote['estimated_credits'], '3.0000')
        # Moving credit between targets changes the deal, even at the same total.
        changed = deepcopy(quote)
        changed['items'][0]['credits'], changed['items'][1]['credits'] = '1.5000', '0.5000'
        with self.assertRaises(RuntimeError):
            verify_quote(changed, profiles, 'image', 'design', list(self.sale.batch.targets))
        self.assertIsNone(unsupported_goal('image_parallel_chain'))
        for case in ('A1-T1', 'A1-J1', 'A1-E1'):
            with patch.object(direct_channel, 'current', return_value=make_offers('ark-image', cases=[case])):
                self.assertEqual(unsupported_goal('image_parallel_chain')['code'], 'unavailable_batch_edit')
        quote['items'][0]['parent_design_id'] = 'sibling'
        with self.assertRaises(RuntimeError):
            verify_quote(quote, profiles, 'image', 'design', list(self.sale.batch.targets))
        with self.assertRaises(OperationError):
            build(self.data, policy_for=make_offers('ark-image',cases=['A1-T1']).resolve(
                'image','seedream-5.0-pro').policy_for)
        for plans in (self.plans[:1], (self.plans[0], self.plans[2]),
                      (replace(self.plans[0], reference=chain.Parent('child')), *self.plans[1:])):
            with self.assertRaises(ValueError):
                direct_snapshot.encode(plans)
        changed = deepcopy(self.snapshot)
        changed['plans'][0]['reference']['target'] = 'sibling'
        del changed['sha256']
        changed['sha256'] = db.fingerprint(changed)
        with self.assertRaises(ValueError):
            direct_snapshot.batch_manifest(changed,expected_quote_digest=self.digest)

    def test_single_freeze_target_settlements_and_budget(self):
        cur = Mock()
        profile, = preflight('image_parallel_chain', self.data, {}, ROOT, CASE)
        order = 'direct.' + APPROVAL
        cur.fetchone.return_value = dict(approval_id=APPROVAL, job_id=JOB, quote_digest=self.digest, total_units=30000)
        attempt = dict(approval_id=APPROVAL, job_id=JOB, quote_digest=self.digest, reserved_credits=3,
                       quote=direct_admission.public_quote(self.sale, 0, 'design'))
        budget = dict(max_credits=4, reserved_credits=3, remaining_credits=1)
        def check(targets, terms=budget):
            amounts = [('grant',40000,None), ('freeze',30000,None), *(('settle',10000,t) for t in targets)]
            cur.fetchall.return_value = [dict(account_version=i, kind=kind, units=units, target=target,
                order_key=order if i > 1 else None, available_after=40000 if i == 1 else 10000,
                frozen_after=0 if i == 1 else (5 - i)*10000)
                for i,(kind,units,target) in enumerate(amounts,1)]
            generation_chain.ledger(cur, OWNER, attempt, terms, profile)

        for sequence in [('parent','sibling','child'), ('sibling','parent','child')]:
            check(sequence)
            self.assertEqual(len(attempt['ledger']), 5)
        for sequence in [('child','sibling','parent'), ('parent','sibling','parent'), ('parent','sibling')]:
            with self.assertRaises(RuntimeError):
                check(sequence)
        for terms in [dict(budget,max_credits=2), dict(budget,remaining_credits=0), dict(budget,reserved_credits=4)]:
            with self.assertRaises(RuntimeError):
                check(('parent','sibling','child'),terms)

    def test_no_hidden_material_or_substitution(self):
        for change in (dict(image_url=URL), dict(source_ref_specs=['design:sibling']),
                       dict(prompt='missing approved index'), dict(ref_audios=['secret']), dict(takes=[{}])):
            data = design()
            data['design_image_stage'][-1].update(change)
            with self.assertRaises(ValueError):
                build(data)
        data = design()
        data['design_image_stage'][-1]['ref_images'][0]['local_path'] = 'untrusted'
        with self.assertRaises(ValueError):
            build(data)
        for ref in (None, chain.Parent('parent'), self.parent.loaded, replace(self.parent,target='sibling'),
                    replace(self.parent,loaded=replace(self.parent.loaded,data=self.png))):
            with self.assertRaises(ValueError):
                direct_snapshot.decode_one(self.snapshot,expected_quote_digest=self.digest,target='child',reference=ref)

    def test_original_jpeg_submission_and_png_result(self):
        plan = direct_snapshot.decode_one(self.snapshot,expected_quote_digest=self.digest,
                                          target='child',reference=self.parent)
        self.assertEqual(plan.compile().quote, self.e.approved.quote)
        a = adapter('ark-image')
        wire = json.loads(a.prepare(plan.intent,clips=(self.jpeg,)).body)
        self.assertEqual(wire, dict(prompt=plan.intent.prompt, model=a.route.upstream_id, size='2048x2048',
                                    watermark=False, response_format='url', output_format='png',
                                    image=['data:image/jpeg;base64,' + base64.b64encode(self.jpeg).decode()]))
        for clips in ((), (self.png,), (self.jpeg,self.jpeg), (generated('mjpeg'),)):
            with self.assertRaises(ValueError):
                a.prepare(plan.intent,clips=clips)
        for fmt, success in (('jpeg',False), ('png',True)):
            transport = fake(dict(data=[dict(url=URL, size='2048x2048', output_format=fmt)]))
            result = asyncio.run(a.submit(plan.intent, transport, clips=(self.jpeg,)))
            self.assertEqual(result.state == 'succeeded', success)
            transport.send.assert_awaited_once()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td).resolve()/'out.png'
            path.write_bytes(self.png)
            path.chmod(0o600)
            artifact = verify_output(a, plan.intent, path, deadline=time.monotonic()+10,
                                     expected_sha256=hashlib.sha256(self.png).hexdigest())
            self.assertEqual((artifact.content_type,artifact.width,artifact.height), ('image/png',2048,2048))

    def test_parent_settlement_and_binding_rechecked(self):
        cur = Mock(rowcount=1)
        cur.fetchone.return_value = dict(state='settled', delivery_digest=self.ref['sha256'])
        cur.fetchall.return_value = [self.asset]
        selector = self.parent.identity()
        actual = self.parent.loaded.identity()
        _, bound = chain.source(cur, self.e, selector, expected=actual)
        self.assertEqual(bound.identity(), actual)
        chain.bind(cur, self.e, self.parent)
        payload,jid,target = cur.execute.call_args.args[1]
        self.assertEqual((db.decode(payload),jid,target), (dict(batch_parent=self.parent.evidence()), JOB, 'child'))
        cur.rowcount = 0
        with self.assertRaises(OperationError):
            chain.bind(cur, self.e, self.parent)
        with self.assertRaises(OperationError):
            chain.source(cur,self.e,selector,expected=dict(actual, size=0))
        for asset in (dict(self.asset,id='7'*32),dict(self.asset,media_type='image/png'),
                      dict(self.asset,object_ref=dict(self.ref,sha256='7'*64))):
            cur.fetchall.return_value = [asset]
            with self.assertRaises(OperationError):
                chain.source(cur,self.e,selector)

    def test_parent_release_closes_unsent_child_and_existing_intent_cannot_resubmit(self):
        transport = fake({})
        args = dict(transport=transport,authority=Mock(),store=Mock(),deadline=time.monotonic()+30)
        cur = Mock()
        cur.fetchone.return_value = dict(state='released',delivery_digest=None)
        def unavailable(e,selector):
            return chain.source(cur,e,selector)
        with patch.object(direct_generation,'_input_source',side_effect=unavailable), \
                patch.object(direct_generation, '_without_submission',return_value='closed') as release:
            self.assertEqual(asyncio.run(direct_generation.advance_original(self.e,self.snapshot,**args)), 'closed')
            release.assert_called_once_with(self.e,'direct_input_parent')
        with patch.object(direct_generation, '_input_source',return_value=None), \
                patch.object(direct_generation, '_advance',new_callable=AsyncMock) as resume:
            asyncio.run(direct_generation.advance_original(self.e,self.snapshot,**args))
            self.assertTrue(resume.await_args.kwargs['recovery_only'])
            self.assertEqual(resume.await_args.kwargs['recovered'].quote,self.e.approved.quote)
        transport.send.assert_not_awaited()

    def test_parallel_only_ready_items_and_observed_intersection(self):
        rows = self.snapshot['plans']
        items = [dict(target=t,state='frozen') for t in self.sale.batch.targets]
        self.assertEqual(chain.select(rows,items,''), ('parent','sibling'))
        cursor = ''
        first = []
        for _ in range(4):
            cursor, _waiting = chain.select(rows, items, cursor)
            first.append(cursor)
        self.assertEqual(first, ['parent', 'sibling'] * 2)
        self.assertEqual(chain.select(rows,items,'',cancelled=True), 'child')
        items[1]['state'] = 'released'
        self.assertEqual(chain.select(rows,items,'parent'), 'child')
        items[1]['state'] = 'frozen'
        items[2]['state'] = 'settled'
        self.assertEqual(chain.select(rows,items,''), 'parent')
        ready = set()
        check = object()

        async def parallel(job, runtime, args, batch, target, *, check_lease):
            self.assertIs(check_lease, check)
            barrier = self.barrier
            api = DirectMediaAdapter(self.e.route, replace(adapter('ark-image').scope,
                            request=direct_execution.request_key(JOB,target)))
            transport = fake({})
            async def send(route,req):
                ready.add(target)
                if len(ready) == 2:
                    barrier.set()
                await asyncio.wait_for(barrier.wait(), 1)
                return Response(200, json.dumps(dict(data=[dict(url=URL,size='2048x2048',output_format='jpeg')])).encode())
            transport.send.side_effect = send
            result = await api.submit(self.plans[1].intent,transport)
            self.assertEqual(result.state,'succeeded')
            return 0
        async def invoke():
            self.barrier = asyncio.Event()
            await direct_dispatch._step({'id':JOB}, None, check_lease=check)
        with patch.object(direct_dispatch,'_start',return_value=({},self.sale.batch,('parent','sibling'))), \
                patch.object(direct_dispatch,'_one',side_effect=parallel), \
                patch.object(direct_dispatch,'_select',return_value=None) as selected, \
                patch.object(direct_dispatch,'report') as report:
            asyncio.run(invoke())
            selected.assert_called_once()
            self.assertEqual(selected.call_args.kwargs['after'], 'parent')
            self.assertEqual(ready, {'parent','sibling'})
            self.assertGreater(report.call_args.kwargs['overlap_ns'], 0)
        self.assertFalse(chain.overlap({'a': (0,3), 'b': (3,5)}, ['a','b']))

    def test_only_actual_bound_parent_and_all_three_takes_can_complete(self):
        args = dict(shot_ids=list(self.sale.batch.targets), phase='design',
                    _generation_settings=self.data['generation_settings']['image'], _direct_snapshot=self.snapshot,
                    quote_digest=self.digest, approval_id=APPROVAL, _direct_order='direct.'+APPROVAL)
        job = dict(id=JOB, owner_id=OWNER, conversation_id=CID, kind='run_generation',
                   run_id='run', generation_domain='image', payload=db.encode(args))
        assets, receipts = {}, []
        for index, target in enumerate(self.sale.batch.targets):
            aid = direct_takes.asset_id(JOB,target)
            data, ext, fmt = (self.png,'png','png') if target == 'child' else (self.jpeg,'jpg','jpeg')
            sha = hashlib.sha256(data).hexdigest()
            assets[target] = dict(id=aid,name=f'{aid}-{target}.{ext}',media_type='image/'+fmt,
                                  object_ref=dict(size=len(data),sha256=sha))
            receipts.append(dict(item_id=target, delivery_digest=sha, request_key=direct_execution.request_key(JOB,target),
                                 attempt_id=index+1))
        attempt = dict(job_id=JOB, domain='image', selected=list(self.sale.batch.targets), phase='design',
                       provider_receipts=receipts, parent_binding=self.parent.evidence(),quote_digest=self.digest)
        direct_takes.reserve(self.data,{},self.sale.batch.targets)
        updated, files = direct_takes.apply(self.data,{},ROOT,job,assets)
        self.assertEqual(len(files),3)
        verify_takes(updated,attempt,[attempt])
        self.assertEqual((updated,files), direct_takes.apply(updated,files,ROOT,job,assets))
        partial, files = direct_takes.apply(self.data,{},ROOT,job,{'sibling':assets['sibling']})
        self.assertEqual([r['status'] for r in partial['design_image_stage']], ['pending','completed','pending'])
        with self.assertRaises(ValueError):
            direct_takes.apply(self.data,{},ROOT,job,{'child':assets['child']})
        wanted = generation_chain.expected(self.snapshot, attempt, CASE, self.jpeg)
        with self.assertRaises(RuntimeError):
            generation_chain.expected(self.snapshot, attempt, CASE, self.png)
        base = dict(job_id=JOB, conversation_id=CID, turn_id=CASE['tid'], _line_sha256='a'*64)
        keys = wanted['requests']
        observed = [dict(base, event='media.direct.observed',operation='submit',route='ark-image',
                         state='completed',**keys[t]) for t in ('parent','sibling','child')]
        observed.insert(2,dict(base,event='media.direct.parallel',overlap_ns=1,
                               request_key=keys['parent']['request_key'], peer_request=keys['sibling']['request_key']))
        observed.append(dict(base,event='media.direct.finishing',committed=True,status='completed',asset_count=3))
        self.assertTrue(generation_chain.evidence(observed,wanted)['complete'])
        for corrupt in (observed[:2]+observed[3:], [*observed,observed[0]],
                        [*observed[:2], dict(observed[2],overlap_ns=0),*observed[3:]],
                        [*observed[:3], dict(observed[3],body_sha256='bad'),observed[4]]):
            with self.assertRaises(RuntimeError):
                generation_chain.evidence(corrupt,wanted)

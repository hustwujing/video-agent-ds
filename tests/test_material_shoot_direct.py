"""Offline boundaries for historical template and control flows. No service access."""
from contextlib import nullcontext, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

import legacy_paid_budget
import material_shoot_direct as direct
import run_real_material_shoot as shoot
import run_real_paid_matrix as matrix
import run_real_upload_reshoot as reshoot
import run_real_v3_template_shoots as templates
from shared import direct_admission, direct_execution, direct_takes, direct_workspace
from shared.credit_pricing import credit_units
from shared.media_routes import RouteChoice
from test_direct_offers import make_offers
from test_direct_story import build, state


class ControlCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('no network')))
        self.enterContext(patch('shared.db.connect', side_effect=AssertionError('no database')))
        self.offers = make_offers('ark-video')
        self.enterContext(patch.object(direct.direct_channel, 'current', return_value=self.offers))

    def test_original_goals_stop_before_creating_any_fixture(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).parents[1]/'.data')))
        self.enterContext(patch.object(legacy_paid_budget, 'DATA', root))
        for index, (entry, selector, code) in enumerate((
                (shoot, None, 'direct_source_clip_unavailable'),
                (reshoot, None, 'direct_combined_visual_unavailable'),
                (templates, 'paid_v3_gesture_control', 'direct_profile_unavailable'),
                (templates, 'paid_v3_seawater_filter', 'direct_dialogue_unavailable'),
                (matrix, 'paid_v3_seawater_single', 'direct_dialogue_unavailable'),
                (matrix, 'paid_v3_trouble_sequential', 'direct_character_binding_unavailable'),
                (matrix, 'paid_v3_trouble_batch', 'direct_character_binding_unavailable'))):
            output = root/f'{index}.json'
            args = ['case','--max-credits','1000','--output',str(output)]
            if selector:
                args += ['--case', selector]
            with self.subTest(case=selector), patch.object(sys,'argv',args), patch.object(entry,'require_enabled'), \
                    patch.object(entry,'select_items',side_effect=AssertionError('no lookup')), redirect_stdout(StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    entry.main()
                self.assertEqual(caught.exception.code,1)
                report=json.loads(output.read_bytes())
                self.assertEqual((report['status'], report['passed']), ('not_run', False))
                self.assertEqual((report['fixtures'], report['attempts']), ([], []))
                self.assertEqual((report['supplier_requests'], report['frozen_units']), (0,0))
                self.assertEqual(report['blocker']['code'],code)
                if selector:
                    self.assertEqual(report['case'],selector)

    def test_reshoot_requires_own_consent_before_looking_up_any_material(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).parents[1]/'.data')))
        self.enterContext(patch.object(legacy_paid_budget, 'DATA', root))
        self.enterContext(patch.object(direct.direct_channel, 'current', return_value=make_offers('happywan')))
        self.enterContext(patch.object(reshoot, 'require_enabled'))
        self.enterContext(patch.object(reshoot, 'select_items',side_effect=AssertionError('no lookup')))
        self.enterContext(redirect_stdout(StringIO()))
        output = root/'denied.json'
        argv = ['case','--max-credits','300','--output',str(output)]
        with patch.object(sys,'argv',argv), self.assertRaises(SystemExit):
            reshoot.main()
        denied = json.loads(output.read_bytes())
        self.assertEqual(denied['blocker']['code'],'original_audio_consent_required')
        self.assertEqual((denied['fixtures'],denied['attempts'],denied['frozen_units']),([],[],0))
        output = root/'allowed.json'
        with patch.object(sys,'argv',argv[:-1]+[str(output),'--consent-original-audio']), \
                patch('legacy_shoot_capture.run_verified',side_effect=RuntimeError('controlled stop')), \
                self.assertRaisesRegex(RuntimeError,'controlled stop'):
            reshoot.main()
        report = json.loads(output.read_bytes())
        self.assertEqual(report['original_audio_authorization'],direct.reshoot_authorization())
        self.assertEqual(report['credit_budget']['reserved_credits'],0)
        self.assertFalse(report['passed'])

    def test_direct_quote_rechecks_profile_and_route(self):
        offer = direct.available(direct.CONTROL)
        data = state()
        story = build(data,'ark-video',route=offer.route,policy_for=offer.policy_for)
        choice = RouteChoice(role='video', explicit=offer.route.ref, selection_revision=3)
        sale = direct_admission.Sale.from_plans(story.plans, self.offers.registry, choice)
        quote = direct_admission.public_quote(sale,None,'batch')
        direct.validate_quote(quote,data,['s'])
        for key,val in (('price_version','other'),('direct',False),('model','other'),('supports_cancel',True),
                        ('provider','unknown')):
            with self.subTest(key=key), self.assertRaises(ValueError):
                direct.validate_quote(dict(quote,**{key:val}),data,['s'])
        for key,val in (('mode','reference_to_video'),('duration_sec',5),('resolution','720p'),('aspect_ratio','9:16'),('enable_audio',True)):
            with self.subTest(key=key), patch.dict(quote['items'][0],{key:val}), self.assertRaises(ValueError):
                direct.validate_quote(quote,data,['s'])

    def test_original_receipts_assets_and_takes_must_match_each_other(self):
        jid, rid, cid, uid, target = 'f'*32, 'run', 'b'*32, 'c'*32, 'shot_01'
        digest = 'd'*64
        key = direct_execution.request_key(jid,target)
        asset_id = direct_takes.asset_id(jid,target)
        case=dict(cid=cid,uid=uid,lease='e'*32)
        result=dict(plan_update='attached', delivered=[target],released=[], phase='smoke',
                    video_results=[dict(shot_id=target,asset_id=asset_id,status='completed')])
        transactions = [
            dict(account_version=1,kind='grant',units=credit_units(200),available_after=credit_units(200),frozen_after=0),
            dict(account_version=2,kind='freeze',units=credit_units(200),available_after=0,frozen_after=credit_units(200),
                 order_key='direct.'+'a'*32),
            dict(account_version=3,kind='settle',units=credit_units(200),available_after=0,frozen_after=0,
                 order_key='direct.'+'a'*32,target=target)]
        provider=dict(pk_id=5, request_key=key,media_kind='video',item_id=target,state='completed',
                      task_id='task',conversation_id=cid)
        link=dict(target=target,delivery_digest=digest,attempt_id=5,credit_item_id=7,result_ref='owned')
        charge=dict(id=7,target=target,settled_units=credit_units(200))
        asset=dict(id=asset_id,media_type='video/mp4',name=f'{asset_id}-{target}.mp4',
                   object_ref=dict(sha256=digest,size=300))
        take=dict(asset_id=asset_id,media_job_id=jid,task_id=key,version=1,sha256=digest)
        shot=dict(shot_id=target,takes=[take],active_take_index=0,status='completed')
        data=dict(run_id=rid,video_shots=[shot])
        cur=Mock()
        read=AsyncMock(return_value=data)
        self.enterContext(patch.object(direct_workspace,'read_state',read))
        self.enterContext(patch.object(direct.db,'tx',return_value=nullcontext(cur)))
        self.enterContext(patch('shared.objects.ObjectStore'))
        def inspect():
            budget=Mock()
            budget.attempt.return_value=dict(job_id=jid,approval_id='a'*32,cid=cid,run_id=rid,shot_ids=[target],
                quote=dict(items=[dict(id=target,credits='200.0000')]), phase='smoke',dedupe_key='k'*64,reserved_credits=200)
            cur.fetchone.side_effect=[dict(id=jid),dict(id='a'*32),dict(id=jid),
                dict(workspace={'runs/run/run_state.json':dict(size=1,sha256=digest)})]
            cur.fetchall.side_effect=deepcopy([[provider],[link],[charge],[asset],transactions])
            videos=direct.original_deliveries(budget,case,jid,result)
            return videos, budget.attempt.return_value
        videos,attempt=inspect()
        self.assertEqual(videos[0][0]['id'],asset_id)
        sql=' '.join(call.args[0] for call in cur.execute.call_args_list)
        self.assertIn('refunded_units=0',sql)
        self.assertIn('released_units=0',sql)
        self.assertIn('JSON_STORAGE_SIZE(object_ref)<=16384',sql)
        self.assertNotIn(' JOIN ',sql)
        self.assertEqual(direct.settled(attempt,[dict(provider,job_id=jid)]),credit_units(200))
        for row, delta in ((transactions[2],dict(kind='release')), (transactions[1],dict(units=1)),
                           (transactions[2],dict(frozen_after=1)), (transactions[2],dict(order_key='other')),
                           (charge,dict(settled_units=0)),(charge,dict(id=8)),(provider,dict(task_id=None)),
                           (provider,dict(request_key='other')),(link,dict(delivery_digest='0'*64)),
                           (link,dict(attempt_id=6)),(take,dict(media_job_id='another')),(take,dict(asset_id='other')),
                           (shot,dict(active_take_index=1)),(shot,dict(takes=[take,take])),(result,dict(released=[target])),
                           (asset,dict(id='other')),(result,dict(video_results=[]))):
            with self.subTest(delta=delta), patch.dict(row,delta), self.assertRaises((RuntimeError,ValueError)):
                inspect()

    def test_unconfirmed_cancellation_never_unlocks_replacement_generation(self):
        case=dict(cid='cid',tid='tid')
        budget=Mock(audit=None)
        budget.attempt.return_value={}
        self.enterContext(patch.object(matrix,'start_case',return_value=(case,{},{},[])))
        self.enterContext(patch.object(matrix,'submit',return_value='job'))
        self.enterContext(patch.object(matrix,'wait_accepted',return_value=[dict(task_id='provider')]))
        self.enterContext(patch.object(matrix.db,'tx',return_value=nullcontext(Mock())))
        cancel=self.enterContext(patch.object(matrix.media,'cancel',return_value='cancelling'))
        self.enterContext(patch.object(matrix,'probe_assets',return_value=[dict(asset_id='a')]))
        normal=self.enterContext(patch.object(matrix,'normal',return_value=dict(job_id='other',provider_tasks=['p2'],
                                                                               videos=[dict(asset_id='b')])))
        for status,message,released in (('cancelled','无法取消',[]),('completed','完成',[]),
                                         ('completed','无法取消',['shot_01'])):
            result=dict(status=status,result=dict(message=message,released=released))
            with patch.object(matrix,'wait_job',return_value=result), self.assertRaises(RuntimeError):
                matrix.generation_changed(budget)
            normal.assert_not_called()
            budget.settle.assert_not_called()
        with patch.object(matrix,'wait_job',return_value=dict(status='completed',result=dict(
                message='已受理的生成无法取消，结果已交付并按实际交付结算', released=[]))):
            output=matrix.generation_changed(budget)
        self.assertEqual(cancel.call_count,4)
        budget.settle.assert_called_once_with('job','completed')
        self.assertEqual(output['videos'],[dict(asset_id='a'),dict(asset_id='b')])
        self.assertEqual(output['cancel_outcome'],'cannot_cancel')
        self.assertNotEqual(matrix.CONTROL_SCENE['topic'],normal.call_args.args[1]['topic'])

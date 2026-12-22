"""Disposable MySQL. Real director lease, API decision, media dispatch and ledger.

Only the private catalog, provider HTTP and remote storage are replaced.
"""
import asyncio
import base64
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'dsh-worker'), str(ROOT/'edit-worker'), str(ROOT/'experiments/video-agent')]

import check_direct_dispatch as dispatch
from api import main
from shared import (agent_settings, business, credit_ledger, db, direct_channel, generation_scope, generation_settings, run_state,
                    script_confirmation, turns, workspace_projection)
from shared.errors import OperationError
from shared.objects import ObjectStore
from test_direct_media_adapters import fake, PROMPT, URL
from test_direct_offers import make_offers
from test_direct_outputs import generated, response
from test_direct_story import state
from tools import Tools


class Director(unittest.TestCase):
    for method in ('setUp','close_database','claim','resources','step','inspect','finish'):
        locals()[method] = getattr(dispatch.Dispatch, method)

    def arrange(self, role='image'):
        self.enterContext(patch.dict(os.environ, XIAOBAI_S3_BUCKET='', XIAOBAI_BOS_BUCKET='', XIAOBAI_LIBRARY_SYNC_ENABLED='0',
                                     XIAOBAI_IMAGE_MODEL='seedream-5.0-pro', XIAOBAI_VIDEO_MODEL='sed2',
                                     XIAOBAI_IMAGE_ALLOWED_MODELS='seedream-5.0-pro', XIAOBAI_VIDEO_ALLOWED_MODELS='sed2'))
        self.root = Path(self.enterContext(TemporaryDirectory(dir=ROOT/'.data')))
        self.store = ObjectStore()
        self.store.local = self.root/'objects'
        self.sale = make_offers()
        self.enterContext(patch.object(direct_channel,'current',return_value=self.sale))
        self.routes = {access.route.ref:access.route for access in self.sale.access}
        self.cli = self.enterContext(patch.object(Tools,'cli',side_effect=AssertionError('legacy CLI called')))
        self.download = self.enterContext(patch('shared.direct_outputs.download'))
        self.uid, self.cid = db.ident(), db.ident()
        self.phase, self.target = ('design','d') if role == 'image' else ('batch','s')
        self.selection = dict(phase=self.phase,run_id='run',shot_ids=[self.target])
        data = state()
        data.update(conversation_id=self.cid, script_doc={'title':'静物示例'})
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES (%s,%s,'unused')",(self.uid,self.uid))
            cur.execute("""INSERT INTO conversations(id,owner_id,title,session_id,workspace,active_run)
                           VALUES (%s,%s,'fixture',%s,'{}','run')""",(self.cid,self.uid,self.cid))
            data['generation_settings'] = generation_settings.resolve(cur,dict(id=self.cid,owner_id=self.uid))
        self.data = data
        self.publish()
        with db.tx() as cur:
            credit_ledger.grant(cur,self.uid,'fixture',units=100_000,actor='fixture',evidence='test')
            db.enqueue(cur,self.cid,'request','user',{'text':'生成示例'})
        self.conv,self.turn = turns.claim()

    def publish(self):
        data = self.data
        recipe = self.root/'recipe.json'
        run_state.write(recipe,data)
        manifest = {'runs/run/run_state.json':self.store.put(recipe)}
        prepared = generation_scope.prepare(data,manifest,self.root)
        creative = script_confirmation.prepare(data)
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s AND owner_id=%s',
                        (db.encode(manifest),self.cid,self.uid))
            workspace_projection.replace(cur,self.cid,manifest)
            generation_scope.sync(cur,self.cid,prepared)
            script_confirmation.sync(cur,self.cid,creative)
            cur.execute("""UPDATE creative_plans SET confirmed_hash=content_hash
                           WHERE conversation_id=%s AND run_id='run' AND is_deleted=0""",(self.cid,))

    def tools(self):
        tools = Tools(self.conv,self.turn,self.root/self.uid,store=self.store)
        tools.root.mkdir(exist_ok=True)
        tools.request = db.decode(self.turn['payload'])
        return tools

    def approve(self):
        director = self.tools()
        args = dict(self.selection, summary='申请生成静物示例')
        offer = director.call('request_approval',args)
        self.assertEqual(director.call('request_approval',args),offer)
        self.assertNotIn(PROMPT,str(offer))
        self.aid = offer['approval_id']
        self.assertEqual(offer['status'],'pending')
        turns.finish(self.conv,self.turn)
        for _ in range(2):
            self.assertEqual(main.decide(self.cid,self.aid,'approved',self.uid),dict(status='approved'))
        self.conv,self.turn = turns.claim()
        self.assertEqual(self.turn['source'],'approval')
        self.generate = dict(self.selection,approval_id=self.aid)

    def enqueue(self, units, *, originals=0):
        director = self.tools()
        result = director.call('run_generation',self.generate)
        self.jid = result['job_id']
        self.assertEqual(director.background_job,self.jid)
        self.assertEqual(director.call('run_generation',self.generate)['job_id'],self.jid)
        self.assertEqual(self.tools().call('run_generation',self.generate)['job_id'],self.jid)
        self.assertEqual(self.inspect(),('queued',originals,100_000-units,units))
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s',(self.jid,))
            payload = db.decode(cur.fetchone()['payload'])
            self.assertEqual(payload['_direct_order'],'direct.'+self.aid)
            self.assertEqual(payload['shot_ids'],[self.target])
        self.cli.assert_not_called()

    def delivered(self, units, raw, mime, *, originals=0):
        self.assertEqual(self.finish(),('completed',1+originals,100_000-units,0))
        with db.tx() as cur:
            cur.execute("""SELECT kind,units FROM credit_transactions WHERE owner_id=%s
                           AND order_key=%s ORDER BY id LIMIT 3""",(self.uid,'direct.'+self.aid))
            self.assertEqual([(x['kind'],x['units']) for x in cur.fetchall()],[('freeze',units),('settle',units)])
            cur.execute('SELECT item_id,state FROM provider_attempts WHERE job_id=%s LIMIT 2',(self.jid,))
            self.assertEqual(list(cur.fetchall()),[dict(item_id=self.target,state='completed')])
            cur.execute('SELECT id,media_type,object_ref FROM assets WHERE conversation_id=%s AND media_type=%s '
                        'AND is_deleted=0 LIMIT 2',(self.cid,mime))
            asset, = cur.fetchall()
            self.assertEqual(asset['media_type'],mime)
            ref = db.decode(asset['object_ref'])
            self.assertEqual(ref['sha256'],hashlib.sha256(raw).hexdigest())
            self.assertEqual(ref['size'],len(raw))
            cur.execute('SELECT workspace FROM conversations WHERE id=%s AND owner_id=%s',(self.cid,self.uid))
            manifest = db.decode(cur.fetchone()['workspace'])
        committed = run_state.read(self.store.local/self.store.key(manifest['runs/run/run_state.json']))
        group = 'video_shots' if self.phase == 'batch' else 'design_image_stage'
        record = committed[group][0]
        take = record['takes'][record['active_take_index']]
        self.assertEqual(record['status'],'completed')
        self.assertEqual((take['asset_id'],take['media_job_id'],take['sha256']),
                         (asset['id'],self.jid,ref['sha256']))
        self.assertIsNone(take['result_url'])
        self.cli.assert_not_called()

    def not_enqueued(self):
        with db.tx() as cur:
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1',(self.cid,))
            self.assertIsNone(cur.fetchone())
            cur.execute('SELECT order_key FROM credit_orders WHERE owner_id=%s LIMIT 1',(self.uid,))
            self.assertIsNone(cur.fetchone())
            balance = credit_ledger.balance(cur,self.uid)
            self.assertEqual((balance['available_units'],balance['frozen_units']),(100_000,0))
        self.cli.assert_not_called()
        self.download.assert_not_awaited()

    def test_preview_never_authorizes_or_reads_local_override(self):
        self.arrange()
        tools = self.tools()
        stale = tools.root/'runs/run/run_state.json'
        stale.parent.mkdir(parents=True)
        stale.write_text('{}')
        preview = tools.call('run_generation',dict(self.selection,dry_run=True))
        self.assertTrue(preview['direct'])
        self.assertEqual(preview['items'][0]['resolution'],'2048x2048')
        self.assertEqual(preview['estimated_credits'],'1.0000')
        self.assertIsNone(preview['expires_at'])
        self.assertNotIn(PROMPT,str(preview))
        with self.assertRaises(ValueError):
            tools.call('run_generation',dict(self.selection,dry_run=True,prompt='other'))
        with db.tx() as cur:
            cur.execute('SELECT id FROM approvals WHERE conversation_id=%s LIMIT 1',(self.cid,))
            self.assertIsNone(cur.fetchone())
        self.not_enqueued()

    def add_png(self, aid):
        png = self.root/'input.png'
        png.write_bytes(generated('png'))
        ref = self.store.put(png)
        with db.tx() as cur:
            cur.execute("""INSERT INTO assets(id,conversation_id,name,media_type,object_ref)
                           VALUES (%s,%s,%s,'image/png',%s)""",(aid,self.cid,aid+'.png',db.encode(ref)))
        return png.read_bytes()

    def test_active_model_switch_refreshes_only_once(self):
        from core.orchestrator import init_run_plan, _apply_patch_stage_in_memory
        self.arrange()
        current = self.data['generation_settings']
        previous = dict(current, image=state(image='gpt-image-2')['generation_settings']['image'])
        self.data = init_run_plan(blueprint_id='free_create', max_shots=1, _persist=False, resolution='480p',
                                  run_id='run', aspect_ratio='16:9', enable_audio=False, conversation_id=self.cid,
                                  generation_settings=previous,
                                  script_shots=[dict(duration_sec=4,visual_action='圆球滚动',dialogue_mode='none')])
        _apply_patch_stage_in_memory(self.data, {}, stage='add_ref_image', payload=dict(
            prompt='圆球',aspect_ratio='1:1',image_resolution='2K'))
        self.publish()
        self.selection['shot_ids'] = [self.data['design_image_stage'][0]['design_id']]
        director = self.tools()
        with self.assertRaises(OperationError):
            director.call('run_generation',dict(self.selection,dry_run=True))
        self.not_enqueued()

        def local_plan_only(command, root, **kwargs):
            self.assertEqual(command[:6],['plan-patch','--run-id','run','--stage','generation_models','--payload-json'])
            self.assertEqual(json.loads(command[6]),current)
            return business.run_cli(command,root,**kwargs)
        self.cli.side_effect = local_plan_only
        args = dict(self.selection, summary='确认切换后的设计图')
        offer = director.call('request_approval',args)
        self.assertEqual(director.call('request_approval',args),offer)
        self.cli.assert_called_once()
        with db.tx() as cur:
            prepared = generation_scope.read(cur,self.cid,'run')
            self.assertEqual(prepared['targets']['generation_settings'],current)

    def test_distinct_reference_limit(self):
        from shared import runtime_config
        self.arrange()
        aid, other = db.ident(), db.ident()
        size = len(self.add_png(aid))
        self.add_png(other)
        first = self.data['design_image_stage'][0]
        first.update(ref_images=[{'asset_id':aid}], require_source_refs=True)
        second = dict(first,design_id='e')
        self.data['design_image_stage'].append(second)
        self.publish()
        args = dict(self.selection,shot_ids=['d','e'],dry_run=True)
        def limited(key):
            return size if key == 'MAX_UPLOAD_BYTES' else runtime_config.value(key)
        with patch('direct_sales.value',side_effect=limited):
            quote = self.tools().call('run_generation',args)
            self.assertEqual(len(quote['items']),2)
            second['ref_images'] = [{'asset_id':other}]
            self.publish()
            with patch('shared.direct_inputs.InputScope.async_load') as load:
                with self.assertRaisesRegex(ValueError,'分批确认'):
                    self.tools().call('run_generation',args)
                load.assert_not_awaited()
        self.not_enqueued()

    def patch_asset(self, aid):
        from core.orchestrator import init_run_plan
        self.data = init_run_plan(blueprint_id='free_create', max_shots=1, _persist=False, resolution='480p',
                                  run_id='run', aspect_ratio='16:9', enable_audio=False, conversation_id=self.cid,
                                  generation_settings=self.data['generation_settings'],
                                  script_shots=[dict(duration_sec=4,visual_action='圆球滚动',dialogue_mode='none')])
        self.publish()
        args = dict(stage='add_ref_image', run_id='run', payload=dict(
            design_id='d',prompt='[参考图1] 圆球',aspect_ratio='1:1',image_resolution='2K',
            source_refs=[{'asset_id':aid}]))
        director = self.tools()
        def local_plan_only(command, root, **kwargs):
            self.assertEqual(command[:6],['plan-patch','--run-id','run','--stage','add_ref_image','--payload-json'])
            self.assertEqual(json.loads(command[6]),args['payload'])
            return business.run_cli(command,root,**kwargs)
        with patch.object(Tools,'cli',side_effect=local_plan_only) as cli:
            result = director.call('plan_patch',args)
            self.assertEqual(result,director.call('plan_patch',args))
            cli.assert_called_once()
        self.assertFalse((director.root/'runs/uploads/index.json').exists())
        self.assertFalse(any(name.startswith('runs/uploads/') for name in director.manifest))
        record = run_state.read(director.root/'runs/run/run_state.json')['design_image_stage'][0]
        self.assertEqual(record['ref_images'],args['payload']['source_refs'])
        self.assertEqual(record['source_ref_specs'],record['ref_images'])
        self.assertNotIn('object_ref',str(result))
        self.assertNotIn('upload_id',str(result))

    def test_denied_foreign_asset_before_plan(self):
        self.arrange()
        aid = db.ident()
        self.add_png(aid)
        with db.tx() as cur:
            sibling = db.ident()
            cur.execute("""INSERT INTO conversations(id,owner_id,title,session_id,workspace)
                           VALUES (%s,%s,'foreign',%s,'{}')""",(sibling,self.uid,sibling))
            cur.execute("UPDATE assets SET conversation_id=%s WHERE conversation_id=%s AND id=%s",
                        (sibling,self.cid,aid))
        args = dict(stage='add_ref_image', run_id='run', payload=dict(
            design_id='new',prompt='圆球',source_refs=[{'asset_id':aid}]))
        with self.assertRaises(OperationError) as error:
            self.tools().call('plan_patch',args)
        self.assertEqual(error.exception.failure.code,'direct_input_changed')
        self.assertNotIn(aid,str(error.exception))
        with patch.object(direct_channel,'current',return_value=None):
            with self.assertRaisesRegex(ValueError,'直连'):
                self.tools().call('plan_patch',args)
        self.not_enqueued()

    def test_approved_edit(self):
        self.arrange()
        image = generated('png')
        async def receive():
            return {'type':'http.request','body':image,'more_body':False}
        request = main.Request({'type':'http','method':'POST','path':'/'},receive)
        with patch.object(ObjectStore,'attachments',return_value=self.store), patch.object(main,'MAX_UPLOAD',len(image)):
            uploaded = asyncio.run(main.upload(self.cid,request,'reference.png',uid=self.uid))
        aid = uploaded['id']
        self.patch_asset(aid)
        with patch('shared.direct_takes.reserve',side_effect=ValueError('capacity')), patch(
                'shared.direct_inputs.InputScope.async_load') as load:
            with self.assertRaisesRegex(ValueError,'capacity'):
                self.tools().call('request_approval',dict(self.selection,summary='静物'))
            load.assert_not_awaited()
            self.not_enqueued()
        with patch.object(direct_channel,'current',return_value=None):
            with self.assertRaisesRegex(ValueError,'直连'):
                self.tools().call('run_generation',dict(self.selection,dry_run=True))
            with self.assertRaisesRegex(ValueError,'直连'):
                self.tools().call('request_approval',dict(self.selection,summary='静物'))
            self.not_enqueued()
        preview = self.tools().call('run_generation',dict(self.selection,dry_run=True))
        self.assertEqual(preview['items'][0]['reference_asset_id'],aid)
        self.assertNotIn('object_ref',str(preview))
        self.assertNotIn('sha256',str(preview))
        self.approve()
        self.enqueue(10_000, originals=1)
        self.transport = fake(dict(data=[dict(url=URL,size='2048x2048',output_format='jpeg')]))
        raw = generated('mjpeg','2048x2048')
        response(self.download,raw)
        self.step()
        self.delivered(10_000,raw,'image/jpeg', originals=1)
        self.transport.send.assert_awaited_once()
        params = json.loads(self.transport.send.await_args.args[1].body)
        self.assertEqual(params['image'],'data:image/png;base64,'+base64.b64encode(image).decode())
        self.assertEqual(params['prompt'],'[参考图1] 圆球')
        self.assertNotIn(aid,str(params))

    def test_missing_or_deleted_reference(self):
        self.arrange()
        aid = db.ident()
        self.data['design_image_stage'][0].update(ref_images=[{'asset_id':aid}],require_source_refs=True)
        self.publish()
        args = dict(self.selection,summary='使用一张附件')
        with self.assertRaises(OperationError) as error:
            self.tools().call('request_approval',args)
        self.assertEqual(error.exception.failure.code,'direct_input_changed')
        self.not_enqueued()
        self.add_png(aid)
        self.approve()
        with db.tx() as cur:
            cur.execute('UPDATE assets SET is_deleted=1 WHERE id=%s AND conversation_id=%s',(aid,self.cid))
        with self.assertRaises(OperationError) as error:
            self.tools().call('run_generation',self.generate)
        self.assertEqual(error.exception.failure.code,'direct_input_changed')
        self.not_enqueued()

    def test_expired_after_confirmation(self):
        self.arrange()
        self.approve()
        with db.tx() as cur:
            cur.execute("UPDATE approvals SET scope=JSON_SET(scope,'$.direct_expires_us',1) WHERE id=%s",(self.aid,))
        with self.assertRaises(OperationError) as error:
            self.tools().call('run_generation',self.generate)
        self.assertEqual(error.exception.failure.code,'generation_quote_expired')
        self.not_enqueued()

    def test_model_switch_after_approval_never_recompiles(self):
        self.arrange()
        self.approve()
        offers = make_offers('ark-image','ark-video','openai-image')
        with patch.dict(os.environ, XIAOBAI_CONVERSATION_MODEL_OVERRIDES_ENABLED='1',
                        XIAOBAI_IMAGE_ALLOWED_MODELS='seedream-5.0-pro,gpt-image-2'), patch.object(
                            direct_channel,'current',return_value=offers):
            agent_settings.save_selection(self.uid,self.cid,'image',model='gpt-image-2',profile=None,
                                          expected_revision=0,request_id=db.ident())
            with self.assertRaises(OperationError) as error:
                self.tools().call('run_generation',self.generate)
            self.assertEqual(error.exception.failure.code,'generation_reconfirmation_required')
        self.not_enqueued()

    def test_authoritative_scope_drift(self):
        self.arrange()
        self.approve()
        self.data['design_image_stage'][0]['prompt'] = 'revised'
        self.publish()
        with self.assertRaises(OperationError) as error:
            self.tools().call('run_generation',self.generate)
        self.assertEqual(error.exception.failure.code,'generation_reconfirmation_required')
        self.not_enqueued()

    def test_busy_and_retry_only_read(self):
        self.arrange()
        with patch('shared.direct_local._SLOTS') as slots:
            slots.acquire.return_value = False
            with self.assertRaises(OperationError) as error:
                self.tools().call('request_approval',dict(self.selection,summary='示例'))
            self.assertEqual(error.exception.failure.code,'direct_input_busy')
            slots.release.assert_not_called()
        self.not_enqueued()
        self.assertTrue(self.tools().call('run_generation',dict(self.selection,dry_run=True))['direct'])

    def test_source_read_faults(self):
        self.arrange()
        for name,cause,code in (
                ('shared.direct_workspace._exchange',TimeoutError,'direct_input_timeout'),
                ('shared.direct_workspace._exchange',OSError('private-source'),'direct_input_read'),
                ('shared.direct_workspace._verify',ValueError('private-source'),'direct_input_invalid')):
            with self.subTest(code=code), patch(name,side_effect=cause):
                with self.assertRaises(OperationError) as error:
                    self.tools().call('request_approval',dict(self.selection,summary='示例'))
                self.assertEqual(error.exception.failure.code,code)
                self.assertNotIn('private-source',str(error.exception))
                self.not_enqueued()

    def test_image(self):
        self.arrange()
        self.approve()
        self.enqueue(10_000)
        self.transport = fake(dict(data=[dict(url=URL,size='2048x2048',output_format='jpeg')]))
        raw = generated('mjpeg','2048x2048')
        response(self.download,raw)
        self.step()
        self.delivered(10_000,raw,'image/jpeg')
        self.transport.send.assert_awaited_once()
        self.assertEqual(json.loads(self.transport.send.await_args.args[1].body)['prompt'],PROMPT)

    def test_video(self):
        self.arrange('video')
        self.approve()
        self.enqueue(40_000)
        self.transport = fake(dict(id='original'))
        self.step()
        self.transport.send.assert_awaited_once()
        request = self.transport.send.await_args.args[1]
        self.assertEqual(request.method,'POST')
        self.assertEqual(json.loads(request.body)['content'][0]['text'],PROMPT)
        self.assertEqual(self.inspect(),('running',0,60_000,40_000))
        self.transport = fake(dict(id='original',status='succeeded',content=dict(video_url=URL)))
        raw = generated('mp4','864x496',frames=97)
        response(self.download,raw,'video/mp4')
        self.delivered(40_000,raw,'video/mp4')
        self.transport.send.assert_awaited_once()
        request = self.transport.send.await_args.args[1]
        self.assertEqual((request.method,request.path),('GET','/contents/generations/tasks/original'))


if __name__ == '__main__':
    unittest.main()

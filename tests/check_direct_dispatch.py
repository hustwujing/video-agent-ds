"""Real lease, SQL approval and media scheduler. Only provider HTTP and object service are local."""
import asyncio
import os
from pathlib import Path
from dataclasses import replace
from time import monotonic
import json
import base64
from tempfile import TemporaryDirectory
from unittest.mock import patch
import unittest

import check_direct_admission as admission
from shared import db, credit_ledger, media
from shared.objects import ObjectStore
from test_direct_media_adapters import fake, intents, URL, PROMPT
from test_direct_outputs import generated, response, HOSTS
import direct_dispatch as worker


class Dispatch(unittest.TestCase):
    for method in ('setUp','close_database','start','offer','approve','submit'):
        locals()[method] = getattr(admission.Admission, method)

    def setup_job(self, count=1, role='image', *, edit=False):
        self.start(count=count,role=role)
        self.root = Path(self.enterContext(TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'.data')))
        self.enterContext(patch.dict(os.environ,XIAOBAI_BOS_BUCKET=''))
        self.store = ObjectStore()
        self.store.local = self.root/'objects'
        if edit:
            self._edit()
        self.approve()
        self.jid = self.submit()['job_id']
        self.transport = fake(dict(data=[dict(url=URL,size="2048x2048",output_format="jpeg")]))
        self.download = self.enterContext(patch('shared.direct_outputs.download'))
        response(self.download, generated('mjpeg','2048x2048'))
        self.routes = {self.sale.batch.route.ref:self.sale.batch.route}

    def _edit(self):
        from shared.direct_references import prepare_edit
        from shared.direct_admission import Sale
        self.input_id = db.ident()
        self.image = generated('png')
        path = self.root/'origin.png'
        path.write_bytes(self.image)
        ref = self.store.put(path)
        with db.tx() as cur:
            cur.execute("""INSERT INTO assets(id,conversation_id,name,media_type,object_ref)
                           VALUES (%s,%s,'input.png','image/png',%s)""",(self.input_id,self.cid,db.encode(ref)))
        intent = next(i for i in intents('ark-image') if i.mode=='edit_image')
        self.blank = replace(self.plans[0],intent=replace(intent,reference_png=None))
        plan = asyncio.run(prepare_edit(self.blank,self.input_id,store=self.store,deadline=monotonic()+10))
        self.sale = Sale.from_plans([plan,*self.plans[1:]],self.sale.registry,self.sale.choice)

    def resources(self, route, *, deadline):
        return dict(transport=self.transport, registry=self.sale.registry, store=self.store, root=self.root,
                    allowed_hosts=HOSTS, deadline=deadline)

    def claim(self):
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET next_at=NOW(6) WHERE id=%s',(self.jid,))
            cur.execute('UPDATE media_job_queue SET next_at=NOW(6) WHERE job_id=%s',(self.jid,))
            cur.execute('UPDATE media_owner_queue SET continuation_head_next_at=NOW(6) WHERE continuation_head_job_id=%s',(self.jid,))
        row = media.claim('generation' if self.phase=='batch' else 'image_generation')
        self.assertTrue(media.is_direct(row))
        return row

    def step(self):
        asyncio.run(worker.execute(self.claim(),self))

    def inspect(self):
        with db.tx() as cur:
            cur.execute("SELECT result,status FROM media_jobs WHERE id=%s",(self.jid,))
            row = cur.fetchone()
            self.assertNotIn(PROMPT,str(row['result']))
            cur.execute('SELECT id FROM assets WHERE conversation_id=%s AND is_deleted=0 LIMIT 101',(self.cid,))
            rows = cur.fetchall()
            balance = credit_ledger.balance(cur,self.uid)
        return row['status'],len(rows),balance['available_units'],balance['frozen_units']

    def finish(self):
        for _ in range(8):
            if self.inspect()[0] != 'running':
                break
            self.step()
        return self.inspect()

    def delete_input(self):
        with db.tx() as cur:
            cur.execute('UPDATE assets SET is_deleted=1 WHERE id=%s',(self.input_id,))

    def test_edit_image_survives_source_loss_after_submission(self):
        self.setup_job(edit=True)
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s',(self.jid,))
            payload = db.decode(cur.fetchone()['payload'])
            self.assertIn(self.input_id,str(payload))
            self.assertNotIn('reference_png',str(payload))
            self.assertNotIn('object_ref',str(payload))
        self.step()
        self.transport.send.assert_awaited_once()
        req = self.transport.send.await_args.args[1]
        self.assertEqual(json.loads(req.body)['image'],'data:image/png;base64,'+base64.b64encode(self.image).decode())
        self.delete_input()
        self.assertEqual(self.finish(),('completed',1,90_000,0))
        self.transport.send.assert_awaited_once()

    def test_missing_reference_releases_only_unsent_target(self):
        self.setup_job(2,edit=True)
        self.delete_input()
        self.step()
        self.transport.send.assert_not_awaited()
        self.assertEqual(self.finish(),('failed',1,90_000,0))
        self.transport.send.assert_awaited_once()
        with db.tx() as cur:
            cur.execute('SELECT result FROM media_jobs WHERE id=%s',(self.jid,))
            result = db.decode(cur.fetchone()['result'])
            self.assertEqual(result['error']['code'],'direct_input_unavailable')
            self.assertNotIn('direct_input_changed',str(result))
            cur.execute("SELECT payload FROM turns WHERE conversation_id=%s AND dedupe_key=%s",(self.cid,'media:'+self.jid))
            self.assertEqual(db.decode(cur.fetchone()['payload'])['untrusted_diagnostic']['code'],'direct_input_changed')

    def test_storage_timeout_expires_without_request(self):
        from shared import credit_expiry
        self.setup_job(edit=True)
        with patch('shared.direct_inputs._fetch_input',side_effect=TimeoutError):
            self.step()
        self.assertEqual(self.inspect(),('running',1,90_000,10_000))
        with db.tx() as cur:
            cur.execute('SELECT 1 FROM provider_attempts WHERE job_id=%s LIMIT 1',(self.jid,))
            self.assertIsNone(cur.fetchone())
            cur.execute('UPDATE credit_order_items SET deadline_us=1 WHERE owner_id=%s',(self.uid,))
        self.assertEqual(credit_expiry.run_once()['released'],1)
        self.assertEqual(self.finish(),('failed',1,100_000,0))
        self.transport.send.assert_not_awaited()
        with db.tx() as cur:
            cur.execute('SELECT result FROM media_jobs WHERE id=%s',(self.jid,))
            error = db.decode(cur.fetchone()['result'])['error']
            self.assertEqual(error['code'],'direct_delivery_unavailable')
            self.assertEqual(error['side_effect_state'], 'none')
            self.assertIn('未提交', error['message'])

    def test_change_after_fetch_before_intent(self):
        from shared.direct_inputs import InputScope
        self.setup_job(edit=True)
        original = InputScope.async_load

        async def change(scope, *args, **kwargs):
            loaded = await original(scope,*args,**kwargs)
            self.delete_input()
            return loaded

        with patch.object(InputScope,'async_load',change):
            self.step()
        self.assertEqual(self.finish(),('failed',0,100_000,0))
        self.transport.send.assert_not_awaited()

    def test_owner_and_cancel_before_read(self):
        from shared.direct_references import prepare_edit
        from shared.errors import OperationError
        self.setup_job(edit=True)
        with self.assertRaises(OperationError):
            asyncio.run(prepare_edit(replace(self.blank,owner_id=db.ident()),self.input_id,
                                     store=self.store,deadline=monotonic()+8))
        row = self.claim()
        with db.tx() as cur:
            media.cancel(cur,self.cid,self.jid)
        with patch('shared.direct_inputs.InputScope.async_load',side_effect=AssertionError) as get:
            asyncio.run(worker.execute(row,self))
            get.assert_not_awaited()
        self.assertEqual(self.inspect(),('cancelled',1,100_000,0))
        self.transport.send.assert_not_awaited()

    def test_rollback_asset_and_recover(self):
        self.setup_job()
        self.step()
        with patch.object(worker,'_asset',side_effect=InterruptedError):
            self.step()
        self.assertEqual(self.inspect(),('running',0,90_000,10_000))
        self.assertEqual(self.finish(),('completed',1,90_000,0))
        self.transport.send.assert_awaited_once()
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.completed' LIMIT 2",(self.cid,))
            events = cur.fetchall()
            self.assertEqual(len(events),1)
            self.assertEqual(len(db.decode(events[0]['payload'])['assets']),1)

    def test_reject_batch_does_not_leak_diagnostics(self):
        self.setup_job(2)
        self.transport = fake(dict(error=dict(code="InvalidParameter")),400)
        self.step()
        self.assertEqual(self.finish(),('failed',0,100_000,0))
        self.assertLessEqual(self.transport.send.await_count,2)
        with db.tx() as cur:
            cur.execute("SELECT result FROM media_jobs WHERE id=%s",(self.jid,))
            result = db.decode(cur.fetchone()['result'])
            self.assertIn('error',result)
            self.assertNotIn('InvalidParameter',str(result))
            cur.execute("SELECT diagnostics FROM direct_execution_bindings WHERE job_id=%s LIMIT 2",(self.jid,))
            self.assertIn('InvalidParameter',str(cur.fetchall()))

            cur.execute("SELECT payload FROM turns WHERE conversation_id=%s AND dedupe_key=%s",(self.cid,'media:'+self.jid))
            self.assertIn('InvalidParameter',str(db.decode(cur.fetchone()['payload'])['untrusted_diagnostic']))

    def test_network_capacity_wait_has_no_intent(self):
        from threading import BoundedSemaphore
        self.setup_job()
        with patch('shared.direct_local._SLOTS',BoundedSemaphore(0)):
            self.step()
        self.transport.send.assert_not_awaited()
        self.assertEqual(self.inspect(),('running',0,90_000,10_000))
        with db.tx() as cur:
            cur.execute("SELECT 1 FROM provider_attempts WHERE job_id=%s LIMIT 1",(self.jid,))
            self.assertIsNone(cur.fetchone())
        self.assertEqual(self.finish(),('completed',1,90_000,0))
        self.transport.send.assert_awaited_once()

    def test_mixed_delivery(self):
        self.setup_job(2)
        self.step()
        self.transport.send.assert_awaited_once()
        self.transport = fake(dict(error=dict(code="InvalidParameter")),400)
        self.assertEqual(self.finish(),('failed',1,90_000,0))
        self.transport.send.assert_awaited_once()
        with db.tx() as cur:
            cur.execute("SELECT result FROM media_jobs WHERE id=%s",(self.jid,))
            result = db.decode(cur.fetchone()['result'])
            self.assertEqual(result['delivered'],['target0'])
            self.assertEqual(result['released'],['target1'])
            self.assertIn('已解冻',result['message'])

    def test_video_async_unsupported_cancel(self):
        from direct_loop import DirectLoop
        self.setup_job(role='video')
        self.transport = fake(dict(ErrCode=0,Resp=dict(video_id=123,credits=24)))
        with DirectLoop(self) as loop:
            loop.submit(self.claim()).result(timeout=8)
        self.transport.send.assert_awaited_once()
        self.assertEqual(self.inspect(),('running',0,70_000,30_000))
        with db.tx() as cur:
            media.cancel(cur,self.cid,self.jid)
        self.transport = fake(dict(ErrCode=0,Resp=dict(id=123,status=5)))
        self.step()
        req = self.transport.send.await_args.args[1]
        self.assertEqual((req.method,req.path),('GET','/video/result/123'))
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.progress' ORDER BY seq DESC LIMIT 1",(self.cid,))
            self.assertIn('无法取消',str(db.decode(cur.fetchone()['payload'])))
        self.transport = fake(dict(ErrCode=0,Resp=dict(id=123,status=1,url=URL,credits=24)))
        response(self.download,generated('mp4','854x480',frames=72),'video/mp4')
        self.assertEqual(self.finish(),('completed',1,70_000,0))
        self.transport.send.assert_awaited_once()
        self.assertEqual(self.transport.send.await_args.args[1].method,'GET')

    def test_expiry_after_acceptance_without_owner(self):
        from shared import credit_expiry
        self.setup_job(role='video')
        self.transport = fake(dict(ErrCode=0,Resp=dict(video_id=123,credits=24)))
        self.step()
        with db.tx() as cur:
            cur.execute('UPDATE credit_order_items SET deadline_us=1 WHERE owner_id=%s',(self.uid,))
        self.assertEqual(credit_expiry.run_once()['released'],1)
        self.assertEqual(self.inspect(),('running',0,100_000,0))
        self.assertEqual(self.finish(),('failed',0,100_000,0))
        self.transport.send.assert_awaited_once()
        with db.tx() as cur:
            cur.execute("SELECT result FROM media_jobs WHERE id=%s", (self.jid,))
            error = db.decode(cur.fetchone()['result'])['error']
        self.assertEqual(error['side_effect_state'], 'accepted')
        self.assertIn('已受理', error['message'])

    def test_cancel_before_send(self):
        self.setup_job(2)
        row = self.claim()
        with db.tx() as cur:
            media.cancel(cur,self.cid,self.jid)
        asyncio.run(worker.execute(row,self))
        self.assertEqual(self.finish(),('cancelled',0,100_000,0))
        self.transport.send.assert_not_awaited()

    def test_cancel_observed_success(self):
        self.setup_job()
        self.step()
        with db.tx() as cur:
            media.cancel(cur,self.cid,self.jid)
        self.assertEqual(self.finish(),('completed',1,90_000,0))
        self.transport.send.assert_awaited_once()

    def test_submit_unknown_and_expire(self):
        self.setup_job()
        self.transport.send.side_effect = TimeoutError()
        self.step()
        self.step()
        self.assertEqual(self.inspect(),('running',0,90_000,10_000))
        with db.tx() as cur:
            cur.execute('UPDATE credit_order_items SET deadline_us=1 WHERE owner_id=%s',(self.uid,))
        self.assertEqual(self.finish(),('failed',0,100_000,0))
        self.transport.send.assert_awaited_once()

    def test_lost_lease_cannot_publish(self):
        self.setup_job()
        self.step()
        row = self.claim()
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET lease_until=NOW(6) WHERE id=%s',(self.jid,))
            cur.execute('UPDATE media_job_queue SET lease_until=NOW(6) WHERE job_id=%s',(self.jid,))
        asyncio.run(worker.execute(row,self))
        self.assertEqual(self.inspect(),('running',0,90_000,10_000))
        self.assertEqual(self.finish(),('completed',1,90_000,0))
        self.transport.send.assert_awaited_once()


if __name__=='__main__':
    unittest.main()

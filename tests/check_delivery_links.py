"""Actual director event persistence, transaction/fence and append isolation."""
import runpy
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from contextlib import contextmanager
from shared import db
import check_provider_deletion as fixtures
from shared.errors import Cancelled
from test_delivery_links import completed_payload, AID
from result_payload import completion_result
from shared.errors import PROVIDER
from pathlib import Path
from scripts.real_machine_hooks import DirectToolEvidence


class DeliveryPersistence(unittest.TestCase):
    setUp = fixtures.ProviderDeletion.setUp
    close_database = fixtures.ProviderDeletion.close_database

    def fixture(self, source='media'):
        uid, cid, tid, lease = [db.ident() for _ in range(4)]
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')", (uid, uid))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,lease,lease_until,director_turn_id) VALUES(%s,%s,'delivery',%s,%s,NOW(6)+INTERVAL 1 HOUR,%s)", (cid,uid,cid,lease,tid))
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) VALUES(%s,%s,%s,%s,%s,'{}','running')", (tid,cid,uid,tid,source))
        ctx = SimpleNamespace(cid=cid,turn=tid,source=source,root_turn_id=tid,root_queued_at=None,
                              suppress_assistant=False,background_job=None,download_links_sent=False,request=completed_payload())
        tools = SimpleNamespace(for_input=lambda ident:ctx)
        notify = runpy.run_path('dsh-worker/main.py')['adapt_events']({'id':cid,'lease':lease},{'id':tid},lambda:None,tools)
        return ctx, notify

    def message(self, text='已放到画布上。'):
        return SimpleNamespace(method='session.event',payload={'event':{'type':'assistant/message','data':{'content':[{'type':'text','text':text}]}}})

    def events(self, ctx):
        with db.tx() as cur:
            cur.execute('SELECT payload FROM conversation_events WHERE conversation_id=%s ORDER BY seq LIMIT 10',(ctx.cid,))
            return [db.decode(row['payload'])['text'] for row in cur.fetchall()]

    def test_saved_outputs_delivered_once_without_new_reads(self):
        ctx,notify = self.fixture();original=db.tx;statements=[]
        @contextmanager
        def counted():
            with original() as cur:
                execute=cur.execute
                def record(sql,args=None):statements.append(sql);return execute(sql,args)
                with patch.object(cur,'execute',record):yield cur
        with patch('shared.db.tx',counted):notify(self.message())
        self.assertEqual(len(statements),5,'Delivery must reuse original fenced event transaction')
        self.assertTrue(ctx.download_links_sent)
        notify(self.message('后续说明。'))
        texts=self.events(ctx)
        expected=f'[下载视频 1](./api/conversations/{ctx.cid}/assets/{AID}?download=true)'
        self.assertIn(expected,texts[0]);self.assertNotIn('silent_up',texts[0]);self.assertNotIn('/assets/',texts[1])
        self.assertEqual(len(texts),2)
        with db.tx() as cur:
            cur.execute('SELECT payload FROM conversation_events WHERE conversation_id=%s ORDER BY seq LIMIT 2',(ctx.cid,))
            payloads=[db.decode(row['payload']) for row in cur.fetchall()]
        self.assertEqual(payloads[0]['assets'],[{'id':AID,'name':'1234abcd-1-shot_03_v1.mp4',
            'media_type':'video/mp4','url':f'./api/conversations/{ctx.cid}/assets/{AID}'}])
        self.assertNotIn('assets',payloads[1])
        print('PASS delivery: original five SQL statements; saved final output; no repeated delivery on later message',flush=True)

    def test_cancel_lease_loss_and_rollback_cannot_publish(self):
        for mode in ('cancel','lease','rollback'):
            with self.subTest(mode=mode):
                ctx,notify=self.fixture()
                if mode=='rollback':
                    original=db.event
                    def fail(*a,**kw):original(*a,**kw);raise RuntimeError('injected rollback')
                    with patch('shared.db.event',fail),self.assertRaisesRegex(RuntimeError,'injected rollback'):notify(self.message())
                else:
                    with db.tx() as cur:
                        if mode=='cancel':cur.execute("UPDATE turns SET cancel_requested=NOW(6) WHERE id=%s",(ctx.turn,))
                        else:cur.execute('UPDATE conversations SET lease=%s WHERE id=%s',(db.ident(),ctx.cid))
                    with self.assertRaises(Cancelled if mode=='cancel' else db.LeaseLost):notify(self.message())
                self.assertFalse(ctx.download_links_sent);self.assertEqual(self.events(ctx),[])
        print('PASS delivery: cancellation, stale lease and transaction rollback preserve event/flag atomicity',flush=True)

    def test_user_and_transient_inputs_do_not_deliver_old_results(self):
        for source,suppressed,background in (('user',False,None),('media',True,None),('media',False,'active-job')):
            ctx,notify=self.fixture(source);ctx.suppress_assistant=suppressed;ctx.background_job=background
            notify(self.message())
            self.assertFalse(ctx.download_links_sent)
            self.assertFalse(any('/assets/' in text for text in self.events(ctx)))
        print('PASS delivery: user input and transient/asynchronous messages never receive stale output links',flush=True)

    def test_partial_generation_failure_delivers_saved_success_with_original_error(self):
        ctx,notify=self.fixture()
        failure=PROVIDER['INSUFFICIENT_CREDIT']
        with DirectToolEvidence(self._testMethodName,{'conversation_id':ctx.cid,'turn_id':ctx.turn}) as evidence:
            def deliver():
                result=completion_result({'ok':False,'video_results':[
                    {'shot_id':'shot_03','status':'completed','local_path':'/owned/shot_03_v1.mp4'},
                    {'shot_id':'shot_04','status':'halted','local_path':None}]},'run_generation',Path('/owned'),failure)
                ctx.request.update(status='failed',result=result)
                notify(self.message(failure.message));notify(self.message('继续说明。'))
                with db.tx() as cur:
                    cur.execute('SELECT payload FROM conversation_events WHERE conversation_id=%s ORDER BY seq LIMIT 3',(ctx.cid,))
                    return [db.decode(row['payload']) for row in cur.fetchall()]
            payloads=evidence.call('persist_partial_delivery',deliver,
                lambda rows:{'result_category':'original_events_read_back','result_count':len(rows)})
            def dedicated():
                self.assertEqual(ctx.request['result']['error'],failure.public())
                self.assertIn(failure.message,payloads[0]['text'])
                return {'result_count':len(payloads)}
            def unique():
                count=sum(len(row.get('assets') or []) for row in payloads)
                self.assertEqual(len(payloads),2);self.assertEqual(count,1)
                self.assertNotIn('assets',payloads[1])
                return {'result_count':count}
            def identity():
                assets=payloads[0]['assets'];self.assertEqual([asset['id'] for asset in assets],[AID])
                self.assertEqual(assets[0]['url'],f'./api/conversations/{ctx.cid}/assets/{AID}')
                return {'matched_count':len(assets)}
            evidence.assertion('dedicated_tools_first',dedicated)
            evidence.assertion('no_duplicate_side_effects',unique)
            evidence.assertion('original_identity_preserved',identity)
        print('PASS delivery: actual failure conversion and fenced SQL event retain successful file and explicit error',flush=True)

if __name__=='__main__':unittest.main(verbosity=2)

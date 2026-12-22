"""Real API, director lease, queue, and ledger in an isolated disposable database."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import os
from pathlib import Path
from threading import Barrier
from unittest.mock import patch
import unittest

from pymysql.cursors import DictCursor
from fastapi import HTTPException
from shared import direct_execution as host
from shared.direct_media import Result
import check_provider_deletion as fixtures
from shared import credit_ledger, db, direct_admission, generation_scope, generation_settings, media, turns
from shared.credit_pricing import CreditPolicy
from shared.direct_batch import compile_batch
from shared.direct_plan import Plan
from shared.errors import OperationError
from shared.media_reconciliation import direct_reader
from shared.media_routes import RouteAccess, RouteChoice, RouteRegistry
from test_direct_media_adapters import adapter, intents, PROMPT


def decide(*args):
    # Import only after the owning case has established its isolated environment.
    from api import main
    return main.decide(*args)


class Admission(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from tests.run_pagination_check import isolated_storage
        cls.enterClassContext(isolated_storage())

    close_database = fixtures.ProviderDeletion.close_database

    def setUp(self):
        # Imported by several suites. Preserve a parent-owned cache when supplied.
        if not getattr(self, 'redis_url', None):
            from tests.run_pagination_check import owned_redis
            self.enterContext(owned_redis())
            self.redis_url = os.environ['XIAOBAI_REDIS_URL']
        fixtures.ProviderDeletion.setUp(self)
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            cur.execute("SELECT DATABASE() AS db")
            self.assertEqual(cur.fetchone()['db'], self.name)
            for name in ('credit_schema', 'direct_execution_schema', 'provider_cost_schema'):
                for statement in (Path(__file__).resolve().parents[1] / 'shared' / (name+'.sql')).read_text().split(';'):
                    if statement.strip():
                        cur.execute(statement)

    def start(self, *, role='image', units=100_000, count=2, existing_owner=None):
        self.uid, self.cid = existing_owner or db.ident(), db.ident()
        self.phase = 'design' if role == 'image' else 'batch'
        targets = ['target'+str(i) for i in range(count)]
        with db.tx() as cur:
            if existing_owner is None:
                cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES (%s,%s,'unused')", (self.uid,self.uid))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace) VALUES (%s,%s,'test',%s,'{}')",
                        (self.cid,self.uid,self.cid))
            settings = generation_settings.resolve(cur, dict(id=self.cid, owner_id=self.uid))
            mapping = {name:db.fingerprint(name) for name in targets}
            prepared = dict(run_id='run',plan_version=1,creative_hash='c'*64,design_reviews={}, targets=dict(
                scope_protocol=generation_scope.SCOPE_VERSION,image={},video={},generation_settings=settings,
                image_inputs=mapping,image_refs={name:{} for name in targets},
                video_inputs=mapping,video_parents={},video_outputs={}))
            prepared['targets'][role] = mapping
            generation_scope.sync(cur,self.cid,prepared)
            cur.execute("INSERT INTO creative_plans(conversation_id,run_id,plan_version,content_hash,script_doc,confirmed_hash) "
                        "VALUES (%s,'run',1,%s,'{}',%s)", (self.cid,'c'*64,'c'*64))
            if existing_owner is None:
                credit_ledger.grant(cur,self.uid,'test',units=units,actor='fixture',evidence='start')
            db.enqueue(cur,self.cid,'request','user',{'text':'test'})
        self.conv,self.turn = turns.claim()
        name = 'ark-image' if role=='image' else 'pixverse-v7'
        route = adapter(name).route
        registry = RouteRegistry(adapters=(route.adapter,),routes=(route,),limit=1,
            access=(RouteAccess(route,'probe',True,True,True),),reconcilers=(direct_reader(route),))
        selection = settings[role]['selection_revision']
        self.plans = [Plan(owner_id=self.uid,conversation_id=self.cid,run_id='run',target=t,revision=1,
                           route=route,selection_revision=selection,intent=next(intents(name)),
                           policy=CreditPolicy(unit_weight=1,reference_weight=0,minimum=0),ttl_seconds=120)
                      for t in targets]
        self.sale = direct_admission.Sale.from_plans(self.plans,registry,RouteChoice(role=role,selection_revision=selection,explicit=route.ref))

    def offer(self):
        return direct_admission.request(self.cid,self.conv['lease'],self.turn['id'],self.phase,
                                        self.sale,valid_seconds=300)

    def approve(self):
        response = self.offer()
        self.assertEqual(self.offer(),response)
        self.aid = response['approval_id']
        self.assertNotIn(PROMPT, str(response))
        turns.finish(self.conv,self.turn)
        for _ in range(2):
            self.assertEqual(decide(self.cid,self.aid,'approved',self.uid)['status'],'approved')
        self.conv,self.turn = turns.claim()
        self.assertEqual(self.turn['source'],'approval')

    def submit(self, sale=None):
        return direct_admission.enqueue(self.cid,self.conv['lease'],self.turn['id'],self.aid,self.phase,sale or self.sale)

    def check_state(self, expected, amount):
        with db.tx() as cur:
            cur.execute("SELECT status,consumed_job_id FROM approvals WHERE id=%s",(self.aid,))
            row = cur.fetchone()
            self.assertEqual(row['status'],'consumed' if expected else 'approved')
            self.assertEqual(bool(row['consumed_job_id']),bool(expected))
            self.assertEqual(credit_ledger.balance(cur,self.uid)['frozen_units'], amount)
            for table,n in [('media_job_queue',1),('media_jobs',1),('credit_orders',1),('credit_order_items',len(self.plans))]:
                cur.execute('SELECT id FROM '+table+' LIMIT 101')
                self.assertEqual(len(cur.fetchall()), n*expected,table)
            cur.execute("SELECT id FROM credit_transactions WHERE kind='freeze' LIMIT 2")
            self.assertEqual(len(cur.fetchall()),expected)
            cur.execute("SELECT seq FROM conversation_events WHERE kind='job.queued' LIMIT 2")
            self.assertEqual(len(cur.fetchall()),expected)
            cur.execute("SELECT active_count FROM queue_admission_usage WHERE category=%s AND owner_id=%s",
                        ('image_generation' if self.phase=='design' else 'generation',self.uid))
            self.assertEqual((cur.fetchone() or {}).get('active_count',0),expected)

    def test_lost_ack_and_concurrent_submit(self):
        self.start()
        self.approve()
        gate = Barrier(2)
        def send(_):
            gate.wait(timeout=5)
            return self.submit()
        with ThreadPoolExecutor(2) as pool:
            a,b = pool.map(send,range(2))
        self.assertEqual(a,b)
        self.assertEqual(a,self.submit())
        self.assertEqual('approved',decide(self.cid,self.aid,'approved',self.uid)['status'])
        self.check_state(1,20_000)
        with db.tx() as cur:
            cur.execute('SELECT * FROM media_jobs WHERE id=%s',(a['job_id'],))
            job = cur.fetchone()
            with self.assertRaises(ValueError):
                generation_scope.require_provider_target(cur,job,'image','target0')

    def test_insufficient_never_partially_freezes(self):
        self.start(units=15_000)
        self.approve()
        with self.assertRaises(OperationError) as caught:
            self.submit()
        self.assertEqual(caught.exception.failure.code,'credit_insufficient')
        self.check_state(0,0)

    def test_rollback_after_queue_or_freeze(self):
        self.start(role='video')
        self.approve()
        for module in ('shared.admission.check','shared.media_queue.enqueue','shared.credit_ledger.freeze','shared.db.event'):
            with patch(module,side_effect=InterruptedError),self.assertRaises(InterruptedError):
                self.submit()
            self.check_state(0,0)
        self.submit()
        self.check_state(1,self.sale.batch.units)

    def test_change_route_targets_expiry_or_legacy_rejected(self):
        self.start()
        self.approve()
        args = dict(approval_id=self.aid,phase=self.phase,shot_ids=list(self.sale.batch.targets))
        with self.assertRaises((OperationError,ValueError)):
            media.submit(self.cid,self.conv['lease'],self.turn['id'],'run_generation','run',args)
        with self.assertRaisesRegex(ValueError,'宿主协议字段'):
            media.submit(self.cid,self.conv['lease'],self.turn['id'],'run_generation','run',dict(args,quote_digest='x'))
        forged = tuple(replace(item,ttl_seconds=999) for item in self.sale.batch.items)
        with self.assertRaises((OperationError,ValueError)):
            self.submit(replace(self.sale,batch=replace(self.sale.batch,items=forged)))
        for plans in (self.plans[:1],[replace(p,ttl_seconds=999) for p in self.plans]):
            with self.assertRaises((OperationError,ValueError)):
                self.submit(replace(self.sale,batch=compile_batch(plans)))
        with db.tx() as cur:
            cur.execute("UPDATE approvals SET scope=JSON_SET(scope,'$.direct_expires_us',1) WHERE id=%s",(self.aid,))
        with self.assertRaises(OperationError):
            self.submit()
        self.check_state(0,0)

    def released(self, jid, status):
        with db.tx() as cur:
            account = credit_ledger.balance(cur, self.uid)
            self.assertEqual((account['available_units'], account['frozen_units']), (100_000, 0))
            cur.execute('SELECT status FROM media_jobs WHERE id=%s', (jid,))
            self.assertEqual(cur.fetchone()['status'], status)
            cur.execute("SELECT id FROM credit_transactions WHERE kind='release' LIMIT 101")
            self.assertEqual(len(cur.fetchall()), len(self.plans))
            cur.execute("SELECT job_id FROM provider_attempts WHERE job_id=%s LIMIT 1", (jid,))
            self.assertIsNone(cur.fetchone())

    def test_cancel_is_atomic_and_idempotent(self):
        self.start()
        self.approve()
        jid = self.submit()['job_id']
        with self.assertRaises(InterruptedError), db.tx() as cur, patch.object(media,'publish',side_effect=InterruptedError):
            media.cancel(cur, self.cid, jid)
        self.check_state(1, self.sale.batch.units)
        for _ in range(2):
            with db.tx() as cur:
                self.assertEqual(media.cancel(cur, self.cid, jid), 'cancelled')
        self.released(jid, 'cancelled')

    def test_expiry_before_worker(self):
        self.start()
        self.approve()
        jid = self.submit()['job_id']
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET queue_deadline=NOW(6)-INTERVAL 1 MINUTE WHERE id=%s', (jid,))
            cur.execute('UPDATE media_job_queue SET deadline=NOW(6)-INTERVAL 1 MINUTE WHERE job_id=%s', (jid,))
        self.assertIsNone(media.claim('image_generation'))
        self.released(jid, 'failed')

    def test_claim_and_recover_before_response(self):
        self.start(count=1)
        self.approve()
        jid = self.submit()['job_id']
        job = media.claim('image_generation')
        self.assertEqual(job['id'],jid)
        execution = self.sale.batch.execution('target0',approval_id=self.aid,job_id=jid,
            order_key='direct.'+self.aid,lease=job['lease'])
        for fresh in (True,False):
            with db.tx() as cur:
                attempt = host.intent(cur,execution,authorize=lambda cur,e:e.route)
                self.assertEqual(attempt.fresh,fresh)
        with db.tx() as cur:
            host.observe(cur,execution,Result('rejected'))
        with db.tx() as cur:
            receipt = host.settle(cur,execution,evidence='provider_rejected')
            self.assertEqual(receipt.reason,'provider_failed')
            self.assertEqual(credit_ledger.balance(cur,self.uid)['available_units'],100_000)

    def test_batch_queries_bounded(self):
        def measure(action):
            calls = 0
            execute = DictCursor.execute
            def count(cur, sql, *args, **kwargs):
                nonlocal calls
                # executemany sends a bytearray. Observe it without changing the wire statement.
                text = sql if isinstance(sql, str) else bytes(sql).decode('utf-8')
                if 'JSON_STORAGE_SIZE' in text.upper():
                    self.assertNotRegex(text.upper(), r'\bJOIN\b')
                calls += 1
                return execute(cur, sql, *args, **kwargs)
            with patch.object(DictCursor, 'execute', count):
                action()
            return calls
        def cancel():
            with db.tx() as cur:
                media.cancel(cur,self.cid,jid)
        samples = []
        for size in (1,100):
            self.start(count=size,units=2_000_000)
            self.approve()
            submits = measure(self.submit)
            jid = self.submit()['job_id']
            samples.append((submits, measure(cancel)))
            turns.finish(self.conv,self.turn)
            for _ in range(3):
                claimed = turns.claim()
                if not claimed:break
                turns.finish(*claimed)
        self.assertEqual(samples[0],samples[1],samples)
        print('PASS SQL submit/cancel 1 and 100 targets', samples)

    def test_expired_offer_frees_capacity(self):
        self.start()
        aid = self.offer()['approval_id']
        with db.tx() as cur:
            cur.execute("UPDATE approvals SET scope=JSON_SET(scope,'$.direct_expires_us',1) WHERE id=%s",(aid,))
        with self.assertRaises(OperationError):
            self.offer()
        with patch.object(direct_admission,'value',side_effect=lambda key:1 if key=='APPROVAL_ACTIVE_LIMIT' else 65536):
            replacement = direct_admission.request(self.cid,self.conv['lease'],self.turn['id'],self.phase,
                                                   self.sale,valid_seconds=301)
        self.assertNotEqual(replacement['approval_id'],aid)
        with db.tx() as cur:
            cur.execute("SELECT status FROM approvals WHERE id=%s",(aid,))
            self.assertEqual(cur.fetchone()['status'],'invalidated')

    def test_expired_or_cross_user_confirmation(self):
        self.start()
        aid = self.offer()['approval_id']
        with self.assertRaises(HTTPException):
            decide(self.cid,aid,'approved',db.ident())
        with db.tx() as cur:
            cur.execute("UPDATE approvals SET scope=JSON_SET(scope,'$.direct_expires_us',1) WHERE id=%s",(aid,))
        with self.assertRaises(HTTPException) as error:
            decide(self.cid,aid,'approved',self.uid)
        self.assertEqual(error.exception.status_code,409)


if __name__=='__main__':
    unittest.main()

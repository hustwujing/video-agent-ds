"""Account ownership, covering admission and multi-API races on disposable SQL."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import os,unittest
from unittest.mock import patch
from api.main import Message,message
from shared import admission,db

LEGACY=("SELECT COUNT(*) AS total,COALESCE(SUM(c.owner_id=%s),0) AS personal,"
        "MAX(IF(j.status='queued',TIMESTAMPDIFF(SECOND,j.created_at,NOW(6)),0)) AS oldest "
        "FROM turns j JOIN conversations c ON c.id=j.conversation_id "
        "WHERE j.status IN ('queued','running') AND j.source IN ('user','studio','copy','approval','interaction')")

from queue_process_hooks import QueueProcessMixin


class TurnAdmission(QueueProcessMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        name=os.environ.get('XIAOBAI_DB_NAME','')
        if not name.startswith('xiaobai_claim_check_'):raise RuntimeError('Disposable database required')
        with db.tx() as cur:
            cur.execute('SELECT DATABASE() AS name');assert cur.fetchone()['name']==name

    def setUp(self):
        settings=patch.dict(os.environ,{'XIAOBAI_LIBRARY_SYNC_ENABLED':'0'})
        settings.start();self.addCleanup(settings.stop)
        with db.tx() as cur:
            for table in ('material_task_refs','provider_attempts','sandbox_agent_updates','sandbox_agent_jobs','conversation_events','media_jobs','approvals','turns','conversations','owner_dispatch','accounts','media_admission'):
                cur.execute('DELETE FROM '+table)

    def owner(self):
        uid=db.ident()
        with db.tx() as cur:cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'admission-'+uid))
        return uid

    def conversation(self,uid):
        cid=db.ident()
        with db.tx() as cur:cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'admission',%s)",(cid,uid,cid))
        self.__dict__.setdefault('queue_owners', {})[cid]=uid
        return cid

    def test_all_sources_derive_owner_and_replay_is_idempotent(self):
        foreign=self.owner()
        for source in ('user','studio','copy','approval','interaction','media'):
            uid=self.owner();cid=self.conversation(uid);key=source+':'+db.ident();payload={'text':'ownership','owner_id':foreign}
            with db.tx() as cur:
                first=db.enqueue(cur,cid,key,source,payload)
                self.assertEqual(db.enqueue(cur,cid,key,source,payload),first)
                cur.execute('SELECT owner_id FROM turns WHERE id=%s',(first,));self.assertEqual(cur.fetchone()['owner_id'],uid)
                with self.assertRaises(ValueError):db.enqueue(cur,cid,key,source,{'text':'changed'})

    def test_projection_counts_match_authority_and_age_uses_index(self):
        uid=self.owner();cid=self.conversation(uid)
        with db.tx() as cur:
            for source in ('user','studio','copy','approval','interaction','media'):
                for status in ('queued','running','completed','cancelled'):
                    cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) VALUES(%s,%s,%s,%s,%s,'{}',%s)",(db.ident(),cid,uid,db.ident(),source,status))
            cur.execute(LEGACY,(uid,));expected=cur.fetchone()
            execute=cur.execute;captured=[]
            def record(sql,args=None):
                if sql.startswith('SELECT'):captured.append((sql,args))
                return execute(sql,args)
            with patch.object(cur,'execute',record),patch.dict(os.environ,{'XIAOBAI_QUEUE_OWNER_LIMIT':'100'}):admission.check(cur,'dialogue',uid)
            self.assertTrue(all('JOIN' not in sql and 'COUNT(*)' not in sql for sql,_ in captured))
            cur.execute("SELECT IF(owner_id LIKE '#%%','',owner_id) AS scope_id,SUM(active_count) AS active_count FROM queue_admission_usage WHERE category='dialogue' AND (owner_id LIKE '#%%' OR owner_id=%s) GROUP BY scope_id",(uid,))
            counts={r['scope_id']:r['active_count'] for r in cur.fetchall()}
            self.assertEqual(counts[''],expected['total']);self.assertEqual(counts[uid],expected['personal'])
            ages=[(sql,args) for sql,args in captured if 'MIN(created_at)' in sql];self.assertEqual(len(ages),1)
            for sql,args in ages:
                self.queue_execute(cur,'EXPLAIN '+sql,args);plans=cur.fetchall()
                self.assertEqual(len(plans),5)
                self.assertTrue(all(plan['key']=='ix_turn_queue' or 'optimized away' in (plan['Extra'] or '') for plan in plans))

    def test_expired_queue_rejects_but_old_running_does_not(self):
        uid=self.owner();cid=self.conversation(uid);writer=self.owner()
        with db.tx() as cur:
            old=db.enqueue(cur,cid,'user:oldqueued','user',{'text':'old'})
            cur.execute('UPDATE turns SET created_at=NOW(6)-INTERVAL 2 DAY WHERE id=%s',(old,))
            with self.assertRaises(admission.Overloaded) as caught:admission.check(cur,'dialogue',writer)
            self.assertEqual(caught.exception.status,503)
            cur.execute("UPDATE turns SET status='running' WHERE id=%s",(old,))
            admission.check(cur,'dialogue',writer)

    def test_internal_callbacks_do_not_consume_external_queue(self):
        uid=self.owner();cid=self.conversation(uid)
        with patch.dict(os.environ,{'XIAOBAI_QUEUE_DIALOGUE_LIMIT':'1','XIAOBAI_QUEUE_OWNER_LIMIT':'1'}):
            with db.tx() as cur:
                self.queue_callback_batch(cur,cid)
                first=db.enqueue(cur,cid,'user:firstmsg','user',{'text':'first'})
                self.assertEqual(db.enqueue(cur,cid,'user:firstmsg','user',{'text':'first'}),first)
                with self.assertRaises(admission.Overloaded) as caught:admission.check(cur,'dialogue',uid)
                self.assertEqual(caught.exception.status,429)
                # Already accepted media completion still enters when external
                # account/global budgets are full.
                db.enqueue(cur,cid,'media:accepted','media',{})

    def test_account_four_slots_replay_and_release(self):
        self.account_slots_replay_and_release(4)

    def test_account_ten_slots_replay_and_release(self):
        self.account_slots_replay_and_release(10)

    def account_slots_replay_and_release(self, limit):
        uid = self.owner()
        requests = [(self.conversation(uid), Message(text='account slots', request_id=db.ident())) for _ in range(limit + 2)]
        barrier = Barrier(len(requests))
        def submit(pair):
            barrier.wait(timeout=10)
            try:
                return self.queue_call('api.message', message, *pair, uid)
            except admission.Overloaded as error:
                self.assertEqual(error.status, 429)
                return None
        with patch.dict(os.environ, {'XIAOBAI_QUEUE_OWNER_LIMIT': str(limit), 'XIAOBAI_QUEUE_DIALOGUE_LIMIT': str(limit * 2)}):
            with ThreadPoolExecutor(max_workers=len(requests)) as pool:
                results = list(pool.map(submit, requests))
            accepted = [i for i, result in enumerate(results) if result]
            rejected = [i for i, result in enumerate(results) if not result]
            self.assertEqual(len(accepted), limit)
            self.assertEqual(len(rejected), 2)
            first = accepted[0]
            self.assertEqual(self.queue_call('api.message', message, *requests[first], uid), results[first])
            with db.tx() as cur:
                cur.execute("UPDATE turns SET status='cancelled' WHERE id=%s", (results[first]['turn_id'],))
            resumed = self.queue_call('api.message', message, *requests[rejected[0]], uid)
            self.assertIsInstance(resumed, dict)
            with db.tx() as cur:
                cur.execute("SELECT SUM(active_count) AS active_count FROM queue_admission_usage WHERE category='dialogue' AND (owner_id LIKE '#%%' OR owner_id=%s) GROUP BY IF(owner_id LIKE '#%%','',owner_id)", (uid,))
                self.assertEqual([row['active_count'] for row in cur.fetchall()], [limit, limit])
                cur.execute("SELECT COUNT(*) AS n FROM conversation_events WHERE kind='turn.queued'")
                self.assertEqual(cur.fetchone()['n'], limit + 1)

    def test_multi_api_competition_keeps_global_and_owner_bounds(self):
        requests=[]
        for _ in range(4):
            uid=self.owner()
            for _ in range(3):requests.append((uid,self.conversation(uid)))
        barrier=Barrier(len(requests))
        def submit(pair):
            uid,cid=pair;barrier.wait(timeout=10)
            try:return self.queue_call('api.message',message,cid,Message(text='concurrent admission',request_id=db.ident()),uid)
            except admission.Overloaded as error:return error.status
        with patch.dict(os.environ,{'XIAOBAI_QUEUE_DIALOGUE_LIMIT':'5','XIAOBAI_QUEUE_OWNER_LIMIT':'2'}),ThreadPoolExecutor(max_workers=len(requests)) as pool:
            results=list(pool.map(submit,requests))
        self.assertEqual(sum(isinstance(value,dict) for value in results),5)
        self.assertTrue(all(isinstance(value,dict) or value in (429,503) for value in results))
        with db.tx() as cur:
            cur.execute('SELECT owner_id,COUNT(*) AS n FROM turns GROUP BY owner_id')
            self.assertTrue(all(row['n']<=2 for row in cur.fetchall()))
            cur.execute("SELECT COUNT(*) AS n FROM conversation_events WHERE kind='turn.queued'")
            self.assertEqual(cur.fetchone()['n'],5,'rejected submissions left committed events')

if __name__=='__main__':unittest.main(verbosity=2)

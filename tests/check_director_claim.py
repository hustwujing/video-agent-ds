"""Real MySQL two-level director projection regression; disposable database only."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import os
import unittest
from unittest.mock import patch

from shared import db,director_queue,turns


class DirectorClaim(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        name=os.environ.get('XIAOBAI_DB_NAME','')
        if not name.startswith('xiaobai_claim_check_'):raise RuntimeError('Only a disposable xiaobai_claim_check_* database is allowed')

    def setUp(self):
        self.settings=patch.dict(os.environ,{'XIAOBAI_DSH_WORKER_COUNT':'1','XIAOBAI_CLUSTER_DIRECTOR_CONCURRENCY':'3',
            'XIAOBAI_DIRECTOR_OWNER_CONCURRENCY':'2','XIAOBAI_REDIS_URL':'','XIAOBAI_LIBRARY_SYNC_ENABLED':'0'})
        self.settings.start();self.addCleanup(self.settings.stop)
        with db.tx() as cur:
            for table in ('conversation_events','turns','conversations','owner_dispatch','accounts','director_conversation_queue','director_owner_queue'):
                cur.execute('DELETE FROM '+table)
            cur.execute("UPDATE director_queue_usage SET running_count=0,is_deleted=0 WHERE scope_key='global'")

    def owner(self):
        uid=db.ident()
        with db.tx() as cur:cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'claim-'+uid))
        return uid

    def conversation(self,owner=None):
        owner=owner or self.owner();cid=db.ident()
        with db.tx() as cur:cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,checkpoint) VALUES(%s,%s,'claim',%s,%s)",(cid,owner,cid,db.encode({'saved':'checkpoint'})))
        return cid

    def turn(self,cid,source='user',expired=False):
        tid=db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO turns(id,conversation_id,dedupe_key,source,payload,owner_id) SELECT %s,%s,%s,%s,'{}',owner_id FROM conversations WHERE id=%s",(tid,cid,tid,source,cid))
            if expired:cur.execute('UPDATE turns SET created_at=NOW(6)-INTERVAL 2 DAY WHERE id=%s',(tid,))
            cur.execute('SELECT id,sequence_id,source,UNIX_TIMESTAMP(created_at)*1000 AS queued_at FROM turns WHERE id=%s',(tid,));row=cur.fetchone()
            cur.execute('SELECT owner_id FROM conversations WHERE id=%s',(cid,));director_queue.enqueue(cur,cid,cur.fetchone()['owner_id'],row)
            if expired:cur.execute('UPDATE director_conversation_queue SET deadline=NOW(6)-INTERVAL 1 SECOND WHERE conversation_id=%s',(cid,))
        return tid

    def status(self,tid):
        with db.tx() as cur:cur.execute('SELECT status FROM turns WHERE id=%s',(tid,));return cur.fetchone()['status']

    def test_serial_order_and_checkpoint(self):
        cid=self.conversation();first=self.turn(cid);second=self.turn(cid)
        conversation,turn=turns.claim();self.assertEqual(turn['id'],first);self.assertIsNone(turns.claim())
        turns.finish(conversation,turn,checkpoint={'saved':'latest'})
        conversation,turn=turns.claim();self.assertEqual(turn['id'],second);self.assertEqual(db.decode(conversation['checkpoint']),{'saved':'latest'})

    def test_idle_conversation_can_reactivate_soft_deleted_projection(self):
        cid=self.conversation();first=self.turn(cid);conversation,turn=turns.claim();self.assertEqual(turn['id'],first);turns.finish(conversation,turn)
        with db.tx() as cur:cur.execute('SELECT is_deleted FROM director_conversation_queue WHERE conversation_id=%s',(cid,));self.assertEqual(cur.fetchone()['is_deleted'],1)
        second=self.turn(cid);conversation,turn=turns.claim();self.assertEqual(turn['id'],second);turns.finish(conversation,turn)

    def test_fairness_uses_owner_then_conversation_projection(self):
        old,new=self.owner(),self.owner();old_cid=self.conversation(old);new_cid=self.conversation(new);self.turn(old_cid);self.turn(new_cid)
        with db.tx() as cur:
            cur.execute("UPDATE director_owner_queue SET last_started='2026-01-01' WHERE owner_id=%s",(old,));cur.execute("UPDATE director_owner_queue SET last_started='2026-01-02' WHERE owner_id=%s",(new,))
            for sql,args,key in (("SELECT * FROM director_owner_queue FORCE INDEX(idx_director_owner_ready) WHERE eligible=1 AND ready_count>0 AND running_count<%s AND is_deleted=0 ORDER BY last_started,id LIMIT 1",(2,),'idx_director_owner_ready'),
                                 ("SELECT * FROM director_conversation_queue FORCE INDEX(idx_director_owner_head) WHERE owner_id=%s AND state='ready' AND is_deleted=0 ORDER BY head_sequence_id,id LIMIT 1",(old,),'idx_director_owner_head')):
                cur.execute('EXPLAIN '+sql,args);self.assertEqual(cur.fetchone()['key'],key)
        row,_=turns.claim();self.assertEqual(row['id'],old_cid)

    def test_expiry_bypasses_full_running_quota(self):
        running=[]
        for _ in range(3):
            cid=self.conversation();tid=self.turn(cid);conversation,turn=turns.claim();running.append((conversation,turn))
        expired=self.turn(self.conversation(),source='approval',expired=True)
        self.assertIsNone(turns.claim());self.assertEqual(self.status(expired),'failed')
        self.assertTrue(all(self.status(turn['id'])=='running' for _,turn in running))

    def test_expired_running_lease_recovers_followup(self):
        cid=self.conversation();old=self.turn(cid);conversation,turn=turns.claim();new=self.turn(cid)
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(cid,));cur.execute('UPDATE director_conversation_queue SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE conversation_id=%s',(cid,))
        self.assertIsNone(turns.claim());self.assertEqual(self.status(old),'interrupted')
        recovered,next_turn=turns.claim();self.assertEqual(next_turn['id'],new);turns.finish(recovered,next_turn)

    def test_concurrent_claims_respect_global_and_owner_limits(self):
        for _ in range(8):self.turn(self.conversation())
        barrier=Barrier(12)
        def compete(_):barrier.wait(timeout=10);return turns.claim()
        with ThreadPoolExecutor(max_workers=12) as pool:claimed=[row for row in pool.map(compete,range(12)) if row]
        self.assertEqual(len(claimed),3);self.assertEqual(len({row[0]['id'] for row in claimed}),3)
        with db.tx() as cur:
            cur.execute("SELECT running_count FROM director_queue_usage WHERE scope_key='global'");self.assertEqual(cur.fetchone()['running_count'],3)
            cur.execute("SELECT conversation_id,COUNT(*) AS n FROM turns WHERE status='running' GROUP BY conversation_id");self.assertTrue(all(row['n']==1 for row in cur.fetchall()))


if __name__=='__main__':unittest.main(verbosity=2)

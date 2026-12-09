"""Real MySQL scheduler regression. Requires a disposable, isolated database.

Refuses the application database. No harness, model, or external generation calls.
Initialize shared/schema.sql and both migrations before running this script.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
import random
from threading import Barrier
import unittest
from unittest.mock import patch

from shared import db, turns


LEGACY = (
    "SELECT c.* FROM conversations c LEFT JOIN owner_dispatch fair ON fair.owner_id=c.owner_id "
    "JOIN turns t ON t.sequence_id=(SELECT MIN(sequence_id) FROM turns WHERE conversation_id=c.id "
    "AND status IN ('queued','running')) "
    "WHERE (c.lease_until IS NULL OR c.lease_until<=NOW(6)) AND t.status IN ('queued','running') "
    "AND ((SELECT COUNT(*) FROM conversations busy WHERE busy.owner_id=c.owner_id "
    "AND busy.id<>c.id AND busy.lease_until>NOW(6))<%s OR "
    "(t.status='queued' AND t.source IN ('user','studio','copy','approval') AND t.created_at<NOW(6)-INTERVAL %s SECOND)) "
    "ORDER BY (t.status='queued' AND t.source IN ('user','studio','copy','approval') "
    "AND t.created_at<NOW(6)-INTERVAL %s SECOND) DESC,COALESCE(fair.last_started,'1970-01-01'),t.sequence_id "
    "LIMIT 1 FOR UPDATE OF c SKIP LOCKED"
)


def candidate():
    class Captured(Exception):
        pass
    result = []
    class Capture:
        def execute(self, sql, args):
            result.extend((sql,args))
            raise Captured()
    @contextmanager
    def borrowed():
        yield Capture()
    try:
        with patch('shared.turns.tx',borrowed):
            turns.claim()
    except Captured:
        pass
    assert len(result)==2
    return result


class DirectorClaim(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        name=os.environ.get('XIAOBAI_DB_NAME','')
        if not name.startswith('xiaobai_claim_check_'):
            raise RuntimeError('Only a disposable xiaobai_claim_check_* database is allowed')
        with db.tx() as cur:
            cur.execute('SELECT DATABASE() AS name')
            assert cur.fetchone()['name']==name

    def setUp(self):
        self.settings=patch.dict(os.environ,{
            'XIAOBAI_DSH_WORKER_COUNT':'1','XIAOBAI_CLUSTER_DIRECTOR_CONCURRENCY':'3',
            'XIAOBAI_DIRECTOR_OWNER_CONCURRENCY':'2','XIAOBAI_REDIS_URL':'',
        })
        self.settings.start();self.addCleanup(self.settings.stop)
        with db.tx() as cur:
            for table in ('conversation_events','turns','conversations','owner_dispatch','accounts','media_admission'):
                cur.execute('DELETE FROM '+table)

    def owner(self):
        uid=db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts VALUES(%s,%s,'unused')",(uid,'claim-'+uid))
        return uid

    def conversation(self, owner=None, lease=None):
        cid=db.ident();owner=owner or self.owner()
        with db.tx() as cur:
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,checkpoint) VALUES(%s,%s,'claim regression',%s,%s)",
                        (cid,owner,cid,db.encode({'saved':'checkpoint'})))
            if lease:
                cur.execute('UPDATE conversations SET lease=%s,lease_until=NOW(6)+INTERVAL '+str(lease)+' SECOND WHERE id=%s',(db.ident(),cid))
        return cid

    def turn(self,cid,status='queued',source='user',expired=False):
        tid=db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO turns(id,conversation_id,dedupe_key,source,payload,status,owner_id) SELECT %s,%s,%s,%s,'{}',%s,c.owner_id FROM conversations c WHERE c.id=%s",
                        (tid,cid,tid,source,status,cid))
            if expired:
                cur.execute('UPDATE turns SET created_at=NOW(6)-INTERVAL 2 DAY WHERE id=%s',(tid,))
        return tid

    def status(self,tid):
        with db.tx() as cur:
            cur.execute('SELECT status FROM turns WHERE id=%s',(tid,))
            return cur.fetchone()['status']

    def history(self,owner,count=512):
        rows=[]
        for _ in range(count):
            cid=db.ident();rows.append((cid,owner,cid))
        with db.tx() as cur:
            cur.executemany("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'history',%s)",rows)

    def test_empty_and_completed_history(self):
        self.assertIsNone(turns.claim())
        self.turn(self.conversation(),status='completed')
        self.assertIsNone(turns.claim())

    def test_plan_drives_from_active_status_index(self):
        owner=self.owner();self.history(owner)
        self.turn(self.conversation(owner))
        query,args=candidate()
        with db.tx() as cur:
            cur.execute('EXPLAIN '+query,args)
            plan=cur.fetchall()
        active=next(row for row in plan if row['table']=='turns')
        conversation=next(row for row in plan if row['table']=='c')
        busy=next(row for row in plan if row['table']=='busy')
        self.assertEqual(active['key'],'ix_turn_queue')
        self.assertIn(active['type'],('range','ref'))
        self.assertEqual(conversation['key'],'PRIMARY')
        self.assertEqual(conversation['type'],'eq_ref')
        self.assertEqual(busy['key'],'ix_conversation_lease_owner')
        self.assertEqual(busy['type'],'range')

    def test_live_lease_counts_match_original_and_follow_deadline_updates(self):
        owner,other=self.owner(),self.owner()
        self.conversation(owner)
        self.conversation(owner,lease=-3600)
        valid=self.conversation(owner,lease=3600)
        tokenless=self.conversation(owner,lease=7200)
        self.conversation(other,lease=3600)
        with db.tx() as cur:
            # Original accounting uses the deadline, including an inconsistent
            # row without a token or active turn. Do not weaken it.
            cur.execute('UPDATE conversations SET lease=NULL WHERE id=%s',(tokenless,))
            def counts(expected_owner,expected_global):
                for hint in ('',' FORCE INDEX (ix_conversation_lease_owner)'):
                    cur.execute('SELECT COUNT(*) AS n FROM conversations'+hint+' WHERE owner_id=%s AND id<>%s AND lease_until>NOW(6)',(owner,valid))
                    self.assertEqual(cur.fetchone()['n'],expected_owner)
                    cur.execute('SELECT COUNT(*) AS n FROM conversations'+hint+' WHERE lease_until>NOW(6)')
                    self.assertEqual(cur.fetchone()['n'],expected_global)
            counts(1,3)
            cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(tokenless,))
            counts(0,2)
            cur.execute('UPDATE conversations SET lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s',(tokenless,))
            counts(1,3)
            cur.execute('UPDATE conversations SET lease_until=NULL WHERE id=%s',(tokenless,))
            counts(0,2)

    def test_transactional_count_queries_use_live_lease_index(self):
        owner=self.owner();self.history(owner)
        self.turn(self.conversation(owner))
        original_tx=db.tx;queries=[]
        @contextmanager
        def captured():
            with original_tx() as cur:
                execute=cur.execute
                def record(sql,args=None):
                    if sql.startswith('SELECT COUNT(*) AS n FROM conversations'):
                        queries.append((sql,args))
                    return execute(sql,args)
                with patch.object(cur,'execute',record):
                    yield cur
        with patch('shared.turns.tx',captured):
            self.assertIsNotNone(turns.claim())
        self.assertEqual(len(queries),2)
        with db.tx() as cur:
            for sql,args in queries:
                cur.execute('EXPLAIN '+sql,args)
                plan=cur.fetchone()
                self.assertEqual(plan['key'],'ix_conversation_lease_owner')
                self.assertEqual(plan['type'],'range')

    def test_candidate_order_matches_legacy(self):
        rng=random.Random(1729)
        for _ in range(12):
            owner=self.owner()
            with db.tx() as cur:
                if rng.choice((False,True)):
                    cur.execute("INSERT INTO owner_dispatch VALUES(%s,'2026-01-01'+INTERVAL %s SECOND)",(owner,rng.randrange(100)))
            for _ in range(4):
                cid=self.conversation(owner,lease=rng.choice((None,None,-100,3600)))
                for _ in range(rng.randrange(1,5)):
                    self.turn(cid,status=rng.choice(('queued','running','completed','cancelled')),
                              source=rng.choice(('user','approval','media','copy','studio')),expired=rng.choice((False,True)))
        query,args=candidate();values=[]
        with db.tx() as cur:
            for sql in (LEGACY,query):
                sql=sql.replace('SELECT c.*','SELECT c.id',1).replace('LIMIT 1 FOR UPDATE OF c SKIP LOCKED','')
                cur.execute(sql,args);values.append([row['id'] for row in cur.fetchall()])
        self.assertGreater(len(values[0]),5)
        self.assertEqual(values[0],values[1])

    def test_serial_order_and_checkpoint(self):
        cid=self.conversation();first=self.turn(cid);second=self.turn(cid)
        a,turn=turns.claim();self.assertEqual(turn['id'],first)
        self.assertIsNone(turns.claim())
        turns.finish(a,turn,checkpoint={'saved':'latest'})
        b,turn=turns.claim();self.assertEqual(turn['id'],second)
        self.assertEqual(db.decode(b['checkpoint']),{'saved':'latest'})

    def test_fairness_and_no_early_candidate_limit(self):
        busy=self.owner()
        for _ in range(2):
            self.turn(self.conversation(busy,lease=3600),status='running')
        for _ in range(40):
            self.turn(self.conversation(busy))
        older,newer=self.owner(),self.owner()
        recent=self.conversation(newer);self.turn(recent)
        waiting=self.conversation(older);self.turn(waiting)
        with db.tx() as cur:
            cur.execute("INSERT INTO owner_dispatch VALUES(%s,'2026-01-01'),(%s,'2026-01-02')",(older,newer))
        row,_=turns.claim();self.assertEqual(row['id'],waiting)

    def test_expiry_bypasses_owner_and_global_capacity(self):
        owner=self.owner()
        live=[]
        for _ in range(2):
            live.append(self.turn(self.conversation(owner,lease=3600),status='running'))
        live.append(self.turn(self.conversation(lease=3600),status='running'))
        expired=self.turn(self.conversation(owner),source='approval',expired=True)
        self.assertIsNone(turns.claim())
        self.assertEqual(self.status(expired),'failed')
        self.assertTrue(all(self.status(tid)=='running' for tid in live))

    def test_expired_running_is_recovered_before_followup(self):
        for cancelled in (False,True):
            cid=self.conversation(lease=-100);old=self.turn(cid,status='running');new=self.turn(cid)
            if cancelled:
                with db.tx() as cur:
                    cur.execute('UPDATE turns SET cancel_requested=NOW(6) WHERE id=%s',(old,))
            self.assertIsNone(turns.claim())
            self.assertEqual(self.status(old),'cancelled' if cancelled else 'interrupted')
            row,turn=turns.claim();self.assertEqual(turn['id'],new)
            self.assertEqual(db.decode(row['checkpoint']),{'saved':'checkpoint'})
            turns.finish(row,turn)

    def test_skip_locked_conversation(self):
        first=self.conversation();self.turn(first)
        second=self.conversation();self.turn(second)
        with db.connect() as lock,lock.cursor() as cur:
            cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(first,))
            row,turn=turns.claim();self.assertEqual(row['id'],second)
            lock.rollback()
        row,turn=turns.claim();self.assertEqual(row['id'],first)

    def test_cancelled_candidate_rechecked(self):
        cid=self.conversation();tid=self.turn(cid)
        original_tx=db.tx
        @contextmanager
        def cancel_before_recheck():
            with original_tx() as cur:
                execute=cur.execute
                def intercept(sql,args=None):
                    if sql.startswith('SELECT * FROM turns WHERE conversation_id='):
                        execute("UPDATE turns SET status='cancelled' WHERE id=%s",(tid,))
                    return execute(sql,args)
                with patch.object(cur,'execute',intercept):
                    yield cur
        with patch('shared.turns.tx',cancel_before_recheck):
            self.assertIsNone(turns.claim())
        self.assertEqual(self.status(tid),'cancelled')

    def test_concurrent_claims_owner_global_and_conversation_limits(self):
        # Separate connections emulate independent Worker instances. Claimed
        # leases stay committed until every contender finishes its claim.
        with patch.dict(os.environ,{'XIAOBAI_DIRECTOR_OWNER_CONCURRENCY':'1'}):
            for wave in range(8):
                with db.tx() as cur:
                    cur.execute("UPDATE turns SET status='completed' WHERE status IN ('queued','running')")
                    cur.execute('UPDATE conversations SET lease=NULL,lease_until=NULL')
                for _ in range(4):
                    owner=self.owner()
                    for _ in range(2):
                        cid=self.conversation(owner);self.turn(cid);self.turn(cid)
                barrier=Barrier(8)
                def compete(_):
                    barrier.wait(timeout=10)
                    return turns.claim()
                with ThreadPoolExecutor(max_workers=8) as pool:
                    claimed=[item for item in pool.map(compete,range(8)) if item]
                self.assertGreater(len(claimed),0)
                for _ in range(3):
                    item=turns.claim()
                    if item:claimed.append(item)
                self.assertEqual(len(claimed),3,('global quota not filled',wave))
                self.assertEqual(len({row['id'] for row,turn in claimed}),3)
                self.assertEqual(len({row['owner_id'] for row,turn in claimed}),3)
                self.assertEqual(len({turn['id'] for row,turn in claimed}),3)
                with db.tx() as cur:
                    cur.execute("SELECT conversation_id,COUNT(*) AS n FROM turns WHERE status='running' GROUP BY conversation_id")
                    self.assertTrue(all(row['n']==1 for row in cur.fetchall()))
                    cur.execute('SELECT COUNT(*) AS n FROM conversations WHERE lease_until>NOW(6)')
                    self.assertEqual(cur.fetchone()['n'],3)


if __name__=='__main__':
    unittest.main(verbosity=2)

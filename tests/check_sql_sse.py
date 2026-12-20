"""Owned MySQL: bounded scope reaping preserves fixed SQL reservation quotas."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier
import os
import unittest
from unittest.mock import patch
import check_real_machine_expansion as lab
from shared import db,sse_limit


class SQLSSE(lab.RealMySQL):
    def setUp(self):
        env=patch.dict(os.environ,XIAOBAI_REDIS_PREFIX='bounded-sse:'+db.ident())
        env.start();self.addCleanup(env.stop)
        self.owner,self.cid=db.ident(),db.ident()
        self.limiter=sse_limit.Limiter(cluster=16,owner=8,conversation=8,local=16,ttl=30)

    def expired(self,n=2):
        reservations=[self.limiter.acquire(self.owner,self.cid) for _ in range(n)]
        with db.tx() as cur:
            cur.execute('UPDATE sse_connections SET expires_at=NOW(6)-INTERVAL 1 SECOND WHERE namespace=%s',(self.limiter.namespace,))
        return reservations

    def count(self):
        with db.tx() as cur:
            cur.execute('SELECT active_count FROM sse_quota_usage WHERE namespace=%s',(self.limiter.namespace,))
            counts=[row['active_count'] for row in cur.fetchall()]
        self.assertEqual(len(set(counts)),1)
        return counts[0]

    def test_overlapping_three_scopes_debit_only_once(self):
        self.expired(3);self.limiter.reap(self.owner,self.cid,0)
        self.assertEqual(self.count(),0)

    def test_concurrent_reapers_and_late_close_do_not_underflow(self):
        reservations=self.expired(3);barrier=Barrier(4)
        def reap(_):
            barrier.wait(timeout=10);self.limiter.reap(self.owner,self.cid,0)
        with ThreadPoolExecutor(4) as pool:list(pool.map(reap,range(4)))
        for reservation in reservations:reservation.close()
        self.assertEqual(self.count(),0)

    def test_future_reservation_is_not_reaped(self):
        old=self.expired(1)
        current=self.limiter.acquire(self.owner,self.cid)
        self.limiter.reap(self.owner,self.cid,0)
        self.assertEqual(self.count(),1)
        old[0].close();self.assertEqual(self.count(),1)
        current.close();self.assertEqual(self.count(),0)

    def test_process_replacement_reclaims_expired_reservation(self):
        self.expired(2)
        replacement=sse_limit.Limiter(cluster=16,owner=8,conversation=8,local=16,ttl=30)
        reservation=replacement.acquire(self.owner,self.cid)
        self.assertEqual(self.count(),1);reservation.close();self.assertEqual(self.count(),0)

    def test_failed_debit_rolls_back_deletion_and_all_scopes(self):
        self.expired(2);original=db.tx
        @contextmanager
        def fail():
            with original() as cur:
                class Cursor:
                    def execute(self,sql,args=None):
                        if sql.startswith('UPDATE sse_quota_usage SET active_count=active_count-'):
                            raise RuntimeError('controlled transaction failure')
                        return cur.execute(sql,args)
                    def __getattr__(self,key):return getattr(cur,key)
                yield Cursor()
        with patch.object(db,'tx',fail),self.assertRaises(RuntimeError):self.limiter.reap(self.owner,self.cid,0)
        self.assertEqual(self.count(),2)
        self.limiter.reap(self.owner,self.cid,0);self.assertEqual(self.count(),0)

    def test_batch_limit_leaves_remaining_reservations_for_next_cycle(self):
        self.expired(3)
        with patch.dict(os.environ,XIAOBAI_SSE_REAP_BATCH_SIZE='1'):
            for expected in (2,1,0):
                self.limiter.reap(self.owner,self.cid,0);self.assertEqual(self.count(),expected)


if __name__ == '__main__':
    from sql_case_capture import sql_evidence
    sql_evidence(SQLSSE)
    unittest.main(verbosity=2)

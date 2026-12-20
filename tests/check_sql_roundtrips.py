"""Owned MySQL: bounded probes cannot authorize claims or bypass fencing."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
import re
import unittest
from unittest.mock import patch

import pymysql
from check_material_exports import ExportFixture
from shared import admission, db, material_exports as exports, material_export_delivery as delivery


@contextmanager
def statements():
    queries=[]
    execute=pymysql.cursors.Cursor.execute
    def capture(cur,sql,args=None):
        if isinstance(sql,str) and ('material_export_' in sql or 'FROM turns' in sql):
            queries.append((sql,args))
        return execute(cur,sql,args)
    with patch.object(pymysql.cursors.Cursor,'execute',capture):
        yield queries


class SQLRoundTrips(ExportFixture):
    def setUp(self):
        super().setUp()
        with db.tx() as cur:
            cur.execute('DELETE FROM turns')
        self.owner,self.cid,_,_=self.conversation()

    def turn(self, source='user', status='queued', *, age=0, deleted=0):
        tid=db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status,created_at,is_deleted) "
                        "VALUES(%s,%s,%s,%s,%s,'{}',%s,NOW(6)-INTERVAL %s SECOND,%s)",
                        (tid,self.cid,self.owner,tid,source,status,age,deleted))
        return tid

    def test_each_external_source_oldest_rejects_without_internal_or_history_scan(self):
        from sql_case_capture import admission_fault
        limit = patch.dict(os.environ, XIAOBAI_QUEUE_DIALOGUE_LIMIT='90')
        limit.start()
        self.addCleanup(limit.stop)
        for source in ('user','studio','copy','approval','interaction'):
            tid=self.turn(source,age=86400)
            with admission_fault(self), self.assertRaises(admission.Overloaded) as raised:
                with db.tx() as cur:admission.check(cur,'dialogue',db.ident())
            self.assertEqual(raised.exception.status,503)
            with db.tx() as cur:cur.execute("UPDATE turns SET status='completed' WHERE id=%s",(tid,))
        self.turn('media',age=86400)
        self.turn('user','running',age=86400)
        self.turn('user',age=86400,deleted=1)
        with statements() as queries,db.tx() as cur:admission.check(cur,'dialogue',db.ident())
        probes=[entry for entry in queries if 'MIN(created_at)' in entry[0]]
        self.assertEqual(len(probes),1)
        with db.tx() as cur:
            cur.execute(probes[0][0],probes[0][1])
            self.assertEqual([row['oldest'] for row in cur.fetchall()],[0]*5)

    def test_future_queue_time_keeps_zero_floor_and_one_statement(self):
        self.turn('user',age=-86400)
        with statements() as queries,db.tx() as cur:admission.check(cur,'dialogue',db.ident())
        self.assertEqual(sum('MIN(created_at)' in sql for sql,_ in queries),1)

    def test_empty_export_probes_do_not_wait_for_control_lock(self):
        with db.tx() as cur:
            exports.guard(cur)
            with ThreadPoolExecutor(2) as pool,statements() as queries:
                futures=[pool.submit(operation) for operation in (exports.claim,delivery.claim)]
                for future in futures:self.assertIsNone(future.result(timeout=2))
        self.assertEqual(len(queries),2)
        self.assertTrue(all('UNION ALL' in sql and 'FOR UPDATE' not in sql for sql,_ in queries))

    def test_new_export_after_empty_probe_is_found_on_next_poll_without_notification(self):
        self.assertIsNone(exports.claim())
        submitted=self.submit()
        claimed=exports.claim()
        self.assertEqual(claimed['job_key'],submitted['id'])
        self.assertIsNone(exports.claim())

    def test_cancel_between_probe_and_global_lock_cannot_claim_or_reserve(self):
        submitted=self.submit();guard=exports.guard
        def cancel_then_lock(cur):
            exports.cancel(self.uid,submitted['id'])
            guard(cur)
        with patch.object(exports,'guard',cancel_then_lock):self.assertIsNone(exports.claim())
        with db.tx() as cur:
            cur.execute('SELECT id FROM material_export_transfers WHERE job_key=%s',(submitted['id'],))
            self.assertIsNone(cur.fetchone())

    def test_expired_pack_is_recovered_without_any_queued_export(self):
        submitted=self.submit();old=exports.claim()
        with db.tx() as cur:
            cur.execute('UPDATE material_export_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(old['id'],))
        self.assertIsNone(exports.claim())
        self.assertEqual(exports.get(self.uid,submitted['id'])['status'],'failed')
        self.assertFalse(exports.finish(old,ref={'size':1,'sha256':'0'*64}))

    def test_renewal_between_probe_and_lock_prevents_false_expiry(self):
        self.submit();old=exports.claim()
        with db.tx() as cur:
            cur.execute('UPDATE material_export_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(old['id'],))
        guard=exports.guard
        def renew_then_lock(cur):
            with db.tx() as writer:
                writer.execute('UPDATE material_export_jobs SET lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s',(old['id'],))
            guard(cur)
        with patch.object(exports,'guard',renew_then_lock):self.assertIsNone(exports.claim())
        with db.tx() as cur:
            cur.execute('SELECT status,lease FROM material_export_jobs WHERE id=%s',(old['id'],))
            self.assertEqual(cur.fetchone(),{'status':'running','lease':old['lease']})

    def transfer(self, state='retry', *, due=False):
        key=db.ident()
        with db.tx() as cur:
            cur.execute('INSERT INTO material_export_transfers(job_key,state,next_at,lease,lease_until,attempts) '
                        'VALUES(%s,%s,NOW(6)+INTERVAL %s SECOND,%s,NOW(6)-INTERVAL 1 SECOND,1)',
                        (key,state,-1 if due else 3600,db.ident()))
        return key

    def test_future_retry_is_skipped_then_due_retry_and_cleanup_are_claimed(self):
        key=self.transfer()
        with statements() as queries:self.assertIsNone(delivery.claim())
        self.assertEqual(len(queries),1)
        with db.tx() as cur:
            cur.execute('UPDATE material_export_transfers SET next_at=NOW(6)-INTERVAL 1 SECOND,verified=1 WHERE job_key=%s',(key,))
        claimed=delivery.claim()
        self.assertEqual(claimed['job_key'],key)
        self.assertTrue(claimed['verified'])

    def test_expired_upload_is_recovered_without_ready_transfer(self):
        key=self.transfer('running')
        self.assertIsNone(delivery.claim())
        with db.tx() as cur:
            cur.execute('SELECT state,lease,attempts,next_at>NOW(6) AS retry_delayed FROM material_export_transfers WHERE job_key=%s',(key,))
            self.assertEqual(cur.fetchone(),{'state':'retry','lease':None,'attempts':1,'retry_delayed':1})

    def test_transfer_changed_after_probe_is_rechecked_under_lock(self):
        key=self.transfer(due=True);guard=exports.guard
        def retire_then_lock(cur):
            with db.tx() as writer:
                writer.execute("UPDATE material_export_transfers SET state='done' WHERE job_key=%s",(key,))
            guard(cur)
        with patch.object(exports,'guard',retire_then_lock):self.assertIsNone(delivery.claim())

    def test_claim_write_failure_rolls_back_reservation_and_lease(self):
        submitted=self.submit();reserve=delivery.reserve
        def fail(cur,key):
            reserve(cur,key)
            raise RuntimeError('injected after reservation')
        with patch.object(delivery,'reserve',fail),self.assertRaisesRegex(RuntimeError,'injected'):
            exports.claim()
        self.assertEqual(exports.get(self.uid,submitted['id'])['status'],'queued')
        self.assertEqual(exports.claim()['job_key'],submitted['id'])

    def test_completed_export_history_does_not_enter_probe_ranges(self):
        with db.tx() as cur:
            for offset in range(0,6000,500):
                keys=[db.ident() for _ in range(500)]
                cur.executemany("INSERT INTO material_export_jobs(job_key,owner_id,request_key,request_hash,scope,selection,revision,upper_item_id,revocation_id,total,status) "
                                "VALUES(%s,%s,%s,%s,'all','[]',1,0,0,0,'completed')",
                                [(key,key,key,'0'*64) for key in keys])
                cur.executemany("INSERT INTO material_export_transfers(job_key,state) VALUES(%s,'done')",[(key,) for key in keys])
        with statements() as queries:
            self.assertIsNone(exports.claim());self.assertIsNone(delivery.claim())
        self.assertEqual(len(queries),2)
        with db.tx() as cur:
            for sql,args in queries:
                cur.execute('EXPLAIN ANALYZE '+sql,args);plan=next(iter(cur.fetchone().values()))
                leaves=[int(n) for line in plan.splitlines() if 'on material_export_' in line
                        for n in re.findall(r'actual time=.*?rows=(\d+)',line)]
                self.assertEqual(leaves,[0,0],plan)


if __name__ == '__main__':
    from sql_case_capture import sql_evidence
    sql_evidence(SQLRoundTrips)
    unittest.main(verbosity=2)

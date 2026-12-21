"""Owned MySQL: advisory scheduler probes and bounded scalar capacity counts."""
from contextlib import contextmanager
import os
import re
import unittest
from unittest.mock import patch
import pymysql
import check_director_claim as director_fixture
import check_provider_domains as provider_fixture
from check_real_machine_expansion import RealMySQL
from shared import db, turns, media, director_queue, media_queue, provider_capacity, admission


@contextmanager
def statements():
    queries=[];execute=pymysql.cursors.Cursor.execute
    def capture(cur,sql,args=None):
        result=execute(cur,sql,args)
        if isinstance(sql,str) and not sql.startswith(('SET ','SHOW ')) and 'database_maintenance' not in sql:
            queries.append((sql,args,cur.rowcount))
        return result
    with patch.object(pymysql.cursors.Cursor,'execute',capture):yield queries


class SchedulingSQL(RealMySQL):
    owner=director_fixture.DirectorClaim.owner
    director_conversation=director_fixture.DirectorClaim.conversation
    turn=director_fixture.DirectorClaim.turn
    status=director_fixture.DirectorClaim.status
    add=provider_fixture.ProviderDomains.add
    budgets=provider_fixture.ProviderDomains.budgets

    def setUp(self):
        settings=patch.dict(os.environ,{'XIAOBAI_DSH_WORKER_COUNT':'1','XIAOBAI_CLUSTER_DIRECTOR_CONCURRENCY':'4',
            'XIAOBAI_DIRECTOR_OWNER_CONCURRENCY':'2','XIAOBAI_MEDIA_OWNER_CONCURRENCY':'2','XIAOBAI_LIBRARY_SYNC_ENABLED':'0'})
        settings.start();self.addCleanup(settings.stop)
        with db.tx() as cur:
            for table in ('conversation_events','turns','media_jobs','conversations','accounts','owner_dispatch',
                          'director_conversation_queue','director_owner_queue','media_job_queue','media_owner_queue','media_owner_usage','provider_attempts'):
                cur.execute('DELETE FROM '+table)
            cur.execute('UPDATE director_queue_usage SET running_count=0')
            cur.execute('UPDATE media_queue_usage SET running_count=0')
            cur.execute('UPDATE media_resource_usage SET active_count=0')
        self.budgets()

    def job(self,kind='video_read',domain='video'):
        uid,cid,tid,_=self.conversation();self.raw_turn(uid,cid,tid)
        key=db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,generation_domain,dedupe_key,payload,status,phase,queue_deadline) "
                        "VALUES(%s,%s,%s,%s,'run',%s,%s,%s,'{}','queued','queued',NOW(6)+INTERVAL 1 HOUR)",(key,cid,uid,tid,kind,domain,key))
            cur.execute('SELECT * FROM media_jobs WHERE id=%s',(key,));media_queue.enqueue(cur,cur.fetchone())
        return key

    def expire(self,job):
        with db.tx() as cur:
            for table,column in (('media_jobs','id'),('media_job_queue','job_id')):
                cur.execute('UPDATE '+table+' SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE '+column+'=%s',(job['id'],))

    def test_empty_scheduler_is_one_nonlocking_query_per_poll(self):
        for call in (turns.claim,lambda:media.claim(),lambda:media.claim('editing',admission=False)):
            with statements() as queries:self.assertIsNone(call())
            self.assertEqual(len(queries),1,queries)
            self.assertIn('UNION ALL',queries[0][0]);self.assertNotIn('FOR UPDATE',queries[0][0])

    def test_new_director_work_after_empty_poll_needs_no_notification(self):
        self.assertIsNone(turns.claim());cid=self.director_conversation();tid=self.turn(cid)
        with statements() as queries:conversation,turn=turns.claim()
        self.assertEqual(turn['id'],tid)
        self.assertEqual(sum('created_at < NOW(6)' in sql for sql,_,_ in queries),1)
        self.assertNotIn('queue_expired',turn)
        turns.finish(conversation,turn)

    def test_all_media_categories_and_both_phases_wake(self):
        for kind,domain,category in (('run_generation','image','image_generation'),('run_generation','video','generation'),
                                     ('video_read','video','editing'),('image_search','video','discovery')):
            self.assertIsNone(media.claim(category,admission=True));key=self.job(kind,domain)
            job=media.claim(category,admission=True);self.assertEqual(job['id'],key)
            self.expire(job)
            recovered=media.claim(category,admission=False);self.assertEqual(recovered['id'],key)
            self.assertNotEqual(recovered['lease'],job['lease'])

    def test_director_cancellation_after_probe_is_rechecked(self):
        cid=self.director_conversation();tid=self.turn(cid);original=director_queue.poll
        def cancel(cur):
            result=original(cur)
            with db.tx() as writer:turns.cancel(writer,cid,tid)
            return result
        with patch.object(director_queue,'poll',cancel):self.assertIsNone(turns.claim())
        self.assertEqual(self.status(tid),'cancelled')

    def test_other_media_worker_claim_after_probe_cannot_duplicate(self):
        key=self.job();original=media_queue.poll;winners=[]
        def compete(cur,role,admission):
            result=original(cur,role,admission)
            with patch.object(media_queue,'poll',original):winners.append(media.claim(role,admission=admission))
            return result
        with patch.object(media_queue,'poll',compete):self.assertIsNone(media.claim('editing',admission=True))
        self.assertEqual(winners[0]['id'],key)
        with db.tx() as cur:
            cur.execute("SELECT SUM(running_count) AS running_count FROM media_queue_usage WHERE category='editing'");self.assertEqual(cur.fetchone()['running_count'],1)

    def test_expired_director_is_recovered_without_ready_owner(self):
        cid=self.director_conversation();tid=self.turn(cid);conversation,_=turns.claim()
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(cid,))
            cur.execute('UPDATE director_conversation_queue SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE conversation_id=%s',(cid,))
        self.assertIsNone(turns.claim());self.assertEqual(self.status(tid),'interrupted')
        with db.tx() as cur:
            cur.execute("SELECT SUM(running_count) AS running_count FROM director_queue_usage WHERE is_deleted=0");self.assertEqual(cur.fetchone()['running_count'],0)

    def test_media_renewal_after_expiry_probe_prevents_recovery(self):
        self.job();job=media.claim('editing',admission=True);self.expire(job);original=media_queue.poll
        def renew(cur,role,admission):
            result=original(cur,role,admission)
            with db.tx() as writer:
                writer.execute('UPDATE media_jobs SET lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s',(job['id'],))
                writer.execute('UPDATE media_job_queue SET lease_until=NOW(6)+INTERVAL 1 HOUR WHERE job_id=%s',(job['id'],))
            return result
        with patch.object(media_queue,'poll',renew):self.assertIsNone(media.claim('editing',admission=False))
        with db.tx() as cur:
            cur.execute('SELECT lease FROM media_jobs WHERE id=%s',(job['id'],));self.assertEqual(cur.fetchone()['lease'],job['lease'])

    def test_future_media_next_at_is_skipped_then_found_without_wakeup(self):
        key=self.job()
        with db.tx() as cur:
            cur.execute('UPDATE media_job_queue SET next_at=NOW(6)+INTERVAL 1 HOUR WHERE job_id=%s',(key,))
            cur.execute('UPDATE media_owner_queue SET admission_head_next_at=NOW(6)+INTERVAL 1 HOUR WHERE admission_head_job_id=%s',(key,))
        with statements() as queries:self.assertIsNone(media.claim('editing',admission=True))
        self.assertEqual(len(queries),1)
        with db.tx() as cur:
            cur.execute('UPDATE media_job_queue SET next_at=NOW(6)-INTERVAL 1 SECOND WHERE job_id=%s',(key,))
            cur.execute('UPDATE media_owner_queue SET admission_head_next_at=NOW(6)-INTERVAL 1 SECOND WHERE admission_head_job_id=%s',(key,))
        self.assertEqual(media.claim('editing',admission=True)['id'],key)

    def test_busy_owner_does_not_hide_expired_director_queue(self):
        owner=self.owner()
        for _ in range(2):self.turn(self.director_conversation(owner));self.assertIsNotNone(turns.claim())
        tid=self.turn(self.director_conversation(owner),expired=True)
        self.assertIsNone(turns.claim());self.assertEqual(self.status(tid),'failed')

    def test_media_expiry_is_not_hidden_by_admission_eligibility(self):
        key=self.job()
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET queue_deadline=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(key,))
            cur.execute('UPDATE media_job_queue SET deadline=NOW(6)-INTERVAL 1 SECOND WHERE job_id=%s',(key,))
            cur.execute('UPDATE media_owner_queue SET eligible_admission=0 WHERE admission_head_job_id=%s',(key,))
        from shared import telemetry
        self.failed_job = key
        with telemetry.bind(injection_point=self._testMethodName):
            self.assertIsNone(media.claim('editing',admission=False))
        with db.tx() as cur:
            cur.execute('SELECT status FROM media_jobs WHERE id=%s',(key,));self.assertEqual(cur.fetchone()['status'],'failed')
        self.assertIsNone(media.claim('editing', admission=False))

    def test_director_claim_failure_rolls_back_original_counts(self):
        cid=self.director_conversation();tid=self.turn(cid);original=director_queue.start
        def fail(*args):original(*args);raise RuntimeError('after original reservation')
        with patch.object(director_queue,'start',fail),self.assertRaisesRegex(RuntimeError,'reservation'):turns.claim()
        self.assertEqual(self.status(tid),'queued');self.assertEqual(turns.claim()[1]['id'],tid)

    def test_media_claim_failure_rolls_back_original_counts(self):
        key=self.job();original=media_queue.start
        def fail(*args):original(*args);raise RuntimeError('after original reservation')
        with patch.object(media_queue,'start',fail),self.assertRaisesRegex(RuntimeError,'reservation'):media.claim('editing',admission=True)
        self.assertEqual(media.claim('editing',admission=True)['id'],key)

    def test_capacity_scalar_at_below_and_above_limit_preserves_reason(self):
        self.budgets(image=2,video=2,rate_image=20,rate_video=20)
        for n in range(6):
            with statements() as queries,db.tx() as cur:result=provider_capacity.blocked(cur,'image')
            expected=None if n<2 else ('domain_inflight',2,2) if n<4 else ('inflight',4,4)
            self.assertEqual(result,expected)
            counts=[(sql,count) for sql,_,count in queries if 'COUNT(*)' in sql]
            self.assertTrue(counts);self.assertTrue(all(count==1 and 'LIMIT %s) AS bounded' in sql for sql,count in counts))
            self.add('image',archived=True,old=True)

    def test_capacity_rate_window_zero_domain_and_archived_requests(self):
        self.budgets(image=2,video=2,rate_image=1,rate_video=3)
        self.add('image','completed',archived=True,old=True)
        with db.tx() as cur:self.assertIsNone(provider_capacity.blocked(cur,'image'))
        self.add('image','completed',archived=True)
        with db.tx() as cur:self.assertEqual(provider_capacity.blocked(cur,'image'),('domain_submission_rate',1,1))
        self.budgets(image=0,video=4)
        with db.tx() as cur:self.assertEqual(provider_capacity.blocked(cur,'image'),('domain_inflight',0,0))

    def test_generation_admission_scalar_preserves_global_provider_cap(self):
        for category in ('generation','image_generation'):
            with statements() as queries,db.tx() as cur:admission.check(cur,category,'owned-admission')
            self.assertTrue(any('COUNT(*) AS n FROM (SELECT pk_id FROM provider_attempts' in sql for sql,_,_ in queries))
        from sql_case_capture import admission_fault
        original = {self.add('video', archived=True, old=True) for _ in range(4)}
        for category in ('generation','image_generation'):
            with admission_fault(self), self.assertRaises(admission.Overloaded) as rejected, db.tx() as cur:
                admission.check(cur, category, 'owned-admission')
            self.assertEqual(rejected.exception.status, 503)
        with db.tx() as cur:
            cur.execute("SELECT job_id,state FROM provider_attempts ORDER BY pk_id LIMIT 5")
            self.assertCountEqual([(row['job_id'], row['state']) for row in cur.fetchall()],
                                  [(key, 'unknown') for key in original])

    def test_retained_deleted_versions_do_not_turn_probes_into_index_scans(self):
        for _ in range(20):
            keys=[db.ident() for _ in range(500)]
            with db.tx() as cur:
                cur.executemany("INSERT INTO director_conversation_queue(conversation_id,owner_id,head_turn_id,head_sequence_id,state,is_deleted) VALUES(%s,%s,%s,1,'ready',1)",[(k,k,k) for k in keys])
                cur.executemany("INSERT INTO media_job_queue(job_id,category,owner_id,state,next_at,is_deleted) VALUES(%s,'editing',%s,'done',NOW(6),1)",[(k,k) for k in keys])
        with db.connect() as snapshot:
            with snapshot.cursor() as cur:
                cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
                cur.execute('START TRANSACTION WITH CONSISTENT SNAPSHOT')
                for table in ('director_conversation_queue','media_job_queue'):
                    cur.execute('SELECT id FROM '+table+' LIMIT 1');cur.fetchone()
            with db.tx() as cur:
                cur.execute('DELETE FROM director_conversation_queue');cur.execute('DELETE FROM media_job_queue')
            cid=self.director_conversation();self.turn(cid);self.job()
            with statements() as queries,db.tx() as cur:
                self.assertIn('ready',director_queue.poll(cur))
                self.assertIn('ready',media_queue.poll(cur,'editing',True))
            with db.tx() as cur:
                for sql,args,_ in queries:
                    cur.execute('EXPLAIN ANALYZE '+sql,args);plan=next(iter(cur.fetchone().values())).lower()
                    for table in ('director_conversation_queue','media_job_queue'):
                        self.assertNotIn('index scan on '+table,plan)
                        self.assertNotIn('table scan on '+table,plan)
            snapshot.rollback()

    def test_terminal_history_is_outside_empty_scheduler_index_ranges(self):
        with db.tx() as cur:
            for _ in range(12):
                keys=[db.ident() for _ in range(500)]
                cur.executemany("INSERT INTO director_conversation_queue(conversation_id,owner_id,head_turn_id,head_sequence_id,state,is_deleted) VALUES(%s,%s,%s,1,'ready',1)",[(k,k,k) for k in keys])
                cur.executemany("INSERT INTO media_job_queue(job_id,category,owner_id,state,next_at,is_deleted) VALUES(%s,'editing',%s,'done',NOW(6),1)",[(k,k) for k in keys])
        with statements() as queries:self.assertIsNone(turns.claim());self.assertIsNone(media.claim())
        self.assertEqual(len(queries),2)
        with db.tx() as cur:
            for sql,args,_ in queries:
                cur.execute('EXPLAIN ANALYZE '+sql,args);plan=next(iter(cur.fetchone().values()))
                leaves=[int(n) for line in plan.splitlines() if ' on ' in line for n in re.findall(r'actual time=.*?rows=(\d+)',line)]
                self.assertTrue(leaves,plan);self.assertTrue(all(n==0 for n in leaves),plan)


if __name__ == '__main__':
    from sql_case_capture import sql_evidence
    sql_evidence(SchedulingSQL)
    unittest.main(verbosity=2)

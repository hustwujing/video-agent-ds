"""Discovery isolation using disposable MySQL, actual transactions and threads.

No model, sandbox or provider submissions. Explicit lease expiry is controlled
fault injection, not evidence of external service availability.
"""
import os
import multiprocessing
from pathlib import Path
import unittest
from unittest.mock import patch

import pymysql

from shared import db, media, media_queue
from shared.runtime_config import media_slots
from discovery_process_checks import tracked_sql


ROOT = Path(__file__).resolve().parents[1]


def claim_process(role, barrier, output):
    try:
        barrier.wait(timeout=15)
        output.put((role, media.claim(role, admission=True), None))
    except Exception as error:
        import traceback
        output.put((role, None, traceback.format_exc()[-3000:]))


from v6_research_hooks import OwnedRedis


class DiscoveryQueue(OwnedRedis, unittest.TestCase):
    def audit_result(self, reason):
        from shared import admission, admission_audit
        emit = admission_audit.emit
        findings = []
        def checked(result):
            if result['status'] == 'ok':
                return emit(result)
            findings.append(result['reason_code'])
            return emit(result, error_code=result['reason_code'], result_count=result['task_count'])
        with patch.object(admission_audit, 'emit', checked):
            healthy = self.observe('admission.audit', admission.audit,
                lambda ok:{'result_category':'audit_result', 'result_count':int(ok)})
        self.assertEqual(findings, [reason] if reason else [])
        return healthy

    @tracked_sql(1, [], 'admission.audit')
    def test_bounded_audit_ignores_retained_zero_counters_and_fences_drift(self):
        self.job('image_search')
        with db.tx() as cur:
            cur.executemany('INSERT INTO queue_admission_usage(category,owner_id,active_count) VALUES(%s,%s,0)',
                            [('discovery', db.ident()) for _ in range(40)])
        self.assertTrue(self.audit_result(None))
        with db.tx() as cur:
            cur.execute("UPDATE queue_admission_usage SET active_count=active_count+1 WHERE category='discovery' AND owner_id='#00'")
        self.assertFalse(self.audit_result('counter_mismatch'))
        with db.tx() as cur:
            cur.execute("SELECT resource FROM media_admission WHERE resource='queue_corrupt:discovery'")
            self.assertIsNone(cur.fetchone())

    @tracked_sql(3, [], 'admission.audit')
    def test_audit_bound_exceeded_is_not_reported_as_reconciled(self):
        from shared import admission
        for _ in range(3): self.job('image_search')
        with patch.object(admission, 'AUDIT_MAX_ACTIVE', 2):
            self.assertFalse(self.audit_result('scan_limit'))
        self.assertTrue(self.audit_result(None))

    def setUp(self):
        self.previous = dict(os.environ)
        self.name = 'xiaobai_claim_check_v4_discovery_' + db.ident()[:10]
        self.admin = pymysql.connect(
            host=os.getenv('XIAOBAI_DB_HOST', '127.0.0.1'),
            port=int(os.getenv('XIAOBAI_DB_PORT', '13307')),
            user='root', password=os.environ['MYSQL_ROOT_PASSWORD'], autocommit=True,
            connect_timeout=5, read_timeout=15, write_timeout=15,
        )
        self.created = False
        self.addCleanup(self.cleanup)
        with self.admin.cursor() as cur:
            cur.execute('CREATE DATABASE `' + self.name + '` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        self.created = True
        os.environ.update(
            XIAOBAI_DB_NAME=self.name, XIAOBAI_DB_USER='root',
            XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'], XIAOBAI_REDIS_URL=getattr(self,'redis_url',''),
            XIAOBAI_REDIS_PREFIX=self.name+':', XIAOBAI_REDIS_CLUSTER_MODE='0',
            XIAOBAI_MEDIA_OWNER_CONCURRENCY='1', XIAOBAI_CLUSTER_DISCOVERY_CONCURRENCY='2',
        )
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            for filename in ('shared/schema.sql', 'shared/material_schema.sql'):
                for statement in (ROOT / filename).read_text().split(';'):
                    if statement.strip():
                        cur.execute(statement)

    def cleanup(self):
        try:
            if self.created:
                assert self.name.startswith('xiaobai_claim_check_v4_discovery_')
                with self.admin.cursor() as cur:
                    cur.execute('DROP DATABASE `' + self.name + '`')
        finally:
            self.admin.close()
            os.environ.clear()
            os.environ.update(self.previous)

    def job(self, kind):
        uid, cid, tid, jid = (db.ident() for _ in range(4))
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')", (uid, 'v4-' + uid))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace) VALUES(%s,%s,'v4',%s,'{}')", (cid, uid, cid))
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) "
                        "VALUES(%s,%s,%s,%s,'user','{}','completed')", (tid, cid, uid, tid))
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,created_at,queue_deadline) "
                        "VALUES(%s,%s,%s,%s,'',%s,%s,'{}','queued','queued',NOW(6),NOW(6)+INTERVAL 5 MINUTE)",
                        (jid, cid, uid, tid, kind, jid))
            cur.execute('SELECT * FROM media_jobs WHERE id=%s', (jid,))
            media_queue.enqueue(cur, cur.fetchone())
        return jid

    def complete(self, job):
        with db.tx() as cur:
            row = media.owned(cur, job, lock=True)
            media_queue.finish(cur, row)
            cur.execute("UPDATE media_jobs SET status='completed',phase='done',lease=NULL,lease_until=NULL WHERE id=%s", (job['id'],))

    @tracked_sql(5, [], 'media_queue.enqueue')
    def test_sql_and_scheduler_classify_search_separately(self):
        expected = {}
        for kind in ('image_search', 'reference_discover', 'reference_analyze', 'video_read', 'run_generation'):
            jid = self.job(kind)
            expected[jid] = 'discovery' if kind in {'image_search', 'reference_discover'} else 'generation' if kind == 'run_generation' else 'editing'
        with db.tx() as cur:
            cur.execute('SELECT id,admission_category FROM media_jobs ORDER BY pk_id LIMIT 6')
            self.assertEqual({r['id']: r['admission_category'] for r in cur.fetchall()}, expected)
            cur.execute('SELECT job_id,category FROM media_job_queue ORDER BY id LIMIT 6')
            self.assertEqual({r['job_id']: r['category'] for r in cur.fetchall()}, expected)
            cur.execute("SELECT category,SUM(active_count) AS active_count FROM queue_admission_usage WHERE owner_id LIKE '#%' GROUP BY category ORDER BY category LIMIT 5")
            counts = {r['category']: r['active_count'] for r in cur.fetchall()}
            self.assertEqual({k: counts[k] for k in ('discovery', 'editing', 'generation')}, {'discovery': 2, 'editing': 2, 'generation': 1})

    def claim(self, category, admission=True):
        return self.observe('media.claim.' + category, lambda:media.claim(category, admission=admission))

    @tracked_sql(3, [], 'media.claim.editing')
    def test_discovery_full_does_not_block_editing_and_completion_releases(self):
        os.environ['XIAOBAI_CLUSTER_DISCOVERY_CONCURRENCY'] = '1'
        jobs = {self.job('image_search'), self.job('reference_discover')}
        editing = self.job('video_read')
        first = self.claim('discovery')
        self.assertIn(first['id'], jobs)
        self.assertIsNone(self.claim('discovery'))
        self.assertEqual(self.claim('editing')['id'], editing)
        self.complete(first)
        self.assertIn(self.claim('discovery')['id'], jobs - {first['id']})

    @tracked_sql(8, [], 'media.claim.processes')
    def test_independent_workers_enforce_cluster_execution_cap(self):
        for _ in range(6):
            self.job('image_search')
        for _ in range(2): self.job('video_read')
        context = multiprocessing.get_context('spawn')
        barrier, output = context.Barrier(6), context.Queue(maxsize=6)
        children = [context.Process(target=claim_process, args=(role,barrier,output))
                    for role in ('discovery',)*4+('editing',)*2]
        try:
            for child in children: child.start()
            results = self.observe('media.claim.processes',
                lambda:[output.get(timeout=25) for _ in children],
                lambda rows:{'result_category':'child_claims','result_count':sum(bool(job) for _,job,_ in rows),
                             'resource_count':len(rows)})
            for child in children:
                child.join(timeout=5)
                self.assertEqual(child.exitcode,0)
            self.assertFalse([error for _,_,error in results if error])
        finally:
            for child in children:
                if child.is_alive(): child.terminate(); child.join(timeout=5)
                if child.is_alive(): child.kill(); child.join(timeout=5)
            output.close(); output.join_thread()
        claimed = [job for role,job,_ in results if role=='discovery' and job]
        editing = [job for role,job,_ in results if role=='editing' and job]
        self.assertEqual(len(claimed), 2)
        self.assertEqual(len(editing), 2, 'Discovery pressure blocked editing workers')
        self.assertEqual(len({job['id'] for job in claimed}), 2)
        with db.tx() as cur:
            cur.execute("SELECT SUM(running_count) AS running_count FROM media_queue_usage WHERE category='discovery' AND is_deleted=0")
            self.assertEqual(cur.fetchone()['running_count'], 2)
        for job in claimed+editing: self.complete(job)
        self.assertIsNotNone(self.claim('discovery'), 'Waiting discovery task never entered')

    @tracked_sql(1, [], 'media.owned.expired')
    def test_expired_lease_recovers_original_slot_and_rejects_old_writer(self):
        os.environ['XIAOBAI_CLUSTER_DISCOVERY_CONCURRENCY'] = '1'
        jid = self.job('image_search')
        old = self.claim('discovery')
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (jid,))
            cur.execute('UPDATE media_job_queue SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE job_id=%s', (jid,))
        restored = self.claim('discovery', admission=False)
        self.assertEqual(restored['id'], jid)
        self.assertNotEqual(restored['lease'], old['lease'])
        with self.assertRaises(db.LeaseLost):
            with db.tx() as cur:
                self.observe('media.owned.expired', lambda:media.owned(cur, old, lock=True))
        with db.tx() as cur:
            cur.execute("SELECT SUM(running_count) AS running_count FROM media_queue_usage WHERE category='discovery' AND is_deleted=0")
            self.assertEqual(cur.fetchone()['running_count'], 1)
        self.complete(restored)

    @tracked_sql(1, [], 'media.cancel')
    def test_cancellation_and_rollback_preserve_admission_counts(self):
        jid = self.job('image_search')
        with db.tx() as cur:
            cur.execute('SELECT conversation_id FROM media_jobs WHERE id=%s', (jid,))
            cid = cur.fetchone()['conversation_id']
        class Rollback(Exception):
            pass
        with self.assertRaises(Rollback):
            with db.tx() as cur:
                self.assertEqual(self.observe('media.cancel', lambda:media.cancel(cur, cid, jid)), 'cancelled')
                raise Rollback()
        with db.tx() as cur:
            cur.execute("SELECT SUM(active_count) AS active_count FROM queue_admission_usage WHERE category='discovery' AND owner_id LIKE '#%'")
            self.assertEqual(cur.fetchone()['active_count'], 1)
            self.assertEqual(self.observe('media.cancel', lambda:media.cancel(cur, cid, jid)), 'cancelled')
            self.assertEqual(self.observe('media.cancel', lambda:media.cancel(cur, cid, jid)), 'cancelled')
        with db.tx() as cur:
            cur.execute("SELECT SUM(active_count) AS active_count FROM queue_admission_usage WHERE category='discovery' AND owner_id LIKE '#%'")
            self.assertEqual(cur.fetchone()['active_count'], 0)

    @tracked_sql(0, [], 'media_slots.discovery')
    def test_discovery_slots_are_independent_and_floor_to_zero(self):
        os.environ.update(XIAOBAI_MEDIA_WORKER_COUNT='3', XIAOBAI_CLUSTER_DISCOVERY_ADMISSION_SLOTS='2',
                          XIAOBAI_CLUSTER_DISCOVERY_POLL_SLOTS='8', XIAOBAI_CLUSTER_GENERATION_ADMISSION_SLOTS='12',
                          XIAOBAI_CLUSTER_GENERATION_POLL_SLOTS='12')
        slots = self.observe('media_slots.discovery', lambda:media_slots('discovery'),
            lambda pair:{'result_category':'admission_and_poll', 'result_count':pair[0], 'resource_count':pair[1]})
        self.assertEqual(slots, (0, 2))


if __name__ == '__main__':
    unittest.main(verbosity=2)

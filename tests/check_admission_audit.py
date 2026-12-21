"""Actual disposable MySQL snapshots, triggers, processes and audit failures."""
from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
import os
import re
import threading
import unittest
from unittest.mock import patch

import pymysql
import check_v4_discovery_queue as fixtures
from shared import admission, admission_audit as audit, admission_audit_schema, db, maintenance
from scripts import migrate_admission_audit


def abandoned_claim(output):
    with db.connect() as connection:
        with connection.cursor() as cur:
            cur.execute("SELECT GET_LOCK(CONCAT('admission-audit:',LEFT(SHA2(DATABASE(),256),40)),0)")
        output.put(audit.claim(connection))
        threading.Event().wait(30)


class AdmissionAudit(unittest.TestCase):
    setUp = fixtures.DiscoveryQueue.setUp
    cleanup = fixtures.DiscoveryQueue.cleanup
    job = fixtures.DiscoveryQueue.job

    def focus(self, category='discovery'):
        with db.tx() as cur:
            cur.execute('UPDATE admission_audit_results SET next_at=NOW(6)+INTERVAL 1 DAY WHERE category<>%s',(category,))
            cur.execute('UPDATE admission_audit_results SET next_at=NOW(6)-INTERVAL 1 SECOND WHERE category=%s',(category,))
            cur.execute("UPDATE admission_audit_control SET next_at=NOW(6)-INTERVAL 1 SECOND WHERE scope_key='global'")

    def result(self, category='discovery'):
        with db.tx() as cur:
            cur.execute('SELECT status,failure_count,report,last_success_at,next_at>NOW(6) AS audit_delayed FROM admission_audit_results WHERE category=%s',(category,))
            row=cur.fetchone()
        if row['report']:row['report']=json.loads(row['report'])
        return row

    def test_drift_logs_exact_data_without_blocking_or_repair(self):
        jid=self.job('image_search');self.focus()
        with db.tx() as cur:
            cur.execute('SELECT owner_id FROM media_jobs WHERE id=%s',(jid,));owner=cur.fetchone()['owner_id']
            cur.execute("UPDATE queue_admission_usage SET active_count=active_count+2 WHERE category='discovery' AND owner_id='#00'")
            cur.execute("INSERT INTO media_admission(resource) VALUES('queue_corrupt:discovery')")
        with patch.object(audit.obs,'event') as event:
            self.assertTrue(audit.tick())
        row=self.result();report=row['report']
        self.assertEqual((row['status'],report['task_count'],report['recorded_total'],report['total_delta']),('drift',1,3,2))
        self.assertEqual(report['differences'][0]['delta'],2)
        self.assertEqual(event.call_args.kwargs['level'],40)
        self.assertFalse(event.call_args.kwargs['admission_blocked'])
        with db.tx() as cur:
            admission.check(cur,'discovery',owner)
            cur.execute("SELECT SUM(active_count) AS active_count FROM queue_admission_usage WHERE category='discovery' AND owner_id LIKE '#%'")
            self.assertEqual(cur.fetchone()['active_count'],3)
            cur.execute("SELECT resource FROM media_admission WHERE resource='queue_corrupt:discovery'")
            self.assertIsNotNone(cur.fetchone())

    def test_normal_account_and_cluster_limits_still_reject(self):
        jid=self.job('image_search')
        with db.tx() as cur:
            cur.execute('SELECT owner_id FROM media_jobs WHERE id=%s',(jid,));owner=cur.fetchone()['owner_id']
            cur.execute("INSERT INTO media_admission(resource) VALUES('queue_corrupt:discovery')")
        for settings in ({'XIAOBAI_QUEUE_OWNER_LIMIT':'1'},{'XIAOBAI_QUEUE_DISCOVERY_LIMIT':'1'}):
            with patch.dict(os.environ,settings),self.assertRaises(admission.Overloaded):
                with db.tx() as cur:admission.check(cur,'discovery',owner)

    def test_concurrent_insert_complete_cancel_share_original_snapshot(self):
        first=self.job('image_search');second=self.job('image_search')
        read=threading.Event();resume=threading.Event();execute=pymysql.cursors.DictCursor.execute
        def paused(cur,sql,args=None):
            result=execute(cur,sql,args)
            if 'AS bounded_active GROUP BY' in sql:
                read.set()
                if not resume.wait(10):raise TimeoutError('test writer did not finish')
            return result
        with ThreadPoolExecutor(max_workers=1) as pool,patch.object(pymysql.cursors.DictCursor,'execute',paused):
            future=pool.submit(audit.audit_category,'discovery')
            try:
                self.assertTrue(read.wait(5))
                with db.tx() as cur:
                    cur.execute("UPDATE media_jobs SET status='completed' WHERE id=%s",(first,))
                    cur.execute("UPDATE media_jobs SET status='cancelled' WHERE id=%s",(second,))
                self.job('image_search')
            finally:resume.set()
            result=future.result(timeout=10)
        self.assertEqual((result['status'],result['task_count'],result['recorded_total']),('ok',2,2))
        self.assertEqual(audit.audit_category('discovery')['task_count'],1)

    def test_rollback_preserves_task_and_global_account_counters(self):
        jid=self.job('image_search')
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:
                cur.execute("UPDATE media_jobs SET status='completed' WHERE id=%s",(jid,))
                raise RuntimeError('rollback')
        result=audit.audit_category('discovery')
        self.assertEqual((result['status'],result['task_count'],result['recorded_total']),('ok',1,1))

    def test_owner_category_and_source_changes_are_atomic(self):
        jid=self.job('image_search');other=self.job('video_read')
        with db.tx() as cur:
            cur.execute('SELECT owner_id FROM media_jobs WHERE id=%s',(other,));owner=cur.fetchone()['owner_id']
            cur.execute("UPDATE media_jobs SET kind='video_read',owner_id=%s WHERE id=%s",(owner,jid))
        self.assertEqual(audit.audit_category('discovery')['status'],'ok')
        self.assertEqual(audit.audit_category('editing')['task_count'],2)
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='queued' WHERE owner_id=%s",(owner,))
        self.assertEqual(audit.audit_category('dialogue')['task_count'],1)
        with db.tx() as cur:cur.execute("UPDATE turns SET source='media' WHERE owner_id=%s",(owner,))
        self.assertEqual(audit.audit_category('dialogue')['task_count'],0)

    def test_missing_extra_negative_and_invalid_counters_have_bounded_samples(self):
        jid=self.job('image_search')
        with db.tx() as cur:
            cur.execute('SELECT owner_id FROM media_jobs WHERE id=%s',(jid,));owner=cur.fetchone()['owner_id']
            cur.execute("UPDATE queue_admission_usage SET active_count=0 WHERE category='discovery' AND owner_id=%s",(owner,))
            cur.executemany('INSERT INTO queue_admission_usage(category,owner_id,active_count) VALUES(%s,%s,%s)',
                            [('discovery',db.ident(),-1 if n==0 else 2) for n in range(15)]+[('unsupported','',9)])
        result=audit.audit_category('discovery')
        self.assertEqual(result['mismatch_count'],16);self.assertEqual(len(result['differences']),10)
        self.assertTrue(result['samples_truncated'])
        invalid=audit.audit_category('invalid')
        self.assertEqual(invalid['differences'][0]['reason'],'invalid_category')
        self.assertEqual(invalid['differences'][0]['recorded'],9)

    def test_dialogue_history_excluded_and_all_active_sources_bounded(self):
        jid=self.job('image_search')
        with db.tx() as cur:
            cur.execute('SELECT conversation_id,owner_id FROM media_jobs WHERE id=%s',(jid,));row=cur.fetchone()
            for first in range(0,6000,1000):
                cur.executemany("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) "
                                "VALUES(%s,%s,%s,%s,'user','{}','completed')",
                                [(f'{n:032x}',row['conversation_id'],row['owner_id'],f'{n:032x}') for n in range(first+1,first+1001)])
            for status in ('queued','running'):
                for source in ('user','studio','copy','approval','interaction'):
                    tid=db.ident()
                    cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) "
                                "VALUES(%s,%s,%s,%s,%s,'{}',%s)",
                                (tid,row['conversation_id'],row['owner_id'],tid,source,status))
        queries=[];execute=pymysql.cursors.DictCursor.execute
        def capture(cur,sql,args=None):
            if 'AS bounded_active GROUP BY' in sql:queries.append((sql,args))
            return execute(cur,sql,args)
        with patch.object(pymysql.cursors.DictCursor,'execute',capture):
            result=audit.audit_category('dialogue')
        self.assertEqual((result['status'],result['task_count'],result['recorded_total']),('ok',10,10))
        with db.tx() as cur:
            cur.execute('EXPLAIN ANALYZE '+queries[0][0],queries[0][1]);plan=next(iter(cur.fetchone().values()))
        leaf_rows=[int(n) for line in plan.splitlines() if 'on turns using' in line
                   for n in re.findall(r'actual time=.*?rows=(\d+)',line)]
        self.assertTrue(leaf_rows,plan)
        self.assertEqual(sum(leaf_rows),10,plan)
        with patch.object(admission,'AUDIT_MAX_ACTIVE',2):
            result=audit.audit_category('dialogue')
        self.assertEqual((result['status'],result['task_count']),('incomplete',3))

    def test_missing_counter_reports_actual_recorded_and_delta(self):
        self.job('image_search')
        with db.tx() as cur:cur.execute("UPDATE queue_admission_usage SET active_count=0 WHERE category='discovery' AND owner_id<>''")
        result=audit.audit_category('discovery')
        self.assertEqual(result['differences'][0]['reason'],'missing_or_zero_counter')
        self.assertEqual((result['differences'][0]['actual'],result['differences'][0]['recorded'],result['differences'][0]['delta']),(1,0,-1))

    def test_scan_overflow_is_incomplete_never_pass_or_drift(self):
        for _ in range(3):self.job('image_search')
        with patch.object(admission,'AUDIT_MAX_ACTIVE',2):result=audit.audit_category('discovery')
        self.assertEqual((result['status'],result['reason_code']),('incomplete','scan_limit'))
        self.assertFalse(result['totals_complete']);self.assertIsNone(result['recorded_total'])

    def test_projection_overflow_is_incomplete(self):
        with db.tx() as cur:
            cur.executemany("INSERT INTO queue_admission_usage(category,owner_id,active_count) VALUES('discovery',%s,1)",[(db.ident(),) for _ in range(4)])
        with patch.object(admission,'AUDIT_MAX_ACTIVE',2):result=audit.audit_category('discovery')
        self.assertEqual(result['status'],'incomplete');self.assertEqual(result['checked_counter_rows'],4)

    def test_timeout_is_logged_persisted_and_retried_without_index_failure(self):
        self.focus()
        with patch.object(audit,'read_category',side_effect=pymysql.err.OperationalError(3024,'Query execution was interrupted, maximum statement execution time exceeded')):
            with patch.object(audit.obs,'event') as event:self.assertTrue(audit.tick())
        row=self.result();self.assertEqual(row['status'],'incomplete');self.assertTrue(row['audit_delayed'])
        self.assertEqual(row['report']['database_errno'],3024);self.assertIsNone(row['last_success_at'])
        self.assertEqual(event.call_args.kwargs['level'],40)
        with db.tx() as cur:
            cur.execute("SELECT state FROM material_search_index_state WHERE scope_key='global'")
            self.assertNotEqual(cur.fetchone()['state'],'error')
        self.assertFalse(audit.tick())

    def test_real_mysql_statement_timeout_rolls_back_snapshot(self):
        self.focus();execute=pymysql.cursors.DictCursor.execute
        def slow(cur,sql,args=None):
            if 'AS bounded_active GROUP BY' in sql:
                return execute(cur,'WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<10000000) SELECT /*+ MAX_EXECUTION_TIME(100) SET_VAR(cte_max_recursion_depth=10000000) */ SUM(n) FROM seq')
            return execute(cur,sql,args)
        with patch.object(pymysql.cursors.DictCursor,'execute',slow):self.assertTrue(audit.tick())
        row=self.result();self.assertEqual(row['status'],'incomplete');self.assertEqual(row['report']['database_errno'],3024)
        self.focus();self.assertTrue(audit.tick());self.assertEqual(self.result()['status'],'ok')

    def test_two_instances_only_one_snapshot_even_after_lease_expiry(self):
        self.focus();read=threading.Event();resume=threading.Event();original=audit.read_category
        def held(*args):
            read.set()
            if not resume.wait(10):raise TimeoutError('test release missing')
            return original(*args)
        with ThreadPoolExecutor(max_workers=1) as pool,patch.object(audit,'read_category',held):
            future=pool.submit(audit.tick)
            try:
                self.assertTrue(read.wait(5))
                with db.tx() as cur:cur.execute("UPDATE admission_audit_control SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE scope_key='global'")
                self.assertFalse(audit.tick())
            finally:resume.set()
            self.assertTrue(future.result(timeout=10))
        self.assertEqual(self.result()['status'],'running')  # stale result was discarded
        self.assertFalse(audit.tick())  # abandoned attempt now backs off
        self.assertEqual(self.result()['report']['reason_code'],'executor_lost')

    def test_process_exit_releases_session_lock_and_other_instance_recovers(self):
        self.focus();context=multiprocessing.get_context('spawn');output=context.Queue()
        process=context.Process(target=abandoned_claim,args=(output,));process.start()
        try:
            claimed=output.get(timeout=10);self.assertEqual(claimed['category'],'discovery')
            self.assertFalse(audit.tick())
        finally:
            process.kill();process.join(timeout=5);output.close()
        with db.tx() as cur:cur.execute("UPDATE admission_audit_control SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE scope_key='global'")
        self.assertFalse(audit.tick());self.assertEqual(self.result()['status'],'incomplete')
        self.focus();self.assertTrue(audit.tick());self.assertEqual(self.result()['status'],'ok')

    def test_late_receipt_cannot_overwrite_new_token(self):
        self.focus()
        with db.connect() as connection:
            claimed=audit.claim(connection)
            with db.tx() as cur:cur.execute("UPDATE admission_audit_control SET lease_token=%s WHERE scope_key='global'",(db.ident(),))
            self.assertFalse(audit.finish(connection,claimed,audit.audit_category('discovery')))
        self.assertEqual(self.result()['status'],'running')

    def test_failure_backoff_grows_and_success_resets(self):
        self.focus()
        with patch.object(audit,'read_category',side_effect=TimeoutError('controlled timeout')):
            self.assertTrue(audit.tick());self.focus();self.assertTrue(audit.tick())
        self.assertEqual(self.result()['failure_count'],2)
        self.focus();self.assertTrue(audit.tick());self.assertEqual(self.result()['failure_count'],0)
        self.assertIsNotNone(self.result()['last_success_at']);self.assertFalse(audit.tick())

    def test_diagnostic_log_redacts_credentials_and_bounds_text(self):
        result=audit.failed(audit.empty_result('discovery'),RuntimeError('password=very-secret token=hidden '+('x'*1000)))
        self.assertNotIn('very-secret',result['error_reason']);self.assertNotIn('hidden',result['error_reason'])
        self.assertLessEqual(len(result['error_reason']),280)

    def test_independent_schedule_is_not_called_by_usage_batches(self):
        from shared.material_indexer import Indexer
        with patch.object(audit,'audit_category',side_effect=AssertionError('must not run')):
            indexer=Indexer();self.assertTrue(indexer.acquire());indexer.reconcile_usage();indexer.reconcile_usage();indexer.close()
        self.assertIsNone(self.result()['report'])

    def test_migration_is_reentrant_preserves_old_data_and_markers(self):
        self.job('image_search')
        with db.tx() as cur:cur.execute("INSERT INTO media_admission(resource) VALUES('queue_corrupt:discovery')")
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            cur.execute('DROP TABLE admission_audit_control,admission_audit_results')
            cur.execute('ALTER TABLE queue_admission_usage DROP INDEX idx_queue_admission_audit,DROP COLUMN audit_category')
        with maintenance.offline(test_database=True):
            before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
            migrate_admission_audit.apply();migrate_admission_audit.apply()
            after=maintenance.data_fingerprints(columns={n:r['columns'] for n,r in before.items()},order_by={n:r['order'] for n,r in before.items()})
            self.assertEqual(before,after)
        with db.tx() as cur:admission_audit_schema.verify(cur)

    def test_migration_rejects_unknown_shape_before_any_ddl(self):
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            cur.execute('DROP TABLE admission_audit_control')
            cur.execute('ALTER TABLE admission_audit_results MODIFY status VARCHAR(32) NOT NULL')
        with maintenance.offline(test_database=True),self.assertRaisesRegex(RuntimeError,'schema drift'):
            migrate_admission_audit.apply()
        with db.tx() as cur:
            cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='admission_audit_control'")
            self.assertIsNone(cur.fetchone())

    def test_schema_gate_rejects_wrong_generated_expression(self):
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            cur.execute("ALTER TABLE queue_admission_usage MODIFY audit_category VARCHAR(16) GENERATED ALWAYS AS (category) STORED")
        with db.tx() as cur,self.assertRaisesRegex(RuntimeError,'generated category differs'):
            admission_audit_schema.verify(cur)


if __name__ == '__main__':
    from background_case_capture import install
    install(AdmissionAudit)
    unittest.main(verbosity=2)

"""First admission and rollback races on an isolated, disposable MySQL schema."""
from concurrent.futures import ThreadPoolExecutor
import os
import socket
import sys
from time import monotonic, sleep
import unittest
from unittest.mock import Mock, patch

import pymysql

import check_v4_discovery_queue as fixtures
from shared import admission, db
from admission_fault_evidence import AdmissionEvidence


class AdmissionOwnerLock(AdmissionEvidence, unittest.TestCase):
    def setUp(self):
        # unittest -v emits an unterminated test name in startTest. Preserve
        # the exact first JSON record the independent runner will hash.
        sys.stderr.write('\n')
        sys.stderr.flush()
        self.enterContext(patch.dict(os.environ, XIAOBAI_DB_HOST='127.0.0.1'))
        fixtures.DiscoveryQueue.setUp(self)

    cleanup = fixtures.DiscoveryQueue.cleanup

    def wait_for(self, owner, count):
        with db.connect(autocommit=True) as monitor, monitor.cursor() as cur:
            end = monotonic() + .35
            while monotonic() < end:
                cur.execute("SELECT COUNT(*) AS waiting FROM performance_schema.metadata_locks "
                            "WHERE OBJECT_TYPE='USER LEVEL LOCK' AND LOCK_STATUS='PENDING' "
                            "AND OBJECT_NAME=" + admission._INITIAL_LOCK, ('dialogue', owner))
                if cur.fetchone()['waiting'] == count:
                    return
                sleep(.002)
        self.fail('Competitors did not reach the same first-admission lock')

    @staticmethod
    def submit(owner):
        try:
            with db.tx() as cur:
                admission.check(cur, 'dialogue', owner)
        except admission.Overloaded as error:
            return error.status
        return 200

    def test_first_holder_rolls_back_full_queue_without_deadlocking_waiters(self):
        self.enterContext(patch.dict(os.environ, XIAOBAI_QUEUE_DIALOGUE_LIMIT='1'))
        with db.tx() as cur:
            cur.execute("UPDATE queue_admission_usage SET active_count=1 "
                        "WHERE category='dialogue' AND owner_id='#00'")
        with ThreadPoolExecutor(max_workers=8) as pool:
            for count in (2, 4, 8):
                owner = db.ident()
                with self.assertRaises(admission.Overloaded) as rejected, db.tx() as cur:
                    try:
                        admission.check(cur, 'dialogue', owner)
                    except admission.Overloaded:
                        tasks = [pool.submit(self.submit, owner) for _ in range(count)]
                        self.wait_for(owner, count)
                        raise
                self.assertEqual(rejected.exception.status, 503)
                self.assertEqual([task.result(timeout=2) for task in tasks], [503] * count)
                with db.tx() as cur:
                    cur.execute(admission._PERSONAL, ('dialogue', owner))
                    self.assertIsNone(cur.fetchone())
        with db.tx() as cur:
            cur.execute("UPDATE queue_admission_usage SET active_count=0 "
                        "WHERE category='dialogue' AND owner_id='#00'")
        self.assertEqual(self.submit(owner), 200)

    def test_waiters_recheck_trigger_commit_then_only_lock_existing_counter(self):
        self.enterContext(patch.dict(os.environ, XIAOBAI_QUEUE_OWNER_LIMIT='1'))
        owner, cid, tid = db.ident(), db.ident(), db.ident()
        with ThreadPoolExecutor(max_workers=2) as pool:
            with db.tx() as cur:
                bucket = admission.check(cur, 'dialogue', owner)
                waiters = [pool.submit(self.submit, owner) for _ in range(2)]
                self.wait_for(owner, 2)
                cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,admission_bucket) "
                            "VALUES(%s,%s,%s,%s,'user','{}',%s)", (tid, cid, owner, tid, bucket))
            self.assertEqual([task.result(timeout=2) for task in waiters], [429, 429])
        with db.tx() as cur:
            with patch.object(cur, 'execute', wraps=cur.execute) as sql:
                self.assertEqual(admission._personal(cur, 'dialogue', owner)['active_count'], 1)
                sql.assert_called_once_with(admission._PERSONAL, ('dialogue', owner))
            cur.execute('EXPLAIN ' + admission._PERSONAL, ('dialogue', owner))
            plan = cur.fetchone()
            self.assertEqual((plan['key'], plan['rows']), ('uk_queue_admission_scope', 1))
            cur.execute("UPDATE turns SET status='cancelled' WHERE id=%s", (tid,))
            self.assertEqual(admission._personal(cur, 'dialogue', owner)['active_count'], 0)

    def test_cold_lock_timeout_scopes_and_disconnect(self):
        owner = db.ident()
        with db.connect() as conn, conn.cursor() as holder:
            for _ in range(2):
                self.assertIsNone(admission._personal(holder, 'dialogue', owner))
            with db.tx() as other:
                self.assertIsNone(admission._personal(other, 'generation', owner))
                self.assertIsNone(admission._personal(other, 'dialogue', db.ident()))
            self.assertEqual(self.submit(owner), 503)
            with patch.dict(os.environ, XIAOBAI_DB_READ_TIMEOUT='1'):
                self.assertEqual(self.submit(owner), 503)
            # One release proves the repeated check did not acquire a second reference.
            holder.execute('SELECT RELEASE_LOCK(' + admission._INITIAL_LOCK + ') AS released', ('dialogue', owner))
            self.assertEqual(holder.fetchone()['released'], 1)
            self.assertEqual(self.submit(owner), 200)
            self.assertIsNone(admission._personal(holder, 'dialogue', owner))
        self.assertEqual(self.submit(owner), 200)

    def test_errors_are_never_retried_or_interpreted_as_capacity(self):
        sql = Mock()
        sql.fetchone.side_effect = [None, {'acquired': None}]
        with self.assertRaises(RuntimeError):
            admission._personal(sql, 'dialogue', db.ident())
        self.assertEqual(sql.execute.call_count, 2)
        for code in (1213, 1205, 2013):
            sql = Mock()
            sql.execute.side_effect = [1, pymysql.OperationalError(code, 'controlled')]
            sql.fetchone.return_value = None
            with self.assertRaises(pymysql.OperationalError) as raised:
                admission._personal(sql, 'dialogue', db.ident())
            self.assertEqual(raised.exception.args[0], code)
            self.assertEqual(sql.execute.call_count, 2)

    def lock_error(self, code):
        owner = db.ident()
        with db.connect() as conn, conn.cursor() as cur:
            original = cur.execute
            calls = []

            def fail(sql, *args):
                if 'GET_LOCK(' not in sql:
                    return original(sql, *args)
                calls.append(sql)
                if not code:
                    return original('SELECT NULL AS acquired')
                if code == 2013:
                    # Interrupt only this test's own socket. Never terminate a server session by id.
                    conn._sock.shutdown(socket.SHUT_RDWR)
                    return original(sql, *args)
                return original("SIGNAL SQLSTATE '45000' SET MYSQL_ERRNO=%s, MESSAGE_TEXT='controlled'", (code,))

            with patch.object(cur, 'execute', fail), self.assertRaises(
                    pymysql.OperationalError if code else RuntimeError) as caught:
                admission._personal(cur, 'dialogue', owner)
            if code == 2013:
                self.assertIn(caught.exception.args[0], (2006, 2013))
            elif code:
                self.assertEqual(caught.exception.args[0], code)
            self.assertEqual(len(calls), 1)
        with db.tx() as cur:
            cur.execute(admission._PERSONAL, ('dialogue', owner))
            self.assertIsNone(cur.fetchone())
        self.assertEqual(self.submit(owner), 200)

    def test_initial_lock_null_result(self):
        self.lock_error(None)

    def test_initial_lock_deadlock_code(self):
        self.lock_error(1213)

    def test_initial_lock_wait_code(self):
        self.lock_error(1205)

    def test_initial_lock_disconnect(self):
        self.lock_error(2013)

    def test_first_provider_rollback(self):
        self.rollback_first('provider')

    def test_first_discovery_rollback(self):
        self.rollback_first('discovery_model')

    def test_first_owner_cross_category_rollback(self):
        self.rollback_first('media_owner_usage')

    def rollback_first(self, stage):
        from shared import media_queue, provider_capacity
        self.enterContext(patch.dict(os.environ, XIAOBAI_PROVIDER_IMAGE_INFLIGHT_LIMIT='0'))
        owner = db.ident()

        class Aborted(Exception):
            pass

        def check(cur, category):
            if stage == 'provider':
                self.assertEqual(provider_capacity.blocked(cur, 'image'), ('domain_inflight', 0, 0))
            elif stage == 'discovery_model':
                self.assertTrue(admission.lock_resource(cur, stage))
            else:
                job = db.ident()
                kind, domain = {'generation': ('run_generation', 'video'),
                                'image_generation': ('run_generation', 'image'),
                                'discovery': ('image_search', 'video'), 'editing': ('video_read', 'video')}[category]
                bucket = admission.check(cur, category, owner)
                cur.execute("INSERT INTO media_jobs(admission_bucket,id,conversation_id,owner_id,turn_id,run_id,"
                            "kind,generation_domain,dedupe_key,payload,queue_deadline) "
                            "VALUES(%s,%s,%s,%s,%s,'',%s,%s,%s,'{}',NOW(6)+INTERVAL 1 MINUTE)",
                            (bucket, job, job, owner, job, kind, domain, job))
                cur.execute('SELECT id,owner_id,kind,generation_domain,status,next_at,queue_deadline '
                            'FROM media_jobs WHERE id=%s', (job,))
                media_queue.enqueue(cur, cur.fetchone())

        def compete(category):
            with self.assertRaises(Aborted), db.tx() as cur:
                check(cur, category)
                raise Aborted()

        with db.connect(autocommit=True) as monitor:
            with ThreadPoolExecutor(max_workers=3) as pool:
                index = 'uk_media_owner_usage' if stage == 'media_owner_usage' else 'uk_media_admission_resource'
                with self.assertRaises(Aborted), db.tx() as cur, monitor.cursor() as admin:
                    check(cur, 'generation')
                    tasks = [pool.submit(compete, category) for category in ('image_generation', 'discovery', 'editing')]
                    end = monotonic() + 2
                    while monotonic() < end:
                        admin.execute("SELECT COUNT(*) AS waiting FROM performance_schema.data_locks WHERE OBJECT_SCHEMA=%s "
                                      "AND INDEX_NAME=%s AND LOCK_STATUS='WAITING'", (self.name, index))
                        if admin.fetchone()['waiting'] == len(tasks):
                            break
                        sleep(.005)
                    else:
                        self.fail('Expected all competing transactions to reach the same unique index')
                    raise Aborted()
                for task in tasks:
                    task.result(timeout=3)
        with db.tx() as cur:
            for table in ('media_owner_queue', 'media_owner_usage', 'media_job_queue', 'media_jobs', 'provider_attempts'):
                cur.execute('SELECT 1 FROM ' + table + ' LIMIT 1')
                self.assertIsNone(cur.fetchone())
            cur.execute("SELECT resource FROM media_admission WHERE resource IN ('provider','discovery_model')")
            self.assertFalse(cur.fetchall())

    def test_resource_resume_and_media_owner_revival(self):
        from shared import media_queue, provider_capacity
        owner = db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO media_admission(resource,is_deleted) VALUES('provider',1)")
            cur.execute('INSERT INTO media_owner_usage(owner_id,is_deleted,running_count) VALUES(%s,1,7)', (owner,))
            self.assertTrue(admission.lock_resource(cur, 'provider'))
            cur.execute("SELECT is_deleted FROM media_admission WHERE resource='provider'")
            self.assertEqual(cur.fetchone()['is_deleted'], 0)
            _, usage = media_queue._lock_owner(cur, 'generation', owner, ensure=True)
            self.assertEqual(usage['running_count'], 0)
            cur.execute('UPDATE media_owner_usage SET running_count=1 WHERE owner_id=%s', (owner,))
            with patch.object(admission, '_initial_lock', side_effect=AssertionError('hot key')):
                self.assertTrue(admission.lock_resource(cur, 'provider'))
                _, usage = media_queue._lock_owner(cur, 'editing', owner, ensure=True)
                self.assertEqual(usage['running_count'], 1)
            for sql, arg, index in (
                    ('SELECT is_deleted FROM media_admission WHERE resource=%s FOR UPDATE',
                     'provider', 'uk_media_admission_resource'),
                    ('SELECT id,running_count FROM media_owner_usage WHERE owner_id=%s AND is_deleted=0 FOR UPDATE',
                     owner, 'uk_media_owner_usage')):
                cur.execute('EXPLAIN ' + sql, (arg,))
                row = cur.fetchone()
                self.assertEqual((row['key'], row['rows']), (index, 1))

    def test_simulated_initial_lock_unavailable(self):
        from shared import media_queue, provider_capacity
        with patch.object(admission, '_initial_lock', return_value=False), db.tx() as cur:
            self.assertEqual(provider_capacity.blocked(cur, 'video'), ('admission_busy', None, None))
            self.assertFalse(admission.lock_resource(cur, 'discovery_model'))
            with self.assertRaises(admission.Overloaded):
                media_queue._lock_owner(cur, 'generation', db.ident(), ensure=True)

    def test_cold_discovery_timeout_no_intent(self):
        self.discovery_timeout('image_search', 'responses', 'discovery_model_busy')

    def test_cold_review_timeout_no_intent(self):
        self.discovery_timeout('video_read', 'video_review', 'video_review_busy')

    def discovery_timeout(self, kind, operation, code):
        from shared import discovery_models
        from shared.errors import OperationError

        job = dict(id=fixtures.DiscoveryQueue.job(self, kind), lease=db.ident())
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET status='running',lease=%s,lease_until=NOW(6)+INTERVAL 1 MINUTE,"
                        "started_at=NOW(6) WHERE id=%s", (job['lease'], job['id']))
        with db.connect() as connection, connection.cursor() as holder:
            self.assertTrue(admission._initial_lock(holder, 'media_admission', 'discovery_model'))
            with patch.dict(os.environ, XIAOBAI_DB_READ_TIMEOUT='1'), self.assertRaises(OperationError) as caught:
                discovery_models.reserve(job, operation, {'max_tokens': 8})
            self.assertEqual(caught.exception.failure.code, code)
        with db.tx() as cur:
            cur.execute("SELECT id FROM discovery_model_attempts LIMIT 1")
            self.assertIsNone(cur.fetchone())
        key, result = discovery_models.reserve(job, operation, {'max_tokens': 8})
        self.assertTrue(key)
        self.assertIsNone(result)
        discovery_models.receipt(job['id'], key, result={'ok': True})
        self.assertEqual(discovery_models.reserve(job, operation, {'max_tokens': 8}), (None, {'ok': True}))
        with db.tx() as cur:
            cur.execute("SELECT request_key FROM discovery_model_attempts WHERE job_id=%s LIMIT 2", (job['id'],))
            self.assertEqual([row['request_key'] for row in cur.fetchall()], [key])


if __name__ == '__main__':
    unittest.main()

"""Owned disposable MySQL/Redis cleanup guards; no cloud calls or global cleaner."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest
from unittest.mock import patch

import check_provider_deletion
from run_pagination_check import owned_redis
from shared import db
from v6_video_fixture_cleanup import begin_cleanup, completed_cleanup


class VideoFixtureCleanup(unittest.TestCase):
    close_database = check_provider_deletion.ProviderDeletion.close_database
    fixture = check_provider_deletion.ProviderDeletion.fixture

    def setUp(self):
        check_provider_deletion.ProviderDeletion.setUp(self)
        self.redis = owned_redis()
        self.redis.__enter__()
        self.addCleanup(self.redis.__exit__, None, None, None)
        self.job, _ = self.fixture(state='completed', running=True)
        job = self.job
        self.case = {'uid': job['owner_id'], 'cid': job['conversation_id'], 'tid': job['turn_id'],
                     'lease': job['lease'], 'username': 'real-material-' + job['owner_id'][:12]}
        self.report = {'fixture': self.case, 'run_id': 'owned-run', 'business_passed': True,
                       'jobs': [{'job_id': job['id'], 'verified': True}]}
        with db.tx() as cur:
            cur.execute('UPDATE accounts SET username=%s WHERE id=%s', (self.case['username'], self.case['uid']))
            cur.execute('UPDATE conversations SET lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR,director_turn_id=%s WHERE id=%s',
                        (self.case['lease'], self.case['tid'], self.case['cid']))
            cur.execute("UPDATE media_jobs SET status='completed',phase='done',run_id='owned-run' WHERE id=%s", (job['id'],))
            cur.execute("UPDATE turns SET status='running' WHERE id=%s", (self.case['tid'],))

    def snapshot(self):
        with db.tx() as cur:
            result = {}
            for table, query, args in (
                ('conversation', 'SELECT * FROM conversations WHERE id=%s', (self.case['cid'],)),
                ('turns', 'SELECT * FROM turns WHERE conversation_id=%s ORDER BY sequence_id', (self.case['cid'],)),
                ('providers', 'SELECT * FROM provider_attempts WHERE conversation_id=%s ORDER BY pk_id', (self.case['cid'],)),
                ('deletion', 'SELECT * FROM conversation_deletion_jobs WHERE conversation_id=%s', (self.case['cid'],))):
                cur.execute(query, args); result[table] = cur.fetchall()
            return result

    def callback(self, **changes):
        payload = {'job_id': self.job['id'], 'kind': 'run_generation', 'status': 'completed',
                   'run_id': 'owned-run', 'origin_turn_id': self.case['tid'], **changes}
        with db.tx() as cur:
            return db.enqueue(cur, self.case['cid'], 'media:' + payload['job_id'], 'media', payload)

    def test_unknown_provider_and_running_job_refuse_without_any_mutation(self):
        for phase in ('provider', 'job'):
            with self.subTest(phase=phase):
                with db.tx() as cur:
                    cur.execute('UPDATE provider_attempts SET state=%s WHERE job_id=%s', ('unknown' if phase == 'provider' else 'completed', self.job['id']))
                    cur.execute('UPDATE media_jobs SET status=%s WHERE id=%s', ('completed' if phase == 'provider' else 'running', self.job['id']))
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    begin_cleanup(self.report)
                self.assertEqual(self.snapshot(), before)

    def test_original_cancellation_is_never_rewritten_as_success(self):
        self.callback()
        for field in ('director', 'turn'):
            with self.subTest(field=field):
                with db.tx() as cur:
                    cur.execute('UPDATE conversations SET director_cancel_requested=IF(%s,NOW(6),NULL) WHERE id=%s', (field == 'director', self.case['cid']))
                    cur.execute('UPDATE turns SET cancel_requested=IF(%s,NOW(6),NULL) WHERE id=%s', (field == 'turn', self.case['tid']))
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    begin_cleanup(self.report)
                self.assertEqual(self.snapshot(), before)

    def test_replaced_lease_or_foreign_account_refuse_without_any_mutation(self):
        for field in ('lease', 'account'):
            with self.subTest(field=field):
                with db.tx() as cur:
                    cur.execute('UPDATE conversations SET lease=%s WHERE id=%s', (db.ident() if field == 'lease' else self.case['lease'], self.case['cid']))
                    cur.execute('UPDATE accounts SET username=%s WHERE id=%s', ('ordinary-user' if field == 'account' else self.case['username'], self.case['uid']))
                before = self.snapshot()
                with self.assertRaises(ValueError):
                    begin_cleanup(self.report)
                self.assertEqual(self.snapshot(), before)

    def test_unrelated_callback_is_not_cancelled_and_transaction_is_unchanged(self):
        self.callback(job_id=db.ident())
        before = self.snapshot()
        with self.assertRaisesRegex(ValueError, 'exact completed'):
            begin_cleanup(self.report)
        self.assertEqual(self.snapshot(), before)

    def test_running_original_callback_is_not_cancelled(self):
        tid = self.callback()
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='running' WHERE id=%s", (tid,))
        before = self.snapshot()
        with self.assertRaises(ValueError):
            begin_cleanup(self.report)
        self.assertEqual(self.snapshot(), before)

    def test_exact_closed_fixture_releases_only_original_turn_and_enqueues_once(self):
        callback = self.callback()
        unrelated_job, _ = self.fixture(state=None, running=True)
        with db.tx() as cur:
            cur.execute('INSERT INTO conversation_deletion_jobs(conversation_id) VALUES(%s)', (unrelated_job['conversation_id'],))
            cur.execute('SELECT * FROM conversation_deletion_jobs WHERE conversation_id=%s', (unrelated_job['conversation_id'],))
            unrelated = cur.fetchone()
        with patch('shared.conversation_deletion.process_one', side_effect=AssertionError('global cleanup invoked')):
            first = begin_cleanup(self.report)
            second = begin_cleanup(self.report)
            self.assertEqual(first['cancelled_callbacks'], 1)
            self.assertTrue(second['already_enqueued'])
            self.assertFalse(completed_cleanup(self.report), 'queued background deletion is not completion')
        result = self.snapshot()
        self.assertTrue(result['conversation'][0]['is_deleted'])
        self.assertIsNone(result['conversation'][0]['lease'])
        self.assertIsNone(result['conversation'][0]['director_turn_id'])
        statuses = {turn['id']: turn['status'] for turn in result['turns']}
        self.assertEqual(statuses, {self.case['tid']: 'completed', callback: 'cancelled'})
        self.assertEqual(len(result['deletion']), 1)
        with db.tx() as cur:
            cur.execute('SELECT * FROM conversation_deletion_jobs WHERE conversation_id=%s', (unrelated_job['conversation_id'],))
            self.assertEqual(cur.fetchone(), unrelated)
            cur.execute('SELECT is_deleted FROM accounts WHERE id=%s', (self.case['uid'],))
            self.assertEqual(cur.fetchone()['is_deleted'], 0)


    def test_existing_background_worker_finishes_only_owned_database_fixture(self):
        from shared import conversation_deletion
        begin_cleanup(self.report)
        # This loop is solely the disposable SQL test's worker simulation.
        # The actual entrypoint never calls process_one and has no global cursor.
        for _ in range(100):
            if completed_cleanup(self.report):
                break
            self.assertTrue(conversation_deletion.process_one())
        else:
            self.fail('Owned background deletion did not complete within bound')
        self.assertTrue(completed_cleanup(self.report))
        with db.tx() as cur:
            cur.execute('SELECT is_deleted FROM accounts WHERE id=%s', (self.case['uid'],))
            self.assertEqual(cur.fetchone()['is_deleted'], 1)
            cur.execute('SELECT is_deleted FROM provider_attempts WHERE job_id=%s', (self.job['id'],))
            self.assertTrue(all(row['is_deleted'] for row in cur.fetchall()))

    def test_two_connections_close_exact_fixture_once(self):
        callback = self.callback()
        barrier = Barrier(2)
        def close():
            barrier.wait(timeout=5)
            return begin_cleanup(self.report)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: close(), range(2)))
        self.assertEqual(sorted(row['already_enqueued'] for row in results), [False, True])
        result = self.snapshot()
        self.assertEqual(len(result['deletion']), 1)
        self.assertEqual(next(row['status'] for row in result['turns'] if row['id'] == callback), 'cancelled')

    def test_enqueue_failure_rolls_back_original_turn_callback_and_lease(self):
        self.callback()
        before = self.snapshot()
        with patch('shared.conversation_deletion.enqueue', side_effect=RuntimeError('owned enqueue failure')):
            with self.assertRaisesRegex(RuntimeError, 'owned enqueue'):
                begin_cleanup(self.report)
        self.assertEqual(self.snapshot(), before)


    def test_original_material_refs_release_once_and_retained_refs_wait_for_background(self):
        callback = self.callback()
        with db.tx() as cur:
            cur.execute('INSERT INTO material_version_usage(item_id,item_version,active_count,retained_count) VALUES(71,1,2,1)')
            cur.execute('INSERT INTO conversation_material_refs(conversation_id,item_id,item_version) VALUES(%s,71,1)', (self.case['cid'],))
            for tid in (self.case['tid'], callback):
                cur.execute("INSERT INTO material_task_refs(conversation_id,ref_type,task_id,item_id,item_version) VALUES(%s,'turn',%s,71,1)", (self.case['cid'], tid))
        with patch.dict(__import__('os').environ, {'XIAOBAI_LIBRARY_SYNC_ENABLED': '1'}):
            begin_cleanup(self.report)
            begin_cleanup(self.report)
        with db.tx() as cur:
            cur.execute('SELECT active_count,retained_count FROM material_version_usage WHERE item_id=71 AND item_version=1')
            self.assertEqual(cur.fetchone(), {'active_count': 0, 'retained_count': 1})
            cur.execute('SELECT active,released_at FROM material_task_refs WHERE conversation_id=%s', (self.case['cid'],))
            refs = cur.fetchall()
            self.assertEqual(len(refs), 2)
            self.assertTrue(all(row['active'] == 0 and row['released_at'] for row in refs))

    def test_actual_plans_for_all_new_reads_with_ten_thousand_history_rows(self):
        import ast
        import hashlib
        import json
        import os
        from pathlib import Path
        root = Path(__file__).resolve().parents[1]
        other = db.ident()
        with db.tx() as cur:
            for offset in range(0, 10000, 1000):
                ids = [db.ident() for _ in range(1000)]
                cur.executemany("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')", [(i, 'sql-plan-'+i) for i in ids])
                cur.executemany("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'owned scale',%s)", [(i, self.case['uid'], i) for i in ids])
                cur.executemany("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase) VALUES(%s,%s,%s,%s,'old','run_generation',%s,'{}','completed','done')", [(i, self.case['cid'], other, other, i) for i in ids])
                cur.executemany("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state) VALUES(%s,%s,'video','history',%s,'completed')", [(i, i, self.case['cid']) for i in ids])
                cur.executemany("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) VALUES(%s,%s,%s,%s,'user','{}','completed')", [(i, self.case['cid'], other, i) for i in ids])
                cur.executemany("INSERT INTO sandbox_allocation_attempts(job_id,attempt_no,allocation_token,state,expires_at) VALUES(%s,1,%s,'active',9999999999)", [(i, i) for i in ids])
            cur.execute('INSERT INTO conversation_deletion_jobs(conversation_id) VALUES(%s)', (self.case['cid'],))
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            for table in ('accounts', 'conversations', 'media_jobs', 'provider_attempts', 'turns', 'sandbox_allocation_attempts'):
                cur.execute('ANALYZE TABLE ' + table); cur.fetchall()
        def literal(node):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):return node.value
            if isinstance(node, ast.Name) and node.id == 'marks':return '%s'
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):return literal(node.left) + literal(node.right)
            raise ValueError('Unsupported SQL expression')
        plans = []
        for name in ('tests/run_real_v6_video_acceptance.py', 'tests/v6_video_fixture_cleanup.py'):
            text = (root / name).read_text()
            tree = ast.parse(text)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != 'execute' or not node.args:
                    continue
                sql = literal(node.args[0])
                if not sql.lstrip('(').startswith('SELECT '):continue
                if 'FROM accounts' in sql:params = (self.case['uid'],)
                elif 'FROM conversations' in sql:params = (self.case['uid'] if 'owner_id=%s' in sql else self.case['cid'],)
                elif 'FROM turns' in sql and 'WHERE id=%s' in sql:params = (self.case['tid'], self.case['cid'], self.case['uid'])
                elif 'FROM media_jobs' in sql:params = (self.case['cid'] if 'conversation_id=%s' in sql else self.job['id'],)
                elif 'FROM provider_attempts' in sql:params = (self.case['cid'] if 'conversation_id=%s' in sql else self.job['id'],) * (4 if 'UNION ALL' in sql else 1)
                elif 'FROM sandbox_allocation_attempts' in sql:params = (self.job['id'],)
                else:params = (self.case['cid'],)
                with db.tx() as cur:
                    cur.execute('EXPLAIN ' + sql, params); explain = cur.fetchall()
                    cur.execute('EXPLAIN ANALYZE ' + sql, params); analyze = '\n'.join(str(next(iter(row.values()))) for row in cur.fetchall())
                self.assertTrue(all(row['type'] not in ('ALL', 'index') for row in explain), (sql, explain))
                self.assertNotIn('Table scan', analyze, sql)
                self.assertNotIn('Index scan', analyze, sql)
                self.assertNotIn('Sort:', analyze, sql)
                plans.append({'path': name, 'line': node.lineno, 'sql': sql,
                              'sql_sha256': hashlib.sha256(sql.encode()).hexdigest(),
                              'file_sha256': hashlib.sha256(text.encode()).hexdigest(), 'explain': explain, 'analyze': analyze})
        self.assertEqual(len(plans), 17)
        old = "SELECT pk_id FROM provider_attempts FORCE INDEX(ix_provider_conversation_state) WHERE conversation_id=%s AND state IN ('submitting','accepted','unknown','collecting') LIMIT 1"
        with db.tx() as cur:
            cur.execute('EXPLAIN ' + old, (self.case['cid'],)); old_plan = cur.fetchall()
            cur.execute('EXPLAIN ANALYZE ' + old, (self.case['cid'],)); old_actual = cur.fetchall()
        path = Path(os.getenv('XIAOBAI_VIDEO_SQL_PLAN_OUTPUT', str(Path(os.environ['TMPDIR']) / ('video-sql-plans-' + db.ident() + '.json'))))
        with path.open('x') as stream:
            json.dump({'scope': 'owned isolated MySQL; 10000 history rows per six tables, not user capacity', 'plans': plans, 'rejected_baseline': {'sql': old, 'explain': old_plan, 'analyze': old_actual}}, stream, indent=2, default=str)
        print(json.dumps({'sql_plan_evidence': str(path), 'statements': len(plans), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}), flush=True)


if __name__ == '__main__':
    unittest.main()

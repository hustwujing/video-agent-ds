"""Real SQL proof that bounded private error evidence survives replay and rollback."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest

from check_real_machine_expansion import RealMySQL
import check_task_activity_sql as activity_sql
from shared import db, sandbox_agents


class SandboxDiagnostics(RealMySQL):
    fixture = activity_sql.ActivitySQL.fixture

    def issue(self, sequence):
        return {'sequence': sequence, 'revision': 0, 'kind': 'issue', 'issue':
                {'code': 'script_command_failed', 'exit_code': 1,
                 'stderr_tail': f'failure {sequence}; password=private-canary',
                 'stdout_tail': 'progress before failure'}}

    def state(self, job):
        with db.tx() as cur:
            cur.execute('SELECT event_cursor,last_issue FROM sandbox_agent_jobs WHERE job_id=%s', (job['id'],))
            row = cur.fetchone(); row['last_issue'] = db.decode(row['last_issue']); return row

    def test_first_and_recent_errors_survive_replay_without_public_diagnostics(self):
        job, _ = self.fixture(); events = [self.issue(i) for i in range(1, 13)]
        sandbox_agents.commit_events(job, events)
        before = self.state(job); sandbox_agents.commit_events(job, events)
        self.assertEqual(self.state(job), before)
        value = before['last_issue']
        self.assertEqual(value['issue_count'], 12)
        self.assertEqual(value['first_issue']['sequence'], 1)
        self.assertEqual([row['sequence'] for row in value['recent_issues']], list(range(5, 13)))
        self.assertNotIn('private-canary', db.encode(value))
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.issue' LIMIT 13", (job['conversation_id'],))
            rows = cur.fetchall()
        self.assertEqual(len(rows), 12)
        self.assertNotIn('stderr', db.encode(rows))
        self.assertNotIn('progress before failure', db.encode(rows))

    def test_rollback_cancel_and_lost_lease_preserve_evidence(self):
        job, _ = self.fixture()
        with self.assertRaises(ValueError): sandbox_agents.commit_events(job, [self.issue(1), self.issue(3)])
        self.assertEqual(self.state(job), {'event_cursor': 0, 'last_issue': None})
        sandbox_agents.commit_events(job, [self.issue(1)])
        before = self.state(job); self.assertEqual(before['last_issue']['issue_count'], 1)
        with db.tx() as cur: cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (job['id'],))
        sandbox_agents.commit_events(job, [self.issue(2)]); self.assertEqual(self.state(job), before)
        with db.tx() as cur: cur.execute('UPDATE media_jobs SET lease=%s WHERE id=%s', (db.ident(), job['id']))
        with self.assertRaises(db.LeaseLost): sandbox_agents.commit_events(job, [self.issue(2)])
        self.assertEqual(self.state(job), before)

    def test_concurrent_replay_is_atomic_and_diagnostic_size_is_bounded(self):
        job, _ = self.fixture(); events = [self.issue(i) for i in range(1, 13)]
        for event in events:
            event['issue'].update(stderr_tail='错' * 10000, stdout_tail='x' * 10000)
        barrier = Barrier(2)
        def run(): barrier.wait(timeout=5); sandbox_agents.commit_events(job, events)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run) for _ in range(2)]
            for future in futures: future.result(timeout=20)
        value = self.state(job)['last_issue']
        self.assertEqual(value['issue_count'], 12)
        self.assertEqual(len(value['recent_issues']), 8)
        self.assertLess(len(db.encode(value).encode()), 48 * 1024)

        escaped = [self.issue(i) for i in range(13, 25)]
        for event in escaped:
            event['issue'].update(stderr_tail='"\\\n\t' * 3000, stdout_tail='"\\\n\t' * 3000)
        sandbox_agents.commit_events(job, escaped)
        value = self.state(job)['last_issue']
        self.assertEqual(value['issue_count'], 24)
        self.assertLess(len(db.encode(value).encode()), 48 * 1024)

    def test_tool_argument_error_is_visible_without_claiming_script_execution(self):
        job, _ = self.fixture()
        event = self.issue(1)
        event['issue'] = {'code': 'script_arguments_invalid',
                          'stderr_tail': 'code is missing; private-canary'}
        sandbox_agents.commit_events(job, [event])
        sandbox_agents.commit_events(job, [event])
        self.assertEqual(self.state(job)['last_issue']['issue_count'], 1)
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.issue' LIMIT 2", (job['conversation_id'],))
            rows = cur.fetchall()
        self.assertEqual(len(rows), 1)
        public = db.decode(rows[0]['payload'])
        self.assertEqual(public['code'], 'script_arguments_invalid')
        self.assertEqual(public['phase'], 'input_validation')
        self.assertIn('尚未执行', public['message'])
        self.assertNotIn('private-canary', db.encode(public))

    def test_python_exception_is_visible_without_raw_traceback_and_survives_replay(self):
        job, _ = self.fixture()
        event = self.issue(1)
        event['issue'] = {'code': 'script_python_error', 'exception_type': 'TypeError',
                          'line': 152, 'exit_code': 1, 'stderr_tail': 'password=private-canary'}
        sandbox_agents.commit_events(job, [event])
        sandbox_agents.commit_events(job, [event])
        value = self.state(job)['last_issue']
        self.assertEqual((value['issue_count'], value['exception_type'], value['line']), (1, 'TypeError', 152))
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.issue' LIMIT 2", (job['conversation_id'],))
            rows = cur.fetchall()
        self.assertEqual(len(rows), 1)
        public = db.decode(rows[0]['payload'])
        self.assertEqual(public['message'], '脚本参数类型不匹配（第 152 行）')
        self.assertEqual(public['phase'], 'sandbox_execution')
        self.assertNotIn('private-canary', db.encode(public))
        self.assertNotIn('stderr', db.encode(public))



if __name__ == '__main__':
    from sql_case_capture import sql_evidence
    sql_evidence(SandboxDiagnostics)
    unittest.main(verbosity=2)

"""Isolated SQL checks for authoritative user text in sandbox handoffs."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest
from unittest.mock import patch

import check_real_machine_expansion as lab
from shared import db, media, sandbox_agents, task_sources, turns
from shared.errors import OperationError


class TaskSources(lab.RealMySQL):
    def fixture(self, text='Keep 原件.bin unchanged; deliver checked-inputs.zip.'):
        uid, cid, tid, lease = self.conversation(lease=True)
        self.raw_turn(uid, cid, tid, status='running')
        with db.tx() as cur:
            cur.execute('UPDATE turns SET payload=%s WHERE id=%s', (db.encode({'text': text}), tid))
        return uid, cid, tid, lease

    def submit(self, cid, tid, lease, **extra):
        with patch.dict('os.environ', {'XIAOBAI_SANDBOX_HARNESSES': 'deepseek',
                                      'XIAOBAI_SANDBOX_MODEL_DEEPSEEK': 'fixture'}):
            return media.submit(cid, lease, tid, 'agent_edit', '', {
                'title': 'source handoff', 'instruction': 'deliver checked.zip',
                'input_mode': 'none', 'result_mode': 'files',
                'expected_artifacts': ['checked.zip'], **extra})

    def spec(self, jid):
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s', (jid,))
            return db.decode(cur.fetchone()['payload'])

    def test_callback_keeps_exact_original_and_caller_cannot_replace_it(self):
        text = 'Keep 原件.bin unchanged.\nDeliver checked-inputs.zip, not a renamed file.'
        uid, cid, root, lease = self.fixture(text)
        callback = db.ident(); self.raw_turn(uid, cid, callback, status='running')
        with db.tx() as cur:
            cur.execute("UPDATE turns SET source='media',root_turn_id=%s,payload=%s WHERE id=%s",
                        (root, db.encode({'text': 'fake model summary'}), callback))
        job = self.submit(cid, callback, lease, user_request={'turn_id': root, 'text': 'forged'})
        spec = self.spec(job['job_id'])
        self.assertEqual(spec['user_request'], {'turn_id': root, 'text': text})
        self.assertEqual(spec['instruction'], 'deliver checked.zip')
        self.assertEqual(self.submit(cid, callback, lease), job)
        with db.tx() as cur:
            cur.execute("EXPLAIN SELECT id,source,JSON_EXTRACT(payload,'$.text') AS text FROM turns WHERE id=%s AND conversation_id=%s AND is_deleted=0", (root, cid))
            plan = cur.fetchone()
        self.assertEqual(plan['key'], 'uk_turn_id'); self.assertLessEqual(plan['rows'], 1)

    def test_updates_preserve_each_user_message_and_replay_without_new_revision(self):
        uid, cid, root, lease = self.fixture()
        jid = self.submit(cid, root, lease)['job_id']
        tid = db.ident(); self.raw_turn(uid, cid, tid, status='running')
        text = 'Only check the existing archive; do not create another output.'
        with db.tx() as cur:
            cur.execute('UPDATE turns SET payload=%s WHERE id=%s', (db.encode({'text': text}), tid))
        barrier = Barrier(2)
        def update():
            barrier.wait(timeout=5)
            with db.tx() as cur:
                turns.assert_running(cur, cid, tid, lease)
                return sandbox_agents.update(cur, cid, tid, jid, 'check', [],
                                             extra={'user_request': {'text': 'forged'}})
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [f.result(timeout=20) for f in [pool.submit(update), pool.submit(update)]]
        self.assertEqual(results[0], results[1]); self.assertEqual(results[0]['revision'], 1)
        with db.tx() as cur:
            cur.execute('SELECT payload FROM sandbox_agent_updates WHERE job_id=%s ORDER BY revision LIMIT 2', (jid,))
            updates = [db.decode(row['payload']) for row in cur.fetchall()]
        history = task_sources.history([self.spec(jid), *updates])
        self.assertEqual([row['turn_id'] for row in history], [root, tid])
        self.assertEqual(history[-1]['text'], text)
        self.assertEqual(task_sources.history([self.spec(jid), *updates, *updates]), history)

    def test_foreign_root_lost_lease_cancel_and_rollback_cannot_publish_sources(self):
        _, other, foreign, _ = self.fixture('other account private text')
        _, cid, tid, lease = self.fixture()
        with db.tx() as cur:
            cur.execute('UPDATE turns SET root_turn_id=%s WHERE id=%s', (foreign, tid))
        with self.assertRaises(OperationError) as caught: self.submit(cid, tid, lease)
        self.assertEqual(caught.exception.failure.code, 'sandbox_user_request_unavailable')
        with db.tx() as cur:
            cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1', (cid,))
            self.assertIsNone(cur.fetchone())
            cur.execute('UPDATE turns SET root_turn_id=%s WHERE id=%s', (tid, tid))
        with self.assertRaises(db.LeaseLost): self.submit(cid, tid, db.ident())
        jid = self.submit(cid, tid, lease)['job_id']
        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with db.tx() as cur:
                sandbox_agents.update(cur, cid, tid, jid, 'check', [])
                raise RuntimeError('rollback')
        with db.tx() as cur:
            cur.execute('SELECT revision FROM sandbox_agent_jobs WHERE job_id=%s', (jid,))
            self.assertEqual(cur.fetchone()['revision'], 0)
            self.assertEqual(media.cancel(cur, cid, jid), 'cancelled')
            self.assertEqual(sandbox_agents.update(cur, cid, tid, jid, 'check', [])['status'], 'closed')

    def test_source_budget_rejects_before_accepting_update_without_truncation(self):
        uid, cid, tid, lease = self.fixture('原' * 100000)
        jid = self.submit(cid, tid, lease)['job_id']
        for number in range(1, 4):
            new = db.ident(); self.raw_turn(uid, cid, new, status='running')
            with db.tx() as cur:
                cur.execute('UPDATE turns SET payload=%s WHERE id=%s', (db.encode({'text': str(number) * 100000}), new))
            with db.tx() as cur:
                sandbox_agents.update(cur, cid, new, jid, 'update', [])
        new = db.ident(); self.raw_turn(uid, cid, new, status='running')
        with db.tx() as cur:
            cur.execute('UPDATE turns SET payload=%s WHERE id=%s', (db.encode({'text': '\x00' * 100000}), new))
        with self.assertRaises(OperationError) as caught:
            with db.tx() as cur: sandbox_agents.update(cur, cid, new, jid, 'update', [])
        self.assertEqual(caught.exception.failure.code, 'sandbox_user_request_too_large')
        with db.tx() as cur:
            cur.execute('SELECT revision FROM sandbox_agent_jobs WHERE job_id=%s', (jid,))
            self.assertEqual(cur.fetchone()['revision'], 3)


if __name__ == '__main__':
    from request_case_capture import install
    install(TaskSources)
    unittest.main(verbosity=2)

"""Real SQL checks for the owned stage fixture's terminal teardown."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest

from check_real_machine_expansion import RealMySQL
from run_real_material_shoot import begin_cleanup, cleanup
from shared import db, conversation_deletion


class FixtureCleanup(RealMySQL):
    def complete(self, case):
        self.assertTrue(begin_cleanup(case))
        # Only this disposable database simulates the existing background worker.
        for _ in range(100):
            if not conversation_deletion.process_one():break
        return cleanup(case)

    def fixture(self):
        uid, cid, tid, lease = self.conversation(lease=True)
        self.raw_turn(uid, cid, tid)
        username = 'real-material-' + uid[:12]
        with db.tx() as cur:
            cur.execute('UPDATE accounts SET username=%s WHERE id=%s', (username, uid))
            cur.execute('UPDATE conversations SET director_turn_id=%s WHERE id=%s', (tid, cid))
        return dict(uid=uid, cid=cid, tid=tid, lease=lease, username=username)

    def callback(self, case):
        with db.tx() as cur:
            return db.enqueue(cur, case['cid'], db.ident(), 'media', {'status': 'failed'})

    def state(self, case):
        with db.tx() as cur:
            cur.execute('SELECT is_deleted,deletion_state,lease FROM conversations WHERE id=%s', (case['cid'],))
            return cur.fetchone()

    def test_callbacks_have_explicit_cancel_events_before_archive(self):
        case = self.fixture(); ids = [self.callback(case), self.callback(case)]
        self.assertTrue(self.complete(case))
        with db.tx() as cur:
            cur.execute('SELECT status,is_deleted FROM turns WHERE id IN %s LIMIT 2', (tuple(ids),))
            self.assertEqual(list(cur.fetchall()), [{'status': 'cancelled', 'is_deleted': 1}] * 2)
            cur.execute("SELECT turn_id FROM conversation_events WHERE conversation_id=%s AND kind='turn.cancelled' LIMIT 3", (case['cid'],))
            self.assertEqual({r['turn_id'] for r in cur.fetchall()}, set(ids))
            cur.execute('SELECT queued_turns,running_turns FROM conversation_activity_state WHERE conversation_id=%s', (case['cid'],))
            self.assertEqual(cur.fetchone(), {'queued_turns': 0, 'running_turns': 0})
        self.assertTrue(self.complete(case))

    def test_cleanup_preserves_running_turns_user_queue_and_cleanup_phase(self):
        for blocker in ('running', 'user', 'cleanup'):
            case = self.fixture(); callback = self.callback(case)
            with db.tx() as cur:
                if blocker == 'running': cur.execute("UPDATE turns SET status='running' WHERE id=%s", (case['tid'],))
                elif blocker == 'user': db.enqueue(cur, case['cid'], db.ident(), 'user', {'text': 'keep this request'})
            if blocker == 'cleanup': self.raw_job(case['uid'], case['cid'], case['tid'], status='completed', phase='cleanup')
            self.assertFalse(begin_cleanup(case), blocker)
            self.assertEqual(self.state(case)['is_deleted'], 0)
            with db.tx() as cur:
                cur.execute('SELECT status,is_deleted FROM turns WHERE id=%s', (callback,))
                self.assertEqual(cur.fetchone(), {'status': 'queued', 'is_deleted': 0})

    def test_unresolved_archived_requests_and_foreign_lease_preserve_fixture(self):
        for blocker in ('accepted', 'unknown', 'submitting', 'model_started', 'model_unknown', 'lease', 'owner', 'expired'):
            case = self.fixture(); self.callback(case)
            if blocker in {'accepted', 'unknown', 'submitting'}:
                jid = self.raw_job(case['uid'], case['cid'], case['tid'], status='failed', phase='done')
                with db.tx() as cur:
                    cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,is_deleted) VALUES(%s,%s,'video','fixture',%s,%s,1)",
                                (jid, db.ident(), case['cid'], blocker))
            elif blocker.startswith('model_'):
                jid = self.raw_job(case['uid'], case['cid'], case['tid'], status='failed', phase='done')
                with db.tx() as cur:
                    cur.execute("INSERT INTO discovery_model_attempts(conversation_id,job_id,call_key,request_key,kind,state,output_budget,is_deleted) "
                                "VALUES(%s,%s,%s,%s,'video_review',%s,256,1)",
                                (case['cid'], jid, db.ident(), db.ident(), blocker.removeprefix('model_')))
            elif blocker == 'lease':
                with db.tx() as cur: cur.execute('UPDATE conversations SET lease=%s WHERE id=%s', (db.ident(), case['cid']))
            elif blocker == 'expired':
                with db.tx() as cur: cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (case['cid'],))
            else: case['uid'] = db.ident()
            before = self.state(case)
            self.assertFalse(begin_cleanup(case), blocker)
            self.assertEqual(self.state(case), before)

    def test_independent_cleanup_attempts_retire_each_callback_once(self):
        case = self.fixture(); callback = self.callback(case); barrier = Barrier(2)
        def run(): barrier.wait(timeout=5); return begin_cleanup(case)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run) for _ in range(2)]
            for future in futures: future.result(timeout=20)
        self.assertTrue(self.complete(case))
        with db.tx() as cur:
            cur.execute("SELECT kind FROM conversation_events WHERE conversation_id=%s AND turn_id=%s AND kind='turn.cancelled' LIMIT 2", (case['cid'], callback))
            self.assertEqual(len(cur.fetchall()), 1)


if __name__ == '__main__':
    from sql_case_capture import sql_evidence
    sql_evidence(FixtureCleanup)
    unittest.main(verbosity=2)

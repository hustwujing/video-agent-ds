"""Cancellation tool replies against owned SQL authority; no paid calls."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
from threading import Barrier
import unittest

import check_real_machine_expansion as lab
from shared import db, media
from shared.errors import Cancelled
from shared.settings import DATA
from tools import Tools


class CancelResultContract(lab.RealMySQL):
    def fixture(self, *, kind='video_read', claim=True):
        uid, cid, tid, lease = self.conversation(lease=True)
        self.raw_turn(uid, cid, tid, status='running')
        jid = self.raw_job(uid, cid, tid, kind=kind)
        self.addCleanup(self.cleanup_job, cid, jid)
        if claim:
            job = media.claim('editing', admission=True)
            self.assertEqual(job['id'], jid)
        else:
            job = {'id': jid, 'conversation_id': cid}
        folder = tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='cancel-reply-')
        self.addCleanup(folder.cleanup)
        context = Tools({'id': cid, 'lease': lease}, {'id': tid}, Path(folder.name), store=object())
        return context, job

    def cleanup_job(self, cid, jid):
        with db.tx() as cur:
            media.cancel(cur, cid, jid)
            cur.execute('SELECT * FROM media_jobs WHERE id=%s', (jid,))
            row = cur.fetchone()
        if row['status'] == 'running':
            media.finish(row, result={'ok': True}, clean=True)

    def state(self, job):
        with db.tx() as cur:
            cur.execute('SELECT status,cancel_requested,lease FROM media_jobs WHERE id=%s', (job['id'],))
            row = cur.fetchone()
            cur.execute("SELECT kind FROM conversation_events WHERE conversation_id=%s "
                        "AND ref_id=%s AND kind IN ('job.cancel_requested','job.cancelled') ORDER BY seq LIMIT 4",
                        (job['conversation_id'], job['id']))
            row['events'] = [event['kind'] for event in cur.fetchall()]
            cur.execute("SELECT running_count FROM media_queue_usage WHERE category='editing'")
            row['running_count'] = cur.fetchone()['running_count']
        return row

    def assert_pending(self, result):
        self.assertEqual(result['status'], 'cancelling')
        self.assertIn('尚未结束', result['message'])
        self.assertIn('可能仍在执行', result['guidance'])
        self.assertIn('费用', result['guidance'])
        self.assertIn('终态通知', result['guidance'])
        self.assertLess(len(db.encode(result).encode()), 1400)

    def test_running_cancellation_returns_pending_until_worker_settles(self):
        for kind, tool in (('video_read', 'cancel_job'), ('agent_edit', 'cancel_sandbox_task')):
            with self.subTest(kind=kind):
                context, job = self.fixture(kind=kind)
                self.assert_pending(context.call(tool, {'job_id': job['id']}))
                pending = self.state(job)
                self.assertEqual((pending['status'], pending['lease'], pending['running_count']),
                                 ('running', job['lease'], 1))
                self.assertIsNotNone(pending['cancel_requested'])
                self.assertEqual(media.finish(job, result={'ok': True}, clean=True), 'cancelled')
                ended = context.call(tool, {'job_id': job['id']})
                self.assertEqual((ended['status'], ended['message']), ('cancelled', '任务已取消'))
                self.assertEqual(self.state(job)['running_count'], 0)

    def test_two_connections_repeat_cancel_once_and_hold_quota(self):
        context, job = self.fixture()
        second = Tools(context.conversation, {'id': context.turn}, context.root, store=object())
        barrier = Barrier(2)
        def cancel(worker):
            barrier.wait(timeout=5)
            return worker.call('cancel_job', {'job_id': job['id']})
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(cancel, worker) for worker in (context, second)]
            for future in futures:
                self.assert_pending(future.result(timeout=15))
        pending = self.state(job)
        self.assertEqual(pending['events'], ['job.cancel_requested'])
        self.assertEqual(pending['running_count'], 1)
        self.assertEqual(media.finish(job, result={'ok': True}, clean=True), 'cancelled')
        self.assertEqual(self.state(job)['running_count'], 0)

    def test_queued_cancel_is_terminal_and_repeat_keeps_one_event(self):
        context, job = self.fixture(claim=False)
        first = context.call('cancel_job', {'job_id': job['id']})
        self.assertEqual(first['status'], 'cancelled')
        self.assertEqual(first['message'], '任务已取消')
        self.assertIn('不证明', first['guidance'])
        self.assertEqual(context.call('cancel_job', {'job_id': job['id']}), first)
        state = self.state(job)
        self.assertEqual(state['status'], 'cancelled')
        self.assertEqual(state['events'], ['job.cancelled'])
        self.assertEqual(state['running_count'], 0)

    def test_completed_failed_missing_and_foreign_jobs_keep_truth(self):
        for failed in (False, True):
            context, job = self.fixture()
            status = media.finish(job, result={'ok': not failed}, failed=failed, clean=True)
            result = context.call('cancel_job', {'job_id': job['id']})
            self.assertEqual(result['status'], status)
            self.assertIn('未改变原结果', result['guidance'])
            self.assertIsNone(self.state(job)['cancel_requested'])
        stranger, foreign = self.fixture(claim=False)
        for jid in (foreign['id'], db.ident()):
            result = context.call('cancel_job', {'job_id': jid})
            self.assertEqual((result['status'], result['message']), ('closed', '没有可取消的任务'))
        self.assertIsNone(self.state(foreign)['cancel_requested'])
        stranger.call('cancel_job', {'job_id': foreign['id']})

    def test_expired_director_lease_and_cancelled_turn_cannot_request_cancel(self):
        for expired in (False, True):
            context, job = self.fixture(claim=False)
            with db.tx() as cur:
                if expired:
                    cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',
                                (context.cid,))
                else:
                    cur.execute('UPDATE turns SET cancel_requested=NOW(6) WHERE id=%s', (context.turn,))
            with self.assertRaises(db.LeaseLost if expired else Cancelled):
                context.call('cancel_job', {'job_id': job['id']})
            self.assertIsNone(self.state(job)['cancel_requested'])
            self.assertEqual(self.state(job)['events'], [])


if __name__ == '__main__':
    unittest.main(verbosity=2)

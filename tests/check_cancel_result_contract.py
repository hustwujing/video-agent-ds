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
from scripts.real_machine_hooks import DirectToolEvidence


class CancelResultContract(lab.PriorityQueueCases):
    def setUp(self):
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName,{'execution_id':db.ident()}))
        self.owned = {}
        self.requests = []

    def request(self, context, op, arguments):
        def invoke():
            self.requests.append((context.cid,arguments['job_id']))
            return context.call(op,arguments)

        def classify(error):
            if isinstance(error,Cancelled):
                return dict(error_code='turn_cancelled',error_phase='cancellation',reason='turn_cancelled')
            if isinstance(error,db.LeaseLost):
                return dict(error_code='lease_lost',error_phase='ownership',reason='lease_lost')
            return {}

        return self.trace.call(op, invoke, lambda reply:dict(result_category=reply['status'],
            result_count=int(reply['status']!='closed')),failure=classify,injection_point=self._testMethodName)

    def settle(self, job, **options):
        return self.trace.call('media.finish',lambda: media.finish(job,**options),
            lambda status:dict(result_category='settled_'+status,result_count=1),
            injection_point=self._testMethodName)

    def tearDown(self):
        counts = {
            'test_running_cancellation_returns_pending_until_worker_settles':(2,2,2,2),
            'test_two_connections_repeat_cancel_once_and_hold_quota':(2,0,1,1),
            'test_queued_cancel_is_terminal_and_repeat_keeps_one_event':(2,0,0,1),
            'test_completed_failed_missing_and_foreign_jobs_keep_truth':(5,0,2,1),
            'test_expired_director_lease_and_cancelled_turn_cannot_request_cancel':(2,0,0,0),
        }
        normal,sandbox,finished,cancelled = counts[self._testMethodName]

        def route():
            names = [row['name'] for row in self.trace.calls]
            self.assertCountEqual(names,['cancel_job']*normal+['cancel_sandbox_task']*sandbox+
                                  ['media.finish']*finished)
            self.assertEqual(len(self.requests),normal+sandbox)
            return dict(result_count=len(names),expected_count=normal+sandbox+finished)

        def identity():
            matched = 0
            with db.tx() as cur:
                for jid,(cid,tid) in self.owned.items():
                    cur.execute('SELECT conversation_id,turn_id FROM media_jobs WHERE id=%s LIMIT 1',(jid,))
                    row = cur.fetchone()
                    self.assertEqual((row['conversation_id'],row['turn_id']),(cid,tid))
                    self.assertIn((cid,jid),self.requests)
                    matched += 1
            self.assertGreater(matched,0)
            return dict(matched_count=matched)

        def unique():
            terminal = 0
            for jid,(cid,_) in self.owned.items():
                row = self.state({'conversation_id':cid,'id':jid})
                self.assertEqual(len(row['events']),len(set(row['events'])))
                self.assertEqual(row['running_count'],0)
                if row['status']=='cancelled':
                    terminal += 1
                    self.assertIn('job.cancelled',row['events'])
                else:
                    self.assertEqual(row['events'],[])
            self.assertEqual(terminal,cancelled)
            return dict(result_count=terminal,expected_count=cancelled)

        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('original_identity_preserved',identity)
        self.trace.assertion('no_duplicate_side_effects',unique)

    def fixture(self, *, kind='video_read', claim=True):
        uid, cid, tid, lease = self.conversation(lease=True)
        self.raw_turn(uid, cid, tid, status='running')
        jid = self.raw_job(uid, cid, tid, kind=kind)
        self.owned[jid] = (cid,tid)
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
            cur.execute("SELECT SUM(running_count) AS running_count FROM media_queue_usage WHERE category='editing'")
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
                self.assert_pending(self.request(context, tool, {'job_id': job['id']}))
                pending = self.state(job)
                self.assertEqual((pending['status'], pending['lease'], pending['running_count']),
                                 ('running', job['lease'], 1))
                self.assertIsNotNone(pending['cancel_requested'])
                self.assertEqual(self.settle(job, result={'ok': True}, clean=True), 'cancelled')
                ended = self.request(context, tool, {'job_id': job['id']})
                self.assertEqual((ended['status'], ended['message']), ('cancelled', '任务已取消'))
                self.assertEqual(self.state(job)['running_count'], 0)

    def test_two_connections_repeat_cancel_once_and_hold_quota(self):
        context, job = self.fixture()
        second = Tools(context.conversation, {'id': context.turn}, context.root, store=object())
        barrier = Barrier(2)
        def cancel(worker):
            barrier.wait(timeout=5)
            return self.request(worker, 'cancel_job', {'job_id': job['id']})
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(cancel, worker) for worker in (context, second)]
            for future in futures:
                self.assert_pending(future.result(timeout=15))
        pending = self.state(job)
        self.assertEqual(pending['events'], ['job.cancel_requested'])
        self.assertEqual(pending['running_count'], 1)
        self.assertEqual(self.settle(job, result={'ok': True}, clean=True), 'cancelled')
        self.assertEqual(self.state(job)['running_count'], 0)

    def test_queued_cancel_is_terminal_and_repeat_keeps_one_event(self):
        context, job = self.fixture(claim=False)
        first = self.request(context, 'cancel_job', {'job_id': job['id']})
        self.assertEqual(first['status'], 'cancelled')
        self.assertEqual(first['message'], '任务已取消')
        self.assertIn('不证明', first['guidance'])
        self.assertEqual(self.request(context, 'cancel_job', {'job_id': job['id']}), first)
        state = self.state(job)
        self.assertEqual(state['status'], 'cancelled')
        self.assertEqual(state['events'], ['job.cancelled'])
        self.assertEqual(state['running_count'], 0)

    def test_completed_failed_missing_and_foreign_jobs_keep_truth(self):
        for failed in (False, True):
            context, job = self.fixture()
            status = self.settle(job, result={'ok': not failed}, failed=failed, clean=True)
            result = self.request(context, 'cancel_job', {'job_id': job['id']})
            self.assertEqual(result['status'], status)
            self.assertIn('未改变原结果', result['guidance'])
            self.assertIsNone(self.state(job)['cancel_requested'])
        stranger, foreign = self.fixture(claim=False)
        for jid in (foreign['id'], db.ident()):
            result = self.request(context, 'cancel_job', {'job_id': jid})
            self.assertEqual((result['status'], result['message']), ('closed', '没有可取消的任务'))
        self.assertIsNone(self.state(foreign)['cancel_requested'])
        self.request(stranger, 'cancel_job', {'job_id': foreign['id']})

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
                self.request(context, 'cancel_job', {'job_id': job['id']})
            self.assertIsNone(self.state(job)['cancel_requested'])
            self.assertEqual(self.state(job)['events'], [])


if __name__ == '__main__':
    unittest.main(verbosity=2)

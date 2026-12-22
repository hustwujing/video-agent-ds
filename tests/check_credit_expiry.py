"""Real MySQL and synthetic jobs on private, disposable schemas only."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import copy_context
from pathlib import Path
import sys
from threading import Barrier, Event
from unittest.mock import patch
import unittest

from pymysql.cursors import DictCursor
from pymysql.err import OperationalError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import check_direct_admission as sales
import check_priority_dispatch as priority
from credit_case_evidence import CreditEvidence
from sql_case_capture import FaultLog
import check_direct_execution as executions
from shared import credit_expiry as expiry, credit_ledger as ledger, db, direct_execution as host, media, telemetry
from shared.direct_media import Result


@contextmanager
def future_tick():
    # Move time on the disposable connections only. Never mutate the immutable
    # quote, ledger deadline or any MySQL global to make the batch expire.
    transaction = db.tx

    @contextmanager
    def future():
        with transaction() as cur:
            cur.execute('SET SESSION timestamp=UNIX_TIMESTAMP()+180')
            yield cur

    with patch.object(db, 'tx', future):
        yield


class Expiry(CreditEvidence, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        priority.PriorityDispatch.setUpClass.__func__(cls)
        cls.redis_url = cls.url

    restore_environment = classmethod(priority.PriorityDispatch.restore_environment.__func__)

    def setUp(self):
        sys.stderr.write('\n')
        sys.stderr.flush()
        sales.Admission.setUp(self)

    close_database = sales.Admission.close_database
    start = sales.Admission.start
    offer = sales.Admission.offer
    approve = sales.Admission.approve
    submit = sales.Admission.submit
    released = sales.Admission.released

    def enqueue(self, count=2):
        self.start(count=count, units=2_000_000 if count > 10 else 100_000)
        self.approve()
        return self.submit()['job_id']

    def expire_batch(self, job, **kwargs):
        # Attach only the injection point. The error fields must come from
        # the real job publication, not from the test's expected result.
        self.failed_job = job
        self.assertIsNone(self.captured_faults)
        selector = self._testMethodName
        faults = self.captured_faults = FaultLog(selector, telemetry.context.get().get('execution_id'))
        telemetry.configure()
        telemetry.log.addHandler(faults)
        try:
            with telemetry.bind(injection_point=selector):
                return expiry.run_once(**kwargs)
        finally:
            telemetry.log.removeHandler(faults)
            faults.close()

    def test_queued_batch_all_or_nothing_and_cannot_start(self):
        job = self.enqueue()
        self.assertEqual(expiry.run_once()['released'], 0)
        with future_tick():
            with self.assertRaises(InterruptedError), patch.object(media, 'publish', side_effect=InterruptedError):
                expiry.run_once()
            with db.tx() as cur:
                self.assertEqual(ledger.balance(cur, self.uid)['frozen_units'], 20_000)
                cur.execute('SELECT status FROM media_jobs WHERE id=%s', (job,))
                self.assertEqual(cur.fetchone()['status'], 'queued')
            result = self.expire_batch(job, limit=1)
            self.assertEqual(result['released'], 2, result)
            self.assertEqual(expiry.run_once(after=result['next_cursor'])['released'], 0)
            self.assertIsNone(media.claim('image_generation'))
        self.released(job, 'failed')
        with db.tx() as cur:
            self.assertEqual(media.cancel(cur, self.cid, job), 'failed')
            cur.execute("SELECT kind FROM conversation_events WHERE ref_id=%s AND kind='job.failed' LIMIT 2", (job,))
            self.assertEqual(len(cur.fetchall()), 1)
            cur.execute("SELECT state,is_deleted FROM media_job_queue WHERE job_id=%s", (job,))
            self.assertEqual(cur.fetchone(), dict(state='done', is_deleted=1))
            rows = ledger.history(cur, self.uid)['items']
            self.assertEqual([r['reason'] for r in rows if r['kind']=='release'], ['expired']*2)

    def test_queued_concurrent_cancellation(self):
        cancelled = self.enqueue()
        owner, conversation = self.uid, self.cid
        expired = self.enqueue()
        discovered, publishing, cancelling = Event(), Event(), Event()
        process, close = expiry._process, media.expire_queued

        def observed(cur, row, batches):
            self.assertEqual(row['owner_id'], owner)
            discovered.set()
            return process(cur, row, batches)

        def closing(cur, job, **kwargs):
            self.assertEqual(job['id'], expired)
            close(cur, job, **kwargs)
            publishing.set()
            self.assertTrue(cancelling.wait(timeout=3))

        def cancel():
            self.assertTrue(publishing.wait(timeout=3))
            with db.tx() as cur:
                cancelling.set()
                return media.cancel(cur, self.cid, expired)

        with future_tick(), ThreadPoolExecutor(1) as pool:
            # Cancellation holds the job lock. The scan still sees the
            # committed freeze and must re-read it after cancellation commits.
            with patch.object(expiry, '_process', observed):
                with db.tx() as cur:
                    self.assertEqual(media.cancel(cur, conversation, cancelled), 'cancelled')
                    scan = pool.submit(copy_context().run, expiry.run_once, limit=1)
                    self.assertTrue(discovered.wait(timeout=3))
                result = scan.result(timeout=5)
                self.assertEqual((result['released'], result['skipped'], result['failures']), (0, 1, []))

            # Reverse the lock order on an independent batch. Only this one
            # must publish credit_hold_expired, exactly once for both items.
            with patch.object(media, 'expire_queued', closing):
                late = pool.submit(copy_context().run, cancel)
                result = self.expire_batch(expired)
                self.assertEqual(late.result(timeout=5), 'failed')
                self.assertEqual((result['released'], result['failures']), (2, []))
            self.assertEqual(expiry.run_once()['released'], 0)
        with db.tx() as cur:
            for uid, job, status, reason in (
                    (owner, cancelled, 'cancelled', 'cancelled_before_send'),
                    (self.uid, expired, 'failed', 'expired')):
                balance = ledger.balance(cur, uid)
                self.assertEqual((balance['available_units'], balance['frozen_units']), (100_000, 0))
                cur.execute('SELECT status FROM media_jobs WHERE id=%s', (job,))
                self.assertEqual(cur.fetchone()['status'], status)
                history = ledger.history(cur, uid)['items']
                self.assertEqual([r['reason'] for r in history if r['kind']=='release'], [reason]*2)
                cur.execute('SELECT job_id FROM provider_attempts WHERE job_id=%s LIMIT 1', (job,))
                self.assertIsNone(cur.fetchone())

    def test_partial_deadline_mismatch_stays_queued_and_cannot_release_one_item(self):
        job = self.enqueue(3)
        with future_tick(), patch.object(media.media_queue, 'cancel_queued', side_effect=RuntimeError('projection')):
            result = expiry.run_once()
        self.assertEqual([code for _, code in result['failures']], ['credit_queue_conflict'])
        with db.tx() as cur:
            cur.execute("UPDATE credit_order_items SET deadline_us=deadline_us+1000000000 "
                        "WHERE owner_id=%s AND target='target2'", (self.uid,))
        with future_tick():
            result = expiry.run_once()
        self.assertEqual(result['released'], 0)
        self.assertEqual(len(result['failures']), 1)
        with db.tx() as cur:
            self.assertEqual(ledger.balance(cur, self.uid)['frozen_units'], 30_000)
            cur.execute("SELECT status FROM media_jobs WHERE id=%s", (job,))
            self.assertEqual(cur.fetchone()['status'], 'queued')

    def test_running_mixed_batch_preserves_delivery_and_releases_pending(self):
        jid = self.enqueue()
        job = media.claim('image_generation')
        self.assertEqual(job['id'], jid)
        first, second = [self.sale.batch.execution(target, approval_id=self.aid, job_id=jid,
                          order_key='direct.'+self.aid, lease=job['lease']) for target in self.sale.batch.targets]
        with db.tx() as cur:
            executions.prepare(cur, first)
            host.observe(cur, first, Result('succeeded'), result_ref='delivered')
            self.assertTrue(host.settle(cur, first, evidence='published',
                            deliver=host.Delivery('delivered','b'*64,1)).can_publish)
            executions.prepare(cur, second)
        with future_tick():
            result = expiry.run_once()
        self.assertEqual(result['released'], 1, result)
        with db.tx() as cur:
            account = ledger.balance(cur, self.uid)
            self.assertEqual((account['available_units'], account['frozen_units']), (90_000, 0))
            cur.execute('SELECT state FROM provider_attempts WHERE job_id=%s ORDER BY item_id LIMIT 3', (jid,))
            self.assertEqual([r['state'] for r in cur.fetchall()], ['completed', 'submitting'])
            cur.execute('SELECT status,lease FROM media_jobs WHERE id=%s', (jid,))
            self.assertEqual(cur.fetchone(), dict(status='running', lease=job['lease']))

    def test_large_queued_batch_one_transaction(self):
        job = self.enqueue(100)
        calls = []
        execute = DictCursor.execute

        def count(cur, sql, *args, **kwargs):
            calls.append(str(sql))
            return execute(cur, sql, *args, **kwargs)

        with future_tick(), patch.object(DictCursor, 'execute', count):
            result = self.expire_batch(job, limit=100, budget_seconds=5)
        self.assertEqual(result['released'], 100, result)
        self.assertEqual(result['failures'], [])
        with db.tx() as cur:
            balance = ledger.balance(cur, self.uid)
            self.assertEqual((balance['available_units'], balance['frozen_units']), (2_000_000, 0))
            cur.execute('SELECT status FROM media_jobs WHERE id=%s', (job,))
            self.assertEqual(cur.fetchone()['status'], 'failed')
            cur.execute('SELECT job_id FROM provider_attempts WHERE job_id=%s LIMIT 1', (job,))
            self.assertIsNone(cur.fetchone())
        self.assertEqual(sum('innodb_lock_wait_timeout' in q for q in calls), 1)
        self.assertLess(len(calls), 100)
        print('PASS SQL queued 100 targets', len(calls))

    def test_takeover_and_late_success_charge_nothing(self):
        with db.tx() as cur:
            e = executions.setup(cur, 'image')
            original = executions.prepare(cur, e)
            current = executions.takeover(cur, e)
            self.assertEqual(executions.prepare(cur, current).state, 'unknown')
            executions.expire(cur, e)
        gate = Barrier(3, timeout=5)

        def sweep(_):
            gate.wait()
            return expiry.run_once()

        with ThreadPoolExecutor(3) as pool:
            results = list(pool.map(sweep, range(3)))
        self.assertEqual(sum(r['released'] for r in results), 1)
        self.assertFalse(any(r['failures'] for r in results), results)
        with db.tx() as cur:
            attempt = executions.prepare(cur, current)
            self.assertFalse(attempt.fresh)
            self.assertEqual((attempt.state, attempt.submission_trace), ('unknown', original.submission_trace))
            self.assertTrue(attempt.settlement_due)
            self.assertEqual(len(host.pending_costs(cur, 'private')), 1)
            host.observe(cur, e, Result('succeeded'), result_ref='retained')
            receipt = host.settle(cur, current, evidence='late', deliver=host.Delivery('retained', 'b'*64, 1))
            self.assertFalse(receipt.can_publish)
            self.assertEqual(ledger.balance(cur, e.owner_id)['available_units'], 50_000)
            self.assertEqual([r['kind'] for r in ledger.history(cur, e.owner_id)['items']],
                             ['release', 'freeze', 'grant'])

    def test_earlier_delivery_decision_wins_lock_race(self):
        with db.tx() as cur:
            e = executions.setup(cur, 'image')
            executions.prepare(cur, e)
            host.observe(cur, e, Result('succeeded'), result_ref='delivery')
        discovered = Event()
        process = expiry._process

        def observed(cur, row, seen_batches):
            discovered.set()
            return process(cur, row, seen_batches)

        def sweep():
            with future_tick(), patch.object(expiry, '_process', observed):
                return expiry.run_once()

        with ThreadPoolExecutor(1) as pool:
            with db.tx() as cur:
                receipt = host.settle(cur, e, evidence='publish', deliver=host.Delivery('delivery', 'd'*64, 1))
                self.assertTrue(receipt.can_publish)
                pending = pool.submit(sweep)
                self.assertTrue(discovered.wait(timeout=3))
            result = pending.result(timeout=5)
        self.assertEqual((result['released'], result['skipped'], result['failures']), (0, 1, []))
        with db.tx() as cur:
            self.assertEqual(ledger.balance(cur, e.owner_id)['available_units'], 40_000)

    def test_orphan_or_conflicting_delivery_does_not_starve_terminal_or_archived_jobs(self):
        with db.tx() as cur:
            e = executions.setup(cur, 'image')
            executions.prepare(cur, e)
            executions.expire(cur, e)
            cur.execute("""UPDATE direct_execution_bindings SET result_ref='pending',delivery_digest=%s,
                           delivery_evidence='conflict' WHERE job_id=%s""", ('d'*64, e.job_id))
            archived = executions.setup(cur, 'image')
            executions.expire(cur, archived)
            cur.execute("UPDATE media_jobs SET status='failed',is_deleted=1 WHERE id=%s", (archived.job_id,))
            cur.execute('UPDATE conversations SET is_deleted=1 WHERE id=%s', (archived.conversation_id,))
        page = expiry.run_once(limit=1)
        self.assertEqual(page['page_items'], 1)
        self.assertGreater(page['page_units'], 0)
        self.assertGreaterEqual(page['page_max_overdue_seconds'], 0)
        self.assertEqual(page['failures'][0][1], 'credit_conflict')
        next_page = expiry.run_once(limit=1, after=page['next_cursor'])
        self.assertEqual(next_page['released'], 1)
        self.assertEqual(page['next_cursor'][2], next_page['next_cursor'][2])
        with db.tx() as cur:
            fresh = executions.setup(cur, 'image')
            deadline = ledger._clock(cur)
            self.assertGreater(deadline, page['next_cursor'][2])
            cur.execute('UPDATE credit_order_items SET deadline_us=%s WHERE owner_id=%s',
                        (deadline, fresh.owner_id))
        tail = expiry.run_once(after=next_page['next_cursor'])
        self.assertTrue(tail['complete'])
        self.assertEqual(tail['released'], 0)
        retry = expiry.run_once()
        self.assertEqual(retry['failures'], page['failures'])
        self.assertEqual(retry['released'], 1)
        with db.tx() as cur:
            self.assertEqual(ledger.balance(cur, e.owner_id)['frozen_units'], 10_000)
            self.assertEqual(ledger.balance(cur, archived.owner_id)['frozen_units'], 0)
            cur.execute('DELETE FROM direct_execution_bindings WHERE job_id=%s', (e.job_id,))
        self.assertEqual(expiry.run_once()['failures'][0][1], 'credit_conflict')

    def test_disconnect_before_and_after_commit(self):
        with db.tx() as cur:
            e = executions.setup(cur)
            executions.expire(cur, e)
        original = ledger.resolve

        def interrupt(*args, **kw):
            self.assertTrue(original(*args, **kw).posted)
            raise OperationalError(2013, 'synthetic disconnect')

        with patch.object(ledger, 'resolve', interrupt), self.assertRaises(OperationalError):
            expiry.run_once()
        with db.tx() as cur:
            self.assertEqual(ledger.balance(cur, e.owner_id)['frozen_units'], 40_000)
        transaction = db.tx
        commits = 0

        @contextmanager
        def lost_ack():
            nonlocal commits
            with transaction() as cur:
                yield cur
            commits += 1
            if commits == 2:  # advisory page, then actual posting
                raise OperationalError(2013, 'lost ack')

        with patch.object(db, 'tx', lost_ack), self.assertRaises(OperationalError):
            expiry.run_once()
        self.assertEqual(expiry.run_once()['released'], 0)
        with db.tx() as cur:
            self.assertEqual(ledger.balance(cur, e.owner_id)['version'], 3)

    def test_indexed_scan_time_budget_and_contended_parent(self):
        with db.tx() as cur:
            first = executions.setup(cur)
            second = executions.setup(cur)
            executions.expire(cur, first)
            executions.expire(cur, second)
            cur.execute("""INSERT INTO credit_order_items
                         (owner_id,order_key,target,media,quantity,reference_images,unit_weight,reference_weight,
                          minimum,amount_units,deadline_us)
                         WITH RECURSIVE digits(n) AS (SELECT 0 UNION ALL SELECT n+1 FROM digits WHERE n<99)
                         SELECT %s,'future',CONCAT(a.n,'-',b.n),'video',1,0,1,0,0,10000,9223372036854775807
                         FROM digits a CROSS JOIN digits b""", (db.ident(),))
        with db.tx() as cur:
            cur.execute('ANALYZE TABLE credit_order_items')
            execute = cur.execute

            def explain(sql, args):
                execute('EXPLAIN ANALYZE ' + sql, args)
                plan = cur.fetchone()['EXPLAIN']
                self.assertIn('idx_credit_expiry', plan)
                self.assertNotIn('Sort:', plan)
                self.assertIn('rows=2 loops=1', plan)
                return execute(sql, args)

            with patch.object(cur, 'execute', explain):
                rows = ledger.expired(cur, limit=20)
                self.assertEqual(len(rows), 2)
        for kwargs in [dict(limit=101), dict(budget_seconds=True), dict(budget_seconds=0),
                       dict(after=(1, -1)), dict(budget_seconds=float('nan'))]:
            with self.assertRaises(ValueError):
                expiry.run_once(**kwargs)
        with patch.object(expiry, 'time') as clock:
            clock.monotonic.side_effect = [0, 3]
            partial = expiry.run_once()
            self.assertFalse(partial['complete'])
            self.assertIsNone(partial['next_cursor'])
        with db.tx() as cur:
            cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE', (first.conversation_id,))
            result = expiry.run_once(budget_seconds=5)
            self.assertEqual(result['failures'], [(rows[0]['id'], 'credit_lock_conflict')])
            self.assertEqual(result['released'], 1)
        self.assertEqual(expiry.run_once()['released'], 1)


if __name__ == '__main__':
    unittest.main()

"""Only a disposable MySQL schema, real occupancy, original identities and ledger."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
import re
from threading import Barrier
import unittest
from unittest.mock import patch

from check_direct_execution import (ROOT, accepted, db, expire, host, isolated_schema, ledger,
                                    OperationError, prepare, Result, setup, takeover, tx)
from credit_case_evidence import CreditEvidence
from check_credit_ledger import DATABASE
from shared import direct_order, external_reconciliation as recovery, provider_capacity


def due(cur, e):
    cur.execute('UPDATE provider_attempts SET unconfirmed_until=NOW(6) WHERE job_id=%s', (e.job_id,))


def attempt(cur, e):
    cur.execute('SELECT * FROM provider_attempts WHERE job_id=%s AND request_key=%s', (e.job_id, e.request))
    return cur.fetchone()


class Occupancy(CreditEvidence, unittest.TestCase):
    ledger_database = DATABASE

    def setUp(self):
        self.enterContext(isolated_schema())
        self.enterContext(patch.object(db, 'tx', tx))
        self.enterContext(patch.dict(os.environ, XIAOBAI_PROVIDER_INFLIGHT_LIMIT='3'))
        with tx() as cur:
            cur.execute((ROOT / 'shared/provider_cost_schema.sql').read_text())

    def test_independent_deadlines_capacity_race_and_late_facts(self):
        with tx() as cur:
            image, video, unknown, other = setup(cur, 'image'), setup(cur), setup(cur), setup(cur)
            first = prepare(cur, image)
            remote = accepted(video, prepare(cur, video))
            host.observe(cur, video, Result('accepted', accepted=remote))
            prepare(cur, unknown)
            host.observe(cur, unknown, Result('unknown'))
            for e in (image, video, unknown):
                expire(cur, e)
                self.assertTrue(host.settle(cur, e, evidence='deadline').posted)
            self.assertEqual(provider_capacity.blocked(cur, 'video')[0], 'inflight')
            self.assertEqual(host.expire_occupancy(cur), (None, []))
            self.assertFalse(hasattr(recovery, 'lookup_command'))
            cur.execute('UPDATE provider_attempts SET is_deleted=1 WHERE job_id=%s', (unknown.job_id,))
            cur.execute("UPDATE media_jobs SET lease=NULL,lease_until=NULL,status='failed' WHERE id=%s",
                        (unknown.job_id,))
            for e in (image, video, unknown):
                due(cur, e)
        with self.assertRaises(OperationError), tx() as cur:
            prepare(cur, other)
        with self.assertRaisesRegex(RuntimeError, 'rollback'), tx() as cur:
            self.assertEqual(len(host.expire_occupancy(cur)[1]), 3)
            raise RuntimeError('rollback')
        gate = Barrier(3, timeout=5)

        def sweep(_):
            with tx() as cur:
                gate.wait()
                return len(host.expire_occupancy(cur)[1])

        with ThreadPoolExecutor(max_workers=3) as pool:
            self.assertEqual(sum(pool.map(sweep, range(3))), 3)
        with tx() as cur:
            self.assertIsNone(provider_capacity.blocked(cur, 'video'))
            self.assertTrue(prepare(cur, other).fresh)
            current = takeover(cur, image)
            late = host.observe(cur, image, Result('succeeded'), result_ref='late-image')
            self.assertEqual(late.submission_trace, first.submission_trace)
            self.assertTrue(prepare(cur, current).settlement_due)
            self.assertFalse(prepare(cur, current).fresh)
            host.observe(cur, video, Result('succeeded', accepted=remote), result_ref='late-video')
            host.observe(cur, video, Result('pending', accepted=remote))
            self.assertTrue(host.record_cost(cur, video, provider='test', account_scope='private',
                                            request=video.request, task_id=video.job_id,
                                            evidence='confirmed', kind='charge', unit='CNY', amount='1.00'))
            self.assertEqual(len(host.pending_costs(cur, 'private')), 3)
            for e in (image, video, unknown):
                row = attempt(cur, e)
                self.assertEqual(row['state'], 'expired_unknown')
                self.assertEqual(row['review_reason'], 'direct_unconfirmed_deadline')
                self.assertIsNotNone(row['review_at'])
                self.assertIsNone(row['reconcile_at'])
                audit = db.decode(row['receipt'])
                self.assertEqual(audit['direct'], 1)
                self.assertTrue(audit['reconciliation']['local_occupancy_released'])
                self.assertEqual(audit['reconciliation']['remote_outcome'], 'unknown')
                if e != unknown:
                    self.assertEqual(audit['late_reconciliation']['status'], 'completed')
                self.assertEqual(ledger.balance(cur, e.owner_id)['available_units'], 50_000)
                self.assertEqual(len(ledger.history(cur, e.owner_id)['items']), 3)
                customer = direct_order.customer_item(cur, e.owner_id, 'order', 'one')
                self.assertEqual(customer['stage'], 'expired')
                self.assertNotIn('attempt_state', customer)
                details = direct_order.audit_item(cur, e.owner_id, 'order', 'one')
                self.assertEqual(details['credits'], customer)
                self.assertEqual(details['attempt_state'], 'expired_unknown')
                self.assertEqual(details['provider'], 'expired_unknown' if e == unknown else 'completed')
                self.assertEqual(details['delivery'], 'not_delivered')
                self.assertEqual(details['platform_cost'], 1 if e == video else None)
        with self.assertRaises(OperationError), tx() as cur:
            host.observe(cur, video, Result('failed', accepted=remote))
        with self.assertRaises(OperationError), tx() as cur:
            host.settle(cur, current, evidence='forbidden', deliver=host.Delivery('late-image', 'f'*64, 1))

    def test_late_acceptance_before_hold_deadline_and_cli_isolation(self):
        with tx() as cur:
            e = setup(cur)
            fresh = prepare(cur, e)
            due(cur, e)
        # Existing reconciliation lane runs the sweep independently of CLI lookup.
        with patch('shared.model_requests.expire_one'), patch('shared.director_model_requests.expire_one'), \
                patch.object(recovery, 'expire_discovery'), patch('shared.process.run') as cli:
            recovery.run_once()
            cli.assert_not_called()
        with tx() as cur:
            original = accepted(e, fresh)
            late = host.observe(cur, e, Result('accepted', accepted=original))
            self.assertEqual((late.state, late.accepted), ('expired_unknown', original))
            self.assertEqual(prepare(cur, takeover(cur, e)).state, 'expired_unknown')
            row = attempt(cur, e)
            self.assertFalse(hasattr(recovery, 'query'))
            self.assertEqual(row['task_id'], e.job_id)
            self.assertEqual(db.decode(row['receipt'])['late_reconciliation']['status'], 'accepted')
            self.assertIsNone(provider_capacity.blocked(cur, 'video'))
            view = direct_order.customer_item(cur, e.owner_id, 'order', 'one')
            self.assertEqual((view['state'], view['stage']), ('frozen', 'provider_unconfirmed'))
            host.observe(cur, e, Result('succeeded', accepted=original), result_ref='late')
            self.assertEqual(attempt(cur, e)['state'], 'expired_unknown')
            self.assertEqual(len(ledger.history(cur, e.owner_id)['items']), 2)

    def test_lost_commit_ack_does_not_block_other_ledgers_or_repeat_release(self):
        with tx() as cur:
            e = setup(cur)
            prepare(cur, e)
            due(cur, e)

        @contextmanager
        def disconnected():
            with tx() as cur:
                yield cur
            raise ConnectionError('injected after commit')

        worker = recovery._DirectExpiry()
        worker.after = (0, 1000)
        with patch.object(recovery, 'expire_direct', worker), patch.object(db, 'tx', disconnected), \
                patch('shared.model_requests.expire_one'), patch('shared.director_model_requests.expire_one'), \
                patch.object(recovery, 'expire_discovery'), patch.object(recovery, 'report') as logged, \
                patch('shared.process.run') as legacy:
            recovery.run_once()
            legacy.assert_not_called()
            self.assertEqual(logged.call_args.args[0], 'provider.direct_expiry_failed')
        self.assertEqual(worker.after, (0, 1000))
        with tx() as cur:
            original = attempt(cur, e)
        self.assertEqual(original['state'], 'expired_unknown')
        worker()
        self.assertIsNone(worker.after)
        with tx() as cur:
            self.assertEqual(attempt(cur, e), original)

    def test_confirmed_running_renews_timeout_does_not_and_locked_row_revisited(self):
        with tx() as cur:
            e = setup(cur)
            remote = accepted(e, prepare(cur, e))
            host.observe(cur, e, Result('accepted', accepted=remote))
            due(cur, e)
            host.observe(cur, e, Result('pending', accepted=remote))
            self.assertEqual(host.expire_occupancy(cur), (None, []))
            due(cur, e)
            original = attempt(cur, e)
            host.observe(cur, e, Result('pending', accepted=remote, issue='timeout'))
            self.assertEqual(attempt(cur, e)['unconfirmed_until'], original['unconfirmed_until'])
            self.assertIsNone(attempt(cur,e)['reconcile_at'])
        self.assertFalse(hasattr(recovery, 'reconcile_provider'))
        with tx() as blocker:
            blocker.execute('SELECT pk_id FROM provider_attempts WHERE job_id=%s FOR UPDATE', (e.job_id,))
            self.assertEqual(blocker.fetchone()['pk_id'], original['pk_id'])
            with tx() as cur:
                self.assertEqual(host.expire_occupancy(cur), (None, []))
        with tx() as cur:
            self.assertEqual(len(host.expire_occupancy(cur)[1]), 1)
            self.assertEqual(attempt(cur, e)['unconfirmed_until'], original['unconfirmed_until'])

    def test_bounded_page_past_future_and_legacy_with_archive_history(self):
        with tx() as cur:
            sql = """INSERT INTO provider_attempts
                     (job_id,request_key,item_id,media_kind,state,unconfirmed_until,created_at)
                     VALUES (%s,%s,'one','video',%s,NOW(6)+INTERVAL %s SECOND,NOW(6)-INTERVAL 1 HOUR)"""
            cur.executemany(sql, [(db.ident(), db.ident(), 'completed', -1) for _ in range(10000)])
            cur.executemany(sql, [(db.ident(), db.ident(), 'submitting', 3600) for _ in range(65)])
            cur.execute(sql, (db.ident(), db.ident(), 'unknown', -1))
            legacy = cur.lastrowid
            e = setup(cur)
        with patch.dict(os.environ, XIAOBAI_PROVIDER_INFLIGHT_LIMIT='100'), tx() as cur:
            prepare(cur, e)
            due(cur, e)
            cur.execute('ANALYZE TABLE provider_attempts')
            cur.fetchall()
        after = None
        for page in range(3):
            with tx() as cur:
                execute = cur.execute
                with patch.object(cur, 'execute', wraps=execute) as captured:
                    after, rows = host.expire_occupancy(cur, after=after)
                self.assertLessEqual(captured.call_count, 4)
                sql, params = captured.call_args_list[0].args
                cur.execute('EXPLAIN ANALYZE ' + sql, params)
                plan = cur.fetchone()['EXPLAIN']
                self.assertIn('ix_provider_reconcile', plan)
                self.assertNotIn('Table scan on provider_attempts', plan)
                self.assertNotIn('Sort:', plan)
                leaves = [line for line in plan.splitlines() if 'ix_provider_reconcile' in line]
                self.assertEqual(len(leaves), 3, plan)
                for line in leaves:
                    actual = re.search(r'actual time=[^)]*? rows=([\d.e+]+)', line)
                    self.assertIsNotNone(actual, plan)
                    self.assertLessEqual(float(actual[1]), 32, plan)
                self.assertEqual(len(rows), int(page == 2))
                self.assertEqual(after is None, page == 2)
        with tx() as cur:
            cur.execute('SELECT state FROM provider_attempts WHERE pk_id=%s', (legacy,))
            self.assertEqual(cur.fetchone()['state'], 'unknown')
            self.assertEqual(attempt(cur, e)['state'], 'expired_unknown')


if __name__ == '__main__':
    unittest.main()

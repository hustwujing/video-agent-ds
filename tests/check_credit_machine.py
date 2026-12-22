"""Disposable MySQL acceptance cases. Synthetic provider facts, no HTTP or billing access."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
import os
import socket

from pymysql.err import OperationalError
from pathlib import Path
import sys
from threading import Barrier
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import check_credit_ledger as accounts
import check_direct_execution as jobs
from shared import credit_expiry, credit_ledger as ledger, direct_bills, direct_execution as host
from shared.direct_media import Result, _reported
from credit_case_evidence import CreditEvidence
from test_direct_media_adapters import adapter


class CreditMachine(CreditEvidence, unittest.TestCase):
    ledger_database = jobs.DATABASE

    def setUp(self):
        sys.stderr.write('\n')
        sys.stderr.flush()
        self.enterContext(patch.dict(os.environ, XIAOBAI_DB_HOST='127.0.0.1', XIAOBAI_DB_NAME=jobs.DATABASE,
                                    XIAOBAI_DB_USER='root', XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'],
                                    XIAOBAI_REDIS_URL=''))
        self.enterContext(jobs.isolated_schema())
        with jobs.tx() as cur:
            cur.execute((ROOT / 'shared/provider_cost_schema.sql').read_text())

    def account(self, cur, owner, available, frozen, kinds):
        balance = ledger.balance(cur, owner)
        self.assertEqual((balance['available_units'], balance['frozen_units']), (available, frozen))
        history = ledger.history(cur, owner, limit=10)
        self.assertFalse(history['has_more'])
        self.assertEqual(balance['version'], len(kinds))
        rows = list(reversed(history['items']))
        self.assertEqual([row['kind'] for row in rows], kinds)
        before = (0, 0)
        for version, row in enumerate(rows, 1):
            self.assertEqual(row['account_version'], version)
            self.assertEqual((row['available_before'], row['frozen_before']), before)
            n = row['units']
            da, df = dict(grant=(n, 0), freeze=(-n, n), release=(n, -n), settle=(0, -n), refund=(n, 0))[row['kind']]
            before = (before[0]+da, before[1]+df)
            self.assertEqual((row['available_after'], row['frozen_after']), before)
        self.assertEqual(before, (available, frozen))
        return rows

    def ledger_fixture(self):
        # Reuse the account fixture's independent order-item audit at cleanup.
        case = accounts.LedgerTests()
        case.setUp()
        self.addCleanup(case.tearDown)
        return case

    def test_grant_freeze_concurrency(self):
        case = self.ledger_fixture()
        posted = accounts.race([case.grant] * 4)
        self.assertEqual(sum(r.posted for r in posted), 1)
        self.assertTrue(all(r.entries == posted[0].entries for r in posted))
        attempts = accounts.race([lambda cur: accounts.freeze(cur, 'one'), lambda cur: accounts.freeze(cur, 'two')])
        self.assertEqual(attempts.count('credit_insufficient'), 1)
        with jobs.tx() as cur:
            self.account(cur, accounts.OWNER, 0, 1_000_000, ['grant', 'freeze'])

    def test_freeze_rollback_and_replay(self):
        case = self.ledger_fixture()
        with jobs.tx() as cur:
            case.grant(cur)
        # Disconnect after the freeze writes but before COMMIT.
        with accounts.connect() as conn, conn.cursor() as cur:
            self.assertTrue(accounts.freeze(cur).posted)
        with jobs.tx() as cur:
            self.account(cur, accounts.OWNER, 1_000_000, 0, ['grant'])
            first = accounts.freeze(cur)
            self.assertTrue(first.posted)
        with jobs.tx() as cur:
            replay = accounts.freeze(cur)
            self.assertTrue(replay.replayed)
            self.assertEqual(replay.entries, first.entries)
            self.account(cur, accounts.OWNER, 0, 1_000_000, ['grant', 'freeze'])

    def test_competing_refunds(self):
        case = self.ledger_fixture()
        with jobs.tx() as cur:
            case.grant(cur)
            accounts.freeze(cur)
            self.assertTrue(accounts.deliver(cur).can_publish)
        results = accounts.race([lambda cur: accounts.refund(cur, 'one', 700_000),
                                 lambda cur: accounts.refund(cur, 'two', 700_000)])
        self.assertEqual(results.count('credit_refund_exceeded'), 1)
        with jobs.tx() as cur:
            self.account(cur, accounts.OWNER, 700_000, 0, ['grant', 'freeze', 'settle', 'refund'])
            self.assertTrue(accounts.refund(cur, 'remaining', 300_000).posted)
        with jobs.tx() as cur:
            self.assertTrue(accounts.refund(cur, 'remaining', 300_000).replayed)
            self.account(cur, accounts.OWNER, 1_000_000, 0, ['grant', 'freeze', 'settle', 'refund', 'refund'])

    def order(self, cur):
        route = adapter('ark-video').route
        e = jobs.setup(cur, account_scope=route.account_scope)
        return replace(e, approved=replace(e.approved, quote=replace(e.approved.quote, route=route)))

    def test_cancel_before_send(self):
        with jobs.tx() as cur:
            e = self.order(cur)
            cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (e.job_id,))
        with jobs.tx() as cur:
            receipt = host.settle(cur, e, evidence='cancel')
            self.assertTrue(receipt.posted)
            self.assertEqual(receipt.reason, 'cancelled_before_send')
        with jobs.tx() as cur:
            self.assertTrue(host.settle(cur, e, evidence='cancel').replayed)
            cur.execute('SELECT 1 FROM provider_attempts WHERE job_id=%s LIMIT 1', (e.job_id,))
            self.assertIsNone(cur.fetchone())
            self.account(cur, e.owner_id, 50_000, 0, ['grant', 'freeze', 'release'])

    def completed(self):
        with jobs.tx() as cur:
            e = self.order(cur)
            attempt = jobs.prepare(cur, e)
            remote = jobs.accepted(e, attempt)
            host.observe(cur, e, Result('accepted', accepted=remote))
            host.observe(cur, e, Result('succeeded', accepted=remote), result_ref='artifact')
            return e, attempt.submission_trace

    def deliver(self, cur, e):
        return host.settle(cur, e, evidence='published', deliver=host.Delivery('artifact', 'd'*64, 4))

    def inspect(self, cur, e, trace):
        return direct_bills.inspect(cur, e.route.account_scope, trace)

    def test_settle_once_and_refund(self):
        e, trace = self.completed()
        with jobs.tx() as cur:
            receipt = self.deliver(cur, e)
            self.assertTrue(receipt.can_publish)
        with jobs.tx() as cur:
            replay = self.deliver(cur, e)
            self.assertTrue(replay.replayed)
            self.assertFalse(replay.can_publish)
            self.assertTrue(self.inspect(cur, e, trace)['execution']['delivery_recorded'])
            self.account(cur, e.owner_id, 10_000, 0, ['grant', 'freeze', 'settle'])
            refund = ledger.refund(cur, e.owner_id, 'refund', order_key=e.order_key, target=e.target,
                                   settlement_key=receipt.entries[0]['op_key'], units=40_000,
                                   actor='auditor', evidence='approved')
            self.assertTrue(refund.posted)
        with jobs.tx() as cur:
            self.account(cur, e.owner_id, 50_000, 0, ['grant', 'freeze', 'settle', 'refund'])
            self.assertTrue(self.inspect(cur, e, trace)['execution']['delivery_recorded'])

    def test_delivery_rollback_and_replay(self):
        e, trace = self.completed()
        with jobs.tx() as cur:
            self.assertTrue(self.deliver(cur, e).can_publish)
            cur.connection.rollback()
        with jobs.tx() as cur:
            self.assertFalse(self.inspect(cur, e, trace)['execution']['delivery_recorded'])
            self.account(cur, e.owner_id, 10_000, 40_000, ['grant', 'freeze'])
            self.assertTrue(self.deliver(cur, e).can_publish)
        with jobs.tx() as cur:
            self.assertFalse(self.deliver(cur, e).can_publish)
            self.assertTrue(self.inspect(cur, e, trace)['execution']['delivery_recorded'])
            self.account(cur, e.owner_id, 10_000, 0, ['grant', 'freeze', 'settle'])

    def test_deadlock_after_delivery_before_commit(self):
        # Two local InnoDB transactions take opposite locks. Give the competing
        # transaction more rollback work so InnoDB picks settlement as the victim.
        e, trace = self.completed()
        with jobs.tx() as cur:
            cur.execute("CREATE TABLE fault_edges (id INT PRIMARY KEY, weight INT NOT NULL) ENGINE=InnoDB")
            cur.executemany("INSERT INTO fault_edges VALUES (%s,0)", [(n,) for n in range(129)])
        gate = Barrier(2, timeout=5)

        def competitor():
            with jobs.tx() as cur:
                cur.execute("UPDATE fault_edges SET weight=1 WHERE id>0")
                self.assertEqual(cur.rowcount, 128)
                gate.wait()
                cur.execute("SELECT weight FROM fault_edges WHERE id=0 FOR UPDATE")
                self.assertEqual(cur.fetchone()['weight'], 0)

        with ThreadPoolExecutor(max_workers=1) as pool:
            rival = pool.submit(competitor)
            with self.assertRaises(OperationalError) as lost, jobs.tx() as cur:
                cur.execute("UPDATE fault_edges SET weight=1 WHERE id=0")
                self.assertTrue(self.deliver(cur, e).can_publish)
                gate.wait()
                cur.execute("SELECT weight FROM fault_edges WHERE id=1 FOR UPDATE")
            self.assertEqual(lost.exception.args[0], 1213)
            rival.result(timeout=6)
        with jobs.tx() as cur:
            report = self.inspect(cur, e, trace)
            self.assertFalse(report['execution']['delivery_recorded'])
            self.assertEqual(report['execution']['attempt_state'], 'completed')
            self.assertEqual(report['cost']['state'], 'unknown')
            self.account(cur, e.owner_id, 10_000, 40_000, ['grant', 'freeze'])
            current = jobs.takeover(cur, e)
            recovered = host.intent(cur, current, authorize=None, recovery_only=True)
            self.assertFalse(recovered.fresh)
            self.assertEqual(recovered.submission_trace, trace)
            self.assertTrue(self.deliver(cur, current).can_publish)
        with jobs.tx() as cur:
            self.assertFalse(self.deliver(cur, current).can_publish)
            self.assertTrue(self.inspect(cur, e, trace)['execution']['delivery_recorded'])
            self.account(cur, e.owner_id, 10_000, 0, ['grant', 'freeze', 'settle'])

    def disconnect_settlement(self, boundary):
        # Close only our disposable SQL socket. The driver observes genuine EOF.
        # In the COMMIT case it has read OK but the caller has no result yet.
        e, trace = self.completed()
        hit = []
        with self.assertRaises(OperationalError) as lost, jobs.tx() as cur:
            connection = cur.connection
            original = cur.execute

            def interrupt():
                hit.append(boundary)
                connection._sock.shutdown(socket.SHUT_RDWR)
                connection._read_packet()
                self.fail('Closed SQL socket unexpectedly returned a packet')

            def statement(sql, *args, **kw):
                result = original(sql, *args, **kw)
                text = sql if isinstance(sql, str) else bytes(sql).decode('utf-8')
                if ' '.join(text.split()).startswith(boundary):
                    interrupt()
                return result

            if boundary == 'COMMIT':
                self.assertTrue(self.deliver(cur, e).can_publish)
                read = connection._read_ok_packet

                def lose_ack():
                    read()
                    interrupt()

                with patch.object(connection, '_read_ok_packet', lose_ack):
                    connection.commit()
            else:
                with patch.object(cur, 'execute', statement):
                    self.deliver(cur, e)
        self.assertIn(lost.exception.args[0], (2006, 2013))
        self.assertEqual(hit, [boundary])
        committed = boundary == 'COMMIT'
        with jobs.tx() as cur:
            self.account(cur, e.owner_id, 10_000, 0 if committed else 40_000,
                         ['grant', 'freeze'] + (['settle'] if committed else []))
            report = self.inspect(cur, e, trace)
            self.assertEqual(report['execution']['delivery_recorded'], committed)
            self.assertEqual(report['execution']['attempt_state'], 'completed')
            self.assertEqual(report['cost']['state'], 'unknown')
            current = jobs.takeover(cur, e)
            recovered = host.intent(cur, current, authorize=None, recovery_only=True)
            self.assertFalse(recovered.fresh)
            self.assertEqual(recovered.submission_trace, trace)
            receipt = self.deliver(cur, current)
            self.assertEqual(receipt.can_publish, not committed)
            self.assertEqual(receipt.replayed, committed)
        with jobs.tx() as cur:
            self.assertTrue(self.inspect(cur, e, trace)['execution']['delivery_recorded'])
            self.assertFalse(self.deliver(cur, current).can_publish)
            self.account(cur, e.owner_id, 10_000, 0, ['grant', 'freeze', 'settle'])

    def test_order_decision_disconnect(self):
        self.disconnect_settlement('UPDATE credit_order_items SET state=')

    def test_account_update_disconnect(self):
        self.disconnect_settlement('UPDATE credit_accounts SET available_units=')

    def test_ledger_insert_disconnect(self):
        self.disconnect_settlement('INSERT INTO credit_transactions')

    def test_delivery_binding_disconnect(self):
        self.disconnect_settlement('UPDATE direct_execution_bindings SET delivery_digest=')

    def test_commit_reply_lost_at_caller(self):
        self.disconnect_settlement('COMMIT')

    def expired(self):
        with jobs.tx() as cur:
            e = self.order(cur)
            first = jobs.prepare(cur, e)
            self.assertTrue(first.fresh)
        # The sender has committed its intent but returned no acknowledgement.
        with jobs.tx() as cur:
            current = jobs.takeover(cur, e)
            recovered = host.intent(cur, current, authorize=None, recovery_only=True)
            self.assertFalse(recovered.fresh)
            self.assertEqual((recovered.state, recovered.submission_trace), ('unknown', first.submission_trace))
            jobs.expire(cur, e)
        for expected in (1, 0):
            result = credit_expiry.run_once()
            self.assertFalse(result['failures'], result)
            self.assertEqual(result['released'], expected)
        with jobs.tx() as cur:
            self.account(cur, e.owner_id, 50_000, 0, ['grant', 'freeze', 'release'])
            self.assertEqual(self.inspect(cur, e, first.submission_trace)['cost']['state'], 'unknown')
            self.assertTrue(jobs.prepare(cur, current).settlement_due)
        return e, first, current

    def test_expiry_takeover_and_late_usage(self):
        e, first, current = self.expired()
        with jobs.tx() as cur:
            before = ledger.history(cur, e.owner_id)
            fields = _reported(e.route, {'usage': {'total_tokens': 40594}})
            self.assertEqual(fields, (('usage.total_tokens', 40594),))
            remote = jobs.accepted(e, first)
            host.observe(cur, e, Result('accepted', accepted=remote))
            late = Result('succeeded', accepted=remote, report_source='query', reported=fields)
            host.observe(cur, e, late, result_ref='artifact')
        with jobs.tx() as cur:
            self.assertFalse(self.deliver(cur, current).can_publish)
            report = self.inspect(cur, e, first.submission_trace)
            self.assertEqual(report['original']['task_id'], e.job_id)
            self.assertEqual(report['provider_reported']['succeeded']['fields'], dict(fields))
            self.assertEqual(report['execution']['attempt_state'], 'completed')
            self.assertFalse(report['execution']['delivery_recorded'])
            self.assertEqual((report['cost']['state'], report['cost']['net']), ('unknown', None))
            self.assertEqual(ledger.history(cur, e.owner_id), before)

    def test_expiry_then_supplier_charge_and_reversal(self):
        e, first, _ = self.expired()
        with jobs.tx() as cur:
            before = ledger.history(cur, e.owner_id)
        for kind, amount, net, revision in [('charge', '2', 2, 1), ('reverse', '2', 0, 2)]:
            for fresh in (True, False):
                with jobs.tx() as cur:
                    posted = host.record_cost(cur, e, provider=e.route.provider, account_scope=e.route.account_scope,
                                              request=e.request, task_id=None, evidence=e.job_id + kind,
                                              kind=kind, unit='CNY', amount=amount)
                    self.assertEqual(posted, fresh)
            with jobs.tx() as cur:
                report = self.inspect(cur, e, first.submission_trace)
                cost = report['cost']
                self.assertEqual((cost['unit'], Decimal(cost['net']), cost['revision']), ('CNY', net, revision))
                self.assertEqual(cost['state'], 'confirmed' if kind == 'charge' else 'reversed')
                self.assertFalse(report['execution']['delivery_recorded'])
                self.assertEqual(ledger.history(cur, e.owner_id), before)


if __name__ == '__main__':
    unittest.main()

"""Real MySQL isolation tests for direct order reads, using only synthetic postings."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from unittest.mock import patch
import unittest
from uuid import uuid4

from check_direct_execution import ROOT, accepted, expire, isolated_schema, prepare, setup, tx

from shared import credit_ledger as ledger, direct_execution as host, direct_order
from shared.direct_media import Result


def audit(cur, e):
    return direct_order.audit_item(cur, e.owner_id, e.order_key, e.target)


def customer(cur, e):
    return direct_order.customer_item(cur, e.owner_id, e.order_key, e.target)


def cost(cur, e, kind, amount):
    return host.record_cost(cur, e, provider=e.route.provider, account_scope=e.route.account_scope,
                            request=e.request, task_id=e.job_id, evidence=uuid4().hex,
                            kind=kind, unit='CNY', amount=amount)


def publish(cur):
    e = setup(cur)
    original = accepted(e, prepare(cur, e))
    host.observe(cur, e, Result('accepted', accepted=original))
    host.observe(cur, e, Result('succeeded', accepted=original), result_ref='private-ref')
    charge = host.settle(cur, e, evidence='delivery', deliver=host.Delivery('private-ref', 'f'*64, 3))
    return e, charge.entries[0]['op_key']


def refund(cur, e, key, units):
    return ledger.refund(cur, e.owner_id, uuid4().hex, order_key=e.order_key, target=e.target,
                         settlement_key=key, units=units, actor='fixture', evidence='private-audit')


class OrderReadTests(unittest.TestCase):
    def test_ownership_and_no_delivery(self):
        with tx() as cur:
            e = setup(cur)
            first = audit(cur, e)
            self.assertEqual(first['delivery'], 'pending')
            self.assertEqual(first['provider'], 'not_sent')
            self.assertIsNone(first['credits']['difference_units'])
            self.assertEqual(first['cost']['state'], 'unknown')
            host.settle(cur, e, evidence='blocked-parent', undeliverable=True)
            view = audit(cur, e)
            self.assertEqual(view['delivery'], 'not_delivered')
            self.assertEqual(view['credits']['bearer'], 'none')
            self.assertEqual(view['credits']['released_units'], 40_000)
            self.assertEqual(view['credits'], customer(cur, e))
        with self.assertRaises(ledger.LedgerError), tx() as cur:
            direct_order.customer_item(cur, uuid4().hex, e.order_key, e.target)
        with self.assertRaises(ValueError), tx() as cur:
            cur.connection.autocommit(True)
            customer(cur, e)

    def test_expired_but_not_yet_posted(self):
        with tx() as cur:
            e = setup(cur)
            self.assertEqual(customer(cur, e)['reason'], 'awaiting_submission')
            prepare(cur, e)
            self.assertEqual(customer(cur, e)['reason'], 'unconfirmed')
            expire(cur, e)
            pending = customer(cur, e)
            self.assertEqual((pending['bearer'], pending['reason']), ('pending', 'expiry_pending'))
            self.assertEqual((pending['frozen_units'], pending['released_units']), (40_000, 0))
            self.assertIsNone(pending['difference_units'])

    def test_audit_read_bounds(self):
        with tx() as cur:
            e, _ = publish(cur)
            cost(cur, e, 'charge', '1.25')
            for _ in range(32):
                cost(cur, e, 'reverse', '0.01')
            with patch.object(cur, 'execute', wraps=cur.execute) as recorded:
                self.assertEqual(audit(cur, e)['cost']['net'], Decimal('0.93'))
            self.assertEqual(recorded.call_count, 7)
            for call in recorded.call_args_list:
                sql, args = call.args
                self.assertNotIn('JOIN', sql.upper())
                cur.execute('EXPLAIN ANALYZE ' + sql, args)
                plan = cur.fetchone()['EXPLAIN']
                self.assertNotIn('Table scan', plan)
                self.assertNotIn('Sort:', plan)
                for line in plan.splitlines():
                    if 'actual time=' in line:
                        self.assertIn('rows=1 loops=1', line)
                self.assertIn('actual time=', plan)
                if 'provider_cost_events' in sql:
                    self.assertIn('uk_cost_attempt', plan)

    def test_party_and_refund_privacy(self):
        with tx() as cur:
            e, key = publish(cur)
            self.assertTrue(cost(cur, e, 'charge', '1.25'))
            original = customer(cur, e)
            self.assertEqual(original['bearer'], 'user')
            self.assertEqual(original['difference_units'], 10_000)
            refund(cur, e, key, 8_000)
            partial = audit(cur, e)
            self.assertIsNone(partial['platform_cost'])
            self.assertEqual(partial['credits']['bearer'], 'shared')
            self.assertEqual(partial['credits']['decision_reason'], 'delivered')
            self.assertEqual(partial['credits']['net_units'], 22_000)
            self.assertEqual(partial['credits']['reason'], 'refund')
            refund(cur, e, key, 22_000)
        with tx() as cur:
            full = audit(cur, e)
            self.assertEqual(full['credits']['bearer'], 'platform')
            self.assertEqual(full['credits']['refunded_units'], 30_000)
            self.assertEqual(full['platform_cost'], Decimal('1.25'))
            self.assertTrue(cost(cur, e, 'reverse', '1.25'))
            reversed_cost = audit(cur, e)
            self.assertEqual(reversed_cost['cost']['state'], 'reversed')
            self.assertEqual(reversed_cost['platform_cost'], 0)
            view = customer(cur, e)
            self.assertEqual(full['credits'], view)
            self.assertFalse(set(view) & {'provider', 'platform_cost', 'cost', 'delivery_digest', 'attempt_id'})
            self.assertNotIn('private', str(view))

    def test_concurrent_refund_and_reversal(self):
        with tx() as cur:
            e, key = publish(cur)
            cost(cur, e, 'charge', '2')
        writers = [Event(), Event()]

        def write(index):
            with tx() as cur:
                writers[index].set()
                if index == 0:
                    refund(cur, e, key, 30_000)
                else:
                    cost(cur, e, 'reverse', '1')

        with ThreadPoolExecutor(max_workers=2) as pool:
            with tx() as cur:
                before = audit(cur, e)
                tasks = [pool.submit(write, index) for index in range(2)]
                for writer in writers:
                    self.assertTrue(writer.wait(timeout=2))
                for task in tasks:
                    with self.assertRaises(TimeoutError):
                        task.result(timeout=0.1)
                self.assertEqual(before, audit(cur, e))
            for task in tasks:
                task.result(timeout=3)
        with tx() as cur:
            after = audit(cur, e)
            self.assertEqual(after['credits']['refunded_units'], 30_000)
            self.assertEqual(after['platform_cost'], Decimal('1'))


if __name__ == '__main__':
    with isolated_schema():
        with tx() as fixture:
            fixture.execute((ROOT / 'shared/provider_cost_schema.sql').read_text())
        unittest.main()

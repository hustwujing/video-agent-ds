"""Real MySQL tests in a disposable schema. No production DB selection or grants."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import sys
from threading import Barrier, Event
import unittest
import uuid

import pymysql

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from credit_case_evidence import CreditEvidence
from shared import credit_ledger as ledger, provider_costs as costs
from shared.errors import OperationError
from decimal import Decimal
from shared.credit_pricing import CreditPolicy
from shared.credit_settlement import DeliveryState, ProviderState


OWNER = '1' * 32
OTHER = '2' * 32
POLICY = CreditPolicy(unit_weight=1, reference_weight=0, minimum=0)
DATABASE = 'xiaobai_claim_check_credits_' + uuid.uuid4().hex[:16]


def connect(*, admin=False):
    return pymysql.connect(
        host='127.0.0.1', port=int(os.getenv('XIAOBAI_DB_PORT', '13307')),
        user='root', password=os.environ['MYSQL_ROOT_PASSWORD'],
        database=None if admin else DATABASE, charset='utf8mb4',
        connect_timeout=5, read_timeout=10, write_timeout=10, autocommit=admin,
        cursorclass=pymysql.cursors.DictCursor,
        init_command='SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED',
    )


@contextmanager
def tx():
    with connect() as connection, connection.cursor() as cur:
        cur.changed_conversations = set()
        cur.execute('SET SESSION innodb_lock_wait_timeout=3')
        yield cur
        connection.commit()


def freeze(cur, key='order', *, count=1, seconds=100, ttl=120):
    items = [ledger.Item(str(i), 'video', POLICY, seconds, 0, ttl) for i in range(count)]
    return ledger.freeze(cur, OWNER, key, approval_id=OWNER+'a'+key, job_id=OWNER+'j'+key,
                         quote_digest='0'*64, items=items)


def deliver(cur, key='decision', target='0', quantity=100):
    return ledger.resolve(cur, OWNER, key, order_key='order', job_id=OWNER+'jorder', target=target,
                          provider=ProviderState.COMPLETED, delivery=DeliveryState.PUBLISHING,
                          quantity=quantity, evidence='proof')


def refund(cur, key, units):
    return ledger.refund(cur, OWNER, key, order_key='order', target='0', settlement_key='decision',
                         units=units, actor='auditor', evidence='refund-approval')


def race(calls):
    gate = Barrier(len(calls), timeout=5)

    def execute(call):
        try:
            with tx() as cur:
                gate.wait()
                return call(cur)
        except ledger.LedgerError as exc:
            return exc.failure.code

    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return list(pool.map(execute, calls))


class LedgerTests(CreditEvidence, unittest.TestCase):
    ledger_database = DATABASE

    def setUp(self):
        global OWNER
        OWNER = uuid.uuid4().hex
        with tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES (%s,%s,'unused')", (OWNER, OWNER))

    def tearDown(self):
        with tx() as cur:
            account = ledger.balance(cur, OWNER)
            first = ledger.history(cur, OWNER, limit=100)
            rows = first['items']
            if first['has_more']:
                tail = ledger.history(cur, OWNER, before_id=first['next_cursor'], limit=100)
                self.assertFalse(tail['has_more'])
                rows += tail['items']
            self.assertEqual(len(rows), account['version'])
            available = frozen = 0
            for version, row in enumerate(reversed(rows), start=1):
                self.assertEqual(row['account_version'], version)
                self.assertEqual((row['available_before'], row['frozen_before']), (available, frozen))
                amount = row['units']
                da, df = {'grant': (amount, 0), 'freeze': (-amount, amount), 'release': (amount, -amount),
                          'settle': (0, -amount), 'refund': (amount, 0)}[row['kind']]
                available += da
                frozen += df
                self.assertEqual((row['available_after'], row['frozen_after']), (available, frozen))
            self.assertEqual((available, frozen), (account['available_units'], account['frozen_units']))
            # Single bounded fixture check, never an online aggregate.
            cur.execute("""SELECT state,amount_units,settled_units,released_units,refunded_units
                           FROM credit_order_items WHERE owner_id=%s LIMIT 1001""", (OWNER,))
            items = cur.fetchall()
            self.assertLessEqual(len(items), 1000)
            self.assertEqual(sum(r['amount_units'] for r in items if r['state'] == 'frozen'), frozen)
            for item in items:
                if item['state'] != 'frozen':
                    self.assertEqual(item['amount_units'], item['settled_units'] + item['released_units'])
                self.assertLessEqual(item['refunded_units'], item['settled_units'])

    def grant(self, cur, units=1_000_000, key='batch'):
        return ledger.grant(cur, OWNER, key, units=units, actor='admin', evidence='approved')

    def test_retired_route_partial_delivery_after_cancel(self):
        # Synthetic approval, provider and delivery. The ledger and route checks are real.
        from dataclasses import replace
        from unittest.mock import patch
        from shared import direct_local
        from shared.media_routes import ApprovedQuote, RouteAccess, RouteChoice, RouteRegistry
        from test_direct_media_adapters import adapter, intents, fake, PROMPT, URL
        import asyncio
        from shared.media_reconciliation import direct_reader
        # Own a real file executor for this serial adapter scenario. Join the
        # worker before CreditEvidence checks for leaked threads or tools.
        files = self.enterContext(ThreadPoolExecutor(max_workers=1, thread_name_prefix='ledger-file'))
        self.enterContext(patch.dict(direct_local._POOLS, file=files))
        original = adapter('ark-video')
        route = original.route
        bindings = dict(adapters=(route.adapter,), routes=(route,), limit=1, reconcilers=(direct_reader(route),))
        registry = RouteRegistry(**bindings, access=(RouteAccess(route, 'fixture', True, True, True),))
        choice = RouteChoice(role='video', selection_revision=1, default=route.ref)
        digests = dict(scope_digest='b' * 64, quote_digest='c' * 64)
        approved = ApprovedQuote(registry.quote(choice, **digests), OWNER)
        intent = next(intents('ark-video'))
        items = [ledger.Item(target, 'video', POLICY, intent.duration_sec, 0, 120) for target in ('one', 'two')]
        with tx() as cur:
            self.grant(cur)
            receipt = ledger.freeze(cur, OWNER, 'paid', approval_id=approved.approval_id, job_id=OWNER,
                                    quote_digest=approved.quote.quote_digest, items=items)
            self.assertTrue(receipt.posted)
        retired = RouteRegistry(**bindings)
        for item in items:
            current = registry.authorize_submission(choice, approved=approved, **digests)
            api = replace(original, route=current, scope=replace(original.scope, owner=OWNER, job=OWNER,
                          item=item.target, request=uuid.uuid4().hex))
            transport = fake(dict(id=item.target))
            result = asyncio.run(api.submit(intent, transport))
            self.assertEqual(result.state, 'accepted')
            args = dict(order_key='paid', job_id=OWNER, target=item.target, cancel_requested=True)
            with tx() as cur:
                wait = ledger.resolve(cur, OWNER, 'cancel.' + item.target, **args,
                                      provider=ProviderState.ACCEPTED, evidence='cancel')
                self.assertEqual(wait.reason, 'cannot_cancel')
                self.assertFalse(wait.posted)
            # Recovery follows the original identity, even after retirement.
            accepted = retired.recover(result.accepted)
            poll = fake(dict(id=item.target, status='succeeded', content=dict(video_url=URL)))
            recovered = asyncio.run(api.query(accepted, poll, prompt=PROMPT))
            self.assertEqual(recovered.state, 'succeeded')
            for client, method, suffix in ((transport, 'POST', ''), (poll, 'GET', '/' + item.target)):
                client.send.assert_called_once()
                client.send.assert_awaited_once()
                actual_route, request = client.send.await_args.args
                self.assertEqual(actual_route, route)
                self.assertEqual((request.method, request.path), (method, '/contents/generations/tasks' + suffix))
            with tx() as cur:
                wait = ledger.resolve(cur, OWNER, 'receipt.' + item.target, **args,
                                      provider=ProviderState.COMPLETED, evidence='provider')
                self.assertFalse(wait.posted)
            facts = (dict(delivery=DeliveryState.PUBLISHING, quantity=intent.duration_sec) if item.target == 'one'
                     else dict(delivery=DeliveryState.UNDELIVERABLE))
            def decide(cur):
                return ledger.resolve(cur, OWNER, 'finish.' + item.target, **args, **facts,
                                      provider=ProviderState.COMPLETED, evidence='verified')
            with self.assertRaises(RuntimeError), tx() as cur:
                decide(cur)
                raise RuntimeError('publication aborted')
            with tx() as cur:
                self.assertEqual(decide(cur).can_publish, item.target == 'one')
            with tx() as cur:
                self.assertFalse(decide(cur).posted)
        with tx() as cur:
            balance = ledger.balance(cur, OWNER)
            self.assertEqual((balance['available_units'], balance['frozen_units']), (960000, 0))
            self.assertEqual([row['kind'] for row in ledger.history(cur, OWNER)['items']],
                             ['release', 'settle', 'freeze', 'grant'])

    def test_late_provider_charge_and_reversal_never_reopen_delivery(self):
        job = OWNER
        request = 'original'
        scope = 'provider.one'
        def post(cur, kind='charge', amount='2', evidence='invoice.1', **changes):
            args = dict(account_scope=scope, evidence=evidence, unit='CNY', kind=kind, amount=amount)
            return costs.record(cur, job, request, **(args | changes))

        def read(cur):
            return costs.inspect_cost(cur, job, request)

        with tx() as cur:
            self.grant(cur)
            ledger.freeze(cur, OWNER, 'order', approval_id=job, job_id=job, quote_digest='a'*64,
                          items=[ledger.Item('shot', 'video', POLICY, 5, 0, 120)])
            cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,state) "
                        "VALUES(%s,%s,'video','shot','unknown')", (job, request))
            cur.execute("UPDATE credit_order_items SET deadline_us=1 WHERE owner_id=%s AND state='frozen'", (OWNER,))
            result = ledger.resolve(cur, OWNER, 'expire', order_key='order', job_id=job, target='shot',
                                    provider=ProviderState.UNKNOWN, evidence='deadline')
            self.assertEqual(result.reason, 'expired')
            self.assertEqual(read(cur)['state'], 'unknown')
            self.assertTrue(post(cur, 'estimate', '1.98', 'estimate.1'))
            self.assertIsNone(read(cur)['net'])
        with tx() as cur:
            cur.execute("UPDATE provider_attempts SET state='completed' WHERE job_id=%s AND request_key=%s",
                        (job, request))
            late = ledger.resolve(cur, OWNER, 'late', order_key='order', job_id=job, target='shot',
                                  provider=ProviderState.COMPLETED, delivery=DeliveryState.PUBLISHING,
                                  quantity=5, evidence='late')
            self.assertFalse(late.can_publish)
            self.assertEqual(read(cur)['state'], 'estimated')
        with self.assertRaises(RuntimeError), tx() as cur:
            self.assertTrue(post(cur))
            raise RuntimeError('lost transaction')
        self.assertCountEqual(race([post, post]), [True, False])
        with tx() as cur:
            self.assertEqual(read(cur)['net'], Decimal('2'))
            self.assertTrue(post(cur, 'reverse', '0.5', 'offset.1'))
            self.assertEqual(read(cur)['net'], Decimal('1.50'))
            self.assertEqual(read(cur)['state'], 'partially_reversed')
        for fields in (dict(amount='2.01'), dict(kind='reverse', amount='1.51', evidence='over'),
                       dict(unit='USD', evidence='other'), dict(evidence='duplicate'),
                       dict(account_scope='elsewhere', evidence='offset.2', kind='reverse', amount='1')):
            with self.assertRaises(OperationError), tx() as cur:
                post(cur, **fields)
        with tx() as cur:
            self.assertTrue(post(cur, 'reverse', '1.5', 'offset.2'))
            self.assertFalse(post(cur, amount='2.000000'))
            self.assertEqual(read(cur)['state'], 'reversed')
            self.assertEqual(read(cur)['net'], 0)
            self.assertEqual(read(cur)['revision'], 4)
            self.assertEqual(ledger.balance(cur, OWNER)['available_units'], 1_000_000)
            self.assertEqual([row['kind'] for row in ledger.history(cur, OWNER)['items']],
                             ['release', 'freeze', 'grant'])
            cur.execute("EXPLAIN SELECT revision FROM provider_cost_events WHERE attempt_id=1 "
                        "ORDER BY revision DESC LIMIT 1")
            self.assertEqual(cur.fetchone()['key'], 'uk_cost_attempt')

    def test_confirmed_zero_and_evidence_scope(self):
        with tx() as cur:
            self.grant(cur)
            for req in ('first', 'second'):
                cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,state) "
                            "VALUES(%s,%s,'image','a','failed')", (OWNER, req))
        args = dict(account_scope='separate', evidence='bill.zero', unit='CNY', kind='charge', amount='0')
        with tx() as cur:
            self.assertTrue(costs.record(cur, OWNER, 'first', **args))
            self.assertEqual(costs.inspect_cost(cur, OWNER, 'first')['state'], 'confirmed')
        for req in ('second', 'FIRST', 'unknown'):
            with self.assertRaises(OperationError), tx() as cur:
                costs.record(cur, OWNER, req, **args)
        for amount in (0.5, '-1', '1.0000001', '1e0'):
            with self.assertRaises(ValueError), tx() as cur:
                costs.record(cur, OWNER, 'first', **(args | dict(amount=amount)))
        with tx() as cur:
            self.assertIsNone(costs.inspect_cost(cur, OWNER, 'second')['net'])

    def test_concurrent_grant_and_freeze(self):
        grants = race([self.grant] * 5)
        self.assertTrue(all(r.entries == grants[0].entries for r in grants))
        self.assertEqual(sum(r.posted for r in grants), 1)
        results = race([lambda cur: freeze(cur, 'one'), lambda cur: freeze(cur, 'two')])
        self.assertEqual(results.count('credit_insufficient'), 1)
        with tx() as cur:
            self.assertEqual(ledger.balance(cur, OWNER)['frozen_units'], 1_000_000)
            self.assertEqual(len(ledger.history(cur, OWNER)['items']), 2)
            self.assertEqual(self.grant(cur).entries, grants[0].entries)

    def test_hot_owner_release_turnover(self):
        # Eight competing sessions, one spendable balance. A previously
        # rejected request must be able to advance after each real release.
        with tx() as cur:
            self.grant(cur)
        pending = ['hot'+str(i) for i in range(8)]
        for iteration in range(3):
            outcomes = race([lambda cur, key=key: freeze(cur, key) for key in pending])
            winners = [k for k, result in zip(pending, outcomes, strict=True)
                       if not isinstance(result, str) and result.posted]
            self.assertEqual(len(winners), 1)
            self.assertEqual(outcomes.count('credit_insufficient'), len(pending)-1)
            key, = winners
            pending.remove(key)
            with tx() as cur:
                self.assertTrue(freeze(cur, key).replayed)
                self.assertEqual(ledger.balance(cur, OWNER)['frozen_units'], 1_000_000)
                receipt = ledger.resolve(cur, OWNER, 'stop'+str(iteration), order_key=key,
                                         job_id=OWNER+'j'+key, target='0', provider=ProviderState.NOT_SENT,
                                         cancel_requested=True, evidence='no_intent')
                self.assertTrue(receipt.posted)
                self.assertFalse(receipt.can_publish)
            with tx() as cur:
                balance = ledger.balance(cur, OWNER)
                self.assertEqual((balance['available_units'], balance['frozen_units']), (1_000_000, 0))
                self.assertEqual(balance['version'], 3 + 2*iteration)

    def test_rollback_disconnect_replay_and_conflict(self):
        with tx() as cur:
            self.grant(cur)
        with connect() as conn, conn.cursor() as cur:
            freeze(cur)
        with tx() as cur:
            self.assertEqual(ledger.balance(cur, OWNER)['available_units'], 1_000_000)
            receipt = freeze(cur)
        with tx() as cur:
            self.assertEqual(freeze(cur).entries, receipt.entries)
        for call in (lambda c: freeze(c, seconds=99), lambda c: self.grant(c, 3)):
            with self.assertRaises(ledger.LedgerError), tx() as cur:
                call(cur)
        with self.assertRaises(RuntimeError), tx() as cur:
            deliver(cur, quantity=60)
            raise RuntimeError('injected rollback after writes')
        with tx() as cur:
            self.assertEqual(ledger.balance(cur, OWNER)['frozen_units'], 1_000_000)
            settled = deliver(cur, quantity=60)
        with tx() as cur:
            replay = deliver(cur, quantity=60)
            self.assertTrue(settled.can_publish)
            self.assertTrue(replay.replayed)
            self.assertFalse(replay.can_publish)
            self.assertEqual(replay.entries, settled.entries)
            self.assertEqual([r['kind'] for r in settled.entries], ['settle', 'release'])
            self.assertEqual(ledger.balance(cur, OWNER)['available_units'], 400_000)

    def test_refund_race_and_cap(self):
        with tx() as cur:
            self.grant(cur)
            freeze(cur)
            deliver(cur)
        results = race([lambda c: refund(c, 'r1', 700_000), lambda c: refund(c, 'r2', 700_000)])
        self.assertEqual(results.count('credit_refund_exceeded'), 1)
        with tx() as cur:
            self.assertEqual(refund(cur, 'r3', 300_000).entries, refund(cur, 'r3', 300_000).entries)
            self.assertEqual(ledger.balance(cur, OWNER)['available_units'], 1_000_000)
        with self.assertRaises(ledger.LedgerError), tx() as cur:
            refund(cur, 'r3', 1)

    def test_terminal_race_and_scope(self):
        with tx() as cur:
            self.grant(cur)
            freeze(cur)
        results = race([deliver, lambda c: ledger.resolve(
            c, OWNER, 'cancel', order_key='order', target='0', job_id=OWNER+'jorder',
            provider=ProviderState.CANCELLED, evidence='cancelled')])
        self.assertEqual(sum(r.posted for r in results), 1)
        with tx() as cur:
            self.assertFalse(deliver(cur, key='late').posted)
            self.assertEqual(ledger.balance(cur, OWNER)['frozen_units'], 0)
            self.assertEqual(len(ledger.history(cur, OWNER)['items']), 3)
            self.assertEqual(ledger.history(cur, OTHER)['items'], [])
        with self.assertRaises(ledger.LedgerError), tx() as cur:
            ledger.resolve(cur, OWNER, 'bad', order_key='order', job_id='other', target='0',
                           provider=ProviderState.FAILED, evidence='failure')

    def test_five_items_and_expiry(self):
        with tx() as cur:
            self.grant(cur, 10_000_000)
            freeze(cur, count=5)
            deliver(cur, 'd0', '0', 101)
            deliver(cur, 'd1', '1')
            for target, provider in [('2', ProviderState.NOT_SENT), ('3', ProviderState.FAILED),
                                     ('4', ProviderState.UNKNOWN)]:
                ledger.resolve(cur, OWNER, 'cancel'+target, order_key='order', job_id=OWNER+'jorder', target=target,
                               provider=provider, cancel_requested=True, evidence='observed')
            account = ledger.balance(cur, OWNER)
            self.assertEqual((account['available_units'], account['frozen_units']), (7_000_000, 1_000_000))
            # Advance only the disposable fixture to the deadline.
            cur.execute("UPDATE credit_order_items SET deadline_us=1 WHERE owner_id=%s AND target='4'", (OWNER,))
        with tx() as cur:
            self.assertIn(OWNER, {row['owner_id'] for row in ledger.expired(cur)})
            self.assertEqual(deliver(cur, 'delayed', '4').reason, 'expired')
            self.assertFalse(deliver(cur, 'late', '4').posted)
            account = ledger.balance(cur, OWNER)
            self.assertEqual((account['available_units'], account['frozen_units']), (8_000_000, 0))


    def test_image_rounding_rejection_and_approval(self):
        policy = CreditPolicy(unit_weight='0.100025', reference_weight='0.010000', minimum=0)
        args = dict(approval_id=OWNER, job_id=OWNER, quote_digest='a'*64,
                    items=[ledger.Item('shot', 'image', policy, 2, 3, 60)])
        with tx() as cur:
            self.grant(cur)
            receipt = ledger.freeze(cur, OWNER, 'image', **args)
            self.assertEqual(receipt.entries[0]['units'], 2601)
            pending = ledger.resolve(cur, OWNER, 'waiting', order_key='image', job_id=OWNER,
                                     target='shot', provider=ProviderState.ACCEPTED,
                                     cancel_requested=True, evidence='accepted')
            self.assertFalse(pending.posted)
            self.assertEqual(pending.reason, 'cannot_cancel')
            pending = ledger.resolve(cur, OWNER, 'done', order_key='image', job_id=OWNER,
                                     target='shot', provider=ProviderState.COMPLETED, evidence='done')
            self.assertFalse(pending.posted)
            decision = ledger.resolve(cur, OWNER, 'published', order_key='image', job_id=OWNER,
                                      target='shot', provider=ProviderState.COMPLETED,
                                      delivery=DeliveryState.PUBLISHING, quantity=1, evidence='result')
            self.assertEqual([r['units'] for r in decision.entries], [1300, 1301])
        for changes in ({'job_id': 'different-job'}, {'approval_id': 'different-approval'}):
            with self.assertRaises(ledger.LedgerError) as exc, tx() as cur:
                ledger.freeze(cur, OWNER, 'different-order', **(args | changes))
            self.assertEqual(exc.exception.failure.code, 'credit_order_conflict')
        with self.assertRaises(ledger.LedgerError), tx() as cur:
            ledger.grant(cur, OTHER, 'g', units=1, actor='admin', evidence='bad')
        with tx() as cur:
            self.assertEqual(ledger.balance(cur, OWNER)['available_units'], 998_700)

    def test_ranges_and_transaction(self):
        for units in (0, -1, True, 1.0, 10**18):
            with self.assertRaises(ValueError), tx() as cur:
                self.grant(cur, units)
        with self.assertRaises(ValueError), connect() as conn, conn.cursor() as cur:
            conn.autocommit(True)
            self.grant(cur)
        with tx() as cur:
            self.grant(cur, 10**18 - 1)
            freeze(cur)
        with self.assertRaises(ledger.LedgerError), tx() as cur:
            self.grant(cur, 1, key='overflow')
        for count in (0, 101):
            with self.assertRaises(ValueError), tx() as cur:
                freeze(cur, count=count)
            with self.assertRaises(ValueError), tx() as cur:
                ledger.history(cur, OWNER, limit=count)
        with self.assertRaises(ledger.LedgerError), tx() as cur:
            refund(cur, 'premature', 1)
        with tx() as cur:
            self.assertEqual(ledger.balance(cur, OWNER)['version'], 2)

    def test_delivery_waiting_on_lock_at_deadline(self):
        with tx() as cur:
            self.grant(cur)
            freeze(cur)
        started = Event()

        def contender():
            with tx() as cur:
                started.set()
                return deliver(cur)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with tx() as cur:
                # Test-only short deadline. The contender must reread time after it obtains this lock.
                cur.execute("""UPDATE credit_order_items
                               SET deadline_us=UNIX_TIMESTAMP(NOW(6))*1000000 + 400000
                               WHERE owner_id=%s AND order_key='order' AND target='0'""", (OWNER,))
                worker = pool.submit(contender)
                self.assertTrue(started.wait(timeout=2))
                with self.assertRaises(TimeoutError):
                    worker.result(timeout=0.5)
            result = worker.result(timeout=2)
        self.assertEqual(result.reason, 'expired')
        self.assertFalse(result.can_publish)
        with tx() as cur:
            self.assertEqual(ledger.balance(cur, OWNER)['available_units'], 1_000_000)

    def test_limits_and_actual_plans(self):
        with tx() as cur:
            self.grant(cur, 100_000_000)
        # Seed skewed history and holds through bounded transactions.
        for i in range(120):
            with tx() as cur:
                self.grant(cur, 1, 'g'+str(i))
        for i in range(10):
            with tx() as cur:
                freeze(cur, 'f'+str(i), count=100, seconds=1)
        with tx() as cur:
            cur.execute("UPDATE credit_order_items SET deadline_us=2 WHERE owner_id=%s AND order_key IN ('f0','f1')",
                        (OWNER,))
            first = ledger.history(cur, OWNER, limit=100)
            self.assertTrue(first['has_more'])
            second = ledger.history(cur, OWNER, before_id=first['next_cursor'], limit=100)
            history_sql = cur._executed
            self.assertFalse(second['has_more'])
            self.assertEqual(len(first['items']) + len(second['items']), 131)
            self.assertEqual(second['items'][0]['account_version'], 31)
            first = ledger.expired(cur, limit=100)
            second = ledger.expired(cur, after=ledger.expiry_cursor(first[-1]), limit=100)
            expiry_sql = cur._executed
            self.assertEqual(len(second), 100)
            self.assertGreater(second[0]['id'], first[-1]['id'])
            for sql, index in [(history_sql, 'idx_credit_history'), (expiry_sql, 'idx_credit_expiry')]:
                cur.execute('EXPLAIN ANALYZE ' + sql)
                plan = cur.fetchone()['EXPLAIN']
                if os.getenv('CREDIT_LEDGER_TEST_PLANS'):
                    print(plan)
                self.assertIn(index, plan)
                self.assertNotIn('Sort:', plan)
            # Keep the test-only expired holds out of later independent scans.
            cur.connection.rollback()


    def test_reconciliation_lock_timeout(self):
        with tx() as cur:
            self.grant(cur)
            freeze(cur)
            cur.execute('UPDATE credit_order_items SET deadline_us=1 WHERE owner_id=%s', (OWNER,))

        @contextmanager
        def short_tx():
            with tx() as cur:
                cur.execute('SET SESSION innodb_lock_wait_timeout=1')
                yield cur

        def sweep():
            return ledger.reconcile_expired(
                short_tx, lock_original=lambda *_: OWNER+'jorder', record_release=lambda *_: None,
                budget_seconds=4)

        with tx() as cur:
            cur.execute('SELECT id FROM credit_accounts WHERE owner_id=%s FOR UPDATE', (OWNER,))
            result = sweep()
            self.assertEqual(result['failures'][0][1], 'credit_lock_conflict')
            self.assertEqual(ledger.balance(cur, OWNER)['frozen_units'], 1_000_000)
        self.assertEqual(sweep()['released'], 1)
        self.assertEqual(sweep()['released'], 0)

    def test_reconciliation_after_failure_and_competing_sweeps(self):
        with tx() as cur:
            self.grant(cur, 4_000_000)
            freeze(cur, count=4)
            deliver(cur, 'settled', '3')
            cur.execute("UPDATE credit_order_items SET deadline_us=1 WHERE owner_id=%s AND state='frozen'",
                        (OWNER,))

        def lock_original(cur, row):
            self.assertEqual(row['owner_id'], OWNER)
            return OWNER + 'jorder'

        def event(cur, row, receipt):
            self.assertEqual(receipt.reason, 'expired')
            if row['target'] == '0':
                raise ledger.LedgerError('fixture_event_failed')

        result = ledger.reconcile_expired(tx, lock_original=lock_original, record_release=event,
                                          budget_seconds=5, limit=2)
        self.assertEqual(result['released'], 1)
        self.assertEqual(result['failures'][0][1], 'fixture_event_failed')
        self.assertFalse(result['complete'])
        tail = ledger.reconcile_expired(tx, lock_original=lock_original, record_release=event,
                                        budget_seconds=5, limit=2, after=result['next_cursor'])
        self.assertEqual(tail['released'], 1)
        self.assertTrue(tail['complete'])
        with tx() as cur:
            self.assertEqual(ledger.balance(cur, OWNER)['frozen_units'], 1_000_000)
            self.assertEqual(len(ledger.expired(cur)), 1)

        gate = Barrier(2, timeout=3)

        def compete(cur, row):
            gate.wait()
            return lock_original(cur, row)

        def sweep():
            return ledger.reconcile_expired(tx, lock_original=compete, record_release=lambda *_: None,
                                            budget_seconds=5)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(sweep) for _ in range(2)]
            pages = [result.result() for result in results]
        self.assertEqual(sum(p['released'] for p in pages), 1)
        self.assertEqual(sum(p['skipped'] for p in pages), 1)
        with tx() as cur:
            self.assertFalse(deliver(cur, 'late', '0').can_publish)
            self.assertEqual(ledger.expired(cur), [])
            self.assertEqual(ledger.balance(cur, OWNER)['available_units'], 3_000_000)
            self.assertEqual(ledger.balance(cur, OWNER)['frozen_units'], 0)
            self.assertEqual(len(ledger.history(cur, OWNER)['items']), 6)


if __name__ == '__main__':
    with connect(admin=True) as admin, admin.cursor() as cursor:
        cursor.execute(f'CREATE DATABASE {DATABASE} CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        try:
            with tx() as fixture:
                schema = (ROOT / 'shared/schema.sql').read_text()
                fixture.execute(next(sql for sql in schema.split(';') if 'CREATE TABLE IF NOT EXISTS accounts (' in sql))
                fixture.execute(next(sql for sql in schema.split(';') if 'CREATE TABLE IF NOT EXISTS provider_attempts (' in sql))
                fixture.execute((ROOT / 'shared/provider_cost_schema.sql').read_text())
                for sql in (ROOT / 'shared/credit_schema.sql').read_text().split(';'):
                    if sql.strip():
                        fixture.execute(sql)
            unittest.main()
        finally:
            cursor.execute(f'DROP DATABASE {DATABASE}')

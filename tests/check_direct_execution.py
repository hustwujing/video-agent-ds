"""Disposable MySQL schema. No provider calls or production schema selection."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import os
from pathlib import Path
import sys
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from check_credit_ledger import DATABASE, connect, tx
from credit_case_evidence import CreditEvidence
from shared import credit_ledger as ledger, db, direct_execution as host, media_errors
from shared.credit_pricing import CreditPolicy
from shared.direct_media import Result
from shared.errors import OperationError
from shared.media_routes import AcceptedRequest, Adapter, ApprovedQuote, MediaRoute, RouteQuote, RouteRef, ReconciliationPolicy


def authorize(cur, execution):
    return execution.approved.quote.route


def prepare(cur, execution):
    return host.intent(cur, execution, authorize=authorize)


def setup(cur, role='video', *, account_scope='private'):
    owner, conversation, job, lease, approval = (uuid4().hex for _ in range(5))
    route = MediaRoute(ref=RouteRef('original', 'v1'), adapter=Adapter(role, 'test', 'v1'),
                       provider='test', region='east', account_scope=account_scope, endpoint_ref='private',
                       model='model', upstream_kind='model', upstream_id='id',
                       reconciliation=ReconciliationPolicy(
                           execution_mode="async" if role == "video" else "sync", progress_mode="stage"),
                       capability_version='c1', price_version='p1')
    approved = ApprovedQuote(RouteQuote(route, 3, 'a'*64, 'b'*64), approval)
    cur.execute("INSERT INTO accounts (id,username,password_hash) VALUES (%s,%s,'unused')", (owner, owner))
    cur.execute("INSERT INTO conversations (id,owner_id,title,session_id) VALUES (%s,%s,'test',%s)",
                (conversation, owner, conversation))
    cur.execute("""INSERT INTO approvals
                   (id,conversation_id,run_id,phase,consumed_job_id,dedupe_key,status,summary,scope)
                   VALUES (%s,%s,'run','design',%s,%s,'consumed','test',%s)""",
                (approval, conversation, job, approval, db.encode(dict(domain=role, shot_ids=['one'], quote_digest='b'*64))))
    cur.execute("""INSERT INTO media_jobs (id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,
                   generation_domain,payload,status,lease,lease_until) VALUES
                   (%s,%s,%s,%s,'run','run_generation',%s,%s,%s,'running',%s,NOW(6)+INTERVAL 1 MINUTE)""",
                (job, conversation, owner, owner, job, role, db.encode(dict(approval_id=approval)), lease))
    ledger.grant(cur, owner, 'grant', units=50_000, actor='test', evidence='fixture')
    policy = CreditPolicy(unit_weight=1, reference_weight=0, minimum=0)
    ledger.freeze(cur, owner, 'order', approval_id=approval, job_id=job, quote_digest='b'*64,
                  items=[ledger.Item('one', role, policy, 4 if role == 'video' else 1, 0, 120)])
    return host.Execution(owner_id=owner, conversation_id=conversation, job_id=job, lease=lease,
                          order_key='order', target='one', approved=approved, input_digest='a'*64)


def accepted(execution, attempt):
    return AcceptedRequest(execution.approved.quote.route, attempt.scope.request, execution.job_id)


def takeover(cur, execution):
    lease = uuid4().hex
    cur.execute('UPDATE media_jobs SET lease=%s WHERE id=%s', (lease, execution.job_id))
    return replace(execution, lease=lease)


def expire(cur, execution):
    cur.execute('UPDATE credit_order_items SET deadline_us=1 WHERE owner_id=%s', (execution.owner_id,))


class ExecutionTests(CreditEvidence, unittest.TestCase):
    ledger_database = DATABASE

    def test_concurrent_intent_and_unknown(self):
        with tx() as cur:
            e = setup(cur)
        barrier = Barrier(4, timeout=3)

        def claim(_):
            with tx() as cur:
                barrier.wait()
                return prepare(cur, e)

        with ThreadPoolExecutor(max_workers=4) as pool:
            claims = list(pool.map(claim, range(4)))
        self.assertEqual(sum(c.fresh for c in claims), 1)
        self.assertEqual(len({c.scope for c in claims}), 1)
        self.assertEqual(len({c.submission_trace for c in claims}), 1)
        trace = claims[0].submission_trace
        self.assertEqual(UUID(trace).version, 4)
        self.assertEqual(str(UUID(trace)), trace)
        incident = media_errors.capture(claims[0].scope, phase='submission', outcome='unknown',
                                        http_status=503, body={'error': {'message': 'prompt: private'}})
        with tx() as cur:
            host.observe(cur, e, Result('unknown', incident=incident, candidate_task_id='candidate'))
        with tx() as cur:
            current = prepare(cur, takeover(cur, e))
            self.assertFalse(current.fresh)
            self.assertIsNone(current.accepted)
            self.assertEqual(current.state, 'unknown')
            self.assertEqual(current.submission_trace, trace)
            self.assertEqual(current.incident.reference, incident.reference)
            self.assertNotIn('private', str(current.incident.private_record()))
            cur.execute('SELECT reconcile_at FROM provider_attempts WHERE job_id=%s LIMIT 2', (e.job_id,))
            self.assertEqual(list(cur.fetchall()), [{'reconcile_at': None}])

    def test_takeover_preserves_reservation_and_accepts_late_receipt(self):
        with tx() as cur:
            e = setup(cur)
            fresh = prepare(cur, e)
            same = prepare(cur, e)
            self.assertFalse(same.fresh)
            self.assertEqual(same.state, 'submitting')
            current = takeover(cur, e)
            cur.execute('SELECT pk_id,unconfirmed_until FROM provider_attempts WHERE job_id=%s', (e.job_id,))
            reservation = cur.fetchone()
        with self.assertRaises(RuntimeError), tx() as cur:
            self.assertEqual(prepare(cur, current).state, 'unknown')
            raise RuntimeError('takeover rollback')
        with tx() as cur:
            cur.execute('SELECT state FROM provider_attempts WHERE job_id=%s', (e.job_id,))
            self.assertEqual(cur.fetchone()['state'], 'submitting')
            recovered = host.intent(cur, current, authorize=None, recovery_only=True)
            self.assertFalse(recovered.fresh or recovered.settlement_due)
            self.assertEqual(recovered.state, 'unknown')
            self.assertEqual(recovered.submission_trace, fresh.submission_trace)
            self.assertEqual(recovered.scope, fresh.scope)
        with tx() as cur:
            cur.execute("""SELECT pk_id,unconfirmed_until FROM provider_attempts
                           WHERE job_id=%s AND state='unknown' AND reconcile_at IS NULL""", (e.job_id,))
            self.assertEqual(cur.fetchone(), reservation)
            original = accepted(e, fresh)
            late = host.observe(cur, e, Result('accepted', accepted=original))
            self.assertEqual(late.submission_trace, fresh.submission_trace)
            self.assertEqual(prepare(cur, takeover(cur, current)).accepted, original)

    def test_cost_projection_is_atomic_and_independent_of_hold(self):
        account = 'Original.bill'
        with tx() as cur:
            e = setup(cur, account_scope=account)
            fresh = prepare(cur, e)
            current = takeover(cur, e)
            self.assertEqual(prepare(cur, current).state, 'unknown')
            expire(cur, e)
            self.assertEqual(host.settle(cur, current, evidence='expiry').reason, 'expired')
            self.assertEqual(host.pending_costs(cur, account.lower()), [])
            pending = host.pending_costs(cur, account)
            self.assertEqual(pending, [dict(id=pending[0]['id'], job_id=e.job_id, target=e.target,
                                            submission_trace=fresh.submission_trace)])
            cur.execute('UPDATE direct_execution_bindings SET is_deleted=1 WHERE job_id=%s', (e.job_id,))

        def bill(cur, kind, value):
            return host.record_cost(cur, e, provider=e.route.provider, account_scope=account,
                                    request=e.request, task_id=None, evidence=e.job_id + kind,
                                    kind=kind, unit='CNY', amount=value)

        with tx() as cur:
            self.assertTrue(bill(cur, 'estimate', '1'))
            self.assertEqual(host.pending_costs(cur, account), pending)
        with self.assertRaises(RuntimeError), tx() as cur:
            self.assertTrue(bill(cur, 'charge', '0'))
            self.assertEqual(host.pending_costs(cur, account), [])
            raise RuntimeError('cost rollback')
        with tx() as cur:
            self.assertEqual(host.pending_costs(cur, account), pending)
            self.assertTrue(bill(cur, 'charge', '0'))
        with tx() as cur:
            self.assertFalse(bill(cur, 'charge', '0.00'))
            self.assertFalse(bill(cur, 'estimate', '1'))
            self.assertEqual(host.pending_costs(cur, account), [])
            self.assertEqual(ledger.balance(cur, e.owner_id)['available_units'], 50_000)

    def test_concurrent_confirm_and_reversal(self):
        account = 'concurrent'
        with tx() as cur:
            e = setup(cur, account_scope=account)
            prepare(cur, e)
        gate = Barrier(2, timeout=3)

        def bill(kind):
            with tx() as cur:
                if kind == 'charge':
                    gate.wait()
                return host.record_cost(cur, e, provider=e.route.provider, account_scope=account,
                                        request=e.request, task_id=None, evidence=e.job_id + kind,
                                        kind=kind, unit='CNY', amount='2')

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(bill, ['charge', 'charge'])), 1)
        self.assertTrue(bill('reverse'))
        with tx() as cur:
            self.assertEqual(host.pending_costs(cur, account), [])
            self.assertEqual(ledger.balance(cur, e.owner_id)['frozen_units'], 40_000)

    def test_pending_cost_bounds_and_index(self):
        with tx() as cur:
            for account, after, limit in [('x'*97, 0, 1), ('', 0, 1), ('x', False, 2), ('x', -1, 1),
                                          ('x', 2**63, 1), ('x', 0, True), ('x', 0, 0), ('x', 0, 101)]:
                with self.assertRaises(ValueError):
                    host.pending_costs(cur, account, after=after, limit=limit)
            with self.assertRaises(ValueError):
                prepare(cur, setup(cur, account_scope='x'*97))
            # Probe the index against skewed archived history in this fixture only.
            cur.executemany("""INSERT INTO direct_execution_bindings
                (job_id,target,attempt_id,credit_item_id,remote_identity,submission_lease_hash,binding,
                 submission_trace,account_scope,cost_pending,is_deleted)
                VALUES (%s,'one',%s,%s,%s,%s,JSON_OBJECT(),%s,'history',%s,1)""",
                [(uuid4().hex, -n, -n, db.fingerprint(n), 'f'*64, str(uuid4()), int(n % 10 == 0))
                 for n in range(1, 1021)])
            first = host.pending_costs(cur, 'history')
            self.assertEqual(len(first), 50)
            with patch.object(cur, 'execute', wraps=cur.execute) as recorded:
                second = host.pending_costs(cur, 'history', after=first[-1]['id'], limit=100)
            self.assertEqual(len(second), 52)
            ids = [row['id'] for row in first + second]
            self.assertEqual(ids, sorted(set(ids)))
            self.assertEqual(host.pending_costs(cur, 'history', after=ids[-1]), [])
            self.assertEqual(recorded.call_count, 1)
            sql, args = recorded.call_args.args
            cur.execute('EXPLAIN ANALYZE ' + sql, args)
            plan = cur.fetchone()['EXPLAIN']
            self.assertIn('ix_direct_pending_cost', plan)
            self.assertNotIn('Sort:', plan)
            self.assertNotIn('Table scan', plan)
            self.assertIn('rows=52 loops=1', plan)
            cur.connection.rollback()

    def test_rollback_and_budget(self):
        with tx() as cur:
            e = setup(cur)
        with self.assertRaises(RuntimeError), tx() as cur:
            self.assertTrue(prepare(cur, e).fresh)
            raise RuntimeError('rollback')
        with patch.dict(os.environ, XIAOBAI_PROVIDER_VIDEO_INFLIGHT_LIMIT='0'):
            with self.assertRaises(OperationError), tx() as cur:
                prepare(cur, e)
        with tx() as cur:
            attempt = prepare(cur, e)
            self.assertTrue(attempt.fresh)
        with patch.dict(os.environ, XIAOBAI_PROVIDER_VIDEO_INFLIGHT_LIMIT='0'), tx() as cur:
            self.assertFalse(prepare(cur, e).fresh)

    def test_late_receipt_and_lease(self):
        with tx() as cur:
            e = setup(cur)
            attempt = prepare(cur, e)
            original = accepted(e, attempt)
            current = takeover(cur, e)
        with self.assertRaises(db.LeaseLost), tx() as cur:
            prepare(cur, e)
        with tx() as cur:
            host.observe(cur, e, Result('accepted', accepted=original))
            resumed = prepare(cur, current)
            self.assertFalse(resumed.fresh)
            self.assertEqual(resumed.accepted, original)
        with self.assertRaises(OperationError), tx() as cur:
            host.observe(cur, current, Result('failed', accepted=replace(original, provider_task_id='other')))
        with tx() as cur:
            host.observe(cur, e, Result('succeeded', accepted=original), result_ref='artifact')
        delivery = host.Delivery('artifact', 'd'*64, 3)
        with self.assertRaises(db.LeaseLost), tx() as cur:
            host.settle(cur, e, evidence='publish', deliver=delivery)
        with self.assertRaises(RuntimeError), tx() as cur:
            self.assertTrue(host.settle(cur, current, evidence='publish', deliver=delivery).can_publish)
            raise RuntimeError('publication failed')
        with tx() as cur:
            self.assertEqual(ledger.balance(cur, e.owner_id)['frozen_units'], 40_000)
            self.assertEqual(prepare(cur, current).result_ref, 'artifact')
            decision = host.settle(cur, current, evidence='publish', deliver=delivery)
            self.assertTrue(decision.can_publish)
            self.assertEqual(ledger.balance(cur, e.owner_id)['available_units'], 20_000)
        with tx() as cur:
            self.assertTrue(host.settle(cur, current, evidence='publish', deliver=delivery).replayed)
        with self.assertRaises(OperationError), tx() as cur:
            host.settle(cur, current, evidence='publish', deliver=replace(delivery, digest='e'*64))

    def test_expired_hold_and_sync_recovery(self):
        with tx() as cur:
            e = setup(cur, 'image')
            self.assertTrue(prepare(cur, e).fresh)
            expire(cur, e)
        with tx() as cur:
            self.assertEqual(host.settle(cur, e, evidence='expiry').reason, 'expired')
            host.observe(cur, e, Result('succeeded'), result_ref='archived')
            replay = prepare(cur, e)
            self.assertEqual(host.settle(cur, e, evidence='expiry').reason, 'already_closed')
            self.assertEqual(replay.state, 'completed')
            self.assertFalse(replay.fresh)
            self.assertEqual(replay.result_ref, 'archived')
            late = host.settle(cur, e, evidence='late', deliver=host.Delivery('archived', 'e'*64, 1))
            self.assertFalse(late.can_publish)
            self.assertEqual(ledger.balance(cur, e.owner_id)['available_units'], 50_000)

    def test_cancelled_before_and_after_acceptance(self):
        for sent in (False, True):
            with tx() as cur:
                e = setup(cur)
                if sent:
                    original = accepted(e, prepare(cur, e))
                    host.observe(cur, e, Result('accepted', accepted=original))
                cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (e.job_id,))
            if not sent:
                with self.assertRaises(OperationError), tx() as cur:
                    prepare(cur, e)
            with tx() as cur:
                receipt = host.settle(cur, e, evidence='cancel')
                if sent:
                    self.assertEqual(receipt.reason, 'cannot_cancel')
                    self.assertTrue(prepare(cur, e).cancel_requested)
                    host.observe(cur, e, Result('cancelled', accepted=original))
                    receipt = host.settle(cur, e, evidence='terminal')
                self.assertTrue(receipt.posted)
                self.assertEqual(ledger.balance(cur, e.owner_id)['available_units'], 50_000)


    def test_stale_identity_and_foreign_task(self):
        with tx() as cur:
            e = setup(cur)
            second = setup(cur)
            attempt = prepare(cur, e)
            original = accepted(e, attempt)
            host.observe(cur, e, Result('accepted', accepted=original))
            other_attempt = prepare(cur, second)
        with self.assertRaises(OperationError), tx() as cur:
            other = replace(original, request_id=other_attempt.scope.request)
            host.observe(cur, second, Result('accepted', accepted=other))
        with self.assertRaises(OperationError), tx() as cur:
            prepare(cur, replace(e, owner_id=second.owner_id))
        with self.assertRaises(ValueError):
            replace(e, input_digest='f'*64)
        changed = replace(e.approved.quote, route=replace(e.route, region='elsewhere'))
        with self.assertRaises(OperationError), tx() as cur:
            prepare(cur, replace(e, approved=replace(e.approved, quote=changed)))
        with tx() as cur:
            self.assertIsNone(prepare(cur, second).accepted)
            self.assertEqual(host.intent(cur, e, authorize=None, recovery_only=True).accepted, original)
            host.observe(cur, e, Result('succeeded', accepted=original), result_ref='verified')
            stale = host.observe(cur, e, Result('pending', accepted=original))
            self.assertEqual(stale.state, 'completed')
        with self.assertRaises(OperationError), tx() as cur:
            host.observe(cur, e, Result('succeeded', accepted=original), result_ref='replaced')
        with self.assertRaises(OperationError), tx() as cur:
            host.observe(cur, e, Result('failed', accepted=original))

    def test_timeout_replay_after_cancellation(self):
        with tx() as cur:
            e = setup(cur)
            attempt = prepare(cur, e)
            original = accepted(e, attempt)
            host.observe(cur, e, Result('accepted', accepted=original))
            expire(cur, e)
            self.assertEqual(host.settle(cur, e, evidence='decision').reason, 'expired')
            self.assertTrue(host.settle(cur, e, evidence='decision').replayed)
            cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (e.job_id,))
            self.assertFalse(host.settle(cur, e, evidence='decision').posted)
            host.observe(cur, e, Result('succeeded', accepted=original), result_ref='late')
            self.assertFalse(host.settle(cur, e, evidence='decision').posted)
            self.assertEqual(ledger.balance(cur, e.owner_id)['available_units'], 50_000)
            self.assertEqual(len(ledger.history(cur, e.owner_id)['items']), 3)

    def test_approval_and_lease_fences(self):
        with tx() as cur:
            e = setup(cur)
            cur.execute("""UPDATE approvals SET scope=JSON_SET(scope,'$.quote_digest','changed')
                           WHERE id=%s""", (e.approved.approval_id,))
        with self.assertRaises(OperationError), tx() as cur:
            prepare(cur, e)
        with tx() as cur:
            other = setup(cur)
            cur.execute('UPDATE media_jobs SET lease_until=NOW(6) WHERE id=%s', (other.job_id,))
        with self.assertRaises(db.LeaseLost), tx() as cur:
            prepare(cur, other)

    def test_expiry_without_live_job(self):
        with tx() as cur:
            e = setup(cur)
            attempt = prepare(cur, e)
            expire(cur, e)
            cur.execute('UPDATE media_jobs SET lease=NULL,lease_until=NULL WHERE id=%s', (e.job_id,))

        def sweep(fence):
            def lock(cur, row):
                return host.lock_expired(cur, row, fence=fence)
            return ledger.reconcile_expired(tx, lock_original=lock, record_release=lambda *_: None,
                                            budget_seconds=3)

        self.assertEqual(sweep(lambda *_: False)['released'], 0)
        self.assertEqual(sweep(lambda cur, job: job == e.job_id)['released'], 1)
        self.assertEqual(sweep(lambda *_: True)['released'], 0)
        with tx() as cur:
            self.assertEqual(ledger.balance(cur, e.owner_id)['available_units'], 50_000)
            receipt = host.observe(cur, e, Result('accepted', accepted=accepted(e, attempt)))
            self.assertEqual(receipt.state, 'accepted')
            self.assertFalse(receipt.fresh)

    def test_closed_or_unbound(self):
        with tx() as cur:
            e = setup(cur)
        with self.assertRaises(OperationError), tx() as cur:
            host.intent(cur, e, authorize=authorize, recovery_only=True)
        with self.assertRaises(OperationError), tx() as cur:
            host.intent(cur, e, authorize=lambda *_: replace(e.route, price_version='new'))
        with tx() as cur:
            cur.execute("""INSERT INTO provider_attempts (job_id,request_key,media_kind,item_id)
                           VALUES (%s,'legacy','video','one')""", (e.job_id,))
        with self.assertRaises(OperationError), tx() as cur:
            prepare(cur, e)
        with tx() as cur:
            other = setup(cur)
            expire(cur, other)
        with self.assertRaises(OperationError), tx() as cur:
            prepare(cur, other)
        with tx() as cur:
            self.assertEqual(host.settle(cur, other, evidence='expired').reason, 'expired')

    def test_concurrent_capacity(self):
        with tx() as cur:
            first, second = setup(cur), setup(cur)
        gate = Barrier(2, timeout=3)

        def compete(e):
            try:
                with tx() as cur:
                    gate.wait()
                    return prepare(cur, e).fresh
            except OperationError as exc:
                self.assertEqual(exc.failure.code, 'direct_capacity')
                return False

        with tx() as cur:
            cur.execute("""SELECT pk_id FROM provider_attempts
                           WHERE state IN ('submitting','accepted','unknown') LIMIT 100""")
            available = len(cur.fetchall()) + 1
        with patch.dict(os.environ, XIAOBAI_PROVIDER_INFLIGHT_LIMIT=str(available)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sum(pool.map(compete, [first, second])), 1)

    def test_reject_unpublished_and_wrong_original(self):
        with tx() as cur:
            e = setup(cur)
            attempt = prepare(cur, e)
            original = accepted(e, attempt)
            host.observe(cur, e, Result('accepted', accepted=original))
        with self.assertRaises(OperationError), tx() as cur:
            host.settle(cur, e, evidence='absent', undeliverable=True)
        with self.assertRaises(OperationError), tx() as cur:
            host.settle(cur, e, evidence='unverified', deliver=host.Delivery('fake', 'f'*64, 1))
        with tx() as cur:
            host.observe(cur, e, Result('completed', accepted=original))
            self.assertFalse(host.settle(cur, e, evidence='observed').posted)
            self.assertTrue(host.settle(cur, e, evidence='archive-failed', undeliverable=True).posted)
            self.assertEqual(ledger.balance(cur, e.owner_id)['available_units'], 50_000)


@contextmanager
def isolated_schema():
    with connect(admin=True) as admin, admin.cursor() as cursor:
        cursor.execute(f'CREATE DATABASE {DATABASE} CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        try:
            with tx() as fixture:
                schema = (ROOT / 'shared/schema.sql').read_text()
                for table in ['accounts', 'conversations', 'approvals', 'media_jobs',
                              'media_admission', 'provider_attempts', 'turns', 'conversation_events']:
                    fixture.execute(next(s for s in schema.split(';') if f'CREATE TABLE IF NOT EXISTS {table} (' in s))
                for filename in ['credit_schema.sql', 'direct_execution_schema.sql']:
                    for sql in (ROOT / 'shared' / filename).read_text().split(';'):
                        if sql.strip():
                            fixture.execute(sql)
            # Keep the 100 video slots for the occupancy scan. Batch and
            # outcome fixtures reserve up to 20 image slots and 50 image RPM.
            with patch.dict(os.environ, XIAOBAI_PROVIDER_INFLIGHT_LIMIT='120',
                            XIAOBAI_PROVIDER_REQUESTS_PER_MINUTE='150',
                            XIAOBAI_PROVIDER_VIDEO_INFLIGHT_LIMIT='100',
                            XIAOBAI_PROVIDER_VIDEO_REQUESTS_PER_MINUTE='100'):
                yield
        finally:
            cursor.execute(f'DROP DATABASE {DATABASE}')



if __name__ == '__main__':
    with isolated_schema():
        with tx() as cur:
            cur.execute((ROOT / 'shared/provider_cost_schema.sql').read_text())
        unittest.main()

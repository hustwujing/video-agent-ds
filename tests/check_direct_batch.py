"""Deterministic quotation and disposable MySQL binding checks. No upstream calls."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import sys
from threading import Barrier
from time import monotonic
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from check_direct_execution import isolated_schema, tx, takeover, prepare
from shared import credit_ledger as ledger, db, direct_execution as host
from shared.credit_pricing import CreditPolicy
from shared.direct_batch import compile_batch
from shared.direct_media import Result
from shared.direct_plan import Plan
from shared.errors import OperationError
from test_direct_media_adapters import adapter, intents


def plans():
    route = adapter('openai-image').route
    sample = next(i for i in intents('openai-image') if not i.reference_png)
    first = Plan(owner_id=uuid4().hex, conversation_id=uuid4().hex, run_id='run1', revision=1, target='A',
                 route=route, selection_revision=3, intent=sample, ttl_seconds=120,
                 policy=CreditPolicy(unit_weight='1.00005', reference_weight=0, minimum=0))
    return first, replace(first, target='a', intent=replace(sample, prompt='Another prompt'))


class BatchChecks(unittest.TestCase):
    def test_reject_foreign_duplicate_mixed_or_oversized_groups(self):
        a, b = plans()
        for inputs in ([], [a, a], [a, None], [a] * 101, [replace(a, target='x' * 97)],
                       [a, replace(b, owner_id=uuid4().hex)], [a, replace(b, conversation_id=uuid4().hex)],
                       [a, replace(b, run_id='run2')], [a, replace(b, revision=2)],
                       [a, replace(b, route=replace(a.route, price_version='changed'))],
                       [a, replace(b, selection_revision=4)]):
            with self.assertRaises(ValueError):
                compile_batch(inputs)
        with patch.dict('os.environ', XIAOBAI_GENERATION_SCOPE_TARGET_LIMIT='1'):
            with self.assertRaises(ValueError):
                compile_batch([a, b])

    def test_sort_binding_and_rounded_units(self):
        a, b = plans()
        batch = compile_batch([b, a])
        self.assertEqual(batch, compile_batch((a, b)))
        self.assertEqual(batch.targets, ('A', 'a'))
        self.assertEqual(batch.units, 20002)
        self.assertEqual(batch.items, (a.compile().item, b.compile().item))
        scope = batch.scope()
        scope['direct_batch']['items'].clear()
        self.assertEqual(batch.scope(), compile_batch([a, b]).scope())
        self.assertNotIn(b.intent.prompt, db.encode(batch.scope()))
        for inputs in ([a], [a, replace(b, target='other')], [a, replace(b, ttl_seconds=1)],
                       [a, replace(b, intent=a.intent)], [a, replace(b, policy=replace(b.policy, minimum=1))]):
            self.assertNotEqual(batch.quote_digest, compile_batch(inputs).quote_digest)
        with self.assertRaises(ValueError):
            replace(batch, items=(replace(batch.items[0], ttl_seconds=1), batch.items[1]))
        with self.assertRaises(ValueError):
            batch.execution('other', approval_id='1'*32, job_id='2'*32, order_key='order', lease='3'*32)

    def test_full_precision_and_overflow(self):
        a, _ = plans()
        high = replace(a, policy=replace(a.policy, unit_weight='999999999999.9999'))
        inputs = [replace(high, target=f't{i}') for i in range(100)]
        batch = compile_batch(inputs)
        self.assertEqual(batch.units, 999_999_999_999_999_900)
        self.assertEqual(batch.scope()['direct_batch']['units'], str(batch.units))
        with patch.dict('os.environ', XIAOBAI_GENERATION_SCOPE_MAX_BYTES='4096'):
            with self.assertRaises(ValueError):
                compile_batch(inputs)
        video = replace(a, route=adapter('pixverse-v7').route, intent=next(intents('pixverse-v7')),
                        policy=high.policy)
        with self.assertRaises(ValueError):
            compile_batch([replace(video, target=f't{i}') for i in range(100)])


class BatchSqlChecks(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict('os.environ', XIAOBAI_PROVIDER_IMAGE_REQUESTS_PER_MINUTE='50',
                                    XIAOBAI_PROVIDER_IMAGE_INFLIGHT_LIMIT='20'))

    def bind(self, inputs, *, order_key='order'):
        self.plans = inputs
        batch = self.batch = compile_batch(self.plans)
        approval, job, lease = (uuid4().hex for _ in range(3))
        owner, cid = batch.owner_id, batch.conversation_id
        self.identifiers = dict(approval_id=approval, job_id=job, lease=lease, order_key=order_key)
        self.a = batch.execution(batch.targets[0], **self.identifiers)
        self.b = batch.execution(batch.targets[-1], **self.identifiers)
        with tx() as cur:
            if order_key == 'order':
                cur.execute("INSERT INTO accounts (id,username,password_hash) VALUES (%s,%s,'unused')", (owner, owner))
                cur.execute("INSERT INTO conversations (id,owner_id,title,session_id) VALUES (%s,%s,'test',%s)",
                            (cid, owner, cid))
                ledger.grant(cur, owner, 'grant', units=max(batch.units, 50_000), actor='test', evidence='fixture')
            cur.execute("""INSERT INTO approvals
                           (id,conversation_id,run_id,phase,consumed_job_id,dedupe_key,status,summary,scope)
                           VALUES (%s,%s,%s,'design',%s,%s,'consumed','test',%s)""",
                        (approval, cid, batch.run_id, job, approval, db.encode(batch.scope())))
            payload = dict(approval_id=approval, quote_digest=batch.quote_digest)
            cur.execute("""INSERT INTO media_jobs (id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,
                           generation_domain,payload,status,lease,lease_until) VALUES
                           (%s,%s,%s,%s,%s,'run_generation',%s,%s,%s,'running',%s,NOW(6)+INTERVAL 1 MINUTE)""",
                        (job, cid, owner, owner, batch.run_id, job, batch.domain, db.encode(payload), lease))
            ledger.freeze(cur, owner, order_key, approval_id=approval, job_id=job,
                          quote_digest=batch.quote_digest, items=batch.items)

    def test_wrong_batch_cross_item_role_and_legacy_downgrade(self):
        self.bind(plans())
        e = self.a
        forged = replace(e.approved.quote, route=replace(e.route, account_scope='other'))
        alternate = compile_batch([self.plans[0]]).execution(e.target, **self.identifiers)
        for invalid in (alternate, replace(e, target=self.b.target), replace(e, batch_digest=None),
                        replace(e, approved=replace(e.approved, quote=forged))):
            with self.assertRaises(OperationError), tx() as cur:
                prepare(cur, invalid)
        with tx() as cur:
            self.assertTrue(prepare(cur, e).fresh)

    def test_scope_payload_frozen_terms_or_total_mutation_denies_intent_and_settlement(self):
        self.bind(plans())
        e = self.a
        for sql, params in (
                ("UPDATE media_jobs SET payload=JSON_REMOVE(payload,'$.quote_digest') WHERE id=%s", (e.job_id,)),
                ("UPDATE approvals SET scope=JSON_REMOVE(scope,'$.direct_batch') WHERE id=%s", (e.approved.approval_id,)),
                ("UPDATE approvals SET scope=JSON_REMOVE(scope,'$.shot_ids[1]') WHERE id=%s", (e.approved.approval_id,)),
                ("UPDATE approvals SET scope=JSON_SET(scope,'$.shot_ids[1]','B') WHERE id=%s", (e.approved.approval_id,)),
                ("UPDATE approvals SET scope=JSON_SET(scope,'$.direct_batch.items[1][1]',true) WHERE id=%s",
                 (e.approved.approval_id,)),
                ("UPDATE approvals SET scope=JSON_SET(scope,'$.direct_batch.items[0][3]',1) WHERE id=%s",
                 (e.approved.approval_id,)),
                ("UPDATE credit_orders SET total_units=1 WHERE owner_id=%s", (e.owner_id,)),
                ("UPDATE credit_order_items SET amount_units=1 WHERE owner_id=%s", (e.owner_id,)),
                ("UPDATE credit_order_items SET unit_weight=1 WHERE owner_id=%s", (e.owner_id,))):
            for operation in (prepare, lambda c, x: host.settle(c, x, evidence='x', undeliverable=True)):
                with self.assertRaises(OperationError) as error, tx() as cur:
                    cur.execute(sql, params)
                    operation(cur, e)
                self.assertEqual(error.exception.failure.code, 'direct_identity_conflict')
        with tx() as cur:
            self.assertTrue(prepare(cur, e).fresh)

    def test_same_batch_four_claims_only_two_fresh(self):
        self.bind(plans())
        barrier = Barrier(4, timeout=3)

        def claim(execution):
            with tx() as cur:
                barrier.wait()
                return prepare(cur, execution)

        with ThreadPoolExecutor(max_workers=4) as pool:
            calls = list(pool.map(claim, (self.a, self.b, self.a, self.b)))
        self.assertEqual(len({x.submission_trace for x in calls}), 2)
        self.assertEqual(sum(x.fresh for x in calls), 2)
        self.assertEqual(calls[0].scope, calls[2].scope)
        self.assertEqual(calls[1].scope, calls[3].scope)
        self.assertNotEqual(calls[0].scope, calls[1].scope)

    def test_hundred_targets_retain_per_intent_query_bound_and_unique_reads(self):
        plan, _ = plans()
        self.bind([replace(plan, target=f't{i:03}') for i in range(100)])
        def measure(execution, *, cold):
            with tx() as cur:
                with patch.object(cur, 'execute', wraps=cur.execute) as recorded:
                    start = monotonic()
                    self.assertTrue(prepare(cur, execution).fresh)
                    elapsed = monotonic() - start
                checked = set()
                regular, initial = [], []
                for call in recorded.call_args_list:
                    sql = call.args[0]
                    if 'GET_LOCK(' in sql:
                        self.assertEqual(call.args[1][:4], ('media_admission', 'provider') * 2)
                        self.assertIn(call.args[1][4], (0, 1))
                        initial.append('GET_LOCK')
                        continue
                    if sql.startswith('INSERT INTO media_admission(resource)'):
                        self.assertEqual(call.args[1], ('provider',))
                        initial.append('INSERT')
                        continue
                    regular.append(sql)
                    for table in ('media_jobs', 'approvals', 'credit_orders', 'credit_order_items', 'media_admission'):
                        if table not in sql.split():
                            continue
                        cur.execute('EXPLAIN ANALYZE ' + sql, call.args[1])
                        plan_text = cur.fetchone()['EXPLAIN']
                        self.assertNotIn('Table scan', plan_text)
                        self.assertNotIn('Sort:', plan_text)
                        self.assertIn('rows=1 loops=1', plan_text)
                        checked.add(table)
                self.assertEqual(len(checked), 5)
                self.assertEqual(initial, ['GET_LOCK', 'INSERT'] if cold else [])
                self.assertLessEqual(len(regular), 16)
                print(f'100-target scope bytes={len(db.encode(self.batch.scope()).encode())} '
                      f'intent queries={recorded.call_count} initial={initial} elapsed_ms={elapsed * 1000:.2f}')
                return regular

        # The isolated schema starts empty. Commit the first intent before
        # measuring a second item under the existing admission row.
        cold = measure(self.a, cold=True)
        self.assertEqual(measure(self.b, cold=False), cold)
        e = self.b
        with patch.dict('os.environ', XIAOBAI_GENERATION_SCOPE_TARGET_LIMIT='1',
                        XIAOBAI_GENERATION_SCOPE_MAX_BYTES='4096'), tx() as cur:
            self.assertFalse(prepare(cur, e).fresh)

    def test_one_delivery_one_unknown_then_expiry_after_takeover(self):
        self.bind(plans())
        a, b = self.a, self.b
        with tx() as cur:
            self.assertTrue(prepare(cur, a).fresh)
            self.assertTrue(prepare(cur, b).fresh)
        with tx() as cur:
            host.observe(cur, a, Result('succeeded', artifact=b'fixture'), result_ref='original')
            delivery = host.Delivery('original', 'f'*64, quantity=1)
            self.assertTrue(host.settle(cur, a, evidence='publish', deliver=delivery).can_publish)
            self.assertFalse(host.settle(cur, a, evidence='publish', deliver=delivery).can_publish)
            b = takeover(cur, b)
        with tx() as cur:
            self.assertEqual(prepare(cur, b).state, 'unknown')
            self.assertEqual(ledger.balance(cur, b.owner_id)['frozen_units'], 10001)
            cur.execute("UPDATE credit_order_items SET deadline_us=1 WHERE owner_id=%s AND target=%s",
                        (b.owner_id, b.target))
            self.assertTrue(host.settle(cur, b, evidence='expire').posted)
            host.observe(cur, b, Result('succeeded', artifact=b'late'), result_ref='late')
            self.assertFalse(host.settle(cur, b, evidence='late', deliver=replace(delivery, result_ref='late')).posted)
            account = ledger.balance(cur, b.owner_id)
            self.assertEqual((account['available_units'], account['frozen_units']), (39999, 0))


if __name__ == '__main__':
    with isolated_schema():
        unittest.main()

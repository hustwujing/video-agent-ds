"""Unstarted direct jobs on a disposable MySQL schema only."""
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

from check_direct_batch import plans
from check_direct_execution import isolated_schema, tx
from scripts import credit_grants
from shared import credit_ledger as ledger, db, direct_order
from shared.direct_batch import compile_batch
from shared.credit_settlement import ProviderState


class Release(unittest.TestCase):
    def enqueue(self, count=2):
        template, _ = plans()
        batch = compile_batch([replace(template, target=f't{i:03}') for i in range(count)])
        self.batch = batch
        owner, cid = batch.owner_id, batch.conversation_id
        approval, job = uuid4().hex, uuid4().hex
        self.order = 'direct.' + approval
        self.args = dict(order_key=self.order, job_id=job, approval_id=approval, quote_digest=batch.quote_digest)
        self.grant = batch.units + 123
        with tx() as cur:
            cur.execute("INSERT INTO accounts (id,username,password_hash) VALUES (%s,%s,'unused')", (owner, owner))
            cur.execute("INSERT INTO conversations (id,owner_id,title,session_id) VALUES (%s,%s,'test',%s)",
                        (cid, owner, cid))
            scope = dict(batch.scope(), run_id=batch.run_id, phase='design', direct_plan_version=batch.revision)
            cur.execute("""INSERT INTO approvals
                           (id,conversation_id,run_id,phase,consumed_job_id,dedupe_key,status,summary,scope)
                           VALUES (%s,%s,%s,'design',%s,%s,'consumed','test',%s)""",
                        (approval, cid, batch.run_id, job, approval, db.encode(scope)))
            payload = dict(approval_id=approval, quote_digest=batch.quote_digest, _direct_order=self.order,
                           shot_ids=list(batch.targets), phase='design')
            cur.execute("""INSERT INTO media_jobs (id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,
                           generation_domain,payload,queue_deadline) VALUES
                           (%s,%s,%s,%s,%s,'run_generation',%s,%s,%s,NOW(6)+INTERVAL 1 MINUTE)""",
                        (job, cid, owner, owner, batch.run_id, job, batch.domain, db.encode(payload)))
            ledger.grant(cur, owner, 'grant', units=self.grant, actor='test', evidence='fixture')
            ledger.freeze(cur, owner, self.order, approval_id=approval, job_id=job,
                          quote_digest=batch.quote_digest, items=batch.items)

    def release(self, cur, reason='cancelled_before_send', **changes):
        cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE', (self.batch.conversation_id,))
        cur.execute('SELECT id FROM media_jobs WHERE id=%s FOR UPDATE', (self.args['job_id'],))
        return ledger.release_unstarted(cur, self.batch.owner_id, reason=reason, **(self.args | changes))

    def audit(self, cur):
        batch = credit_grants.Batch('grant', 'test', 'fixture', ((self.batch.owner_id, self.grant),))
        self.assertEqual(credit_grants._audit(cur, batch), {})

    def test_invalid_and_changed_identity_or_started_jobs_rejected(self):
        self.enqueue()
        job, owner, approval = self.args['job_id'], self.batch.owner_id, self.args['approval_id']
        with self.assertRaises(ValueError), tx() as cur:
            self.release(cur, 'delivered')
        for key in self.args:
            with self.assertRaises(ledger.LedgerError), tx() as cur:
                self.release(cur, **{key: 'a' * len(self.args[key])})
        for statement, args in (
                ("UPDATE media_jobs SET status='running' WHERE id=%s", (job,)),
                ("UPDATE media_jobs SET started_at=NOW(6) WHERE id=%s", (job,)),
                ("UPDATE media_jobs SET lease=%s WHERE id=%s", (uuid4().hex, job)),
                ("UPDATE media_jobs SET payload=JSON_REMOVE(payload,'$.shot_ids[0]') WHERE id=%s", (job,)),
                ("UPDATE approvals SET status='approved' WHERE id=%s", (approval,)),
                ("UPDATE approvals SET scope=JSON_REMOVE(scope,'$.direct_batch.items[0]') WHERE id=%s", (approval,)),
                ("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,is_deleted) "
                 "VALUES(%s,'old','image','t000',1)", (job,)),
                ("UPDATE credit_orders SET total_units=10 WHERE owner_id=%s", (owner,)),
                ("UPDATE credit_order_items SET unit_weight=9 WHERE owner_id=%s", (owner,)),
                ("UPDATE credit_order_items SET is_deleted=1 WHERE owner_id=%s AND target='t000'", (owner,)),
                ("UPDATE credit_order_items SET deadline_us=deadline_us+1000000 WHERE owner_id=%s", (owner,)),
                ("UPDATE credit_transactions SET request_hash=REPEAT('0',64) WHERE owner_id=%s AND kind='freeze'", (owner,)),
                ("UPDATE credit_transactions SET frozen_after=0 WHERE owner_id=%s AND kind='freeze'", (owner,)),
                ("UPDATE credit_transactions SET is_deleted=1 WHERE owner_id=%s AND kind='freeze'", (owner,)),
                ("UPDATE credit_accounts SET frozen_units=100 WHERE owner_id=%s", (owner,))):
            with self.subTest(statement=statement), self.assertRaises(ledger.LedgerError), tx() as cur:
                cur.execute(statement, args)
                self.release(cur)
        with tx() as cur:
            self.audit(cur)
            self.assertEqual(ledger.balance(cur, owner)['frozen_units'], self.batch.units)

    def test_partial_release_denies_batch(self):
        self.enqueue()
        with tx() as cur:
            ledger.resolve(cur, self.batch.owner_id, 'earlier', order_key=self.order, job_id=self.args['job_id'],
                           target='t000', provider=ProviderState.NOT_SENT, evidence='cancel', cancel_requested=True)
        with self.assertRaises(ledger.LedgerError), tx() as cur:
            self.release(cur)
        with tx() as cur:
            self.audit(cur)
            self.assertEqual(ledger.balance(cur, self.batch.owner_id)['frozen_units'], self.batch.amounts[-1])

    def test_rollback_timeout_replay_and_grant_audit(self):
        self.enqueue()
        with self.assertRaises(ledger.LedgerError), tx() as cur:
            self.release(cur, 'expired')
        with self.assertRaises(RuntimeError), tx() as cur:
            self.assertTrue(self.release(cur).posted)
            raise RuntimeError('after release before status')
        with tx() as cur:
            self.audit(cur)
            cur.execute('UPDATE media_jobs SET queue_deadline=NOW(6) WHERE id=%s', (self.args['job_id'],))
            first = self.release(cur, 'expired')
            self.assertTrue(first.posted)
            self.assertFalse(first.can_publish)
            self.assertEqual(sum(r['units'] for r in first.entries), self.batch.units)
        with tx() as cur:
            ledger.grant(cur, self.batch.owner_id, 'another', units=5, actor='test', evidence='fixture')
            replay = self.release(cur, 'expired')
            self.assertTrue(replay.replayed)
            self.assertEqual(replay.entries, first.entries)
            self.audit(cur)
            facts = direct_order.customer_item(cur, self.batch.owner_id, self.order, 't001')
            self.assertEqual((facts['stage'], facts['reason'], facts['bearer']), ('expired', 'expired', 'none'))
        with self.assertRaises(ledger.LedgerError), tx() as cur:
            self.release(cur, 'undeliverable')

    def test_concurrent_cancellation_and_history(self):
        self.enqueue()
        barrier = Barrier(4, timeout=5)
        def cancel(_):
            with tx() as cur:
                barrier.wait()
                return self.release(cur)
        with ThreadPoolExecutor(max_workers=4) as pool:
            calls = list(pool.map(cancel, range(4)))
        self.assertEqual(sum(c.posted for c in calls), 1)
        self.assertTrue(all(c.entries == calls[0].entries for c in calls))
        with tx() as cur:
            self.audit(cur)
            for target in self.batch.targets:
                facts = direct_order.customer_item(cur, self.batch.owner_id, self.order, target)
                self.assertEqual((facts['stage'], facts['net_units']), ('cancelled', 0))

    def test_constant_roundtrips_one_and_hundred(self):
        counts = []
        for size in (1, 100):
            self.enqueue(size)
            owner = self.batch.owner_id
            with tx() as cur:
                with patch.object(cur, 'execute', wraps=cur.execute) as recorded:
                    start = monotonic()
                    result = self.release(cur, 'undeliverable')
                    elapsed = monotonic() - start
                counts.append(recorded.call_count - 2)
                self.assertEqual(len(result.entries), size)
                self.assertEqual([r['target'] for r in result.entries], list(self.batch.targets))
                self.assertEqual([r['part'] for r in result.entries], [0] * size)
                self.assertEqual(len({r['op_key'] for r in result.entries}), size)
                self.assertEqual(ledger.balance(cur, owner), dict(available_units=self.grant, frozen_units=0,
                                                                 version=size + 2))
                self.audit(cur)
                first = direct_order.customer_item(cur, owner, self.order, 't000')
                self.assertEqual((first['stage'], first['reason']), ('failed', 'undeliverable'))
                print(f'release size={size} statements={counts[-1]} elapsed_ms={elapsed*1000:.2f}')
        self.assertEqual(counts[0], counts[1])
        self.assertLessEqual(counts[1], 16)


if __name__ == '__main__':
    with isolated_schema():
        unittest.main()

"""Run only against a newly created, random, loopback MySQL schema."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import sys
from threading import Barrier
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import check_credit_ledger as fixture
from scripts import credit_grants as grants
from credit_case_evidence import CreditEvidence
from shared import credit_ledger as ledger, db
from shared.credit_pricing import CreditPolicy
from shared.credit_settlement import DeliveryState, ProviderState


def manifest(*owners):
    return dict(batch='test-001', actor='operator-test', evidence='approval-test',
                grants=[dict(owner_id=owner, credits='12.0001') for owner in owners])


def invoke(batch, *args):
    raw = batch if isinstance(batch, bytes) else json.dumps(batch).encode()
    output = io.StringIO()
    with redirect_stdout(output):
        status = grants.main(args, io.BytesIO(raw))
    return status, json.loads(output.getvalue())


class GrantTests(CreditEvidence, unittest.TestCase):
    ledger_database = fixture.DATABASE

    def setUp(self):
        self.assertEqual(os.environ.get('XIAOBAI_DB_NAME'), fixture.DATABASE)
        self.owners = sorted(uuid.uuid4().hex for _ in range(3))
        with fixture.tx() as cur:
            cur.executemany("INSERT INTO accounts(id,username,password_hash) VALUES (%s,%s,'unused')",
                            [(owner, owner) for owner in self.owners])
        self.batch = manifest(*self.owners)

    def preview(self):
        status, report = invoke(self.batch)
        self.assertEqual(status, 0, report)
        return report['digest']

    def test_validation_before_sql(self):
        owner = self.owners[0]
        bad = [manifest(), manifest('1'), manifest('A'*32), manifest(owner, owner),
               manifest(*(uuid.uuid4().hex for _ in range(101))),
               dict(self.batch, actor=''), dict(self.batch, batch='*'), dict(self.batch, evidence=False),
               dict(self.batch, all=True), b'{"batch":0,"batch":1}', b'[' * 1000, b' ' * 17000]
        for credits in [0, True, 3.1, '', '-2', '0', '1.00001', '100000000000000', '1e2']:
            bad.append(dict(self.batch, grants=[dict(owner_id=owner, credits=credits)]))
        with patch.object(db, 'connect') as connect:
            for data in bad:
                self.assertNotEqual(invoke(data)[0], 0)
            self.assertNotEqual(invoke(self.batch, '--apply', 'a'*64)[0], 0)
            connect.assert_not_called()
        with fixture.tx() as cur:
            cur.execute('SELECT 1 FROM credit_accounts WHERE owner_id IN (%s,%s,%s) LIMIT 1', self.owners)
            self.assertIsNone(cur.fetchone())

    def test_inactive_and_exact_id(self):
        with fixture.tx() as cur:
            cur.execute("UPDATE accounts SET is_deleted=1 WHERE id=%s", (self.owners[-1],))
        for batch in [self.batch, manifest(uuid.uuid4().hex)]:
            self.assertEqual(invoke(batch)[1]['error'], 'owner_missing')

    def test_resume_and_conflicts(self):
        digest = self.preview()
        self.assertEqual(invoke(self.batch, '--verify')[1]['pending'], 3)
        with fixture.tx() as cur:
            cur.execute('SELECT id FROM credit_accounts WHERE owner_id IN %s LIMIT 4', (self.owners,))
            self.assertFalse(cur.fetchall())
        original = ledger.grant

        def interrupt(cur, owner, *args, **kwargs):
            receipt = original(cur, owner, *args, **kwargs)
            if owner == self.owners[1]:
                raise RuntimeError('PRIVATE SQL failure')
            return receipt

        with patch.object(ledger, 'grant', interrupt):
            status, result = invoke(self.batch, '--apply', digest)
        self.assertNotEqual(status, 0)
        self.assertNotIn('PRIVATE', str(result))
        self.assertNotIn(self.owners[1], str(result))
        self.assertEqual(invoke(self.batch, '--verify')[1]['pending'], 2)
        changed = manifest(*self.owners)
        changed['grants'][0]['credits'] = '9'
        for conflict in [changed, dict(self.batch, actor='other'), dict(self.batch, evidence='other')]:
            self.assertEqual(invoke(conflict)[1]['error'], 'credit_key_conflict')
        self.batch['grants'].reverse()
        self.assertEqual(self.preview(), digest)
        self.assertEqual(invoke(self.batch, '--apply', digest)[1]['posted'], 2)
        self.assertEqual(invoke(self.batch, '--apply', digest)[1]['posted'], 0)
        self.assertEqual(invoke(self.batch, '--verify')[0], 0)
        with fixture.tx() as cur:
            for owner in self.owners:
                self.assertEqual(ledger.balance(cur, owner), dict(version=1, available_units=120001, frozen_units=0))

    def test_concurrent_operators(self):
        digest = self.preview()
        gate = Barrier(2, timeout=5)

        def execute():
            gate.wait()
            return grants.run(grants.parse(json.dumps(self.batch).encode()), apply=digest)

        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = [pool.submit(execute) for _ in range(2)]
            self.assertEqual(sum(f.result(timeout=20)['posted'] for f in replies), 3)
        self.assertEqual(invoke(self.batch, '--verify')[0], 0)
        self.assertEqual(invoke(self.batch, '--apply', digest)[1]['posted'], 0)

    def test_disconnect_after_commit(self):
        digest = self.preview()
        original = db.tx
        calls = 0

        @contextmanager
        def disconnected():
            nonlocal calls
            with original() as cur:
                yield cur
            calls += 1
            if calls == 2:  # Snapshot, then the first real posting has committed.
                raise ConnectionError('lost acknowledgement')

        with patch.object(db, 'tx', disconnected):
            status, result = invoke(self.batch, '--apply', digest)
        self.assertNotEqual(status, 0)
        self.assertTrue(result['verify_original'])
        self.assertEqual(invoke(self.batch, '--verify')[1]['pending'], 2)
        self.assertEqual(invoke(self.batch, '--apply', digest)[1]['posted'], 2)
        self.assertEqual(invoke(self.batch, '--verify')[0], 0)

    def test_maximum_batch_and_read_bounds(self):
        users = [uuid.uuid4().hex for _ in range(grants.MAX_USERS)]
        with fixture.tx() as cur:
            cur.executemany("INSERT INTO accounts(id,username,password_hash) VALUES (%s,%s,'unused')",
                            [(owner, owner) for owner in users])
        self.batch = manifest(*users)
        digest = self.preview()
        status, result = invoke(self.batch, '--apply', digest)
        self.assertEqual(status, 0, result)
        self.assertEqual(result['posted'], 100)
        self.assertEqual(result['credits'], '1200.0100')
        with patch.object(grants, 'MAX_ROWS', 100):
            self.assertEqual(invoke(dict(self.batch, batch='next'))[1]['error'], 'audit_limit')
        policy = CreditPolicy(unit_weight=1, reference_weight=0, minimum=0)
        with fixture.tx() as cur:
            for owner in users:
                ledger.freeze(cur, owner, 'order', approval_id=owner, job_id=owner, quote_digest='1'*64,
                              items=[ledger.Item('single', 'video', policy, 3, 0, 120)])
        with patch.object(grants, 'MAX_ROWS', 199):
            self.assertEqual(invoke(self.batch, '--verify')[1]['error'], 'audit_limit')
        self.assertEqual(invoke(self.batch, '--verify')[0], 0)
        if os.getenv('CREDIT_GRANTS_TEST_PLANS') == '1':
            read = grants._read

            def observe(cur, sql, owners, limit=grants.MAX_ROWS):
                cur.execute('EXPLAIN ANALYZE ' + sql, (owners, limit + 1))
                plan = next(iter(cur.fetchone().values()))
                index = re.search(r'FORCE INDEX\((\w+)\)', sql).group(1)
                rows = re.findall(r'actual time=[^)]*?rows=(\d+) loops=(\d+)', plan)
                print(index, 'actual_rows_loops', rows, 'sort', 'Sort:' in plan, file=sys.stderr)
                self.assertIn(index, plan)
                return read(cur, sql, owners, limit)
            with patch.object(grants, '_read', observe):
                self.assertEqual(invoke(self.batch, '--verify')[0], 0)

    def test_overflow_and_archived_receipt(self):
        self.batch = manifest(self.owners[0])
        self.batch['grants'][0]['credits'] = '99999999999999.9999'
        self.assertEqual(invoke(self.batch, '--apply', self.preview())[0], 0)
        self.assertEqual(invoke(dict(self.batch, batch='next'))[1]['error'], 'credit_range')
        with fixture.tx() as cur:
            cur.execute("UPDATE credit_transactions SET is_deleted=1 WHERE owner_id=%s", (self.owners[0],))
        self.assertEqual(invoke(self.batch, '--verify')[1]['error'], 'ledger_mismatch')

    def test_direct_delivery_mismatch_and_overdue(self):
        owner = self.owners[0]
        self.assertEqual(invoke(self.batch, '--apply', self.preview())[0], 0)
        policy = CreditPolicy(unit_weight=1, reference_weight=0, minimum=0)
        with fixture.tx() as cur:
            ledger.freeze(cur, owner, 'direct.test', approval_id=owner, job_id=owner, quote_digest='1'*64,
                          items=[ledger.Item(t, 'video', policy, 3, 0, 120) for t in ('one', 'two')])
            cur.execute("UPDATE credit_order_items SET deadline_us=1 WHERE owner_id=%s AND target='two'", (owner,))
        status, report = invoke(self.batch, '--verify')
        self.assertEqual(status, 0, report)
        self.assertEqual(report['audit']['overdue_items'], 1)
        self.assertEqual(report['audit']['overdue_units'], '30000')
        with fixture.tx() as cur:
            ledger.resolve(cur, owner, 'done', target='one', order_key='direct.test', job_id=owner,
                           provider=ProviderState.COMPLETED, delivery=DeliveryState.PUBLISHING,
                           quantity=2, evidence='delivery')
        self.assertEqual(invoke(self.batch, '--verify')[1]['error'], 'ledger_mismatch')
        with fixture.tx() as cur:
            cur.execute("SELECT id,target FROM credit_order_items WHERE owner_id=%s LIMIT 2", (owner,))
            items = cur.fetchall()
            cur.executemany("""INSERT INTO direct_execution_bindings
                (job_id,target,attempt_id,credit_item_id,remote_identity,submission_lease_hash,binding,
                 submission_trace,account_scope,result_ref,delivery_digest,delivery_evidence)
                VALUES (%s,%s,%s,%s,%s,%s,JSON_OBJECT(),%s,'scope','ref',%s,'delivery')""",
                [(owner, r['target'], r['id'], r['id'], db.fingerprint(r['id']), 'f'*64, str(uuid.uuid4()), 'a'*64)
                 for r in items])
        self.assertEqual(invoke(self.batch, '--verify')[1]['error'], 'ledger_mismatch')
        with fixture.tx() as cur:
            cur.execute("""UPDATE direct_execution_bindings SET delivery_evidence=NULL,delivery_digest=NULL
                           WHERE job_id=%s AND target='two'""", (owner,))
        self.assertEqual(invoke(self.batch, '--verify')[0], 0)

    def test_real_order_refund_and_drift(self):
        owner = self.owners[0]
        digest = self.preview()
        self.assertEqual(invoke(self.batch, '--apply', digest)[0], 0)
        policy = CreditPolicy(unit_weight=1, reference_weight=0, minimum=0)
        with fixture.tx() as cur:
            ledger.freeze(cur, owner, 'order', approval_id=owner, job_id=owner, quote_digest='1'*64,
                          items=[ledger.Item(t, 'video', policy, 3, 0, 120) for t in ('one', 'two')])
            ledger.resolve(cur, owner, 'done', target='one', order_key='order', job_id=owner,
                           provider=ProviderState.COMPLETED, delivery=DeliveryState.PUBLISHING,
                           quantity=2, evidence='delivery')
            ledger.refund(cur, owner, 'refund', order_key='order', target='one', settlement_key='done',
                          units=5000, actor='admin', evidence='refund')
        self.assertEqual(invoke(self.batch, '--verify')[0], 0)
        with fixture.tx() as cur:
            cur.execute('UPDATE credit_accounts SET frozen_units=frozen_units+1 WHERE owner_id=%s', (owner,))
        self.assertEqual(invoke(self.batch, '--verify')[1]['error'], 'ledger_mismatch')
        with fixture.tx() as cur:
            cur.execute('UPDATE credit_accounts SET frozen_units=frozen_units-1 WHERE owner_id=%s', (owner,))
            cur.execute("UPDATE credit_order_items SET refunded_units=0 WHERE owner_id=%s AND target='one'", (owner,))
        self.assertEqual(invoke(self.batch, '--apply', digest)[1]['error'], 'ledger_mismatch')


if __name__ == '__main__':
    database = fixture.DATABASE
    if not re.fullmatch('xiaobai_claim_check_credits_[0-9a-f]{16}', database):
        raise RuntimeError('Disposable test schema required')
    with fixture.connect(admin=True) as admin, admin.cursor() as cursor:
        cursor.execute(f'CREATE DATABASE {database} CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        try:
            with fixture.tx() as cur:
                cur.execute((ROOT / 'shared/direct_execution_schema.sql').read_text())
                schema = (ROOT / 'shared/schema.sql').read_text()
                cur.execute(next(sql for sql in schema.split(';') if 'CREATE TABLE IF NOT EXISTS accounts (' in sql))
                for sql in (ROOT / 'shared/credit_schema.sql').read_text().split(';'):
                    if sql.strip():
                        cur.execute(sql)
            with patch.dict(os.environ, XIAOBAI_DB_HOST='127.0.0.1', XIAOBAI_DB_NAME=database,
                            XIAOBAI_DB_USER='root', XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD']):
                unittest.main()
        finally:
            cursor.execute(f'DROP DATABASE {database}')

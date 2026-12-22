"""ASGI and SQL regression using only synthetic sessions in a disposable schema."""
import asyncio
from datetime import datetime
from unittest.mock import patch
from uuid import uuid4
import unittest

import httpx
from pymysql.err import OperationalError

from check_direct_execution import ROOT, accepted, expire, isolated_schema, prepare, setup, tx
from check_direct_order import publish, refund

from api import main
from shared import accounts, credit_ledger as ledger, credit_views, db, direct_execution as host
from shared.api_gate import Gate
from shared.credit_pricing import MAX_CREDIT_UNITS, CreditPolicy
from shared.direct_media import Result

BASE = '/api/credits/'


def login(cur, uid):
    token = uuid4().hex
    cur.execute('INSERT INTO login_sessions(token_hash,owner_id,expires) VALUES(%s,%s,NOW(6)+INTERVAL 1 MINUTE)',
                (accounts.token_hash(token), uid))
    return token


class CreditViews(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(db, 'tx', tx))
        self.enterContext(patch.object(db, 'connect', side_effect=AssertionError('non-fixture database')))
        self.enterContext(patch('api.auth.live_state.cache_session'))
        self.enterContext(patch('api.main.request_gate', Gate()))
        self.enterContext(patch('api.observability.obs.debug_enabled', return_value=True))
        self.capture = self.enterContext(patch('api.observability.obs.capture'))
        self.enterContext(patch('api.observability.obs.event'))

    def get(self, path, token=None, status=200):
        async def call():
            cookies = {'xiaobai_session': token} if token else {}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                                         base_url='http://test', cookies=cookies) as client:
                return await client.get(BASE + path)
        response = asyncio.run(call())
        self.assertEqual(response.status_code, status, response.text)
        self.assertIn('no-store', response.headers.get('cache-control', ''))
        self.capture.assert_not_called()
        self.assertEqual(main.request_gate.inflight, 0)
        result = response.json()
        if status != 200:
            self.assertEqual(result['error']['side_effect_state'], 'none')
            self.assertEqual(result['error']['reference'], response.headers['x-trace-id'])
            if status == 503:
                self.assertIn('retry-after', response.headers)
        return result

    def test_session_scope_paging_and_rate(self):
        with tx() as cur:
            a = setup(cur)
            b = uuid4().hex
            ta, tb = login(cur, a.owner_id), login(cur, b)
        for path in ('balance', 'transactions', 'orders/order'):
            self.get(path, status=401)
        self.get('orders/order', tb, 404)
        self.get('orders/missing', ta, 404)
        unopened = self.get('balance', tb)
        self.assertNotEqual(unopened['account_ref'], self.get('balance', ta)['account_ref'])
        self.assertEqual(unopened, dict(account_exists=False, available='0.0000', frozen='0.0000',
                                        version='0', account_ref=unopened['account_ref']))
        self.assertEqual(self.get('transactions', tb)['items'], [])
        first = self.get('transactions?page_size=1', ta)
        self.assertTrue(first['has_more'])
        self.assertEqual(first['items'][0]['kind'], 'freeze')
        cursor = first['next_cursor']
        self.get('transactions?cursor=' + cursor, tb, 422)
        for path in ('transactions?page_size=-1', 'transactions?page_size=101', 'transactions?cursor=bad',
                     'transactions?page_size=1&page_size=1', 'orders/bad!', 'balance?owner_id=' + a.owner_id):
            self.get(path, ta, 422)
        with tx() as cur:
            cur.execute('UPDATE login_sessions SET is_deleted=1 WHERE owner_id=%s', (b,))
        self.get('balance', tb, 401)
        with patch.object(db, 'tx', side_effect=AssertionError('must reject before authentication')):
            main.request_gate.rates['read'] = 0
            for path in ('balance', 'orders/cancel', 'orders/files', 'orders/events', 'transactions'):
                self.assertEqual(Gate.category('GET', BASE + path), 'read')
                self.get(path, ta, 503)

    def test_mismatch_storage_outage_and_archived_account_do_not_zero(self):
        with tx() as cur:
            e, _ = publish(cur)
            token = login(cur, e.owner_id)
            cur.execute('UPDATE direct_execution_bindings SET attempt_id=4611686018427387904 WHERE job_id=%s', (e.job_id,))
        self.get('orders/order', token, 409)
        with patch.object(ledger, 'balance', side_effect=OperationalError(2013, 'private connection detail')):
            result = self.get('balance', token, 503)
            self.assertNotIn('private', str(result))
            self.assertNotIn('available', result)
        with tx() as cur:
            cur.execute('UPDATE credit_accounts SET is_deleted=1 WHERE owner_id=%s', (e.owner_id,))
        self.get('balance', token, 409)

    def test_pending_expired_and_late_receipt(self):
        with tx() as cur:
            e = setup(cur)
            original = accepted(e, prepare(cur, e))
            token = login(cur, e.owner_id)
            expire(cur, e)
        row = self.get('orders/order', token)['items'][0]
        self.assertEqual((row['state'], row['stage'], row['bearer'], row['difference']),
                         ('frozen', 'expired', 'pending', None))
        self.assertIn('待解冻', row['stage_message'])
        with tx() as cur:
            host.settle(cur, e, evidence='expire')
        before = self.get('orders/order', token)
        self.assertEqual(before['items'][0]['bearer'], 'platform')
        self.assertEqual(before['released'], '4.0000')
        with tx() as cur:
            host.observe(cur, e, Result('accepted', accepted=original))
            host.observe(cur, e, Result('succeeded', accepted=original), result_ref='private-late')
        self.assertEqual(before, self.get('orders/order', token))

    def test_refund_snapshot_privacy_and_ledger(self):
        with tx() as cur:
            e, key = publish(cur)
            token = login(cur, e.owner_id)
        first = self.get('transactions?page_size=2', token)
        self.assertEqual([r['kind'] for r in first['items']], ['release', 'settle'])
        with tx() as cur:
            # Open the HTTP reader in the normal READ COMMITTED environment.
            # Inject a commit between balance and items. No writer may be blocked.
            execute = cur.execute
            def commit_during_read(sql, *args):
                if 'FROM credit_order_items' in sql:
                    with tx() as second:
                        refund(second, e, key, 1234)
                return execute(sql, *args)
            with patch.object(cur, 'execute', side_effect=commit_during_read):
                before = credit_views.order(cur, e.owner_id, e.order_key)
        self.assertEqual((before['version'], before['net'], before['items'][0]['bearer']), ('4', '3.0000', 'user'))
        current = self.get('orders/order', token)
        item = current['items'][0]
        self.assertEqual((current['net'], current['version'], item['bearer']), ('2.8766', '5', 'shared'))
        self.assertEqual(item['difference'], '1.1234')
        self.assertEqual(item['released'], '1.0000')
        self.assertEqual(item['refunded'], '0.1234')
        self.assertIsNotNone(datetime.fromisoformat(item['deadline']).tzinfo)
        with tx() as cur:
            refund(cur, e, key, 28766)
            cur.execute('UPDATE media_jobs SET is_deleted=1 WHERE id=%s', (e.job_id,))
            cur.execute('UPDATE provider_attempts SET is_deleted=1 WHERE job_id=%s', (e.job_id,))
        last = self.get('orders/order', token)
        self.assertEqual((last['items'][0]['bearer'], last['net']), ('platform', '0.0000'))
        second = self.get('transactions?cursor=' + first['next_cursor'], token)
        self.assertFalse(second['has_more'])
        self.assertIsNone(second['next_cursor'])
        self.assertEqual([r['kind'] for r in second['items']], ['freeze', 'grant'])
        history = self.get('transactions', token)
        self.assertEqual([r['version'] for r in history['items']], list('654321'))
        self.assertEqual(self.get('balance', token), dict(account_exists=True, available='5.0000',
                         frozen='0.0000', version='6', account_ref=last['account_ref']))
        self.assertEqual(history['account_ref'], last['account_ref'])
        for movement in history['items']:
            self.assertIsNotNone(datetime.fromisoformat(movement['created_at']).tzinfo)
        for hidden in ('private', 'attempt_id', e.job_id, e.owner_id, 'diagnostics', 'cost', 'actor',
                       'quote_digest', 'op_key', 'evidence', 'decision_key', 'request_hash', 'result_ref'):
            self.assertNotIn(hidden, str((history, current, last)))

    def test_max_amount_and_same_timestamp(self):
        with tx() as cur:
            uid = uuid4().hex
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES (%s,%s,'unused')", (uid, uid))
            token = login(cur, uid)
            ledger.grant(cur, uid, 'first', units=MAX_CREDIT_UNITS-1, actor='test', evidence='fixture')
            ledger.grant(cur, uid, 'other', units=1, actor='test', evidence='fixture')
            cur.execute('UPDATE credit_transactions SET ctime=NOW(6) WHERE owner_id=%s', (uid,))
        self.assertEqual(self.get('balance', token)['available'], '99999999999999.9999')
        page = self.get('transactions?page_size=1', token)
        self.assertEqual(page['items'][0]['amount'], '0.0001')
        prior = self.get('transactions?cursor=' + page['next_cursor'], token)
        self.assertEqual(prior['items'][0]['amount'], '99999999999999.9998')

    def test_max_batch_fixed_budget_and_plans(self):
        with tx() as cur:
            e = setup(cur)
            token = login(cur, e.owner_id)
            # A synthetic second batch with the same authenticated user.
            job = uuid4().hex
            cur.execute("""INSERT INTO media_jobs
                           (id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,generation_domain,payload)
                           VALUES (%s,%s,%s,%s,'run','run_generation',%s,'video',JSON_OBJECT())""",
                        (job, e.conversation_id, e.owner_id, job, job))
            ledger.grant(cur, e.owner_id, 'more', units=1_000_000, actor='fixture', evidence='fixture')
            policy = CreditPolicy(unit_weight=1, reference_weight=0, minimum=0)
            items = [ledger.Item(str(i), 'video', policy, 1, 0, 300) for i in range(100)]
            ledger.freeze(cur, e.owner_id, 'big', approval_id=uuid4().hex, job_id=job,
                          quote_digest='a'*64, items=items)
            for item in items:
                ledger.resolve(cur, e.owner_id, uuid4().hex, order_key='big', job_id=job,
                               target=item.target, provider=ledger.ProviderState.NOT_SENT,
                               evidence='fixture', cancel_requested=True)
        order = self.get('orders/big', token)
        self.assertEqual(len(order['items']), 100)
        self.assertEqual(order['released'], '100.0000')
        self.assertTrue(all(i['bearer'] == 'none' and i['stage'] == 'cancelled' for i in order['items']))
        with tx() as cur:
            with patch.object(cur, 'execute', wraps=cur.execute) as records:
                credit_views.order(cur, e.owner_id, 'big')
                self.assertLessEqual(records.call_count, 8)
                credit_views.transactions(cur, e.owner_id, limit=100)
                credit_views.balance(cur, e.owner_id)
            for call in records.call_args_list:
                sql, *args = call.args
                if sql.startswith('SET '):
                    continue
                self.assertNotRegex(sql.upper(), r'JOIN|OFFSET|FOR SHARE|FOR UPDATE|SELECT \*|RECEIPT|DIAGNOSTICS')
                cur.execute('EXPLAIN ANALYZE ' + sql, *args)
                plan = cur.fetchone()['EXPLAIN']
                self.assertNotIn('Table scan', plan)
                self.assertNotIn('Sort:', plan)


if __name__ == '__main__':
    with isolated_schema():
        with tx() as cur:
            cur.execute(next(s for s in (ROOT / 'shared/schema.sql').read_text().split(';')
                             if 'CREATE TABLE IF NOT EXISTS login_sessions (' in s))
        unittest.main()

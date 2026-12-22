"""ASGI and SQL regression using only synthetic sessions in a disposable schema."""
import asyncio
from datetime import datetime
import json
import logging
import os
import socket
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4
import unittest

import httpx

from check_direct_execution import DATABASE, ROOT, accepted, expire, isolated_schema, prepare, setup, tx
from check_direct_order import publish, refund

from visibility_evidence import VisibilityEvidence
from shared import telemetry
from shared.runtime_config import value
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


class RequestLog(logging.Handler):
    def __init__(self):
        super().__init__()
        self.events = []

    def emit(self, record):
        if len(self.events) >= 128:
            raise AssertionError('Unexpected number of credit log events')
        self.events.append(json.loads(record.getMessage()))


class IsolatedApp(VisibilityEvidence):
    asgi = True

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from tests.run_pagination_check import owned_redis
        cls.enterClassContext(owned_redis())
        cls.enterClassContext(patch.dict(os.environ, XIAOBAI_DB_HOST='127.0.0.1',
            XIAOBAI_DB_NAME=DATABASE, XIAOBAI_DB_USER='root', XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'],
            XIAOBAI_LIBRARY_SYNC_ENABLED='0'))
        from shared import direct_channel, direct_runtime
        root = cls.enterClassContext(TemporaryDirectory(dir=ROOT / '.data'))
        cls.enterClassContext(patch.object(direct_runtime, 'DATA', Path(root)))
        cls.enterClassContext(patch.object(direct_channel, '_current', None))
        from api import main
        cls.main = main

    def database_name(self):
        return DATABASE

    def setUp(self):
        self.enterContext(isolated_schema())
        with tx() as cur:
            # Startup verifies schema indexes, protocol seeds and triggers.
            for file in ('schema.sql', 'material_schema.sql'):
                for statement in (ROOT / 'shared' / file).read_text().split(';'):
                    if statement.strip():
                        cur.execute(statement)
        self.enterContext(patch.object(db, 'tx', tx))
        self.enterContext(patch.object(db, 'connect', side_effect=AssertionError('non-fixture database')))
        self.enterContext(patch('api.auth.live_state.cache_session'))
        self.enterContext(patch('api.main.request_gate', Gate()))
        self.enterContext(patch('api.observability.obs.debug_enabled', return_value=True))
        self.capture = self.enterContext(patch.object(telemetry, 'capture', wraps=telemetry.capture))
        self.log = RequestLog()
        telemetry.log.addHandler(self.log)
        self.addCleanup(telemetry.log.removeHandler, self.log)
        self.stack = self.main.app.build_middleware_stack()
        self.enterContext(patch.object(self.main.app, 'middleware_stack', self.stack))
        self.addCleanup(self.assertEqual, self.storage_counts, dict(sdk_requests=0, transport_requests=0))
        # Simulate a separate replica holding the refresh cycle. Never let an
        # unrelated background SQL refresh race the admission fault injection.
        from shared import live_state, priority_cache
        live_state.client().set(priority_cache.key('refresh', 'users') + ':cycle', db.ident(), ex=120)
        asyncio.run(self.main.app.router.startup())
        self.addCleanup(lambda: asyncio.run(self.main.app.router.shutdown()))


class CreditViews(IsolatedApp, unittest.TestCase):

    def get(self, path, token=None, status=200, code=None):
        phase = {401: 'authorization', 404: 'credit_settlement', 409: 'credit_settlement',
                 422: 'input_validation', 503: 'admission' if code == 'api_operation_unavailable'
                 else 'infrastructure'}.get(status)
        index = len(self.log.events)

        async def call():
            cookies = {'xiaobai_session': token} if token else {}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.main.app),
                                         base_url='http://test', cookies=cookies) as client:
                # Bind only this injected request. Verify the public and internal codes below.
                with telemetry.bind(error_code=code, error_phase=phase, reason=code,
                                    attempt=1 if code else None):
                    return await asyncio.wait_for(client.get(BASE + path), timeout=15)

        response = self.trace.call('asgi.credits.get', lambda: asyncio.run(call()),
                                   lambda r: dict(result_category='asgi_response', response_bytes=len(r.content)),
                                   injection_point=self._testMethodName if code else None)
        self.assertEqual(response.request.method, 'GET')
        self.assertEqual(response.request.url.raw_path.decode(), BASE + path)
        self.assertEqual(response.status_code, status)
        self.assertIn('no-store', response.headers.get('cache-control', ''))
        self.capture.assert_not_called()
        self.assertEqual(self.main.request_gate.inflight, 0)
        result = response.json()
        trace, request = response.headers['x-trace-id'], response.headers['x-request-id']
        rows = self.log.events[index:]
        for row in rows:
            self.assertEqual((row['trace_id'], row['request_id']), (trace, request))
            self.assertEqual(row['call_id'], self.trace.calls[-1]['id'])
            self.assertEqual(row['execution_id'], self.trace.identities['execution_id'])
        self.assertTrue(rows)
        end = rows[-1]
        if phase == 'admission':
            self.assertEqual(end['event'], 'http.admission.rejected')
            self.assertEqual(end['status_counts'], {'503': 1})
            self.assertEqual(end['rejection_counts'], {'read.rate_disabled': 1})
        else:
            route = 'orders/{order_key}' if path.startswith('orders/') else path.partition('?')[0]
            self.assertEqual(end['event'], 'http.server.end')
            self.assertEqual((end['method'], end['route'], end['status']), ('GET', BASE + route, status))
            self.assertTrue(end['response_complete'])
            self.assertFalse(end['client_disconnected'])
            self.assertEqual(end['response_bytes'], len(response.content))
        if status == 401:
            self.assertEqual(response.headers['x-auth-reason'], code)
            self.assertEqual(end['auth_rejection_reason'], code)
        if status in (409, 503) and phase != 'admission':
            self.assertEqual(len(rows), 2)
            conflict = status == 409
            self.assertEqual(rows[0]['event'], 'credit.read_conflict' if conflict else 'credit.read_unavailable')
            self.assertEqual(rows[0]['error_code'], 'credit_conflict' if conflict else 'credit_read_unavailable')
            cause = rows[0]['exception_chain'][0]
            self.assertEqual(cause['type'], 'LedgerError' if conflict else 'OperationalError')
            if not conflict:
                self.assertEqual(cause['database_code'], 2013)
        else:
            self.assertEqual(len(rows), 1)
        self.routes.append(response.request.url.path)
        self.identities.append(request)
        if status != 200:
            failure = result['error']
            self.assertEqual((failure['code'], failure['phase']), (code, phase))
            self.assertEqual(failure['side_effect_state'], 'none')
            self.assertEqual(failure['reference'], trace)
            if status == 503:
                self.assertIn('retry-after', response.headers)
        return result

    def account(self):
        with tx() as cur:
            e = setup(cur)
            return e, login(cur, e.owner_id)

    def auth_rejected(self, path, code, invalid=None):
        e, token = self.account()
        if code in ('session_expired', 'session_revoked'):
            assignment = 'expires=NOW(6)' if code == 'session_expired' else 'is_deleted=1'
            with tx() as cur:
                cur.execute('UPDATE login_sessions SET ' + assignment + ' WHERE owner_id=%s', (e.owner_id,))
                invalid = token
                token = login(cur, e.owner_id)
        self.get(path, invalid, 401, code)
        self.assertTrue(self.get('balance', token)['account_exists'])

    def test_balance_missing_session(self):
        self.auth_rejected('balance', 'session_missing')

    def test_transactions_missing_session(self):
        self.auth_rejected('transactions', 'session_missing')

    def test_order_missing_session(self):
        self.auth_rejected('orders/order', 'session_missing')

    def test_invalid_session(self):
        self.auth_rejected('balance', 'session_invalid', 'a' * 100)

    def test_unknown_session(self):
        self.auth_rejected('balance', 'session_not_found', uuid4().hex)

    def test_expired_session(self):
        self.auth_rejected('balance', 'session_expired')

    def test_revoked_session(self):
        self.auth_rejected('balance', 'session_revoked')

    def test_cross_account_order(self):
        e, token = self.account()
        with tx() as cur:
            other = login(cur, uuid4().hex)
        self.get('orders/order', other, 404, 'credit_order_missing')
        self.assertEqual(self.get('orders/order', token)['order_key'], e.order_key)

    def test_missing_order(self):
        e, token = self.account()
        self.get('orders/missing', token, 404, 'credit_order_missing')
        self.assertEqual(self.get('orders/order', token)['order_key'], e.order_key)

    def test_unopened_account(self):
        _, ta = self.account()
        with tx() as cur:
            tb = login(cur, uuid4().hex)
        unopened = self.get('balance', tb)
        self.assertNotEqual(unopened['account_ref'], self.get('balance', ta)['account_ref'])
        self.assertEqual(unopened, dict(account_exists=False, available='0.0000', frozen='0.0000',
                                        version='0', account_ref=unopened['account_ref']))
        self.assertEqual(self.get('transactions', tb)['items'], [])

    def test_cross_account_cursor(self):
        _, ta = self.account()
        with tx() as cur:
            tb = login(cur, uuid4().hex)
        first = self.get('transactions?page_size=1', ta)
        self.assertTrue(first['has_more'])
        self.assertEqual(first['items'][0]['kind'], 'freeze')
        path = 'transactions?cursor=' + first['next_cursor']
        self.get(path, tb, 422, 'credit_query_invalid')
        self.assertEqual(self.get(path, ta)['items'][0]['kind'], 'grant')

    def invalid(self, path):
        _, token = self.account()
        self.get(path, token, 422, 'credit_query_invalid')
        self.assertEqual(self.get('transactions', token)['items'][0]['kind'], 'freeze')

    def test_negative_page_size(self):
        self.invalid('transactions?page_size=-1')

    def test_oversized_page(self):
        self.invalid('transactions?page_size=101')

    def test_malformed_cursor(self):
        self.invalid('transactions?cursor=bad')

    def test_duplicate_parameter(self):
        self.invalid('transactions?page_size=1&page_size=1')

    def test_bad_order_key(self):
        self.invalid('orders/bad!')

    def test_selecting_other_owner(self):
        self.invalid('balance?owner_id=' + uuid4().hex)

    def test_query_too_long(self):
        self.invalid('transactions?cursor=' + 'a' * 257)

    def rate_disabled(self, path):
        _, token = self.account()
        middleware = self.stack
        while not isinstance(middleware, self.main.TraceMiddleware):
            middleware = middleware.app
        middleware.rejected_at = perf_counter() - value('API_REJECTION_LOG_SECONDS')
        self.assertEqual(Gate.category('GET', BASE + path), 'read')
        with patch.object(db, 'tx', side_effect=AssertionError('must reject before authentication')), \
                patch.dict(self.main.request_gate.rates, read=0):
            self.get(path, token, 503, 'api_operation_unavailable')
        self.assertTrue(self.get('balance', token)['account_exists'])

    def test_balance_rate_disabled(self):
        self.rate_disabled('balance')

    def test_transactions_rate_disabled(self):
        self.rate_disabled('transactions')

    def test_cancel_order_key_rate_disabled(self):
        self.rate_disabled('orders/cancel')

    def test_files_order_key_rate_disabled(self):
        self.rate_disabled('orders/files')

    def test_events_order_key_rate_disabled(self):
        self.rate_disabled('orders/events')

    def test_binding_mismatch(self):
        with tx() as cur:
            e, _ = publish(cur)
            token = login(cur, e.owner_id)
            cur.execute('SELECT attempt_id FROM direct_execution_bindings WHERE job_id=%s', (e.job_id,))
            original = cur.fetchone()['attempt_id']
            cur.execute('UPDATE direct_execution_bindings SET attempt_id=4611686018427387904 WHERE job_id=%s', (e.job_id,))
        self.get('orders/order', token, 409, 'credit_read_conflict')
        with tx() as cur:
            cur.execute('UPDATE direct_execution_bindings SET attempt_id=%s WHERE job_id=%s', (original, e.job_id))
        self.assertEqual(self.get('orders/order', token)['net'], '3.0000')

    def test_storage_outage_does_not_zero(self):
        _, token = self.account()
        before = self.get('balance', token)

        balance = ledger.balance

        def disconnect(cur, *args, **kwargs):
            execute = cur.execute

            def interrupt(sql, *params, **options):
                self.assertIn('FROM credit_accounts', sql)
                execute(sql, *params, **options)
                cur.connection._sock.shutdown(socket.SHUT_RDWR)
                cur.connection._read_packet()
                self.fail('Closed SQL socket unexpectedly returned a packet')

            with patch.object(cur, 'execute', interrupt):
                return balance(cur, *args, **kwargs)

        with patch.object(ledger, 'balance', disconnect):
            result = self.get('balance', token, 503, 'credit_read_unavailable')
            public = {k: v for k, v in result['error'].items() if k != 'reference'}
            for hidden in ('OperationalError', '2013', 'Lost connection', 'private', 'exception_chain'):
                self.assertNotIn(hidden, str((result['detail'], public)))
            self.assertNotIn('available', result)
        self.assertEqual(self.get('balance', token), before)

    def test_archived_account_does_not_zero(self):
        e, token = self.account()
        before = self.get('balance', token)
        with tx() as cur:
            cur.execute('UPDATE credit_accounts SET is_deleted=1 WHERE owner_id=%s', (e.owner_id,))
        result = self.get('balance', token, 409, 'credit_read_conflict')
        self.assertNotIn('available', result)
        with tx() as cur:
            cur.execute('UPDATE credit_accounts SET is_deleted=0 WHERE owner_id=%s', (e.owner_id,))
        self.assertEqual(self.get('balance', token), before)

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


class AttachmentBoundary(IsolatedApp, unittest.TestCase):
    def test_online_raw_upload_rejected_before_body(self):
        with tx() as cur:
            e = setup(cur)
            token = login(cur, e.owner_id)
        path = '/api/conversations/' + e.conversation_id + '/assets'
        attempted = []

        async def body():
            attempted.append(True)
            yield b'unexpected'

        async def post():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.main.app),
                                         base_url='http://test', cookies={'xiaobai_session': token}) as client:
                return await asyncio.wait_for(client.post(path, content=body()), timeout=15)

        with patch.dict(os.environ, XIAOBAI_BOS_BUCKET='managed-guard-fixture'), \
                telemetry.bind(reason='raw_body_for_managed_bucket'):
            response = self.trace.call('asgi.attachment.raw', lambda: asyncio.run(post()),
                lambda r: dict(result_category='asgi_response', response_bytes=len(r.content)),
                injection_point=self._testMethodName)
        self.assertEqual(response.status_code, 409)
        failure = response.json()['error']
        self.assertEqual((failure['code'], failure['phase'], failure['side_effect_state'], failure['retryable']),
                         ('attachment_direct_required', 'input_validation', 'none', False))
        self.assertEqual(failure['reference'], response.headers['x-trace-id'])
        self.assertEqual(response.request.url.path, path)
        self.assertEqual(attempted, [])
        self.capture.assert_not_called()
        self.assertEqual(self.main.request_gate.inflight, 0)
        end, = self.log.events
        self.assertEqual((end['event'], end['method'], end['status']), ('http.server.end', 'POST', 409))
        self.assertTrue(end['response_complete'])
        self.assertEqual((end['error_code'], end['error_phase']), (failure['code'], failure['phase']))
        self.assertEqual(end['request_id'], response.headers['x-request-id'])
        self.assertEqual(end['trace_id'], failure['reference'])
        self.assertEqual(end['execution_id'], self.trace.identities['execution_id'])
        self.assertEqual(end['call_id'], self.trace.calls[-1]['id'])
        self.routes.append(path)
        self.identities.append(end['request_id'])
        with tx() as cur:
            for table in ('assets', 'asset_uploads'):
                cur.execute('SELECT id FROM ' + table + ' WHERE conversation_id=%s LIMIT 1', (e.conversation_id,))
                self.assertIsNone(cur.fetchone())
            cur.execute("SELECT seq FROM conversation_events WHERE conversation_id=%s AND kind='asset.ready' LIMIT 1",
                        (e.conversation_id,))
            self.assertIsNone(cur.fetchone())


if __name__ == '__main__':
    unittest.main()

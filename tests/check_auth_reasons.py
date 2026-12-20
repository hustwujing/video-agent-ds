"""Owned MySQL/Redis authentication diagnostics; no production account or paid work."""
import json
import os
import socket
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import redis
from fastapi import Request
from fastapi.testclient import TestClient
from pymysql.err import OperationalError
import check_real_machine_expansion as lab
from shared import accounts, db, live_state


def wait_owned_redis(process, client):
    deadline = time.monotonic() + 5
    while True:
        if process.poll() is not None:
            raise RuntimeError('Owned Redis exited before readiness')
        if time.monotonic() >= deadline:
            raise RuntimeError('Owned Redis readiness deadline exceeded')
        try:
            if client.ping():
                if client.info('server')['process_id'] != process.pid:
                    raise RuntimeError('Redis port belongs to a different process')
                if process.poll() is not None:
                    raise RuntimeError('Owned Redis exited during readiness')
                return
        except redis.RedisError:
            if time.monotonic() >= deadline:
                raise
        time.sleep(.03)


def stop_owned_redis(process):
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


class AuthReasons(lab.RealMySQL):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # unittest skips tearDownClass after a setup error; register the owned
        # database/environment cleanup before acquiring any further resource.
        cls.addClassCleanup(super().tearDownClass)
        cls.temp = tempfile.TemporaryDirectory(dir=os.environ['XIAOBAI_DATA'],
                                               prefix='auth-redis-')
        cls.addClassCleanup(cls.temp.cleanup)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
        cls.process = subprocess.Popen(['redis-server', '--bind', '127.0.0.1', '--port', str(port),
            '--save', '', '--appendonly', 'no', '--maxmemory', '64mb',
            '--maxmemory-policy', 'noeviction', '--dir', cls.temp.name],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.addClassCleanup(stop_owned_redis, cls.process)
        cls.url = f'redis://127.0.0.1:{port}/0'
        cls.redis = redis.Redis.from_url(cls.url, decode_responses=True,
                                        socket_timeout=.5, socket_connect_timeout=.5)
        cls.addClassCleanup(cls.redis.close)
        wait_owned_redis(cls.process, cls.redis)
        os.environ.update(XIAOBAI_REDIS_URL=cls.url, XIAOBAI_REDIS_PREFIX='auth-check:'+db.ident()+':',
                          XIAOBAI_REDIS_CLUSTER_MODE='0', XIAOBAI_LIBRARY_SYNC_ENABLED='0',
                          XIAOBAI_S3_BUCKET='auth-owned-unused',
                          XIAOBAI_S3_ENDPOINT='http://127.0.0.1:1',
                          AWS_ACCESS_KEY_ID='owned-fixture', AWS_SECRET_ACCESS_KEY='owned-fixture',
                          AWS_SESSION_TOKEN='', AWS_EC2_METADATA_DISABLED='true')
        # These state/auth cases never use object storage. Reject any accidental
        # SDK request instead of inheriting deployed storage credentials.
        storage = patch('botocore.endpoint.Endpoint.make_request',
                        side_effect=AssertionError('Owned auth fixture must not call object storage'))
        blocked_storage = storage.start()
        cls.addClassCleanup(storage.stop)
        cls.addClassCleanup(blocked_storage.assert_not_called)

    @classmethod
    def tearDownClass(cls):
        # Class cleanups run on both normal completion and setUpClass failure.
        pass

    def setUp(self):
        from api import main, auth
        from shared.api_gate import Gate
        self.api, self.auth = main, auth
        self.enterContext(patch('api.main.request_gate', Gate()))
        self.uid, self.cid, _, _ = self.conversation()
        self.client = self.enterContext(TestClient(main.app, raise_server_exceptions=False))
        self.token = db.ident()
        with db.tx() as cur: accounts.create_session(cur, self.uid, self.token)
        self.digest = accounts.token_hash(self.token)
        self.client.cookies.set(auth.COOKIE, self.token)
        self.events = self.enterContext(patch('api.observability.obs.event'))

    def request(self):
        return Request({'type':'http', 'headers':[(b'cookie', ('xiaobai_session='+self.token).encode())]})

    def denied(self, code, path='/api/conversations', status=401):
        response = self.client.get(path)
        self.assertEqual(response.status_code, status, response.text)
        error = response.json()['error']
        self.assertEqual(error['code'], code)
        if status==401:self.assertEqual(response.headers['x-auth-reason'],code)
        self.assertEqual(error['phase'], 'authorization')
        self.assertEqual(error['side_effect_state'], 'none')
        self.assertEqual(error['reference'], response.headers['x-trace-id'])
        self.assertNotIn(self.token, response.text)
        ends = [c.kwargs for c in self.events.call_args_list if c.args[0]=='http.server.end']
        self.assertTrue(ends)
        self.assertEqual(ends[-1]['auth_rejection_reason'],
                         'session_database_read_failed' if code=='session_database_unavailable' else code)
        self.assertNotIn(self.token, repr(self.events.call_args_list))
        self.assertNotIn(self.digest, repr(self.events.call_args_list))
        return response

    def test_missing_and_invalid_credentials_do_not_query_any_dependency(self):
        for token,code in [('', 'session_missing'),('x'*100,'session_invalid')]:
            with self.subTest(code=code):
                self.client.cookies.clear()
                if token:self.client.cookies.set(self.auth.COOKIE, token)
                with patch('shared.db.connect', side_effect=AssertionError('SQL before valid credential')), \
                     patch('shared.live_state.client', side_effect=AssertionError('Redis before valid credential')):
                    self.denied(code, '/api/library/items')
                    self.denied(code, '/api/conversations/'+self.cid+'/activity')
                    head=self.client.head('/api/conversations/'+self.cid+'/assets/'+db.ident())
                    self.assertEqual(head.status_code,401)
                    self.assertEqual(head.content,b'')
                    self.assertEqual(head.headers['x-auth-reason'],code)

    def test_unknown_session_is_not_claimed_expired(self):
        self.client.cookies.set(self.auth.COOKIE, db.ident())
        self.denied('session_not_found', '/api/library/items')

    def test_expired_session_is_explicit_and_cannot_fill_cache(self):
        with db.tx() as cur:cur.execute('UPDATE login_sessions SET expires=NOW(6)-INTERVAL 1 SECOND WHERE token_hash=%s',(self.digest,))
        self.denied('session_expired')
        self.assertIsNone(live_state.session(self.digest))

    def test_revoked_row_is_not_authorized_or_hidden_as_missing(self):
        with db.tx() as cur:cur.execute('UPDATE login_sessions SET is_deleted=1 WHERE token_hash=%s',(self.digest,))
        self.denied('session_revoked')
        self.assertIsNone(live_state.session(self.digest))

    def test_cleanup_of_expired_row_reports_only_known_evidence(self):
        with db.tx() as cur:cur.execute('UPDATE login_sessions SET expires=NOW(6)-INTERVAL 1 SECOND WHERE token_hash=%s',(self.digest,))
        self.denied('session_expired')
        with db.tx() as cur:cur.execute('DELETE FROM login_sessions WHERE token_hash=%s',(self.digest,))
        self.denied('session_not_found')

    def test_valid_lookup_uses_unique_index_and_one_transaction(self):
        with patch('shared.db.tx', wraps=db.tx) as transactions:
            self.assertEqual(self.auth.owner(self.request()),self.uid)
            self.assertEqual(transactions.call_count,1)
        with db.tx() as cur:
            cur.execute('EXPLAIN SELECT owner_id,UNIX_TIMESTAMP(expires) AS expires_at,expires<=NOW(6) AS expired,is_deleted FROM login_sessions WHERE token_hash=%s',(self.digest,))
            plan=cur.fetchone()
        self.assertEqual(plan['key'],'uk_login_token');self.assertEqual(plan['rows'],1)
        self.assertEqual(plan['type'],'const')
        if os.getenv('AUTH_PLAN_OUTPUT'):
            from pathlib import Path
            Path(os.environ['AUTH_PLAN_OUTPUT']).write_text(json.dumps({'plan':plan,'query_count':1,'join_count':0},indent=2,default=str)+'\n')

    def test_indexed_read_matches_baseline_work_and_latency(self):
        import statistics
        statements = {
            'baseline': 'SELECT owner_id,UNIX_TIMESTAMP(expires) AS expires_at FROM login_sessions WHERE token_hash=%s AND expires>NOW(6) AND is_deleted=0',
            'candidate': 'SELECT owner_id,UNIX_TIMESTAMP(expires) AS expires_at,expires<=NOW(6) AS expired,is_deleted FROM login_sessions WHERE token_hash=%s',
        }
        samples = {name: [] for name in statements}; plans = {}
        with db.tx() as cur:
            for name, query in statements.items():
                cur.execute('EXPLAIN '+query,(self.digest,));plans[name]=cur.fetchone()
                self.assertEqual(plans[name]['key'],'uk_login_token')
                self.assertEqual(plans[name]['rows'],1)
            for iteration in range(500):
                # Alternate order on the same connection and owned valid credential.
                order=list(statements) if iteration%2 else list(reversed(statements))
                for name in order:
                    started=time.perf_counter()
                    cur.execute(statements[name],(self.digest,));row=cur.fetchone()
                    samples[name].append((time.perf_counter()-started)*1000)
                    self.assertEqual(row['owner_id'],self.uid)
        results={name:{'samples':len(values),'median_ms':statistics.median(values),
                       'p95_ms':sorted(values)[int(len(values)*.95)]} for name,values in samples.items()}
        if os.getenv('AUTH_BENCHMARK_OUTPUT'):
            from pathlib import Path
            Path(os.environ['AUTH_BENCHMARK_OUTPUT']).write_text(json.dumps({'plans':plans,'latency':results,
                'scope':'same connection, alternating 500 reads per version, owned isolated MySQL; not 100k users'},indent=2,default=str)+'\n')

    def test_warm_auth_across_clients_needs_no_sql(self):
        self.assertEqual(self.auth.owner(self.request()),self.uid)
        with patch('shared.db.connect',side_effect=AssertionError('warm authentication queried SQL')):
            with ThreadPoolExecutor(max_workers=8) as pool:
                results=list(pool.map(lambda _:self.auth.live_owner(self.request()),range(32)))
        self.assertEqual(results,[self.uid]*32)

    def test_logout_invalidates_original_session_without_new_identity(self):
        self.assertEqual(self.auth.owner(self.request()),self.uid)
        response=self.client.post('/api/logout');self.assertEqual(response.status_code,200,response.text)
        self.client.cookies.set(self.auth.COOKIE,self.token)
        self.denied('session_not_found','/api/conversations/'+self.cid+'/activity')
        self.assertIsNone(live_state.session(self.digest))

    def test_redis_failure_is_retryable_503_not_session_expiration(self):
        for error,code in [(redis.AuthenticationError('controlled'), 'session_state_auth_failed'),
                           (redis.TimeoutError('controlled'),'session_state_timeout'),
                           (redis.ConnectionError('controlled'),'session_state_unavailable')]:
            with self.subTest(code=code),patch('shared.live_state.session',side_effect=error):
                response=self.denied(code,'/api/conversations/'+self.cid+'/activity',503)
                self.assertTrue(response.json()['error']['retryable'])
                self.assertIn('Retry-After',response.headers)

    def test_database_failure_is_not_a_login_redirect(self):
        with patch('shared.db.connect',side_effect=OperationalError(2003,'controlled')):
            response=self.denied('session_database_unavailable',status=503)
        self.assertIn('无需重新登录',response.text)

    def test_successful_sql_auth_survives_cache_fill_failure(self):
        with patch('shared.live_state.cache_session',side_effect=redis.ConnectionError('controlled')):
            request=self.request()
            self.assertEqual(self.auth.owner(request),self.uid)
            self.assertNotIn('xiaobai_auth_failure',request.scope)


if __name__ == '__main__':
    from request_case_capture import install
    install(AuthReasons)
    unittest.main(verbosity=2)

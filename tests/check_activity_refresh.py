"""Owned MySQL/Redis activity races; no model or user task is submitted."""
from concurrent.futures import ThreadPoolExecutor
import os
import json
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import redis
from fastapi.testclient import TestClient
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


class ActivityRefresh(lab.RealMySQL):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # unittest skips tearDownClass after a setup error; register the owned
        # database/environment cleanup before acquiring any further resource.
        cls.addClassCleanup(super().tearDownClass)
        cls.temp = tempfile.TemporaryDirectory(dir=os.environ['XIAOBAI_DATA'],
                                               prefix='activity-redis-')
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
        os.environ.update(XIAOBAI_REDIS_URL=cls.url, XIAOBAI_REDIS_PREFIX='activity-check:'+db.ident()+':',
                          XIAOBAI_REDIS_CLUSTER_MODE='0', XIAOBAI_LIBRARY_SYNC_ENABLED='0',
                          XIAOBAI_S3_BUCKET='activity-owned-unused',
                          XIAOBAI_S3_ENDPOINT='http://127.0.0.1:1',
                          AWS_ACCESS_KEY_ID='owned-fixture', AWS_SECRET_ACCESS_KEY='owned-fixture',
                          AWS_SESSION_TOKEN='', AWS_EC2_METADATA_DISABLED='true')
        # These state/auth cases never use object storage. Reject any accidental
        # SDK request instead of inheriting deployed storage credentials.
        storage = patch('botocore.endpoint.Endpoint.make_request',
                        side_effect=AssertionError('Owned activity fixture must not call object storage'))
        blocked_storage = storage.start()
        cls.addClassCleanup(storage.stop)
        cls.addClassCleanup(blocked_storage.assert_not_called)

    @classmethod
    def tearDownClass(cls):
        # Class cleanups run on both normal completion and setUpClass failure.
        pass

    def setUp(self):
        from api import main
        from shared.api_gate import Gate
        self.api = main
        # Each independent case gets its own process-local rate window. Keep
        # the real configured limits; a preceding case must not spend its burst.
        self.enterContext(patch('api.main.request_gate', Gate()))
        self.uid, self.cid, self.tid, _ = self.conversation()
        self.raw_turn(self.uid, self.cid, self.tid, status='queued')
        self.addCleanup(self.release_fixture)

    def release_fixture(self):
        # Raw fixtures default to #00. Leave no reservation for the next API startup.
        with db.tx() as cur:
            cur.execute("DELETE FROM turns WHERE id=%s AND conversation_id=%s AND owner_id=%s",
                        (self.tid, self.cid, self.uid))

    def complete(self):
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s", (self.tid,))
            db.event(cur, self.cid, 'turn.completed', {}, self.tid)

    def http(self):
        token = db.ident()
        with db.tx() as cur: accounts.create_session(cur, self.uid, token)
        live_state.cache_session(accounts.token_hash(token), self.uid, 600)
        client = TestClient(self.api.app)
        client.cookies.set('xiaobai_session', token)
        self.addCleanup(client.close)
        return client

    def test_commit_during_load_returns_consistent_snapshot_without_retry(self):
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='running' WHERE id=%s", (self.tid,))
        original = self.api.conversation
        calls = []
        def racing(*args, **kwargs):
            row = original(*args, **kwargs)
            calls.append(row['next_seq'])
            if len(calls) == 1: self.complete()
            return row
        with patch('api.main.conversation', side_effect=racing):
            state = self.api.activity_snapshot(self.cid, self.uid)
        self.assertEqual(state, {'cursor': 0, 'queued': False, 'running': True})
        self.assertEqual(len(calls), 1)
        self.assertIsNone(self.redis.get(live_state.key('state', self.cid)))
        terminal = self.api.activity_snapshot(self.cid, self.uid)
        self.assertEqual(terminal, {'cursor': 1, 'queued': False, 'running': False})
        with patch('shared.db.connect', side_effect=AssertionError('warm read queried SQL')):
            self.assertEqual(self.api.activity_snapshot(self.cid, self.uid), terminal)
        with self.assertRaises(PermissionError):
            live_state.activity(self.cid, db.ident(), lambda: self.fail('foreign cache miss'))

    def test_http_progress_race_returns_200_and_sse_delivers_terminal(self):
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='running' WHERE id=%s", (self.tid,))
        original = self.api.conversation
        calls = []
        def racing(*args, **kwargs):
            row = original(*args, **kwargs); calls.append(1)
            self.complete()
            return row
        client = self.http(); path = '/api/conversations/'+self.cid
        with patch('api.main.conversation', side_effect=racing):
            response = client.get(path+'/activity')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['running']); self.assertEqual(len(calls), 1)
        stream = client.get(path+'/events?after=0')
        self.assertEqual(stream.status_code, 200)
        self.assertIn('turn.completed', stream.text)
        self.assertIn('"running": false', stream.text)

    def test_competing_reader_does_not_bypass_cache_fill_lock(self):
        entered, release = threading.Event(), threading.Event()
        calls = []
        state = {'owner_id': self.uid, 'cursor': 0, 'queued': True, 'running': False}
        def load():
            calls.append(1); entered.set()
            if not release.wait(5): raise AssertionError('reader not released')
            return state
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(live_state.activity, self.cid, self.uid, load)
            try:
                self.assertTrue(entered.wait(5))
                with patch('shared.db.connect', side_effect=AssertionError('contender queried SQL')):
                    with self.assertRaises(live_state.ActivityRefreshPending) as error:
                        live_state.activity(self.cid, self.uid, lambda: self.fail('second loader'))
                self.assertEqual(error.exception.reason, 'lock_busy')
            finally: release.set()
            self.assertEqual(first.result(5), state)
        self.assertEqual(calls, [1])
        self.assertEqual(live_state.activity(self.cid, self.uid, lambda: self.fail('warm load')), state)

    def test_http_contender_returns_pending_without_sql_and_recovers(self):
        client = self.http()
        self.redis.set(live_state.key('lock', self.cid), 'owned-holder', ex=15)
        with patch('shared.db.connect', side_effect=AssertionError('contender queried SQL')):
            response = client.get('/api/conversations/'+self.cid+'/activity')
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json(), {'state':'refreshing','retry_after_ms':1000,
                                          'retry_limit':3,'retry_fallback_ms':30000})
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertNotIn('cursor', response.json())
        self.redis.delete(live_state.key('lock', self.cid))
        response = client.get('/api/conversations/'+self.cid+'/activity')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'cursor':0,'running':False,'queued':True})

    def test_sse_handshake_contention_is_finite_without_reservation(self):
        client = self.http()
        self.redis.set(live_state.key('lock', self.cid), 'owned-holder', ex=15)
        with patch.object(self.api.sse_limiter, 'acquire', side_effect=AssertionError('allocated SSE')):
            with patch('api.main.event_page', side_effect=AssertionError('read private history')):
                response = client.get('/api/conversations/'+self.cid+'/events')
        self.assertEqual(response.status_code, 200)
        self.assertIn('event: refresh_pending\n', response.text)
        self.assertLess(len(response.content), 512)
        self.assertNotIn('cursor', response.text)
        self.assertNotIn('owner_id', response.text)
        self.assertEqual(self.redis.get(live_state.key('lock', self.cid)), 'owned-holder')

    def test_admitted_sse_exposes_exact_dependency_failure_and_closes(self):
        from api.state_errors import unavailable
        client=self.http()
        error=unavailable(redis.exceptions.TimeoutError('owned private endpoint timeout'))
        with patch('api.main.activity_snapshot',side_effect=[
                {'cursor':0,'running':True,'queued':False},error]):
            response=client.get('/api/conversations/'+self.cid+'/events')
        self.assertEqual(response.status_code,200)
        self.assertIn('event: state_unavailable\n',response.text)
        self.assertIn('state_cache_timeout',response.text)
        self.assertIn('"retry_after": 30',response.text)
        self.assertNotIn('owned private endpoint',response.text)

    def test_hot_contenders_keep_one_sql_loader(self):
        entered, release = threading.Event(), threading.Event()
        loads=[]
        def load():
            loads.append(1);entered.set()
            if not release.wait(5):raise AssertionError('owned holder stalled')
            return {'owner_id':self.uid,'cursor':0,'queued':True,'running':False}
        def contender(_):
            try: live_state.activity(self.cid,self.uid,lambda:self.fail('extra SQL loader'))
            except live_state.ActivityRefreshPending as error:return error.reason
            self.fail('contender invented a state')
        with ThreadPoolExecutor(max_workers=9) as pool:
            holder=pool.submit(live_state.activity,self.cid,self.uid,load)
            try:
                self.assertTrue(entered.wait(5))
                self.assertEqual(list(pool.map(contender,range(32))), ['lock_busy']*32)
            finally:release.set()
            self.assertEqual(holder.result(5)['cursor'],0)
        self.assertEqual(len(loads),1)

    def test_abandoned_refresh_lock_expires_and_owner_is_rechecked(self):
        client = self.http()
        lock=live_state.key('lock',self.cid)
        self.redis.set(lock,'dead-owned-process',ex=1)
        self.assertEqual(client.get('/api/conversations/'+self.cid+'/activity').status_code,202)
        deadline=time.monotonic()+3
        while self.redis.exists(lock) and time.monotonic()<deadline:time.sleep(.05)
        self.assertFalse(self.redis.exists(lock))
        with self.assertRaises(self.api.HTTPException) as error:
            self.api.activity_snapshot(self.cid,db.ident())
        self.assertEqual(error.exception.status_code,404)
        self.assertEqual(client.get('/api/conversations/'+self.cid+'/activity').status_code,200)

    def test_expired_lock_cannot_overwrite_or_release_successor(self):
        old = {'owner_id': self.uid, 'cursor': 0, 'queued': True, 'running': False}
        new = {**old, 'cursor': 1, 'queued': False}
        def load():
            # Fault injection replaces an expired lease with another process's.
            self.redis.set(live_state.key('lock', self.cid), 'successor', ex=15)
            self.redis.set(live_state.key('state', self.cid), json.dumps(new), ex=15)
            return old
        self.assertEqual(live_state.activity(self.cid, self.uid, load), old)
        self.assertEqual(json.loads(self.redis.get(live_state.key('state', self.cid))), new)
        self.assertEqual(self.redis.get(live_state.key('lock', self.cid)), 'successor')

    def test_sse_minimum_cursor_uses_one_load_without_regression(self):
        self.complete()
        stale = {'owner_id': self.uid, 'cursor': 0, 'queued': True, 'running': False}
        self.redis.set(live_state.key('state', self.cid), json.dumps(stale), ex=15)
        with patch('api.main.conversation', wraps=self.api.conversation) as calls:
            state = self.api.activity_snapshot(self.cid, self.uid, 1)
        self.assertEqual(state['cursor'], 1); self.assertEqual(calls.call_count, 1)
        with patch('api.main.conversation', wraps=self.api.conversation) as calls:
            with self.assertRaises(self.api.HTTPException) as error:
                self.api.activity_snapshot(self.cid, self.uid, 2)
        self.assertEqual(error.exception.status_code, 503)
        self.assertEqual(calls.call_count, 1)

    def test_dependency_failure_keeps_backoff_and_never_reads_sql(self):
        client = self.http()
        with patch('shared.live_state.client', side_effect=redis.RedisError('owned outage')):
            with patch('shared.db.connect', side_effect=AssertionError('outage queried SQL')):
                response = client.get('/api/conversations/'+self.cid+'/activity')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers['Retry-After'], '30')

    def test_state_dependency_failures_preserve_specific_public_reason(self):
        client=self.http()
        for error,code,message in ((redis.TimeoutError('private endpoint'),'state_cache_timeout','读取任务进度超时'),
                                   (redis.ConnectionError('private endpoint'),'state_cache_unavailable','暂时无法连接任务进度服务'),
                                   (redis.AuthenticationError('private credential'),'state_cache_auth_failed','任务进度服务认证失败')):
            with self.subTest(code=code),patch('shared.live_state.activity',side_effect=error):
                response=client.get('/api/conversations/'+self.cid+'/activity')
            self.assertEqual(response.status_code,503)
            failure=response.json()['error']
            self.assertEqual(failure['code'],code);self.assertEqual(failure['message'],message)
            self.assertEqual(failure['phase'],'state_read');self.assertTrue(failure['retryable'])
            self.assertTrue(failure['reference']);self.assertNotIn('private',response.text)
            self.assertEqual(response.headers['Retry-After'],'30')

    def test_session_dependency_failure_is_distinct_from_login_expiry(self):
        client=self.http()
        with patch('shared.live_state.session',side_effect=redis.TimeoutError('private endpoint')):
            response=client.get('/api/conversations/'+self.cid+'/activity')
        self.assertEqual(response.status_code,503)
        self.assertEqual(response.json()['error']['code'],'session_state_timeout')
        self.assertEqual(response.json()['error']['phase'],'authorization')
        self.assertNotIn('private',response.text)
        self.assertEqual(client.get('/api/conversations/'+self.cid+'/activity').status_code,200)

    def test_cache_write_and_unlock_outage_cannot_fail_completed_sql_read(self):
        real = live_state.client()
        class FailedWrites:
            def __getattr__(self, name): return getattr(real, name)
            def eval(self, *args): raise redis.RedisError('owned cache write outage')
        with patch('shared.live_state.client', return_value=FailedWrites()):
            with patch('api.main.conversation', wraps=self.api.conversation) as calls:
                state = self.api.activity_snapshot(self.cid, self.uid)
        self.assertEqual(state, {'cursor': 0, 'queued': True, 'running': False})
        self.assertEqual(calls.call_count, 1)

    def test_cache_unlock_failure_does_not_mask_owner_rejection(self):
        real = live_state.client()
        class FailedRelease:
            def __getattr__(self, name): return getattr(real, name)
            def eval(self, *args): raise redis.RedisError('owned unlock outage')
        with patch('shared.live_state.client', return_value=FailedRelease()):
            with self.assertRaises(self.api.HTTPException) as error:
                self.api.activity_snapshot(self.cid, db.ident())
        self.assertEqual(error.exception.status_code, 404)

    def test_logout_does_not_claim_success_if_revocation_cache_write_fails(self):
        from shared.api_gate import Gate
        clock = [0.]
        self.enterContext(patch('api.main.request_gate', Gate(clock=lambda: clock[0])))
        client = self.http(); token = client.cookies.get('xiaobai_session')
        with patch('shared.live_state.revoke', side_effect=redis.RedisError('owned revoke fault')):
            response = client.post('/api/logout')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers['Retry-After'], '30')
        with db.tx() as cur:
            cur.execute('SELECT owner_id FROM login_sessions WHERE token_hash=%s', (accounts.token_hash(token),))
            self.assertEqual(cur.fetchone()['owner_id'], self.uid)
        clock[0] += 30  # Honor Retry-After without sleeping or relaxing admission.
        client.post('/api/logout').raise_for_status()
        client.cookies.set('xiaobai_session', token)
        self.assertEqual(client.get('/api/conversations/'+self.cid+'/activity').status_code, 401)

    def test_rollback_and_foreign_owner_preserve_cache_authority(self):
        state = self.api.activity_snapshot(self.cid, self.uid)
        with self.assertRaisesRegex(RuntimeError, 'rollback'):
            with db.tx() as cur:
                cur.execute("UPDATE turns SET status='completed' WHERE id=%s", (self.tid,))
                db.event(cur, self.cid, 'turn.completed', {}, self.tid)
                raise RuntimeError('rollback')
        with patch('shared.db.connect', side_effect=AssertionError('rollback invalidated cache')):
            self.assertEqual(self.api.activity_snapshot(self.cid, self.uid), state)
        self.redis.delete(live_state.key('state', self.cid))
        with self.assertRaises(self.api.HTTPException) as error:
            self.api.activity_snapshot(self.cid, db.ident())
        self.assertEqual(error.exception.status_code, 404)
        self.assertIsNone(self.redis.get(live_state.key('lock', self.cid)))

    def test_native_cluster_and_existing_live_lifecycle(self):
        import check_live_state, check_redis_cluster, check_multi_api
        check_live_state.main()
        check_redis_cluster.main()
        check_multi_api.main()
        self.assertEqual(self.redis.info('server')['process_id'], self.process.pid)


if __name__ == '__main__':
    from background_case_capture import install
    install(ActivityRefresh)
    unittest.main(verbosity=2)

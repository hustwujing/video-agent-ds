"""Installed SDK and real sockets/processes; no paid sandbox is created."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Barrier, Event, Thread
from concurrent.futures import ThreadPoolExecutor
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'edit-worker'))
import sandbox_create
import check_sandbox_reconciliation as fixtures
from shared.errors import OperationError


class SandboxCreate(fixtures.SandboxReconciliation):
    # Only new methods are selected by the manifest; SQL fixture helpers reused.
    def check_command(self, mode, background=False):
        import httpx
        import sandbox_commands
        from types import SimpleNamespace
        from e2b.connection_config import ConnectionConfig
        from packaging.version import Version
        calls = []
        closed = Event()

        def envelope(payload, flag=0):
            data = json.dumps(payload).encode()
            return bytes([flag]) + len(data).to_bytes(4, 'big') + data

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                self.connection.settimeout(4)
                self.rfile.read(int(self.headers['Content-Length']))
                calls.append((self.path, self.headers.get('X-Access-Token')))
                try:
                    if mode == 'silent':
                        self.connection.recv(1)
                        return
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/connect+json')
                    self.end_headers()
                    if mode in ('resource_exhausted', 'unauthenticated', 'invalid_argument'):
                        self.wfile.write(envelope({'error': {'code': mode, 'message': 'owned-secret'}}, 2))
                        return
                    self.wfile.write(envelope({'event': {'start': {'pid': 17}}}))
                    if mode == 'ping':
                        for _ in range(100):
                            self.wfile.write(envelope({'event': {'keepalive': {}}}))
                            time.sleep(.05)
                        return
                    self.wfile.write(envelope({'event': {'data': {'stdout': 'b2s='}}}))
                    self.wfile.write(envelope({'event': {'end': {'exitCode': 27 if mode == 'exit' else 0, 'exited': True}}}))
                    self.wfile.write(envelope({}, 2))
                except (ConnectionResetError, BrokenPipeError):
                    pass
                finally:
                    closed.set()

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, args=(.05,), daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        config = ConnectionConfig(extra_sandbox_headers={'X-Access-Token': 'owned-stream'})
        sandbox = SimpleNamespace(envd_api_url=f'http://127.0.0.1:{server.server_port}',
                                  connection_config=config, _envd_version=Version('0.3.0'))
        limit = {'silent': 2, 'ping': 2, 'expired': -1}.get(mode, 10)
        if mode in ('silent', 'ping'):
            from shared import telemetry
            job = self.job()
            self.enterContext(telemetry.bind(job_id=job['id']))
        command = sandbox_commands.Commands(sandbox, time.time() + limit)
        started = time.monotonic()
        if mode == 'ok':
            reply = command.run('printf ok', user='user', timeout=25, background=background)
            self.assertEqual(reply.stdout, '' if background else 'ok')
        elif mode in ('resource_exhausted', 'unauthenticated', 'invalid_argument', 'exit'):
            with self.assertRaises(OperationError) as caught:
                command.run('true', user='user', timeout=25, background=background, step='launch' if background else 'dependencies')
            failure = caught.exception.failure
            self.assertEqual(failure.code, 'sandbox_command_' + mode)
            self.assertEqual(failure.side_effect_state, 'none')
            self.assertFalse(failure.retryable)
            self.assertNotIn('owned-secret', str(failure.public()))
            if mode == 'exit':
                self.assertIn('27', failure.message)
                self.assertIn('媒体依赖检查', failure.message)
        elif background:
            with self.assertRaises(OperationError) as caught:
                command.run('true', user='user', timeout=490, background=True)
            self.assertEqual(caught.exception.failure.side_effect_state, 'unknown')
            self.assertIsInstance(caught.exception.__cause__, httpx.TransportError)
        else:
            with self.assertRaises(httpx.ReadTimeout):
                command.run('uname', user='user', timeout=25)
        self.assertLess(time.monotonic() - started, max(0, limit) + 1)
        if mode != 'expired':
            self.assertTrue(closed.wait(1))
        self.assertEqual(calls, [] if mode == 'expired' else [('/process.Process/Start', 'owned-stream')])

    def test_command_explicit_errors(self):
        from shared import telemetry
        self.enterContext(telemetry.bind(job_id=self.job()['id']))
        for mode in ('resource_exhausted', 'unauthenticated', 'invalid_argument', 'exit'):
            with self.subTest(mode=mode):
                self.check_command(mode, background=mode != 'exit')

    def test_command_silent_launch_retains_unknown(self):
        self.check_command('silent', background=True)

    def test_command_keepalive_does_not_extend_deadline(self):
        self.check_command('ping')

    def test_command_stream_receives_probe_output(self):
        self.check_command('ok')

    def test_command_background_receives_start(self):
        self.check_command('ok', background=True)

    def test_command_expired_never_dispatches(self):
        self.check_command('expired')

    def server(self, slow=False, token='owned-envd-token', status=201, version='0.2.5', before_reply=None,
               error_identity=False):
        calls = []; entered = Event(); disconnected = Event()
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_POST(self):
                calls.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                entered.set()
                if before_reply: before_reply()
                body = json.dumps({'clientID': 'owned', 'sandboxID': 'owned-original',
                    'templateID': 'owned-template', 'envdVersion': version,
                    'domain': 'owned.invalid', 'envdAccessToken': token,
                    'trafficAccessToken': 'owned-traffic-token'}).encode()
                if status != 201:
                    body=json.dumps({'code':status,'message':'controlled refusal',
                                     **({'sandboxID':'contradictory-resource'} if error_identity else {})}).encode()
                self.send_response(status); self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                try:
                    if slow:
                        for byte in body:
                            self.wfile.write(bytes([byte])); self.wfile.flush(); time.sleep(.08)
                    else:
                        self.wfile.write(body); self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError): disconnected.set()
            def do_DELETE(self):
                calls.append(('DELETE '+self.path,{}))
                body=b'{"code":401,"message":"controlled cleanup authorization failure"}'
                self.send_response(401);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True); thread.start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        options = dict(template='owned-template', timeout=600, secure=True,
            api_key='owned-key', validate_api_key=False,
            api_url=f'http://127.0.0.1:{server.server_port}', domain='owned.invalid', request_timeout=2)
        return options, calls, entered, disconnected

    def test_explicit_create_refusals_close_original_and_never_auto_recreate(self):
        for status in (400,401,429):
            opts,calls,_,_=self.server(status=status);job=self.job(allocated=False)
            with self.assertRaises(sandbox_create.CreationRejected) as caught:
                fixtures.aliyun.create_sandbox(job,**opts)
            failure=caught.exception.failure
            self.assertEqual(failure.side_effect_state,'none');self.assertFalse(failure.retryable)
            self.assertIn('未受理',failure.message)
            if status==429:self.assertIn('并发已满',failure.message)
            self.assertFalse(fixtures.aliyun.recover_failed_preparation(job,failure))
            with self.assertRaises(sandbox_create.CreationRejected):fixtures.aliyun.create_sandbox(job,**opts)
            self.assertEqual(len(calls),1)
            row=fixtures.aliyun.allocation(job);self.assertEqual(row['state'],'retired')
            self.assertEqual(fixtures.db.decode(row['cleanup_receipt'])['remote_outcome'],'rejected')
            self.assertTrue(fixtures.aliyun.retire(job,require_confirmed=True));self.assertEqual(len(calls),1)

    def test_unknown_create_server_error_retains_original_without_replay(self):
        opts,calls,_,_=self.server(status=500);job=self.job(allocated=False)
        for _ in range(2):
            with self.assertRaises(OperationError) as caught:fixtures.aliyun.create_sandbox(job,**opts)
            self.assertEqual(caught.exception.failure.side_effect_state,'unknown')
        self.assertEqual(len(calls),1);self.assertEqual(fixtures.aliyun.allocation(job)['state'],'active')

    def test_post_create_cleanup_auth_error_is_not_creation_rejection(self):
        opts,calls,_,_=self.server(version='0.0.1');job=self.job(allocated=False)
        with patch.dict(os.environ,{'E2B_API_URL':opts['api_url'],'E2B_API_KEY':'owned-key','E2B_VALIDATE_API_KEY':'false'}):
            with self.assertRaises(OperationError) as caught:fixtures.aliyun.create_sandbox(job,**opts)
        self.assertEqual(caught.exception.failure.side_effect_state,'unknown')
        self.assertEqual([x[0] for x in calls],['/sandboxes','DELETE /sandboxes/owned-original'])
        self.assertEqual(fixtures.aliyun.allocation(job)['state'],'active')

    def test_late_refusal_after_parent_lease_change_only_closes_original(self):
        job=self.job(allocated=False)
        def change_parent():
            with fixtures.db.tx() as cur:
                cur.execute('UPDATE media_jobs SET lease=%s,cancel_requested=NOW(6) WHERE id=%s',('replacement',job['id']))
        opts,calls,_,_=self.server(status=429,before_reply=change_parent)
        with self.assertRaises(sandbox_create.CreationRejected):fixtures.aliyun.create_sandbox(job,**opts)
        self.assertEqual(fixtures.aliyun.allocation(job)['state'],'retired');self.assertEqual(len(calls),1)
        with fixtures.db.tx() as cur:
            cur.execute('SELECT status,lease FROM media_jobs WHERE id=%s',(job['id'],))
            self.assertEqual(cur.fetchone(),{'status':'running','lease':'replacement'})

    def test_late_refusal_after_expiry_preserves_release_and_identity(self):
        job=self.job(allocated=False)
        def expire():
            with fixtures.db.tx() as cur:
                cur.execute("UPDATE sandbox_allocation_attempts SET state='expired_unknown',review_at=NOW(6) WHERE job_id=%s",(job['id'],))
        opts,_,_,_=self.server(status=429,before_reply=expire)
        with self.assertRaises(sandbox_create.CreationRejected):fixtures.aliyun.create_sandbox(job,**opts)
        row=fixtures.aliyun.allocation(job);self.assertEqual(row['state'],'expired_unknown')
        self.assertEqual(fixtures.db.decode(row['cleanup_receipt'])['late_submission_rejection']['http_status'],429)

    def test_conflicting_error_resource_identity_remains_unknown(self):
        opts,calls,_,_=self.server(status=429,error_identity=True);job=self.job(allocated=False)
        with self.assertRaises(OperationError) as caught:fixtures.aliyun.create_sandbox(job,**opts)
        self.assertEqual(caught.exception.failure.side_effect_state,'unknown')
        self.assertEqual(fixtures.aliyun.allocation(job)['state'],'active');self.assertEqual(len(calls),1)

    def test_restart_after_persisted_refusal_preserves_reason_and_blocks_preparation_retry(self):
        opts,calls,_,_=self.server(status=429);job=self.job(allocated=False)
        with self.assertRaises(sandbox_create.CreationRejected):fixtures.aliyun.create_sandbox(job,**opts)
        with fixtures.db.tx() as cur:
            cur.execute('UPDATE media_jobs SET allocation_deadline=UNIX_TIMESTAMP()-1 WHERE id=%s',(job['id'],))
            cur.execute('SELECT * FROM media_jobs WHERE id=%s',(job['id'],));job=cur.fetchone()
        self.assertFalse(fixtures.aliyun.recover_expired_preparation(job))
        import agent_job
        with patch.object(agent_job,'_configuration',return_value=('owned-template',opts)):
            with self.assertRaises(sandbox_create.CreationRejected):agent_job.allocate(job,None,'127.0.0.1')
        self.assertEqual(len(calls),1);self.assertEqual(fixtures.aliyun.allocation(job)['state'],'retired')

    def test_rejected_cleanup_preserves_user_reason_and_stale_cleanup_cannot_reopen(self):
        job=self.job(allocated=False);claims=[]
        from shared import media, media_queue
        with fixtures.db.tx() as cur:media_queue.enqueue(cur,job)
        def claim():claims.append(fixtures.aliyun.claim_cleanup(job))
        opts,calls,_,_=self.server(status=429,before_reply=claim)
        with self.assertRaises(sandbox_create.CreationRejected) as caught:fixtures.aliyun.create_sandbox(job,**opts)
        self.assertEqual(fixtures.aliyun.finish_cleanup(claims[0],{'ok':False}),'retired')
        failure=caught.exception.failure
        media.finish(job,result={'error':failure.public(),'message':failure.message},failed=True)
        fixtures.aliyun.cleanup()
        with fixtures.db.tx() as cur:
            cur.execute('SELECT phase,result FROM media_jobs WHERE id=%s',(job['id'],));row=cur.fetchone()
            self.assertEqual(row['phase'],'done');self.assertIn('并发已满',fixtures.db.decode(row['result'])['error']['message'])
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.cleanup.completed' ORDER BY seq DESC LIMIT 1",(job['conversation_id'],))
            self.assertEqual(fixtures.db.decode(cur.fetchone()['payload'])['remote_outcome'],'rejected')
            cur.execute("SELECT SUM(active_count) AS active_count FROM media_resource_usage WHERE resource='sandbox'")
            self.assertEqual(cur.fetchone()['active_count'],0)
        self.assertEqual(len(calls),1)

    def test_create_trickle_has_total_deadline_and_never_replays(self):
        opts, calls, _, disconnected = self.server(slow=True)
        job = self.job(allocated=False); started = time.monotonic()
        with patch.object(sandbox_create, 'value', return_value=2):
            with self.assertRaises(OperationError) as caught:
                fixtures.aliyun.create_sandbox(job, **opts)
        self.assertEqual(caught.exception.failure.side_effect_state, 'unknown')
        self.assertLess(time.monotonic() - started, 4)
        self.assertTrue(disconnected.wait(2))
        with self.assertRaises(OperationError): fixtures.aliyun.create_sandbox(job, **opts)
        self.assertEqual(len(calls), 1)
        row = fixtures.aliyun.allocation(job)
        self.assertEqual(calls[0][1]['metadata']['allocation_token'], row['allocation_token'])
        self.assertIsNone(row['sandbox_id'])

    def test_create_restores_sdk_without_connect_resume_or_extra_post(self):
        opts, calls, _, _ = self.server()
        job = self.job(allocated=False)
        sandbox, current = fixtures.aliyun.create_sandbox(job, **opts)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], '/sandboxes')
        self.assertEqual(current['sandbox_id'], 'owned-original')
        self.assertEqual(sandbox.sandbox_domain, 'owned.invalid')
        self.assertEqual(sandbox._envd_access_token, 'owned-envd-token')
        self.assertEqual(sandbox.traffic_access_token, 'owned-traffic-token')
        self.assertEqual(sandbox.connection_config.sandbox_headers['X-Access-Token'], 'owned-envd-token')
        self.assertIsNotNone(sandbox.files); self.assertIsNotNone(sandbox.commands)

    def test_create_parent_death_closes_original_request_without_replay(self):
        opts, calls, entered, disconnected = self.server(slow=True)
        opts['metadata'] = {'app': fixtures.aliyun.APP, 'job_id': '1' * 32, 'allocation_token': '2' * 32}
        script = "import json,sys;sys.path.insert(0,'edit-worker');import sandbox_create;sandbox_create.create(json.load(sys.stdin),deadline=30)"
        parent = subprocess.Popen([sys.executable, '-c', script], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(lambda: parent.kill() if parent.poll() is None else None)
        parent.stdin.write(json.dumps(opts).encode()); parent.stdin.close()
        self.assertTrue(entered.wait(8))
        os.kill(parent.pid, signal.SIGKILL); parent.wait(timeout=3)
        self.assertTrue(disconnected.wait(3))
        self.assertEqual(len(calls), 1)
        parent.stdout.close(); parent.stderr.close()

    def test_create_expired_preparation_does_not_start_provider(self):
        opts, calls, _, _ = self.server()
        job = self.job(allocated=False)
        with fixtures.db.tx() as cur:
            cur.execute('UPDATE media_jobs SET allocation_deadline=UNIX_TIMESTAMP()-1 WHERE id=%s', (job['id'],))
        with self.assertRaises(OperationError): fixtures.aliyun.create_sandbox(job, **opts)
        self.assertEqual(calls, [])

    def test_two_create_workers_submit_original_identity_once(self):
        opts, calls, _, _ = self.server(); job = self.job(allocated=False); barrier = Barrier(2)
        def create():
            barrier.wait(timeout=5)
            try: return fixtures.aliyun.create_sandbox(job, **opts)[0].sandbox_id
            except OperationError as error: return error.failure.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: create(), range(2)))
        self.assertCountEqual(outcomes, ['owned-original', 'sandbox_allocation_pending'])
        self.assertEqual(len(calls), 1)

    def test_oversized_create_receipt_keeps_unknown_identity_without_replay(self):
        opts, calls, _, _ = self.server(token='x' * 70000); job = self.job(allocated=False)
        with self.assertRaises(OperationError) as caught: fixtures.aliyun.create_sandbox(job, **opts)
        self.assertEqual(caught.exception.failure.side_effect_state, 'unknown')
        with self.assertRaises(OperationError): fixtures.aliyun.create_sandbox(job, **opts)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(fixtures.aliyun.allocation(job)['sandbox_id'])


if __name__ == '__main__':
    from background_case_capture import install
    install(SandboxCreate)
    # Avoid executing inherited cases a second time in this standalone suite.
    suite = unittest.TestSuite(SandboxCreate(name) for name in SandboxCreate.__dict__ if name.startswith('test_'))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())

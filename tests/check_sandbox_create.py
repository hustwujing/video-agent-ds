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
    def server(self, slow=False, token='owned-envd-token'):
        calls = []; entered = Event(); disconnected = Event()
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_POST(self):
                calls.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                entered.set()
                body = json.dumps({'clientID': 'owned', 'sandboxID': 'owned-original',
                    'templateID': 'owned-template', 'envdVersion': '0.2.5',
                    'domain': 'owned.invalid', 'envdAccessToken': token,
                    'trafficAccessToken': 'owned-traffic-token'}).encode()
                self.send_response(201); self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                try:
                    if slow:
                        for byte in body:
                            self.wfile.write(bytes([byte])); self.wfile.flush(); time.sleep(.08)
                    else:
                        self.wfile.write(body); self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError): disconnected.set()
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True); thread.start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown)
        options = dict(template='owned-template', timeout=600, secure=True,
            api_key='owned-key', validate_api_key=False,
            api_url=f'http://127.0.0.1:{server.server_port}', domain='owned.invalid', request_timeout=2)
        return options, calls, entered, disconnected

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
    # Avoid executing inherited cases a second time in this standalone suite.
    suite = unittest.TestSuite(SandboxCreate(name) for name in SandboxCreate.__dict__ if name.startswith('test_'))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())

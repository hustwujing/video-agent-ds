"""Native loopback bridge fault injection with real sockets and bounded threads."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import socket
import sys
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/name) for name in ('sandbox-runtime','shared','edit-worker')]
import model_transport
import runner


class ModelBridge(unittest.TestCase):
    def fixture(self,mode,*,issue_sink=None):
        self.calls=0;self.issues=[];self.forwarded=[]
        owner=self
        class Upstream(BaseHTTPRequestHandler):
            def log_message(self,*_):pass
            def do_POST(self):
                owner.calls+=1;owner.forwarded.append((self.path,self.headers.get('Authorization')))
                self.rfile.read(int(self.headers['Content-Length']))
                if mode=='drop':self.connection.shutdown(socket.SHUT_RDWR);return
                if mode=='headers':time.sleep(1.5)
                try:
                    self.send_response(409 if mode=='unknown' else 200)
                    if mode=='unknown':self.send_header('x-xiaobai-model-error','model_outcome_unknown')
                    self.end_headers()
                    if mode=='drip':
                        for _ in range(30):self.wfile.write(b': ping\n\n');self.wfile.flush();time.sleep(.05)
                    else:self.wfile.write(b'{}')
                except (BrokenPipeError,ConnectionResetError):pass
        upstream=ThreadingHTTPServer(('127.0.0.1',0),Upstream);upstream.daemon_threads=True
        thread=Thread(target=upstream.serve_forever,daemon=True);thread.start()
        self.addCleanup(upstream.server_close);self.addCleanup(upstream.shutdown)
        bridge=model_transport.server(f'http://127.0.0.1:{upstream.server_port}','deepseek','private-fixture',issue_sink or self.issues.append,timeout=.6)
        thread=Thread(target=bridge.serve_forever,daemon=True);thread.start()
        self.addCleanup(bridge.server_close);self.addCleanup(bridge.shutdown)
        self.bridge=bridge;self.client=build_opener(ProxyHandler({}))
        self.url=f'http://127.0.0.1:{bridge.server_port}/v1/messages'

    def call(self,body=b'{}'):
        return self.client.open(Request(self.url,data=body),timeout=2)

    def assert_latched(self, *, status=None, error=None, streamed=False):
        self.assertTrue(self.issues)
        original = self.issues[0]
        expected = dict(code='model_outcome_unknown', request_sent=True, response_bytes=0,
                        transport_stage='response_headers')
        if status is not None:
            expected['http_status'] = status
        if error is not None:
            expected['transport_error_type'] = error
        if streamed:
            self.assertIn(original['transport_stage'], ('response_read', 'client_write'))
            self.assertGreater(original['response_bytes'], 0)
            self.assertLess(original['response_bytes'], 30 * len(b': ping\n\n'))
            expected.update(transport_stage=original['transport_stage'], response_bytes=original['response_bytes'])
        self.assertEqual(original, expected)
        with self.assertRaises(HTTPError) as blocked:self.call(b'{"changed":true}')
        self.assertEqual(blocked.exception.code,400);blocked.exception.close()
        self.assertEqual(self.calls,1)
        self.assertGreaterEqual(len(self.issues), 2)
        self.assertTrue(all(row == expected for row in self.issues))

    def test_original_gateway_unknown_blocks_native_sdk_retry(self):
        self.fixture('unknown')
        with self.assertRaises(HTTPError) as first:self.call()
        self.assertEqual(first.exception.code,400);first.exception.close();self.assert_latched(status=409)

    def test_lost_response_headers_never_replays(self):
        self.fixture('drop')
        with self.assertRaises(HTTPError) as first:self.call()
        first.exception.close();self.assert_latched(error='RemoteDisconnected')

    def test_slow_headers_are_terminated_by_total_clock(self):
        import http.client
        self.fixture('headers');start=time.monotonic()
        with self.assertRaises((http.client.RemoteDisconnected,HTTPError)):self.call()
        self.assertLess(time.monotonic()-start,1.2);self.assert_latched(error='TimeoutError')

    def test_heartbeat_stream_cannot_extend_bridge_deadline(self):
        self.fixture('drip');start=time.monotonic()
        with self.call() as response:response.read(4096)
        self.assertLess(time.monotonic()-start,1.2);self.assert_latched(status=200, error='TimeoutError', streamed=True)

    def test_diagnostic_write_failure_cannot_disable_deadline_or_unknown_latch(self):
        def failed_issue(_):raise OSError('injected diagnostic storage failure')
        self.fixture('drip',issue_sink=failed_issue);start=time.monotonic()
        with self.call() as response:response.read(4096)
        self.assertLess(time.monotonic()-start,1.2)
        with self.assertRaises(HTTPError) as blocked:self.call(b'{"changed":true}')
        self.assertEqual(blocked.exception.code,400);blocked.exception.close()
        self.assertEqual(self.calls,1)

    def test_original_capability_route_and_success_allow_next_call(self):
        self.fixture('complete')
        for _ in range(2):
            with self.call() as response:self.assertEqual(response.read(),b'{}')
        self.assertEqual(self.issues,[])
        self.assertEqual(self.forwarded,[('/v1/models/deepseek/v1/messages','Bearer private-fixture')]*2)

    def test_slow_local_headers_use_bounded_slots_and_expire(self):
        self.fixture('complete');sockets=[]
        try:
            for _ in range(4):
                conn=socket.create_connection(self.bridge.server_address,timeout=2);sockets.append(conn)
                conn.sendall(b'POST /v1/messages HTTP/1.1\r\n')
            deadline=time.monotonic()+.3
            while self.bridge.slots._value and time.monotonic()<deadline:time.sleep(.005)
            with socket.create_connection(self.bridge.server_address,timeout=2) as fifth:
                self.assertIn(b'503',fifth.recv(4096))
            time.sleep(.7)
            with self.call() as response:self.assertEqual(response.read(),b'{}')
            self.assertEqual(self.calls,1)
        finally:
            for conn in sockets:conn.close()

    def test_unknown_or_missing_agent_issue_does_not_restart_harness(self):
        for issue in (None,{'code':'model_request_unavailable'},{'code':'model_outcome_unknown'}):
            with tempfile.TemporaryDirectory() as directory:
                from types import SimpleNamespace
                root=Path(directory);delivery=root/'out';delivery.mkdir()
                journal=SimpleNamespace(last_issue=issue,emit=lambda *a,**kw:None)
                with patch.object(runner,'run_harness',return_value=False) as run:
                    self.assertEqual(runner.run_with_retries({'runtime_options':{'agent_retries':5}},'task','gateway',journal,delivery,root/'result.json'),(False,0))
                self.assertEqual(run.call_count,1)


if __name__=='__main__':unittest.main()

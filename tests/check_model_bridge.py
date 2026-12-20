"""Native loopback bridge fault injection with real sockets and bounded threads."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import io
import socket
import uuid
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
from scripts.real_machine_hooks import DirectToolEvidence


class ModelBridge(unittest.TestCase):
    def setUp(self):
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id':uuid.uuid4().hex}))
        self.attempts = []
        self.reported = []

    def tearDown(self):
        if not hasattr(self, 'bridge'):
            return
        def identity():
            self.assertEqual(self.forwarded,[('/v1/models/deepseek/v1/messages','Bearer private-fixture')]*self.calls)
            self.assertEqual(self.bodies,[b'{}']*self.calls)
            return dict(matched_count=len(self.forwarded),expected_count=self.calls)

        def route():
            expected = ['bridge.local_capacity'] if self._testMethodName.startswith('test_slow_local_') else []
            expected += ['bridge.post']*(1 if expected else 2)
            self.assertEqual([call['name'] for call in self.trace.calls],expected)
            self.assertEqual(self.attempts,[b'{}',b'{"changed":true}'] if self.mode!='complete'
                             else [b'{}']*self.calls)
            return dict(matched_count=len(self.trace.calls),expected_count=len(expected))

        def unique():
            self.assertEqual(self.calls, len(self.attempts) if self.mode=='complete' else 1)
            if self.mode != 'complete':
                self.assertGreaterEqual(len(self.reported),2)
                self.assertTrue(all(row==self.reported[0] for row in self.reported))
                self.assertEqual(self.reported[0]['code'],'model_outcome_unknown')
            self.assertEqual(len(set(call['id'] for call in self.trace.calls)),len(self.trace.calls))
            return dict(submit_count=self.calls,result_count=len(self.bodies))

        self.trace.assertion('original_identity_preserved',identity)
        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',unique)

    def fixture(self,mode,*,issue_sink=None):
        self.mode, self.bodies = mode, []
        def report(row):
            if len(self.reported) >= 16:
                raise AssertionError('Excessive diagnostics')
            self.reported.append(dict(row))
            (issue_sink or self.issues.append)(row)
        self.calls=0;self.issues=[];self.forwarded=[]
        owner=self
        class Upstream(BaseHTTPRequestHandler):
            def log_message(self,*_):pass
            def do_POST(self):
                owner.calls+=1;owner.forwarded.append((self.path,self.headers.get('Authorization')))
                owner.bodies.append(self.rfile.read(int(self.headers['Content-Length'])))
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
        bridge=model_transport.server(f'http://127.0.0.1:{upstream.server_port}','deepseek','private-fixture',report,timeout=.6)
        thread=Thread(target=bridge.serve_forever,daemon=True);thread.start()
        self.addCleanup(bridge.server_close);self.addCleanup(bridge.shutdown)
        self.bridge=bridge;self.client=build_opener(ProxyHandler({}))
        self.url=f'http://127.0.0.1:{bridge.server_port}/v1/messages'

    def call(self,body=b'{}'):
        import http.client
        before = self.calls
        self.attempts.append(body)

        def invoke():
            with self.client.open(Request(self.url,data=body),timeout=2) as response:
                data = response.read(4097)
                self.assertLessEqual(len(data),4096)
                return data

        def failure(exc):
            if isinstance(exc,HTTPError) and exc.code==400:
                code = 'bridge_blocked' if before else 'model_outcome_unknown'
            elif isinstance(exc,http.client.RemoteDisconnected) and self.mode=='headers' and not before:
                code = 'model_outcome_unknown'
            else:
                return {}
            return dict(error_code=code,reason=code,error_phase='model',
                        side_effect_state='none' if before else 'unknown',
                        data=dict(submit_count=self.calls-before))

        def summary(data):
            fields = dict(result_category='bridge_body',response_bytes=len(data),submit_count=self.calls-before)
            if self.mode=='drip':
                self.assertIn(b': ping',data)
                self.assertEqual(self.reported[0]['transport_error_type'],'TimeoutError')
                fields.update(failure=dict(error_code=self.reported[0]['code'],error_phase='model',
                                          reason='model_outcome_unknown',side_effect_state='unknown'))
            return fields

        data = self.trace.call('bridge.post',invoke,summary,failure=failure,
                               injection_point=self._testMethodName if self.mode!='complete' else None)
        return io.BytesIO(data)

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
                def capacity(raw):
                    self.assertTrue(raw.startswith(b'HTTP/1.0 503 Busy'))
                    return dict(result_category='capacity',submit_count=self.calls,
                                failure=dict(error_code='bridge_capacity',error_phase='admission',
                                             reason='bridge_capacity',side_effect_state='none'))
                raw = self.trace.call('bridge.local_capacity',lambda:fifth.recv(4096),capacity,
                                      injection_point=self._testMethodName)
                self.assertIn(b'503',raw)
            time.sleep(.7)
            with self.call() as response:self.assertEqual(response.read(),b'{}')
            self.assertEqual(self.calls,1)
        finally:
            for conn in sockets:conn.close()

    def test_unknown_or_missing_agent_issue_does_not_restart_harness(self):
        checked = []
        for issue in (None,{'code':'model_request_unavailable'},{'code':'model_outcome_unknown'}):
            with tempfile.TemporaryDirectory() as directory:
                from types import SimpleNamespace
                root=Path(directory);delivery=root/'out';delivery.mkdir()
                journal=SimpleNamespace(last_issue=issue,emit=lambda *a,**kw:None)
                with patch.object(runner,'run_harness',return_value=False) as run:
                    def invoke():
                        return runner.run_with_retries({'runtime_options':{'agent_retries':5}},
                                                       'task','gateway',journal,delivery,root/'result.json')
                    result = self.trace.call('runner.retry_policy',invoke,
                        lambda result:dict(result_category='stopped',submit_count=run.call_count,
                                           failed_attempt=result[1],failure=dict(error_code='harness_stopped',
                                           error_phase='model',reason='harness_stopped',side_effect_state='unknown')),
                        injection_point=self._testMethodName)
                    self.assertEqual(result,(False,0))
                self.assertEqual(run.call_count,1)
                checked.append((issue,journal.last_issue,run.call_count))

        def identity():
            self.assertEqual([item[0] for item in checked],[None,{'code':'model_request_unavailable'},
                                                          {'code':'model_outcome_unknown'}])
            self.assertTrue(all(before is after for before,after,_ in checked))
            return dict(matched_count=len(checked),expected_count=3)

        def route():
            self.assertEqual([call['name'] for call in self.trace.calls],['runner.retry_policy']*3)
            return dict(matched_count=len(self.trace.calls),expected_count=3)

        def unique():
            self.assertEqual([item[2] for item in checked],[1,1,1])
            return dict(submit_count=sum(item[2] for item in checked),expected_count=3)

        self.trace.assertion('original_identity_preserved',identity)
        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',unique)


if __name__=='__main__':unittest.main()

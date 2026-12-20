"""Installed native DeepSeek Harness against the real bridge, no paid model."""
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
from pathlib import Path
import json
import sys
import tempfile
from threading import Thread
import unittest

from deepseek_harness import DeepSeekHarness
from shared.settings import DATA,ROOT
sys.path.insert(0,str(ROOT/'sandbox-runtime'))
import model_transport
from scripts.real_machine_hooks import DirectToolEvidence


class NativeModelRetry(unittest.TestCase):
    def test_native_sdk_stops_after_original_unknown_without_second_post(self):
        upstream_calls=[];activity=[];issues=[]
        class Upstream(BaseHTTPRequestHandler):
            def log_message(self,*_):pass
            def do_POST(self):
                upstream_calls.append(self.path)
                self.rfile.read(int(self.headers['Content-Length']))
                body=json.dumps({'type':'error','error':{'type':'model_outcome_unknown','message':'original result unknown'}}).encode()
                self.send_response(409);self.send_header('x-xiaobai-model-error','model_outcome_unknown')
                self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(body)))
                self.end_headers();self.wfile.write(body)
        upstream=ThreadingHTTPServer(('127.0.0.1',0),Upstream);upstream.daemon_threads=True
        bridge=model_transport.server(f'http://127.0.0.1:{upstream.server_port}','deepseek','fixture',issues.append,
                                      activity=lambda *args:activity.append(args),timeout=10)
        threads=[Thread(target=server.serve_forever,daemon=True) for server in (upstream,bridge)]
        for thread in threads:thread.start()
        try:
            with tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='model-native-') as folder:
                root=Path(folder)
                harness=DeepSeekHarness(profile='sdk-minimal',dsh_home=str(root/'home'),cwd=str(root),runtime_cwd=str(root),
                    provider='deepseek-official',model='fixture',base_url=f'http://127.0.0.1:{bridge.server_port}',
                    api_key='fixture',request_timeout_seconds=5,shutdown_timeout_seconds=3,
                    env={'DSH_PERMISSION_MODE':'danger-full-access','DSH_HOME':str(root/'home'),'TMPDIR':str(root)})
                process=None
                try:
                    harness.start();process=harness.client._proc
                    trace = self.enterContext(DirectToolEvidence(self._testMethodName,
                        {'execution_id':root.name}))
                    def invoke():
                        try:
                            harness.start_session('unknown-fixture').run('Return the word done.')
                        except Exception:
                            if not issues or issues[0].get('code') != 'model_outcome_unknown':
                                raise
                        return issues[0]

                    def observed(issue):
                        self.assertEqual(issue.get('http_status'),409)
                        self.assertEqual(issue['code'],'model_outcome_unknown')
                        return dict(result_category='bridge_rejection', submit_count=len(upstream_calls),
                                    response_bytes=issue['response_bytes'], request_sent=issue['request_sent'],
                                    failure=dict(error_code=issue['code'],error_phase='model',
                                                 reason=issue['code'],side_effect_state='unknown'))

                    trace.call('deepseek.native_session',invoke,observed,injection_point=self._testMethodName)
                    self.assertEqual(upstream_calls,['/v1/models/deepseek/v1/messages'])
                    self.assertEqual(sum(row[-1]=='started' for row in activity),1)
                    expected = dict(code='model_outcome_unknown', request_sent=True, http_status=409,
                                    transport_stage='response_headers', response_bytes=0)
                    self.assertTrue(issues)
                    self.assertTrue(all(row == expected for row in issues))
                finally:
                    harness.close()
                    if process is not None:
                        for stream in (process.stdin,process.stdout,process.stderr):
                            if stream is not None:stream.close()
        finally:
            for server in (bridge,upstream):server.shutdown();server.server_close()
            for thread in threads:thread.join(timeout=3)

        def identity():
            self.assertEqual(upstream_calls,['/v1/models/deepseek/v1/messages'])
            self.assertTrue(all(row == expected for row in issues))
            return dict(matched_count=len(issues),expected_count=len(issues))

        def route():
            self.assertIsNotNone(process.returncode)
            self.assertFalse(any(t.is_alive() for t in threads))
            self.assertEqual(trace.calls[0]['name'],'deepseek.native_session')
            return dict(result_count=len(trace.calls))

        def unique():
            count = sum(row[-1]=='started' for row in activity)
            self.assertEqual((count,len(upstream_calls)),(1,1))
            return dict(submit_count=len(upstream_calls),expected_count=count)

        trace.assertion('original_identity_preserved',identity)
        trace.assertion('dedicated_tools_first',route)
        trace.assertion('no_duplicate_side_effects',unique)


if __name__=='__main__':unittest.main(verbosity=2)

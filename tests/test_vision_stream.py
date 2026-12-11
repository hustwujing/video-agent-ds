"""Exercise real HTTP streaming, phase evidence, bounds and safe diagnostic logs."""
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from shared import vision
from shared.errors import OperationError
from shared.runtime_config import value
from shared.settings import DATA


def frame(delta=None,finish=None,**extra):
    result={'choices':[{'delta':delta or {},'finish_reason':finish}],**extra}
    return b'data: '+json.dumps(result,ensure_ascii=False).encode()+b'\n\n'


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def do_POST(self):
        self.server.requests+=1
        request=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.last_request=request
        case=self.server.case
        if case.get('headers_delay'):time.sleep(case['headers_delay'])
        try:
            self.send_response(case.get('status',200));self.send_header('Content-Type',case.get('content_type','text/event-stream'))
            self.send_header('X-Request-Id','provider-request');self.send_header('X-Bili-Trace-Id','trace:span:0')
            self.send_header('X-Llmgw-Req-Arrive-Time','1000');self.send_header('X-Llmgw-Resp-Start-Time','1500');self.send_header('X-Llmgw-Upstream-Time','450')
            self.send_header('Connection','close');self.end_headers()
            for part in case.get('parts',[]):
                if isinstance(part,float):time.sleep(part)
                else:self.wfile.write(part);self.wfile.flush()
        except (BrokenPipeError,ConnectionResetError):pass


class Streaming(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        threading.Thread(target=cls.server.serve_forever,daemon=True).start()
    @classmethod
    def tearDownClass(cls):cls.server.shutdown();cls.server.server_close()

    def call(self,case,*,env=None,timeout=None,connect_failures=0):
        self.server.case=case;self.server.requests=0
        phases=[];logs=[]
        failures=[connect_failures]
        def report(stage,**details):phases.append((stage,details))
        def connection(host,timeout):
            client=HTTPConnection('127.0.0.1',self.server.server_port,timeout=timeout);connect=client.connect
            def flaky():
                if failures[0]:failures[0]-=1;raise OSError('temporary connect failure')
                return connect()
            client.connect=flaky;return client
        original=value
        def setting(name):return timeout if name=='VISION_TIMEOUT_SECONDS' and timeout is not None else original(name)
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as root,patch.dict(os.environ,{'BILIBILI_LLM_GATEWAY_API_KEY':'test-secret-only',**(env or {})}),patch('shared.vision.HTTPSConnection',side_effect=connection),patch('shared.vision.value',side_effect=setting),patch('shared.vision.obs.event',side_effect=lambda name,**fields:logs.append({'event':name,**fields})):
            path=Path(root)/'test.jpg';path.write_bytes(b'fixture')
            try:result=vision.recognize(path,'private image question',progress=report,request_id='own-request')
            except OperationError as error:result=error.failure
        return result,phases,logs

    def test_empty_role_is_not_inference_and_request_wait_is_processing(self):
        result,phases,logs=self.call({'parts':[frame({'role':'assistant'}),.03,frame({'reasoning_content':'PRIVATE_REASONING'}),.03,frame({'content':'完成'}),frame(finish='stop'),b'data: [DONE]\n\n']})
        self.assertEqual(result,'完成')
        names=[stage for stage,_ in phases]
        self.assertEqual(names,['preparing','connecting','uploading','waiting_response','inference','responding','reviewing','completed'])
        self.assertNotIn('queued',names)
        inference=next(data for stage,data in phases if stage=='inference');self.assertEqual(inference['phase_evidence'],'reasoning_delta')
        summary=next(row for row in logs if row['event']=='vision.end')
        self.assertNotIn('upstream_queue_ms',summary)
        self.assertGreater(summary['phase_durations_ms']['inference'],20)
        self.assertEqual(summary['gateway_request_id'],'provider-request')
        text=json.dumps(logs,ensure_ascii=False)
        for secret in ('PRIVATE_REASONING','private image question','test-secret-only','完成'):self.assertNotIn(secret,text)
        self.assertEqual(self.server.requests,1)
        self.assertTrue(self.server.last_request['stream'])

    def test_external_queue_frames_are_not_shown_as_our_system_queue(self):
        result,phases,logs=self.call({'parts':[b'event: queued\ndata: {"status":"queued"}\n\n',.03,frame({'reasoning_content':'r'}),frame({'content':'answer'},finish='stop')]})
        self.assertEqual(result,'answer');self.assertNotIn('queued',[stage for stage,_ in phases])
        self.assertNotIn('upstream_queue_ms',logs[-1])

    def test_content_only_models_are_identified_without_invented_reasoning(self):
        result,phases,logs=self.call({'parts':[frame({'content':'answer'},finish='stop')]})
        self.assertEqual(result,'answer');self.assertNotIn('inference',[stage for stage,_ in phases]);self.assertIn('responding',[stage for stage,_ in phases])

    def test_fragmented_utf8_and_multiple_data_lines(self):
        data='data: {"choices":\ndata: [{"delta":{"content":"图像"},"finish_reason":"stop"}]}\n\n'.encode()
        result,_,_=self.call({'parts':[data[:45],.01,data[45:47],.01,data[47:]]})
        self.assertEqual(result,'图像')

    def test_statuses_cannot_flood_phase_writes_or_regress_from_output(self):
        parts=[frame({'reasoning_content':'r'}),frame({'content':'a'})]
        for _ in range(100):parts.extend([b'data: {"status":"queued"}\n\n',frame({'reasoning_content':'r'}),frame({'content':'a'})])
        parts.append(frame(finish='stop'))
        result,phases,_=self.call({'parts':parts})
        self.assertEqual(len(result),101);self.assertLessEqual(len(phases),9);self.assertNotIn('queued',[stage for stage,_ in phases])

    def test_nonstream_response_stays_observably_unknown(self):
        body=json.dumps({'choices':[{'message':{'content':'answer'}}]}).encode()
        result,phases,logs=self.call({'content_type':'application/json','parts':[body]})
        self.assertEqual(result,'answer');self.assertIn('waiting_response',[stage for stage,_ in phases]);self.assertNotIn('inference',[stage for stage,_ in phases]);self.assertNotIn('upstream_queue_ms',logs[-1])

    def test_disconnect_does_not_return_partial_success_or_retry(self):
        result,_,logs=self.call({'parts':[frame({'content':'partial'})]})
        self.assertEqual(result.code,'vision_failed');self.assertEqual(logs[-1]['outcome'],'failed');self.assertEqual(self.server.requests,1)

    def test_upstream_error_and_output_limit_are_explicit(self):
        for case,code in [({'parts':[b'data: {"error":{"message":"private upstream error"}}\n\n']},'vision_stream_failed'),({'parts':[frame({'content':'partial'},finish='length')]},'vision_output_truncated'),({'status':429},'vision_busy')]:
            result,_,logs=self.call(case);self.assertEqual(result.code,code);self.assertEqual(logs[-1]['error_code'],code)
            self.assertNotIn('private upstream error',json.dumps(logs))

    def test_stream_event_and_total_response_are_bounded(self):
        for case,env in [({'parts':[b'data: '+b'x'*2000+b'\n\n']},{'XIAOBAI_VISION_MAX_EVENT_BYTES':'1024'}),({'parts':[b':'+b'x'*900+b'\n\n']*100},{'XIAOBAI_VISION_MAX_RESPONSE_BYTES':'65536'})]:
            result,_,logs=self.call(case,env=env);self.assertEqual(result.code,'vision_failed');self.assertEqual(logs[-1]['outcome'],'failed')

    def test_timeout_reports_the_phase_and_never_retries(self):
        result,_,logs=self.call({'headers_delay':.2},timeout=.08)
        self.assertEqual(result.code,'vision_timeout');self.assertEqual(result.side_effect_state,'unknown');self.assertEqual(logs[-1]['phase'],'waiting_response');self.assertEqual(self.server.requests,1)
        result,_,logs=self.call({'parts':[frame({'reasoning_content':'r'}),.2,frame({'content':'late'},finish='stop')]},timeout=.08)
        self.assertEqual(result.code,'vision_timeout');self.assertEqual(result.side_effect_state,'unknown');self.assertEqual(logs[-1]['phase'],'inference');self.assertEqual(self.server.requests,1)

    def test_connect_jitter_retries_only_before_request_is_sent(self):
        result,_,logs=self.call({'parts':[frame({'content':'answer'},finish='stop')]},connect_failures=1)
        self.assertEqual(result,'answer');self.assertEqual(self.server.requests,1)
        self.assertEqual(sum(row['event']=='vision.connect_retry' for row in logs),1)
        result,_,logs=self.call({'parts':[frame({'content':'unused'},finish='stop')]},connect_failures=3)
        self.assertEqual(result.code,'vision_failed');self.assertEqual(result.side_effect_state,'none');self.assertEqual(self.server.requests,0)


if __name__=='__main__':unittest.main()

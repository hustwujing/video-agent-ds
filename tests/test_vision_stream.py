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

    def call(self,case,*,env=None,timeout=None,connect_failures=0,responses=False,chat=None):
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
            try:
                if chat is not None:
                    return vision.complete([{'role':'user','content':'filter'}], **chat), phases, logs
                result=(vision.responses({'model':'owned-model','input':'private image question'},timeout=timeout,request_id='own-request')
                        if responses else vision.recognize(path,'private image question',progress=report,request_id='own-request'))
            except OperationError as error:result=error.failure
        return result,phases,logs

    def test_filter_sends_declared_options_once_and_other_chats_keep_defaults(self):
        case = {'parts': [frame({'content': 'ok'}, finish='stop')]}
        options = {'model': 'hy4-flash', 'max_tokens': 512, 'thinking': {'type': 'disabled'}}
        for params in (options, {}):
            with self.subTest(filter=bool(params)):
                result, _, _ = self.call(case, chat=params)
                self.assertEqual(result, 'ok')
                self.assertEqual(self.server.requests, 1)
                if params:
                    for key, expected in params.items():
                        self.assertEqual(self.server.last_request[key], expected)
                else:
                    self.assertNotIn('thinking', self.server.last_request)
                    self.assertEqual(self.server.last_request['max_tokens'], value('VISION_MAX_OUTPUT_TOKENS'))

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

    def test_nested_terminal_state_overrides_parent_success(self):
        for item,code in [
            (dict(type='web_search_call',status='failed',action=dict(type='search',sources=[])), 'vision_search_failed'),
            (dict(type='web_search_call',error={'message':'PRIVATE'},action={'sources':[]}), 'vision_search_failed'),
            (dict(type='message',status='incomplete',content=[dict(type='output_text',text='PRIVATE')]), 'vision_response_incomplete'),
            (dict(type='message',status='failed',content=[]), 'vision_response_failed')]:
            with self.subTest(code=code):
                payload=dict(status='completed',output_text='PRIVATE',output=[item])
                failure,_,logs=self.call({'parts':[json.dumps(payload).encode()]},responses=True)
                self.assertEqual((failure.code,failure.side_effect_state,failure.retryable),(code,'completed',False))
                self.assertNotIn('PRIVATE',str(logs)+str(failure))
                self.assertEqual(self.server.requests,1)

    def test_chat_refusal_and_error_never_publish_partial_text(self):
        for finish,extra,code,effect in [
                ('stop',{'refusal':'PRIVATE'},'vision_response_refused','completed'),
                ('error',{},'vision_finish_failed','unknown'),
                ('unexpected',{},'vision_finish_failed','unknown')]:
            message=dict(content='PRIVATE',**extra)
            body=json.dumps(dict(choices=[dict(finish_reason=finish,message=message)])).encode()
            for case in [dict(parts=[frame(message,finish)]),dict(content_type='application/json',parts=[body])]:
                with self.subTest(finish=finish,mode=case.get('content_type','stream')):
                    failure,_,logs=self.call(case)
                    self.assertEqual((failure.code,failure.side_effect_state,failure.retryable),(code,effect,False))
                    self.assertNotIn('PRIVATE',str(logs)+str(failure))
                    self.assertEqual(self.server.requests,1)

    def test_disconnect_does_not_return_partial_success_or_retry(self):
        result,_,logs=self.call({'parts':[frame({'content':'partial'})]})
        self.assertEqual(result.code,'vision_stream_interrupted');self.assertEqual(logs[-1]['outcome'],'failed');self.assertEqual(self.server.requests,1)

    def test_upstream_error_and_output_limit_are_explicit(self):
        truncated=json.dumps({'choices':[{'message':{'content':'PRIVATE_PARTIAL'},'finish_reason':'length'}]}).encode()
        for case,code,effect in [
            ({'parts':[b'data: {"error":{"message":"private upstream error"}}\n\n']},'vision_stream_failed','unknown'),
            ({'parts':[frame({'content':'PRIVATE_PARTIAL'},finish='length')]},'vision_output_truncated','completed'),
            ({'content_type':'application/json','parts':[truncated]},'vision_output_truncated','completed'),
            ({'status':429},'vision_busy','none')]:
            result,_,logs=self.call(case);self.assertEqual(result.code,code);self.assertEqual(logs[-1]['error_code'],code)
            self.assertEqual(result.side_effect_state,effect)
            if effect!='none':self.assertFalse(result.retryable)
            self.assertEqual(self.server.requests,1)
            self.assertEqual(logs[-1]['side_effect_state'],effect)
            if code=='vision_output_truncated':
                self.assertEqual(logs[-1]['finish_reason'],'length')
                self.assertGreater(logs[-1]['response_bytes'],0)
                self.assertEqual(logs[-1]['output_chars'],len('PRIVATE_PARTIAL'))
            self.assertNotIn('private upstream error',json.dumps(logs));self.assertNotIn('PRIVATE_PARTIAL',json.dumps(logs))

    def test_stream_event_and_total_response_are_bounded(self):
        for case,env in [({'parts':[b'data: '+b'x'*2000+b'\n\n']},{'XIAOBAI_VISION_MAX_EVENT_BYTES':'1024'}),({'parts':[b':'+b'x'*900+b'\n\n']*100},{'XIAOBAI_VISION_MAX_RESPONSE_BYTES':'65536'})]:
            result,_,logs=self.call(case,env=env);self.assertEqual(result.code,'vision_failed');self.assertEqual(logs[-1]['outcome'],'failed')

    def test_timeout_reports_the_phase_and_never_retries(self):
        result,_,logs=self.call({'headers_delay':.2},timeout=.08)
        self.assertEqual(result.code,'vision_timeout');self.assertEqual(result.side_effect_state,'unknown');self.assertEqual(logs[-1]['phase'],'waiting_response');self.assertEqual(self.server.requests,1)
        self.assertFalse(result.retryable)
        result,_,logs=self.call({'parts':[frame({'reasoning_content':'r'}),.2,frame({'content':'late'},finish='stop')]},timeout=.08)
        self.assertEqual(result.code,'vision_timeout');self.assertEqual(result.side_effect_state,'unknown');self.assertEqual(logs[-1]['phase'],'inference');self.assertEqual(self.server.requests,1)
        self.assertFalse(result.retryable)

    def test_responses_timeout_and_transport_failure_never_allow_unknown_replay(self):
        for case,timeout in (({'headers_delay':.2},.08),({'parts':[b'invalid JSON']},None)):
            with self.subTest(case=case):
                failure,_,logs=self.call(case,timeout=timeout,responses=True)
                self.assertEqual(failure.side_effect_state,'unknown')
                self.assertFalse(failure.retryable)
                self.assertIn('不自动重发',failure.guidance)
                self.assertEqual(self.server.requests,1)
                self.assertEqual(logs[-1]['error_code'],failure.code)
                self.assertEqual(logs[-1]['error_phase'],failure.phase)
        failure,_,_=self.call({},responses=True,connect_failures=1)
        self.assertEqual(failure.side_effect_state,'none')
        self.assertEqual(self.server.requests,0)

    def test_connect_jitter_retries_only_before_request_is_sent(self):
        result,_,logs=self.call({'parts':[frame({'content':'answer'},finish='stop')]},connect_failures=1)
        self.assertEqual(result,'answer');self.assertEqual(self.server.requests,1)
        self.assertEqual(sum(row['event']=='vision.connect_retry' for row in logs),1)
        result,_,logs=self.call({'parts':[frame({'content':'unused'},finish='stop')]},connect_failures=3)
        self.assertEqual(result.code,'vision_failed');self.assertEqual(result.side_effect_state,'none');self.assertEqual(self.server.requests,0)

    def test_http_failure_preserves_exact_rejection_or_unknown_for_both_apis(self):
        for responses in (False,True):
            for status in (401,403,404,429,400,408,500,502,503):
                with self.subTest(responses=responses,status=status):
                    failure,_,logs=self.call({'status':status,'parts':[b'PRIVATE_UPSTREAM_RESPONSE']},responses=responses)
                    effect='none' if status in {401,403,404,429} else 'unknown'
                    self.assertIn(f'HTTP {status}',failure.message)
                    if status in (401,403,404):
                        self.assertIn({401:'认证',403:'权限',404:'未找到'}[status],failure.message)
                    self.assertNotIn('PRIVATE_UPSTREAM_RESPONSE',failure.message)
                    self.assertEqual(failure.side_effect_state,effect)
                    if effect=='unknown':self.assertFalse(failure.retryable)
                    self.assertEqual(self.server.requests,1)
                    headers=next(row for row in logs if row['event']=='vision.headers')
                    self.assertEqual(headers['status'],status)
                    terminal=next(row for row in reversed(logs) if row['event'] in {'vision.end','vision.responses.end'})
                    for row in (headers,terminal):
                        self.assertEqual(row['error_code'],failure.code)
                        self.assertEqual(row['error_phase'],failure.phase)
                        self.assertEqual(row['side_effect_state'],effect)
                        self.assertEqual(row['reason'],failure.code)
                    self.assertNotIn('PRIVATE_UPSTREAM_RESPONSE',json.dumps(logs))

    def test_http_error_forwards_only_bounded_request_sizes(self):
        from shared import business
        _, _, logs = self.call({'status':400,'parts':[b'private']},chat={'max_tokens':512})
        for row in (item for item in logs if item['event'] in ('vision.headers','vision.end')):
            row = dict(row,service='edit-cli')
            self.assertGreater(row['request_bytes'],0)
            self.assertEqual(row['max_output_tokens'],512)
            with patch.object(business.obs,'event') as emit:
                business._forward_child_line(json.dumps(row),'video-read')
                self.assertEqual(emit.call_args.kwargs['request_bytes'],row['request_bytes'])
                self.assertEqual(emit.call_args.kwargs['max_output_tokens'],512)
                bad = dict(row,request_bytes='private',max_output_tokens=True)
                business._forward_child_line(json.dumps(bad),'video-read')
                self.assertNotIn('request_bytes',emit.call_args.kwargs)
                self.assertNotIn('max_output_tokens',emit.call_args.kwargs)

    def test_incomplete_response_reason_survives_bounded_child_forwarding(self):
        from shared import business
        from shared.error_diagnostics import safe_diagnostic
        for raw, expected, hint in (
            ('max_output_tokens', 'max_output_tokens', '输出额度'),
            ('content_filter', 'content_filter', '内容策略'),
            ('PRIVATE', 'other', '未识别'),
            (['PRIVATE'], 'invalid', '格式'),
            (None, 'missing', '未说明'),
        ):
            for nested in (True, False):
                with self.subTest(reason=expected, nested=nested):
                    item = dict(type='message', status='incomplete', output_text='PRIVATE')
                    if raw is not None:
                        item['incomplete_details'] = {'reason':raw}
                    payload = dict(status='completed', output=[item]) if nested else item
                    payload['usage'] = dict(output_tokens=2800, output_tokens_details={'reasoning_tokens':2600})
                    failure, _, logs = self.call({'parts':[json.dumps(payload).encode()]}, responses=True)
                    self.assertEqual((failure.code, failure.side_effect_state, failure.retryable),
                                     ('vision_response_incomplete', 'completed', False))
                    self.assertIn(hint, failure.message)
                    self.assertEqual(self.server.requests, 1)
                    row = dict(logs[-1], service='edit-cli')
                    with patch.object(business.obs, 'event') as emit:
                        business._forward_child_line(json.dumps(row), 'reference-discover')
                        data = emit.call_args.kwargs['diagnostic']
                    self.assertEqual(data['incomplete_reason'], expected)
                    self.assertEqual(data['parse_phase'], 'output_incomplete' if nested else 'incomplete')
                    self.assertEqual((data['output_tokens'], data['reasoning_tokens']), (2800, 2600))
                    self.assertGreater(data['max_output_tokens'], 0)
                    self.assertNotIn('PRIVATE', str(logs) + str(failure))
        self.assertEqual(safe_diagnostic(dict(incomplete_reason='PRIVATE', output_tokens=True,
                                               reasoning_tokens=-1, max_output_tokens=2**63)), {})

    def test_http_200_error_and_partial_output_never_become_success(self):
        for payload,code,effect in [
                ({'status':'completed'},'vision_response_invalid','completed'),
                ({'status':'failed','error':{'message':'PRIVATE'}},'vision_response_failed','accepted'),
                ({'status':'incomplete','output_text':'partial'},'vision_response_incomplete','completed'),
                ({'error':{'message':'PRIVATE'}},'vision_response_failed','unknown'),
                ({'status':'queued'},'vision_response_invalid','unknown')]:
            with self.subTest(code=code,effect=effect):
                failure,_,logs=self.call({'parts':[json.dumps(payload).encode()]},responses=True)
                self.assertEqual((failure.code,failure.side_effect_state,failure.retryable),(code,effect,False))
                self.assertNotIn('PRIVATE',str(logs))
                self.assertEqual(self.server.requests,1)
        for item,code in [
                ({},'vision_response_invalid'),
                ({'type':'message','content':[None]},'vision_response_invalid'),
                ({'type':'web_search_call','action':{'type':'search','sources':[None]}},'vision_response_invalid'),
                ({'type':'message','content':[{'type':'refusal','refusal':'PRIVATE'}]},'vision_response_refused')]:
            with self.subTest(item=item):
                raw=json.dumps(dict(status='completed',output=[item])).encode()
                failure,_,logs=self.call({'parts':[raw]},responses=True)
                self.assertEqual((failure.code,failure.side_effect_state,failure.retryable),(code,'completed',False))
                self.assertNotIn('PRIVATE',str(logs)+str(failure))
                self.assertEqual(self.server.requests,1)
        valid={'status':'completed','output':[{'type':'web_search_call','action':{'sources':[]}}]}
        self.assertEqual(self.call({'parts':[json.dumps(valid).encode()]},responses=True)[0],valid)

    def test_filter_overrides_partial_content_in_both_protocols(self):
        for case in ({'parts':[frame({'content':'partial'},finish='content_filter')]},
                     {'content_type':'application/json','parts':[b'{"choices":[{"finish_reason":"content_filter"}]}']}):
            failure,_,_=self.call(case)
            self.assertEqual((failure.code,failure.side_effect_state),('vision_content_filtered','completed'))
            self.assertEqual(self.server.requests,1)

    def test_known_rejection_is_not_lost_to_slow_error_body(self):
        for responses in (False,True):
            with self.subTest(responses=responses):
                failure,_,_=self.call({'status':429,'parts':[.2,b'PRIVATE_UPSTREAM_RESPONSE']},
                                     timeout=.08,responses=responses)
                self.assertEqual(failure.code,'vision_busy')
                self.assertEqual(failure.side_effect_state,'none')
                self.assertEqual(self.server.requests,1)


if __name__=='__main__':unittest.main()

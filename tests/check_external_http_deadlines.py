"""Real loopback sockets with trickled responses; no cloud model invocation."""
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import os
import threading
import time
import unittest
from unittest.mock import patch

from shared import vision
from shared.errors import OperationError


class SlowResponse(BaseHTTPRequestHandler):
    def log_message(self,*args):pass

    def do_POST(self):
        self.server.requests+=1
        self.rfile.read(int(self.headers['Content-Length']))
        self.server.request_ids.append(self.headers['X-Client-Request-Id'])
        case=self.server.case
        try:
            if case=='headers':
                for part in (b'HTTP/1.1 200 OK\r\nX-Slow: ',*[b'x']*40,b'\r\nContent-Length: 2\r\n\r\n{}'):
                    self.wfile.write(part);self.wfile.flush();time.sleep(.02)
            else:
                reply = ({'status':'completed','output':[{'type':'message','content':[
                    {'type':'output_text','text':'complete'}]}]} if self.path.endswith('/responses')
                    else {'choices':[{'message':{'content':'complete'}}]})
                body=json.dumps(reply).encode()
                self.send_response(200);self.send_header('Content-Type','application/json')
                self.send_header('Content-Length',str(len(body)));self.send_header('Connection','close');self.end_headers()
                for part in ([body] if case=='success' else [body[i:i+1] for i in range(len(body))]):
                    self.wfile.write(part);self.wfile.flush()
                    if case!='success':time.sleep(.02)
        except (BrokenPipeError,ConnectionResetError):pass


class ExternalHTTPDeadlines(unittest.TestCase):
    def setUp(self):
        self.server=ThreadingHTTPServer(('127.0.0.1',0),SlowResponse)
        self.server.requests=0;self.server.request_ids=[]
        self.thread=threading.Thread(target=self.server.serve_forever,kwargs={'poll_interval':.01},daemon=True)
        self.thread.start();self.addCleanup(self.close_server)
        env=patch.dict(os.environ,{'BILIBILI_LLM_GATEWAY_API_KEY':'owned-fixture-only','XIAOBAI_VISION_CONNECT_RETRIES':'0'})
        env.start();self.addCleanup(env.stop)
        connect=patch('shared.vision.HTTPSConnection',side_effect=lambda host,timeout:HTTPConnection('127.0.0.1',self.server.server_port,timeout=timeout))
        connect.start();self.addCleanup(connect.stop)

    def close_server(self):
        self.server.shutdown();self.server.server_close();self.thread.join(timeout=1)

    def invoke(self,kind,timeout):
        if kind=='responses':return vision.responses({'model':'fixture','input':'owned input'},timeout=timeout,request_id='original-request')
        return vision.complete([{'role':'user','content':'owned input'}],model='fixture',timeout=timeout,request_id='original-request')

    def assert_deadline(self,kind,case):
        self.server.case=case;start=time.monotonic()
        with self.assertRaises(OperationError) as result:self.invoke(kind,.15)
        elapsed=time.monotonic()-start
        self.assertEqual(result.exception.failure.code,'vision_timeout')
        self.assertEqual(result.exception.failure.side_effect_state,'unknown')
        self.assertLess(elapsed,.7)
        self.assertEqual(self.server.requests,1)
        self.assertEqual(self.server.request_ids,['original-request'])

    def test_responses_trickled_body_cannot_extend_total_deadline(self):
        self.assert_deadline('responses','body')

    def test_chat_nonstream_trickle_cannot_extend_total_deadline(self):
        self.assert_deadline('chat','body')

    def test_trickled_headers_are_interrupted_without_resubmission(self):
        self.assert_deadline('responses','headers')

    def test_complete_responses_and_chat_preserve_original_result(self):
        self.server.case='success'
        self.assertEqual(self.invoke('responses',1)['output'][0]['content'][0]['text'],'complete')
        self.assertEqual(self.invoke('chat',1),'complete')
        self.assertEqual(self.server.requests,2)


if __name__ == '__main__':
    from background_case_capture import install
    install(ExternalHTTPDeadlines)
    unittest.main(verbosity=2)

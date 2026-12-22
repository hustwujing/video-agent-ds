"""Real loopback HTTP and isolated SQL; injected failures, no paid model calls."""
import importlib.util
import asyncio
import json
import os
from pathlib import Path
import socket
import tempfile
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Thread, Event, Lock
import time
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import uvicorn
from shared import db
import check_gateway_lifecycle as fixtures


class GatewayTransport(fixtures.GatewayLifecycle):
    # Transport cases only; the ledger suite separately owns its five cases.
    def setUp(self):
        super().setUp()
        self.mode='complete';self.submissions=0;self.identities=[]
        owner=self
        class Upstream(BaseHTTPRequestHandler):
            def log_message(self,*_):pass
            def do_POST(self):
                self.rfile.read(int(self.headers['content-length']))
                owner.submissions+=1;owner.identities.append(self.headers.get('x-client-request-id'))
                if owner.mode=='headers':time.sleep(1.6)
                if owner.mode=='drop':self.connection.close();return
                status=429 if owner.mode=='reject' else 200
                try:
                    self.send_response(status);self.send_header('Content-Type','text/event-stream')
                    self.send_header('request-id','original-provider-id');self.end_headers()
                    if owner.mode=='drip':
                        for _ in range(20):self.wfile.write(b': ping\n\n');self.wfile.flush();time.sleep(.1)
                    else:
                        self.wfile.write(b'data: {"type":"message_start","message":{"usage":{"input_tokens":10,"output_tokens":5}}}\n\ndata: {"type":"message_stop"}\n\n')
                        if owner.mode == 'delayed_eof':
                            self.wfile.flush()
                            time.sleep(.2)
                except (BrokenPipeError,ConnectionResetError):pass
        self.upstream=ThreadingHTTPServer(('127.0.0.1',0),Upstream)
        self.upstream.daemon_threads=True
        thread=Thread(target=self.upstream.serve_forever,daemon=True);thread.start()
        self.addCleanup(self.upstream.server_close);self.addCleanup(self.upstream.shutdown)
        env=patch.dict(os.environ,{'XIAOBAI_GATEWAY_DEEPSEEK_UPSTREAM':f'http://127.0.0.1:{self.upstream.server_port}/v1',
            'XIAOBAI_PROVIDER_INFLIGHT_LIMIT':'30','XIAOBAI_GATEWAY_DEEPSEEK_KEY':'fixture','XIAOBAI_GATEWAY_TOTAL_SECONDS':'1'})
        env.start();self.addCleanup(env.stop)
        spec=importlib.util.spec_from_file_location('gateway_transport_fixture',Path(__file__).resolve().parents[1]/'model-gateway/main.py')
        module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);self.module=module
        listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen(8)
        self.url=f'http://127.0.0.1:{listener.getsockname()[1]}/v1/models/deepseek/v1/messages'
        self.gateway=uvicorn.Server(uvicorn.Config(module.app,log_level='critical',lifespan='off'))
        self.thread=Thread(target=self.gateway.run,kwargs={'sockets':[listener]},daemon=True);self.thread.start()
        def close():
            self.gateway.should_exit=True;self.thread.join(timeout=5);listener.close()
            self.assertFalse(self.thread.is_alive())
        self.addCleanup(close)
        deadline=time.monotonic()+5
        while not self.gateway.started and time.monotonic()<deadline:time.sleep(.01)
        self.assertTrue(self.gateway.started)
        job,execution,_=self.scope();self.job=job
        self.token=job+'.'+execution+'.'+'a'*64
        from hashlib import sha256
        with db.tx() as cur:
            cur.execute('UPDATE sandbox_agent_jobs SET capability_hash=%s WHERE job_id=%s',
                        (sha256(self.token.encode()).hexdigest(),job))

    def request(self,text='original'):
        return httpx.post(self.url,headers={'x-api-key':self.token},json={
            'model':'fixture','max_tokens':100,'stream':True,'messages':[{'role':'user','content':text}]},timeout=4,trust_env=False)

    def row(self):
        # Stream finally commits asynchronously with respect to client EOF.
        for _ in range(100):
            with db.tx() as cur:
                cur.execute('SELECT * FROM model_gateway_requests WHERE job_id=%s ORDER BY id DESC LIMIT 1',(self.job,))
                row=cur.fetchone()
            if row and row['state']!='started':return row
            time.sleep(.01)
        self.fail('Settlement did not become durable')

    def test_http_complete_preserves_original_identity_and_settles(self):
        self.mode = 'delayed_eof'
        payload = {'model':'fixture','max_tokens':100,'stream':True,
                   'messages':[{'role':'user','content':'original'}]}
        with httpx.stream('POST', self.url, headers={'x-api-key':self.token}, json=payload,
                          timeout=4, trust_env=False) as first:
            self.assertEqual(first.status_code,200)
            self.assertTrue(any('message_stop' in line for line in first.iter_lines()))
            # No sleep or polling after terminal, even if the client closes immediately.
            with db.tx() as cur:
                cur.execute('SELECT state,actual_tokens,request_id,provider_request_id '
                            'FROM model_gateway_requests WHERE job_id=%s ORDER BY id DESC LIMIT 1',(self.job,))
                row = cur.fetchone()
            self.assertEqual(row['state'],'completed')
            self.assertEqual(row['actual_tokens'],15)
            self.assertEqual(self.identities,[row['request_id']])
            self.assertEqual(row['provider_request_id'],'original-provider-id')
            self.assertEqual(self.request().status_code,409)
            self.assertEqual(self.submissions,1)
            self.mode = 'complete'
            self.assertEqual(self.request('next-step').status_code,200)
        self.assertEqual(self.submissions,2)
        self.assertNotEqual(self.identities[0], self.identities[1])
        self.assertEqual(self.row()['state'],'completed')

    def test_http_slow_headers_total_deadline_blocks_changed_retry(self):
        self.mode='headers';start=time.monotonic()
        self.assertEqual(self.request().status_code,409);self.assertLess(time.monotonic()-start,2)
        self.assertEqual(self.row()['error_code'], 'model_response_timeout')
        self.assertEqual(self.row()['state'],'unknown')
        self.assertEqual(self.request('changed').status_code,409);self.assertEqual(self.submissions,1)

    def test_http_heartbeat_cannot_extend_total_deadline(self):
        self.mode='drip';start=time.monotonic()
        with self.assertRaises(httpx.RemoteProtocolError):self.request()
        self.assertLess(time.monotonic()-start,2)
        self.assertEqual(self.row()['error_code'], 'model_response_timeout')
        self.assertEqual(self.row()['state'],'unknown');self.assertEqual(self.request('changed').status_code,409)
        self.assertEqual(self.submissions,1)

    def test_http_lost_headers_keeps_budget_and_stops_retry(self):
        self.mode='drop'
        self.assertEqual(self.request().status_code,409);row=self.row()
        self.assertEqual(row['state'],'unknown');self.assertIsNone(row['actual_tokens'])
        self.assertEqual(self.request().status_code,409);self.assertEqual(self.submissions,1)

    def test_http_known_rejection_can_retry_after_no_effect(self):
        self.mode='reject';self.assertEqual(self.request().status_code,429)
        self.assertEqual(self.row()['state'],'rejected');self.assertEqual(self.row()['actual_tokens'],0)
        self.mode='complete';self.assertEqual(self.request().status_code,200)
        self.assertEqual(self.row()['state'],'completed');self.assertEqual(self.submissions,2)

    def test_two_gateway_processes_share_one_global_pending_slot(self):
        self.mode='headers'
        job,execution,_=self.scope();token=job+'.'+execution+'.'+'b'*64
        from hashlib import sha256
        with db.tx() as cur:
            cur.execute('UPDATE sandbox_agent_jobs SET capability_hash=%s WHERE job_id=%s',
                        (sha256(token.encode()).hexdigest(),job))
        listener=socket.socket();listener.bind(('127.0.0.1',0));listener.listen(8)
        other=f'http://127.0.0.1:{listener.getsockname()[1]}'
        with patch.dict(os.environ,{'XIAOBAI_GATEWAY_INFLIGHT_LIMIT':'1'}):
            child_log = self.enterContext(tempfile.TemporaryFile())
            child=subprocess.Popen([sys.executable,'-m','uvicorn','main:app','--app-dir','model-gateway',
                '--fd',str(listener.fileno()),'--lifespan','off','--log-level','critical','--no-access-log'],
                cwd=Path(__file__).resolve().parents[1],pass_fds=(listener.fileno(),),
                stdout=child_log,stderr=subprocess.STDOUT)
            try:
                deadline=time.monotonic()+5
                while time.monotonic()<deadline:
                    try:
                        if httpx.get(other+'/healthz',timeout=.2,trust_env=False).status_code==200:break
                    except httpx.HTTPError:pass
                    time.sleep(.02)
                else:self.fail('Second gateway process did not start')
                def second():
                    return httpx.post(other+'/v1/models/deepseek/v1/messages',headers={'x-api-key':token},
                        json={'model':'fixture','max_tokens':100,'stream':True,'messages':[]},timeout=4,trust_env=False)
                with ThreadPoolExecutor(max_workers=2) as pool:
                    first=pool.submit(self.request);next_request=pool.submit(second)
                    statuses=sorted([first.result().status_code,next_request.result().status_code])
                self.assertEqual(statuses,[409,429]);self.assertEqual(self.submissions,1)
            finally:
                child.terminate()
                try:child.wait(timeout=5)
                except subprocess.TimeoutExpired:child.kill();child.wait(timeout=5)
                listener.close()
                child_log.seek(0)
                raw = child_log.read(65537)
                self.assertLessEqual(len(raw),65536)
                from shared import telemetry
                for line in raw.splitlines():
                    event = json.loads(line)
                    self.assertEqual(event['pid'],child.pid)
                    self.assertTrue(event['event'].startswith('sandbox.model'))
                    telemetry.log.info(line.decode('utf-8'))

    def test_http_budget_rejections_keep_original_balance(self):
        # Two UTF-8 payloads differ by exactly one input unit at the boundary.
        with db.tx() as cur:
            cur.execute('UPDATE sandbox_agent_jobs SET requests_left=1,tokens_left=200 WHERE job_id=%s',
                        (self.job,))

        def balance():
            with db.tx() as cur:
                cur.execute('SELECT requests_left,tokens_left FROM sandbox_agent_jobs WHERE job_id=%s',
                            (self.job,))
                return cur.fetchone()

        def denied(text, code):
            response = self.request(text)
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.headers['x-xiaobai-model-error'], code)
            self.assertEqual(response.json(), {'detail': code})

        text = '星图' * 18
        denied(text + 'ab', 'model_context_over_budget')
        self.assertEqual(balance(), {'requests_left': 1, 'tokens_left': 200})
        self.assertEqual(self.submissions, 0)
        with db.tx() as cur:
            cur.execute('SELECT id FROM model_gateway_requests WHERE job_id=%s LIMIT 1', (self.job,))
            self.assertIsNone(cur.fetchone())
        self.assertEqual(self.request(text).status_code, 200)
        self.assertEqual(self.row()['state'], 'completed')
        denied('harbor', 'model_budget_exhausted')
        self.assertEqual(balance(), {'requests_left': 0, 'tokens_left': 185})
        self.assertEqual(self.submissions, 1)

    def test_thousand_gateway_arrivals_respect_equal_share_before_sql(self):
        from fastapi import HTTPException
        release=Event();lock=Lock();admitted=[]
        def grant(*args):
            with lock:admitted.append(1)
            release.wait(timeout=3)
            raise HTTPException(401,'fixture_invalid_capability')
        async def exercise():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.module.app),base_url='http://fixture') as client:
                requests=[asyncio.create_task(client.post('/v1/models/deepseek/v1/messages',content=b'{}')) for _ in range(1000)]
                try:
                    await asyncio.sleep(.15)
                    self.assertLessEqual(len(admitted),2)
                finally:release.set()
                return [response.status_code for response in await asyncio.gather(*requests)]
        with patch.dict(os.environ,{'XIAOBAI_GATEWAY_ENTRY_LIMIT':'5','XIAOBAI_GATEWAY_INSTANCE_COUNT':'2'}), \
             patch.object(self.module,'grant',side_effect=grant), \
             patch.object(self.module.db,'tx',side_effect=AssertionError('Admission must precede SQL')) as sql:
            statuses=asyncio.run(exercise())
            self.assertEqual(statuses.count(401),2);self.assertEqual(statuses.count(503),998)
            self.assertEqual(sql.call_count,0)
        self.assertEqual(self.submissions,0)


    def test_shadow_then_enabled(self):
        # A real HTTP stream and SQL ledger must keep the original reservation in shadow.
        history = [{'role':'user','content':'x' * 6000}]
        for mode in ('shadow', 'shadow', 'apply'):
            with patch.dict(os.environ, XIAOBAI_GATEWAY_INPUT_CALIBRATION=mode,
                            XIAOBAI_GATEWAY_CALIBRATED_ROUTES='deepseek/fixture'):
                response = httpx.post(self.url, headers={'x-api-key':self.token},
                                      json={'model':'fixture','max_tokens':100,'stream':True,'messages':history}, timeout=4, trust_env=False)
            self.assertEqual(response.status_code, 200)
            full = len(response.request.content) // 2
            row = self.row()
            self.assertEqual(row['state'], 'completed')
            self.assertEqual(row['request_id'], self.identities[-1])
            self.assertEqual(row['actual_tokens'], 15)
            expected = full if mode == 'shadow' else 11 + 512 + full - previous
            self.assertEqual(row['reserved_tokens'], expected + 100)
            previous = full
            history.append({'role':'assistant','content':'next'})
        self.assertEqual(self.submissions, 3)


# Do not duplicate inherited ledger selectors in this suite/catalog.
for _name in tuple(fixtures.GatewayLifecycle.__dict__):
    if _name.startswith('test_'):setattr(GatewayTransport,_name,None)

if __name__=='__main__':
    from background_case_capture import install
    install(GatewayTransport)
    unittest.main(verbosity=2)

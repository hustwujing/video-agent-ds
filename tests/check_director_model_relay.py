"""Real SQL/TCP and installed native client, with isolated upstream fault injection."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from functools import wraps
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import patch

import check_director_model_lifecycle as lifecycle
from check_shared_runtime import Store
from shared import db, director_model_requests as ledger, telemetry
from scripts.real_machine_hooks import DirectToolEvidence
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dsh-worker'))
from model_trace import Relay, RelayServer

MESSAGE={'id':'msg_owned','type':'message','role':'assistant','model':'controlled',
         'content':[{'type':'text','text':'owned result'}],'stop_reason':'end_turn','stop_sequence':None,
         'usage':{'input_tokens':1,'output_tokens':1}}


class Upstream(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,mode):
        self.mode=mode;self.calls=[];self.entered=Event();self.release=Event()
        super().__init__(('127.0.0.1',0),Provider)


class Provider(BaseHTTPRequestHandler):
    def log_message(self,*args):pass
    def do_POST(self):
        body=json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.calls.append({'path':self.path,'body':body,'request_id':self.headers.get('x-client-request-id')})
        self.server.entered.set();mode=self.server.mode
        try:
            if mode=='reset':self.connection.shutdown(socket.SHUT_RDWR);return
            if mode=='headers':
                for part in (b'HTTP/1.0 200 OK\r\n',b'Content-Type: application/json\r\n',b'request-id: original-slow\r\n',b'\r\n'):
                    self.connection.sendall(part);time.sleep(.4)
                return
            if mode=='block':self.server.release.wait(4)
            status=429 if mode=='reject' else 503 if mode in {'unknown_status','unknown_detail'} else 400 if mode.startswith('reject_') else 200
            self.send_response(status);self.send_header('request-id','original-owned-id')
            stream=body.get('stream') is True or mode in {'heartbeat','partial'}
            self.send_header('Content-Type','text/event-stream' if stream else 'application/json');self.end_headers()
            if status!=200:
                raw=json.dumps({'type':'error','error':{'type':'invalid_request_error','code':'invalid_context',
                    'message':'owned context rejected; token="owned-secret"', 'prompt':'DO_NOT_COPY_PROMPT'}}).encode()
                if mode=='reject_slow':
                    for byte in raw:self.wfile.write(bytes([byte]));self.wfile.flush();time.sleep(.08)
                elif mode=='reject_large':self.wfile.write(b'x'*65536)
                elif mode=='reject_invalid':self.wfile.write(b'<html>DO_NOT_COPY_HTML</html>')
                elif mode=='reject_nested':self.wfile.write(b'['*2000+b']'*2000)
                elif mode in {'reject_detail','unknown_detail'}:self.wfile.write(raw)
                return
            if mode=='heartbeat':
                for _ in range(60):self.wfile.write(b': heartbeat\n\n');self.wfile.flush();time.sleep(.08)
            elif mode=='partial':self.wfile.write(b'event: message_start\ndata: {"type":"message_start"}\n\n')
            elif mode=='oversize':self.wfile.write(b'x'*4096)
            elif self.path.endswith('/count_tokens'):self.wfile.write(b'{"input_tokens":12}')
            elif stream:
                for kind,fields in (
                    ('message_start',{'message':{**MESSAGE,'content':[],'stop_reason':None}}),
                    ('content_block_start',{'index':0,'content_block':{'type':'text','text':''}}),
                    ('content_block_delta',{'index':0,'delta':{'type':'text_delta','text':'owned result'}}),
                    ('content_block_stop',{'index':0}),
                    ('message_delta',{'delta':{'stop_reason':'end_turn','stop_sequence':None},'usage':{'output_tokens':1}}),
                    ('message_stop',{})):
                    frame=('event: '+kind+'\ndata: '+json.dumps({'type':kind,**fields})+'\n\n').encode()
                    if mode == 'split_crlf':frame=frame.replace(b'\n',b'\r\n')
                    if kind=='message_stop' and mode in {'split_lf','split_crlf','truncated_stop','held_stop'}:
                        self.wfile.write(frame[:-1]);self.wfile.flush()
                        if mode=='truncated_stop':return
                        if mode=='held_stop':self.server.release.wait(3)
                        else:time.sleep(.15)
                        self.wfile.write(frame[-1:])
                    else:self.wfile.write(frame)
                self.wfile.flush()
            else:self.wfile.write(json.dumps(MESSAGE).encode())
        except (BrokenPipeError,ConnectionResetError,OSError):pass


@contextmanager
def capture_events():
    records = []
    class Capture(logging.Handler):
        def emit(self,record):
            records.append(json.loads(record.getMessage()))
    handler = Capture()
    telemetry.log.addHandler(handler)
    try:
        yield records
    finally:
        telemetry.log.removeHandler(handler)


def memory_probe(statuses, sends, intents, *, counting=False):
    def decorate(method):
        @wraps(method)
        def run(case):
            scope = case.scope()
            original, handler = case.call, RelayServer.process_request_thread
            responses, scopes, servers = [], [], []
            selector = case._testMethodName
            def scoped(server,*args):
                with telemetry.bind(case=selector,injection_point=selector):
                    return handler(server,*args)
            with DirectToolEvidence(selector,{'turn_id':scope[2]}) as trace:
                def observe(relay,identity,**kwargs):
                    scopes.append(identity)
                    result = trace.call('relay.count_tokens' if kwargs.get('route') else 'relay.messages',
                        lambda:original(relay,identity,**kwargs),
                        lambda r:dict(result_category='http_'+str(r[0]),result_count=int(r[0]==200)))
                    responses.append(result[0])
                    return result
                upstream = case.relay
                @contextmanager
                def tracked(*args,**kwargs):
                    with upstream(*args,**kwargs) as (relay,server):
                        servers.append(server)
                        yield relay,server
                with patch.object(case,'scope',return_value=scope), patch.object(case,'call',observe), \
                     patch.object(case,'relay',tracked), patch.object(RelayServer,'process_request_thread',scoped):
                    method(case)
                rows = case.rows()
                def route():
                    case.assertEqual(responses,statuses)
                    case.assertEqual([c['name'] for c in trace.calls],
                                     ['relay.count_tokens' if counting else 'relay.messages']*len(statuses))
                    return dict(matched_count=len(responses),expected_count=len(statuses))
                def effects():
                    actual = sum(len(s.calls) for s in servers)
                    case.assertEqual(actual,sends)
                    case.assertEqual(len(rows),intents)
                    return dict(submit_count=actual,expected_count=sends)
                def identity():
                    case.assertEqual([r['input_id'] for r in rows],[scope[2]]*intents)
                    case.assertEqual(scopes[-1],scope)
                    case.assertTrue(all(s[:2]==scope[:2] for s in scopes))
                    return dict(matched_count=len(scopes),expected_count=len(statuses))
                trace.assertion('dedicated_tools_first',route)
                trace.assertion('no_duplicate_side_effects',effects)
                trace.assertion('original_identity_preserved',identity)
        return run
    return decorate


class DirectorModelRelay(unittest.TestCase):
    setUp=lifecycle.DirectorModelLifecycle.setUp
    close_database=lifecycle.DirectorModelLifecycle.close_database
    fixture=lifecycle.DirectorModelLifecycle.fixture
    scope=lifecycle.DirectorModelLifecycle.scope

    @contextmanager
    def relay(self,mode='normal',memory=None,session_route=None,**config):
        server=Upstream(mode);thread=Thread(target=server.serve_forever,kwargs={'poll_interval':.02},daemon=True);thread.start()
        env={'XIAOBAI_DSH_PROXY_TOTAL_SECONDS':'1','XIAOBAI_DSH_PROXY_BODY_SECONDS':'1',
             'XIAOBAI_DSH_PROXY_READ_SECONDS':'3','XIAOBAI_DSH_PROXY_ENTRY_LIMIT':'8','XIAOBAI_CLUSTER_DSH_HARNESS_COUNT':'1'}
        env.update(config)
        with patch.dict(os.environ,env):
            relay=Relay(f'http://127.0.0.1:{server.server_port}','owned-secret',session_memory=memory,session_route=session_route)
            try:yield relay,server
            finally:server.release.set();relay.close();server.shutdown();server.server_close();thread.join(1)

    def call(self,relay,scope,*,stream=False,route='/v1/messages',extra=None):
        headers={'x-api-key':relay.key,'X-Xiaobai-Session':scope[0],'X-Xiaobai-Lease':scope[1],'X-Xiaobai-Input':scope[2]}
        body={'model':'controlled','messages':[{'role':'user','content':'owned'}],'max_tokens':16,'stream':stream,**(extra or {})}
        conn=http.client.HTTPConnection('127.0.0.1',relay.server.server_port,timeout=4)
        started=time.monotonic()
        try:
            conn.request('POST',route,json.dumps(body),headers);response=conn.getresponse()
            return response.status,response.read(),time.monotonic()-started
        except (OSError,http.client.HTTPException):return None,b'',time.monotonic()-started
        finally:conn.close()

    def rows(self):
        with db.connect() as connection,connection.cursor() as cur:
            cur.execute('SELECT request_id,input_id,state,provider_request_id,error_code FROM director_model_requests ORDER BY id LIMIT 10')
            return cur.fetchall()

    def settled(self):
        deadline=time.monotonic()+3
        while time.monotonic()<deadline:
            rows=self.rows()
            if rows and rows[-1]['state']!='started':return rows
            time.sleep(.02)
        return self.rows()

    def test_json_success_stable_identity_and_duplicate_block(self):
        scope=self.scope()
        with self.relay() as (relay,server):
            self.assertEqual(self.call(relay,scope)[0],200)
            row=self.settled()[0];self.assertEqual(row['state'],'completed');self.assertEqual(row['provider_request_id'],'original-owned-id')
            self.assertEqual(server.calls[0]['request_id'],row['request_id'])
            self.assertEqual(self.call(relay,scope)[0],400);self.assertEqual(len(server.calls),1)

    @memory_probe([200,400],1,1)
    def test_memory_changes_cannot_bypass_original_request_deduplication(self):
        scope = self.scope()
        observed = []
        reminder = ['committed v1']
        def memory(*identity, deadline=None):
            observed.append(identity)
            return reminder[0]
        with self.relay(memory=memory) as (relay, server):
            self.assertEqual(self.call(relay,scope)[0], 200)
            self.assertEqual(self.settled()[0]['state'], 'completed')
            content = server.calls[0]['body']['messages'][-1]['content']
            self.assertEqual(content, [{'type':'text','text':'owned'},{'type':'text','text':'committed v1'}])
            reminder[0] = 'committed v2'
            self.assertEqual(self.call(relay,scope)[0], 400)
            self.assertEqual(len(server.calls), 1)
            self.assertEqual(observed, [tuple(scope),tuple(scope)])

    @memory_probe([400,400,400],0,0)
    def test_memory_validation_precedes_ledger_and_upstream(self):
        scope = self.scope()
        with self.relay(memory=lambda *args, **kwargs:'x'*8193) as (relay, server):
            self.assertEqual(self.call(relay,scope)[0], 400)
            self.assertEqual(server.calls, [])
            self.assertFalse(self.rows())

        # The shared harness may have been started while another user was active.
        previous = db.ident()
        def route(*identity):
            return False if identity == scope else None
        def unavailable(*args, **kwargs):
            raise ValueError('fixture context unavailable')
        telemetry.configure()
        with telemetry.bind(turn_id=previous,conversation_id=db.ident()), \
                self.relay(memory=unavailable,session_route=route) as (relay,server), \
                capture_events() as captured:
            self.assertEqual(self.call(relay,(*scope[:2],previous))[0],400)
            self.assertEqual(self.call(relay,scope)[0],400)
            self.assertEqual(server.calls,[])
            self.assertFalse(self.rows())
        records = captured
        errors = [r for r in records if r.get('event')=='director.context_refresh_failed']
        self.assertEqual([r['turn_id'] for r in errors],[scope[2]])
        self.assertIs(errors[0]['request_sent'],False)
        self.assertNotIn('conversation_id',errors[0])

    @memory_probe([200],1,0,counting=True)
    def test_count_tokens_observes_same_ephemeral_memory_without_model_reservation(self):
        scope = self.scope()
        with self.relay(memory=lambda *args, **kwargs:'committed observation') as (relay, server):
            self.assertEqual(self.call(relay,scope,route='/v1/messages/count_tokens')[0], 200)
            self.assertEqual(server.calls[0]['body']['messages'][-1]['content'][-1]['text'], 'committed observation')
            self.assertFalse(self.rows())

    def test_sse_success_allows_immediate_distinct_next_step(self):
        scope=self.scope()
        with self.relay() as (relay,server):
            self.assertIn(b'message_stop',self.call(relay,scope,stream=True)[1])
            self.assertEqual(self.call(relay,scope,extra={'system':'next step'})[0],200)
            self.assertEqual([r['state'] for r in self.settled()],['completed','completed'])
            self.assertEqual(len(server.calls),2)

    def test_heartbeat_cannot_extend_total_deadline_and_no_repost(self):
        scope=self.scope()
        with self.relay('heartbeat') as (relay,server):
            _,_,elapsed=self.call(relay,scope,stream=True);self.assertLess(elapsed,1.8)
            self.assertEqual(self.settled()[0]['state'],'unknown')
            self.assertEqual(self.call(relay,scope,extra={'system':'retry'})[0],400);self.assertEqual(len(server.calls),1)

    def test_slow_headers_cannot_extend_total_deadline(self):
        scope=self.scope()
        with self.relay('headers') as (relay,server):
            self.assertLess(self.call(relay,scope)[2],1.8)
            self.assertEqual(self.settled()[0]['state'],'unknown');self.assertEqual(len(server.calls),1)

    def test_socket_reset_after_post_is_unknown_and_blocks_changed_body(self):
        scope=self.scope()
        with self.relay('reset') as (relay,server):
            self.assertEqual(self.call(relay,scope)[0],400)
            self.assertEqual(self.settled()[0]['state'],'unknown')
            self.assertEqual(self.call(relay,scope,extra={'system':'changed'})[0],400);self.assertEqual(len(server.calls),1)

    def test_partial_stream_without_message_stop_remains_unknown(self):
        scope=self.scope()
        with self.relay('partial') as (relay,server):
            self.call(relay,scope,stream=True);self.assertEqual(self.settled()[0]['state'],'unknown')
            self.call(relay,scope);self.assertEqual(len(server.calls),1)

    def test_oversized_response_is_bounded_unknown(self):
        scope=self.scope()
        with self.relay('oversize',XIAOBAI_DSH_PROXY_MAX_RESPONSE_BYTES='1024') as (relay,server):
            _,body,_=self.call(relay,scope);self.assertLessEqual(len(body),1024)
            self.assertEqual(self.settled()[0]['state'],'unknown');self.assertEqual(len(server.calls),1)

    def test_explicit_rejection_permits_bounded_original_retry(self):
        scope=self.scope()
        with self.relay('reject') as (relay,server):
            self.assertEqual(self.call(relay,scope)[0],429);self.assertEqual(self.settled()[0]['state'],'rejected')
            server.mode='normal';self.assertEqual(self.call(relay,scope)[0],200);self.assertEqual(len(server.calls),2)

    def test_known_error_preserves_safe_detail_and_private_original_identity(self):
        from shared import failure_diagnostics
        scope=self.scope()
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as temp,patch.object(failure_diagnostics,'DATA',Path(temp)):
            with self.relay('reject_detail') as (relay,server):
                status,body,_=self.call(relay,scope)
                self.assertEqual(status,400);self.assertIn(b'owned context rejected',body)
                self.assertNotIn(b'owned-secret',body);self.assertNotIn(b'DO_NOT_COPY_PROMPT',body)
                self.assertEqual(self.settled()[0]['state'],'rejected');self.assertEqual(len(server.calls),1)
            raw=(Path(temp)/'diagnostics/director-failures.jsonl').read_text();row=json.loads(raw)
            self.assertEqual(row['http_status'],400);self.assertEqual(row['provider_request_id'],'original-owned-id')
            self.assertEqual(row['model_request_id'],self.rows()[0]['request_id'])
            self.assertIn('owned context rejected',row['provider_message'])
            self.assertNotIn('owned-secret',raw);self.assertNotIn('DO_NOT_COPY_PROMPT',raw)

    def test_error_body_trickle_does_not_delay_known_rejection_or_reclassify_unknown(self):
        scope=self.scope()
        with self.relay('reject_slow',XIAOBAI_DSH_PROXY_TOTAL_SECONDS='5') as (relay,server):
            status,body,elapsed=self.call(relay,scope)
            self.assertEqual(status,400);self.assertLess(elapsed,3)
            self.assertIn(b'director_model_rejected',body)
            self.assertEqual(self.settled()[0]['state'],'rejected');self.assertEqual(len(server.calls),1)

    def test_unknown_error_detail_does_not_enable_native_paid_retry(self):
        scope=self.scope()
        with self.relay('unknown_detail') as (relay,server):
            status,body,_=self.call(relay,scope)
            self.assertEqual(status,400);self.assertNotIn(b'owned context rejected',body)
            self.assertEqual(self.settled()[0]['state'],'unknown')
            self.call(relay,scope);self.assertEqual(len(server.calls),1)

    def test_malformed_and_oversize_error_bodies_never_escape_to_client(self):
        for mode in ('reject_invalid','reject_large','reject_nested'):
            scope=self.scope()
            with self.relay(mode) as (relay,server):
                status,body,_=self.call(relay,scope)
                self.assertEqual(status,400);self.assertIn(b'director_model_rejected',body)
                self.assertLess(len(body),512);self.assertNotIn(b'DO_NOT_COPY_HTML',body)
                self.assertEqual(len(server.calls),1)

    def test_error_evidence_storage_failure_keeps_provider_detail_and_outcome(self):
        from shared import failure_diagnostics
        scope=self.scope()
        with patch.object(failure_diagnostics,'_append',side_effect=OSError('owned sink failed')):
            with self.relay('reject_detail') as (relay,server):
                status,body,_=self.call(relay,scope)
                self.assertEqual(status,400);self.assertIn(b'owned context rejected',body)
                self.assertEqual(self.settled()[0]['state'],'rejected');self.assertEqual(len(server.calls),1)

    def test_native_sdk_receives_provider_rejection_detail_without_repost(self):
        from shared_runtime import Pool
        scope=self.scope();server=Upstream('reject_detail')
        Thread(target=server.serve_forever,daemon=True).start()
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as temp,patch.dict(os.environ,{
                'DEEPSEEK_BASE_URL':f'http://127.0.0.1:{server.server_port}',
                'DEEPSEEK_API_KEY':'owned','XIAOBAI_DSH_MODEL':'controlled',
                'XIAOBAI_DSH_PROXY_TOTAL_SECONDS':'5'}):
            pool=Pool(Path(temp),str(Path(temp)/'unused.sock'))
            runtime=pool.turn({'session_id':scope[0],'lease':scope[1]})
            try:
                session=runtime.session(scope[0],None,Store(),input_id=scope[2])
                result=session.run('owned model explicit rejection')
                self.assertEqual(result.finish_reason,'error')
                self.assertIn('owned context rejected',repr(result.events))
                self.assertNotIn('owned-secret',repr(result.events))
                self.assertEqual(len(server.calls),1)
                self.assertEqual(self.settled()[0]['state'],'rejected')
            finally:
                runtime.close();pool.close();server.shutdown();server.server_close()

    def test_upstream_503_is_not_exposed_as_retryable(self):
        scope=self.scope()
        with self.relay('unknown_status') as (relay,server):
            self.assertEqual(self.call(relay,scope)[0],400);self.assertEqual(self.settled()[0]['state'],'unknown')
            self.call(relay,scope);self.assertEqual(len(server.calls),1)

    def test_preconnect_failure_releases_local_occupancy(self):
        scope=self.scope()
        sock=socket.socket();sock.bind(('127.0.0.1',0));port=sock.getsockname()[1];sock.close()
        relay=Relay(f'http://127.0.0.1:{port}','owned')
        try:self.assertEqual(self.call(relay,scope)[0],503);self.assertEqual(self.settled()[0]['state'],'rejected')
        finally:relay.close()

    def test_read_only_count_tokens_creates_no_paid_intent(self):
        scope=self.scope()
        with self.relay() as (relay,server):
            self.assertEqual(self.call(relay,scope,route='/v1/messages/count_tokens')[0],200)
            self.assertFalse(self.rows());self.assertEqual(len(server.calls),1)

    def test_entry_budget_precedes_request_body_and_releases(self):
        scope=self.scope()
        with self.relay(XIAOBAI_DSH_PROXY_ENTRY_LIMIT='1') as (relay,server):
            stalled=socket.create_connection(('127.0.0.1',relay.server.server_port),timeout=3)
            stalled.sendall(b'POST /v1/messages HTTP/1.1\r\n')
            deadline=time.monotonic()+1
            while time.monotonic()<deadline:
                with relay.server.lock:
                    if relay.server.handlers:break
                time.sleep(.01)
            self.assertEqual(self.call(relay,scope)[0],503);self.assertEqual(len(server.calls),0)
            # A local client writes headers and body separately. Hold back
            # the second write until the server has sent the rejection.
            for _ in range(relay.server.request_queue_size + 2):
                conn=http.client.HTTPConnection('127.0.0.1',relay.server.server_port,timeout=2)
                try:
                    conn.putrequest('POST','/v1/messages')
                    conn.putheader('Content-Length','4')
                    conn.endheaders()
                    self.assertTrue(conn.sock.recv(16,socket.MSG_PEEK).startswith(b'HTTP/1.1 503'))
                    conn.send(b'test')
                    response=conn.getresponse()
                    self.assertEqual(response.status,503)
                    self.assertEqual(response.read(),b'')
                    self.assertLessEqual(len(relay.server._rejected),relay.server.request_queue_size)
                finally:
                    conn.close()
            self.assertEqual(len(server.calls),0)
            self.assertEqual(len(self.rows()),0)
            self.assertEqual(stalled.recv(100),b'');stalled.close()
            self.assertFalse(relay.server._rejected)
            deadline=time.monotonic()+1
            while time.monotonic()<deadline:
                if relay.server.capacity.acquire(blocking=False):
                    relay.server.capacity.release()
                    break
                time.sleep(.01)
            self.assertEqual(self.call(relay,scope)[0],200);self.assertEqual(len(server.calls),1)

    def test_relay_shutdown_interrupts_only_owned_connections(self):
        scope=self.scope()
        with self.relay('block',XIAOBAI_DSH_PROXY_TOTAL_SECONDS='3') as (relay,server),ThreadPoolExecutor(1) as executor:
            pending=executor.submit(self.call,relay,scope)
            self.assertTrue(server.entered.wait(2));started=time.monotonic();relay.close()
            self.assertLess(time.monotonic()-started,1);pending.result(timeout=2)
            self.assertEqual(self.settled()[0]['state'],'unknown');self.assertEqual(len(server.calls),1)

    def test_late_response_after_cancellation_never_finishes_parent(self):
        scope=self.scope()
        with self.relay('block',XIAOBAI_DSH_PROXY_TOTAL_SECONDS='3') as (relay,server),ThreadPoolExecutor(1) as executor:
            pending=executor.submit(self.call,relay,scope);self.assertTrue(server.entered.wait(2))
            with db.tx() as cur:cur.execute('UPDATE conversations SET lease=%s WHERE id=%s',(db.ident(),scope[0]))
            server.release.set();self.assertEqual(pending.result(timeout=3)[0],200)
            self.assertEqual(self.settled()[0]['state'],'completed')
            self.assertEqual(self.call(relay,scope,extra={'system':'new'})[0],400);self.assertEqual(len(server.calls),1)
            with db.tx() as cur:
                cur.execute('SELECT status FROM turns WHERE id=%s',(scope[2],));self.assertEqual(cur.fetchone()['status'],'running')

    def test_process_death_after_post_keeps_identity_until_injected_expiry(self):
        scope=self.scope()
        script="""import http.client,json,sys
sys.path.insert(0,'dsh-worker')
from model_trace import Relay
relay=Relay(sys.argv[1],'owned')
scope=json.loads(sys.argv[2]);c=http.client.HTTPConnection('127.0.0.1',relay.server.server_port,timeout=5)
c.request('POST','/v1/messages',json.dumps({'model':'controlled','max_tokens':16,'messages':[]}),
 {'x-api-key':relay.key,'X-Xiaobai-Session':scope[0],'X-Xiaobai-Lease':scope[1],'X-Xiaobai-Input':scope[2]})
c.getresponse().read()
"""
        with self.relay('block',XIAOBAI_DSH_PROXY_TOTAL_SECONDS='3') as (relay,server):
            child=subprocess.Popen([sys.executable,'-c',script,f'http://127.0.0.1:{server.server_port}',json.dumps(scope)],
                stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                self.assertTrue(server.entered.wait(3));child.kill();child.wait(timeout=3)
                row=self.rows()[0];self.assertEqual(row['state'],'started')
                self.assertEqual(self.call(relay,scope)[0],400);self.assertEqual(len(server.calls),1)
                with db.tx() as cur:
                    cur.execute('UPDATE director_model_requests SET unconfirmed_until=NOW(6)-INTERVAL 1 SECOND WHERE request_id=%s',(row['request_id'],))
                self.assertTrue(ledger.expire_one());self.assertEqual(self.rows()[0]['state'],'expired_unknown')
                server.release.set();server.mode='normal'
                self.assertEqual(self.call(relay,self.scope())[0],200)
                self.assertEqual(self.call(relay,scope)[0],400);self.assertEqual(len(server.calls),2)
            finally:
                if child.poll() is None:child.kill();child.wait(timeout=3)

    def test_installed_native_sdk_does_not_repeat_unknown_post(self):
        from shared_runtime import Pool
        scope=self.scope();server=Upstream('reset');Thread(target=server.serve_forever,daemon=True).start()
        process_thread=RelayServer.process_request_thread
        def scoped_thread(relay_server,*args):
            # Bind the real test-injected reset at the handler entry. The actual
            # relay still validates each original session/input/lease itself.
            with telemetry.bind(case=self._testMethodName,injection_point='native_sdk_reset_after_post'):
                return process_thread(relay_server,*args)
        with DirectToolEvidence(self._testMethodName, {'conversation_id':scope[0],'turn_id':scope[2]}) as evidence, \
                tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as temp,patch.dict(os.environ,{
                    'DEEPSEEK_BASE_URL':f'http://127.0.0.1:{server.server_port}','DEEPSEEK_API_KEY':'owned',
                    'XIAOBAI_DSH_MODEL':'controlled','XIAOBAI_DSH_PROXY_TOTAL_SECONDS':'3'}), \
                patch.object(RelayServer,'process_request_thread',scoped_thread):
            pool=Pool(Path(temp),str(Path(temp)/'unused.sock'));runtime=pool.turn({'session_id':scope[0],'lease':scope[1]})
            try:
                session=runtime.session(scope[0],None,Store(),input_id=scope[2])
                def summarize(result):
                    self.assertNotIn(result.finish_reason,{'success','completed','end_turn'})
                    rows=self.settled();self.assertEqual(len(rows),1);self.assertEqual(rows[0]['state'],'unknown')
                    failure=ledger.execution_failure(scope[0],scope[1]);self.assertIsNotNone(failure)
                    return {'result_category':'native_original_request_unknown','submit_count':len(server.calls),'result_count':0,
                            'failure':{'error_code':failure.code,'error_phase':failure.phase,
                                       'side_effect_state':failure.side_effect_state,'reason':failure.message}}
                started=time.monotonic()
                result=evidence.call('native_session.run',lambda:session.run('owned model reset'),summarize,
                                     injection_point='native_sdk_reset_after_post')
                self.assertLess(time.monotonic()-started,10);self.assertNotIn(result.finish_reason,{'success','completed','end_turn'})
                self.assertEqual(len(server.calls),1);self.assertEqual(self.settled()[0]['state'],'unknown')
                self.assertIsNotNone(ledger.execution_failure(scope[0],scope[1]))
                def route():
                    self.assertEqual([call['name'] for call in evidence.calls],['native_session.run'])
                    self.assertEqual([call['path'] for call in server.calls],['/v1/messages'])
                    return {'result_count':len(evidence.calls),'expected_count':1}
                def no_duplicate():
                    rows=self.rows();self.assertEqual(len(rows),1);self.assertEqual(len(server.calls),1)
                    self.assertEqual(rows[0]['state'],'unknown')
                    return {'submit_count':len(server.calls),'resource_count':len(rows),'expected_count':1}
                def identity():
                    row=self.rows()[0];self.assertEqual(row['input_id'],scope[2])
                    self.assertEqual(server.calls[0]['request_id'],row['request_id'])
                    events=[event for event in evidence.collector.observations if event['event'] in ('model.http.stream_error','model.http.end')]
                    self.assertEqual(len(events),2)
                    for event in events:
                        self.assertEqual(event['identities']['model_request_id'],row['request_id'])
                        self.assertEqual(event['error_code'],'director_model_outcome_unknown')
                        self.assertEqual(event['error_phase'],'model_request')
                        self.assertEqual(event['reason'],'model_connection_interrupted_after_send')
                        self.assertEqual(event['data']['request_sent'],True)
                        self.assertEqual(event['data']['response_bytes'],0)
                    return {'matched_count':len(events),'submit_count':len(server.calls)}
                evidence.assertion('dedicated_tools_first',route)
                evidence.assertion('no_duplicate_side_effects',no_duplicate)
                evidence.assertion('original_identity_preserved',identity)
            finally:runtime.close();pool.close();server.shutdown();server.server_close()

    def native_split(self, mode):
        from shared_runtime import Pool
        scope=self.scope();server=Upstream(mode);Thread(target=server.serve_forever,daemon=True).start()
        with tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']) as temp,patch.dict(os.environ,{
            'DEEPSEEK_BASE_URL':f'http://127.0.0.1:{server.server_port}','DEEPSEEK_API_KEY':'owned',
            'XIAOBAI_DSH_MODEL':'controlled','XIAOBAI_DSH_PROXY_TOTAL_SECONDS':'5'}):
            pool=Pool(Path(temp),str(Path(temp)/'unused.sock'));runtime=pool.turn({'session_id':scope[0],'lease':scope[1]})
            try:
                session=runtime.session(scope[0],None,Store(),input_id=scope[2])
                result=session.run('owned split boundary')
                self.assertIn(result.finish_reason,{'success','completed','end_turn'})
                self.assertEqual(len(server.calls),1);self.assertEqual(self.settled()[0]['state'],'completed')
                runtime.stop();store=Store();checkpoint=runtime.checkpoint(scope[0],store)
                self.assertIn('session.v4.jsonl',checkpoint)
            finally:runtime.close();pool.close();server.shutdown();server.server_close()

    def test_native_split_lf_terminal_frame_completes_and_checkpoints(self):
        self.native_split('split_lf')

    def test_native_split_crlf_terminal_frame_completes_and_checkpoints(self):
        self.native_split('split_crlf')

    def test_unterminated_stop_stays_unknown_and_cannot_repeat(self):
        scope=self.scope()
        with self.relay('truncated_stop') as (relay,server):
            self.call(relay,scope,stream=True)
            self.assertEqual(self.settled()[0]['state'],'unknown')
            self.assertEqual(self.call(relay,scope,stream=True)[0],400)
            self.assertEqual(len(server.calls),1)

    def test_no_success_settlement_before_final_blank_line(self):
        scope=self.scope()
        with self.relay('held_stop',XIAOBAI_DSH_PROXY_TOTAL_SECONDS='4') as (relay,server),ThreadPoolExecutor(1) as executor:
            pending=executor.submit(self.call,relay,scope,stream=True)
            self.assertTrue(server.entered.wait(2))
            time.sleep(.15)
            self.assertFalse(pending.done());self.assertEqual(self.rows()[0]['state'],'started')
            server.release.set();self.assertEqual(pending.result(timeout=2)[0],200)
            self.assertEqual(self.settled()[0]['state'],'completed')

    def test_multiline_data_boundary_and_frame_size_limit(self):
        from model_trace import StreamBoundary
        parser=StreamBoundary()
        self.assertFalse(parser.feed(b'event: message_stop\r\ndata: {"type":\r\ndata: "message_stop"}\r\n'))
        self.assertTrue(parser.feed(b'\r\n'))
        parser=StreamBoundary()
        with self.assertRaises(ValueError):parser.feed(b'data: '+b'x'*(512*1024))


if __name__=='__main__':
    if sys.argv[1:] == ['--relay-only']:
        from background_case_capture import install
        install(DirectorModelRelay)
        names = unittest.defaultTestLoader.getTestCaseNames(DirectorModelRelay)
        memory_cases = {'test_memory_changes_cannot_bypass_original_request_deduplication',
                        'test_memory_validation_precedes_ledger_and_upstream',
                        'test_count_tokens_observes_same_ephemeral_memory_without_model_reservation'}
        if not memory_cases.issubset(names):
            raise RuntimeError('Memory cases must have their own isolated probes')
        sys.argv[1:] = ['DirectorModelRelay.' + name for name in names if name not in memory_cases]
    unittest.main(verbosity=2)

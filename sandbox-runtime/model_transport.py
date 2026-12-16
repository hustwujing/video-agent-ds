"""Bounded native model bridge; uncertain paid calls latch the execution closed."""

import http.client
from http.client import HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
from threading import BoundedSemaphore, Event, Lock, Timer
from urllib.parse import urlsplit
from uuid import uuid4


def atomic(path, data):
    pending = path.with_suffix(path.suffix + '.tmp')
    pending.write_bytes(data)
    pending.replace(path)


def server(gateway, harness, capability, issue, *, max_request_bytes=8 * 1024**2,
           timeout=125, activity=None, max_response_bytes=16 * 1024**2):
    routes = {'responses'} if harness == 'codex' else {'messages', 'messages/count_tokens'}
    target=urlsplit(gateway)
    if target.scheme not in {'http','https'} or not target.hostname or target.username or target.password:
        raise ValueError('Invalid private model gateway')
    uncertain=Event();uncertain_details={};unknown_lock=Lock()
    def report(code, **details):
        try:issue({'code':code, **details})
        except (OSError,RuntimeError,ValueError):pass

    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*_):pass

        def setup(self):
            self.model_connection=None;self.sent=False;self.paid=False;self.timed_out=False
            self.transport_stage='client_body';self.response_bytes=0;self.response_status=None
            super().setup()
            self.deadline=Timer(timeout,self.expire);self.deadline.daemon=True;self.deadline.start()

        def unknown(self, error=None):
            if self.paid:
                details={'transport_stage':self.transport_stage,'response_bytes':self.response_bytes,
                         'request_sent':self.sent}
                if self.response_status is not None:details['http_status']=self.response_status
                if error is not None:details['transport_error_type']=type(error).__name__
                with unknown_lock:
                    if not uncertain.is_set():
                        uncertain_details.update(details);uncertain.set()
                    details=dict(uncertain_details)
                report('model_outcome_unknown', **details)

        def expire(self):
            self.timed_out=True
            if self.sent:self.unknown(TimeoutError())
            for connection in (self.connection,getattr(self.model_connection,'sock',None)):
                if connection is not None:
                    try:connection.shutdown(socket.SHUT_RDWR)
                    except OSError:pass

        def finish(self):
            self.deadline.cancel()
            if self.model_connection is not None:self.model_connection.close()
            try:super().finish()
            except OSError:pass

        def do_POST(self):
            identity=uuid4().hex
            route=urlsplit(self.path).path.lstrip('/').removeprefix('v1/')
            self.paid=route in routes and not route.endswith('count_tokens')
            def notify(status):
                if activity and self.paid:
                    try:activity(identity,'model',status)
                    except (OSError,RuntimeError,ValueError):pass
            notify('started')
            try:self.forward(route)
            finally:notify('finished');self.close_connection=True

        def forward(self,path):
            if path not in routes:self.send_error(404);return
            if uncertain.is_set():
                report('model_outcome_unknown', **uncertain_details);self.send_error(400);return
            try:size=int(self.headers.get('Content-Length','0'))
            except ValueError:size=0
            if not 0<size<=max_request_bytes:self.send_error(413);return
            headers={'Content-Type':'application/json','Authorization':'Bearer '+capability}
            for name in ('anthropic-version','anthropic-beta','accept'):
                if name in self.headers:headers[name]=self.headers[name]
            body=self.rfile.read(size)
            if len(body)!=size or self.timed_out:return
            connection_type=HTTPSConnection if target.scheme=='https' else HTTPConnection
            upstream_connection=connection_type(target.hostname,target.port,timeout=timeout)
            self.model_connection=upstream_connection
            try:
                # Connect explicitly before submission, so only this failure is
                # demonstrably free of upstream side effects.
                upstream_connection.connect()
            except OSError:
                report('model_preconnect_failed');self.send_error(503);return
            if self.timed_out:return
            try:
                self.sent=True
                self.transport_stage='request_send'
                upstream_connection.request('POST',target.path.rstrip('/')+f'/v1/models/{harness}/v1/{path}',body=body,headers=headers)
                self.transport_stage='response_headers'
                upstream=upstream_connection.getresponse()
            except (OSError,http.client.HTTPException) as error:
                self.unknown(error)
                if not self.timed_out:self.send_error(400)
                return
            status=upstream.status
            self.response_status=status
            if status>=400:
                code=upstream.headers.get('x-xiaobai-model-error') or (
                    'model_throttled' if status==429 else 'model_outcome_unknown' if status>=500 else 'model_request_rejected')
                allowed={'model_throttled','model_outcome_unknown','model_preconnect_failed','model_capacity',
                         'model_request_rejected','model_request_duplicate','model_budget_exhausted','model_context_over_budget'}
                if code not in allowed:code='model_request_rejected'
                if code=='model_outcome_unknown':self.unknown();status=400
                else:self.sent=False;report(code)
                if code=='model_request_duplicate':status=400
                if status==429 and code in {'model_budget_exhausted','model_context_over_budget'}:status=400
            try:
                self.transport_stage='client_headers'
                self.send_response(status)
                self.send_header('Content-Type',upstream.headers.get('Content-Type','application/json'))
                self.send_header('Connection','close');self.end_headers()
                while True:
                    self.transport_stage='response_read'
                    chunk=upstream.read1(32*1024)
                    if not chunk:break
                    self.response_bytes+=len(chunk)
                    if self.response_bytes>max_response_bytes:raise ValueError('model_response_too_large')
                    self.transport_stage='client_write'
                    self.wfile.write(chunk);self.wfile.flush()
                self.sent=False
            except (OSError,http.client.HTTPException,ValueError) as error:
                if status<400:self.unknown(error)
            finally:upstream.close()

    class BoundedServer(ThreadingHTTPServer):
        daemon_threads=True
        request_queue_size=4
        def __init__(self,*args):
            self.slots=BoundedSemaphore(4)
            super().__init__(*args)
        def process_request(self,request,address):
            if not self.slots.acquire(blocking=False):
                try:
                    request.settimeout(1)
                    request.sendall(b'HTTP/1.0 503 Busy\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                except OSError:pass
                finally:self.shutdown_request(request)
                return
            try:super().process_request(request,address)
            except BaseException:self.slots.release();raise
        def process_request_thread(self,request,address):
            try:super().process_request_thread(request,address)
            finally:self.slots.release()
        def handle_error(self,request,address):
            # Expected disconnected local native clients carry no prompt dumps.
            pass

    return BoundedServer(('127.0.0.1',0),Handler)

"""Director model transport with bounded threads and durable original-input intent."""
from shared.error_diagnostics import exception_details
from collections import deque
from hashlib import sha256
import hmac
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
import socket
import sys
import ssl
from threading import BoundedSemaphore, Event, Lock, Thread, Timer
from time import monotonic
from urllib.parse import urlsplit

from shared import director_diagnostics, director_model_requests as ledger, telemetry as obs
from shared.errors import exception_site
from shared.runtime_config import allocation, value as configured

ROUTES = {'/v1/messages', '/v1/messages/count_tokens'}


class StreamBoundary:
    """Recognize complete SSE events, never an unterminated data line."""
    def __init__(self):
        self.pending = b''
        self.data = []
        self.frame_bytes = 0

    def feed(self, block):
        lines = (self.pending + block).split(b'\n')
        self.pending = lines.pop()
        if len(self.pending) > 512 * 1024:
            raise ValueError('director_model_event_too_large')
        terminal = False
        for line in lines:
            line = line.removesuffix(b'\r')
            self.frame_bytes += len(line) + 1
            if self.frame_bytes > 512 * 1024:
                raise ValueError('director_model_event_too_large')
            if not line:
                try: event = json.loads(b'\n'.join(self.data))
                except (ValueError, UnicodeError): event = None
                terminal = terminal or isinstance(event, dict) and event.get('type') == 'message_stop'
                self.data, self.frame_bytes = [], 0
            elif line.startswith(b'data:'):
                self.data.append(line[5:].removeprefix(b' '))
        return terminal


def shutdown(connection):
    if connection is not None:
        try: connection.shutdown(socket.SHUT_RDWR)
        except OSError: pass


class RelayServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 4

    def __init__(self, address, handler):
        self.capacity = BoundedSemaphore(allocation('DSH_PROXY_ENTRY_LIMIT', 'CLUSTER_DSH_HARNESS_COUNT'))
        self.lock = Lock()
        self.handlers = set()
        # Only the accept loop touches these sockets until shutdown joins it.
        self._rejected = deque()
        super().__init__(address, handler)

    def process_request(self, request, address):
        if not self.capacity.acquire(blocking=False):
            try:
                request.settimeout(.2)
                request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n')
                # A client can still be between writing headers and body.
                # Closing with unread bytes can reset it before it sees the 503.
                request.shutdown(socket.SHUT_WR)
            except OSError:
                self.close_request(request)
            else:
                if len(self._rejected) >= self.request_queue_size:
                    self.close_request(self._rejected.popleft()[1])
                self._rejected.append((monotonic() + .1, request))
            return
        try: super().process_request(request, address)
        except BaseException:
            self.capacity.release()
            raise

    def service_actions(self):
        # No body reads, handler threads, sleeps or per-rejection timers.
        now = monotonic()
        while self._rejected and self._rejected[0][0] <= now:
            self.close_request(self._rejected.popleft()[1])

    def server_close(self):
        while self._rejected:
            self.close_request(self._rejected.popleft()[1])
        super().server_close()

    def process_request_thread(self, request, address):
        try: super().process_request_thread(request, address)
        finally: self.capacity.release()

    def abort_handlers(self):
        with self.lock: handlers = tuple(self.handlers)
        for handler in handlers: handler.abort()

    def handle_error(self, request, client_address):
        error = sys.exc_info()[1]
        obs.event('director.model_connection_failed', error_type=type(error).__name__, **exception_details(error),
                  exception_site=exception_site(error))


class Relay:
    def __init__(self, upstream, key, should_yield=None, session_route=None, session_memory=None):
        target = urlsplit(upstream)
        if target.scheme not in {'http', 'https'} or not target.hostname or target.username or target.password or target.query or target.fragment:
            raise ValueError('Invalid director model endpoint')
        self.key = secrets.token_urlsafe(32)
        guard, fields = self.key, obs.context.get()

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args): pass

            def setup(self):
                super().setup()
                self.deadline = monotonic() + configured('DSH_PROXY_TOTAL_SECONDS')
                self.expired, self.wire, self.timer = Event(), None, None
                self.request_id, self.sent, self.response_started = None, False, False
                with self.server.lock: self.server.handlers.add(self)
                self.arm(min(configured('DSH_PROXY_BODY_SECONDS'), configured('DSH_PROXY_TOTAL_SECONDS')))

            def arm(self, seconds):
                if self.timer: self.timer.cancel()
                self.timer = Timer(max(.001, seconds), self.abort)
                self.timer.daemon = True
                self.timer.start()

            def abort(self):
                self.expired.set()
                shutdown(self.connection)
                shutdown(self.wire)

            def finish(self):
                if self.timer: self.timer.cancel()
                with self.server.lock: self.server.handlers.discard(self)
                try: super().finish()
                except OSError: pass

            def remaining(self):
                remaining = self.deadline - monotonic()
                if self.expired.is_set() or remaining <= 0:
                    raise TimeoutError('Director model deadline exceeded')
                return remaining

            def reply(self, status, code, detail=None):
                raw = json.dumps({'type': 'error', 'error': detail or {'type': 'invalid_request_error', 'message': code}}).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.send_header('Connection', 'close')
                self.send_header('x-xiaobai-model-error', code)
                if self.request_id: self.send_header('x-xiaobai-model-request-id', self.request_id)
                self.end_headers()
                self.response_started = True
                self.wfile.write(raw)
                self.wfile.flush()

            def upstream_error(self, response, provider_id):
                raw, capture_state = bytearray(), 'complete'
                expired = Event()
                def stop_read():
                    expired.set()
                    shutdown(self.wire)
                # A slow error body must not consume the remaining model budget.
                # Close only the upstream socket; keep the SDK connection usable
                # for the already-known rejection response.
                timer = Timer(min(2., self.remaining()), stop_read)
                timer.daemon = True; timer.start()
                try:
                    while len(raw) <= 16384:
                        block = response.read1(min(4096, 16385 - len(raw)))
                        if not block: break
                        raw.extend(block)
                    if len(raw) > 16384: capture_state = 'truncated'
                    elif response.length not in (None, 0): capture_state = 'incomplete'
                except Exception as error:
                    capture_state = type(error).__name__[:80]
                finally: timer.cancel()
                if expired.is_set(): capture_state = 'timeout'
                return director_diagnostics.record_upstream(bytes(raw[:16384]), status=response.status,
                    request_id=self.request_id, provider_id=provider_id, capture_state=capture_state), len(raw)

            def do_POST(self):
                if self.expired.is_set(): return
                presented = self.headers.get('x-api-key', '') or self.headers.get('Authorization', '').removeprefix('Bearer ')
                if self.path not in ROUTES or not hmac.compare_digest(presented, guard):
                    self.reply(404, 'director_model_route_invalid')
                    return
                try: size = int(self.headers.get('Content-Length', '0'))
                except ValueError: size = -1
                if not 0 < size <= configured('DSH_PROXY_MAX_REQUEST_BYTES'):
                    self.reply(413, 'director_model_body_invalid')
                    return
                # Shared relays outlive individual turns. Never attribute an early
                # rejection to the turn that happened to start the harness.
                request_fields = {} if session_route else fields
                try:
                    body = self.rfile.read(size)
                    if len(body) != size or self.expired.is_set(): return
                    payload = json.loads(body)
                    if not isinstance(payload, dict): raise ValueError('Expected model object')
                    routed = session_route(self.headers.get('X-Xiaobai-Session'), self.headers.get('X-Xiaobai-Lease'),
                                           self.headers.get('X-Xiaobai-Input')) if session_route else False
                    if session_route and routed is None:
                        self.reply(400, 'director_model_scope_invalid')
                        return
                    if session_route:
                        input_id = self.headers.get('X-Xiaobai-Input') or ''
                        if re.fullmatch('[0-9a-f]{32}', input_id):
                            request_fields = {'turn_id':input_id}
                    if self.path == '/v1/messages':
                        handoff = routed if session_route else (should_yield and should_yield())
                        if handoff:
                            with obs.bind(**request_fields): self.finish_turn(body, handoff)
                            return
                    if session_memory:
                        from working_memory import append_tail
                        self.arm(self.remaining())
                        try:
                            memory = session_memory(self.headers.get('X-Xiaobai-Session'),
                                                    self.headers.get('X-Xiaobai-Lease'),
                                                    self.headers.get('X-Xiaobai-Input'), deadline=self.deadline)
                        except Exception as error:
                            with obs.bind(**request_fields):
                                obs.event('director.context_refresh_failed', error_code='director_context_unavailable',
                                          error_phase='context_restore', side_effect_state='none',
                                          reason='context_restore_failed', request_sent=False, status=400,
                                          error_type=type(error).__name__, **exception_details(error))
                            self.reply(400, 'director_context_unavailable')
                            return
                        self.remaining()
                        body = append_tail(payload, memory) or body
                    self.arm(self.remaining())
                    context = {}
                    if self.path == '/v1/messages':
                        # Deduplicate the original SDK request. A derived reminder
                        # changing must not grant a second external request identity.
                        digest = sha256((self.path + '\n' + json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False)).encode()).hexdigest()
                        context = ledger.reserve(self.headers.get('X-Xiaobai-Session'), self.headers.get('X-Xiaobai-Lease'),
                                                 self.headers.get('X-Xiaobai-Input'), digest)
                        self.request_id = context.pop('request_id')
                    with obs.bind(**{**request_fields, **context}): self.forward(body)
                except ledger.Rejected as error:
                    with obs.bind(**request_fields):
                        obs.event('director.model_rejected', code=error.code, status=error.status,
                                  error_code=error.code, error_phase='admission', reason=error.code,
                                  side_effect_state='none', request_sent=False)
                    try: self.reply(error.status, error.code)
                    except OSError: pass
                except (ValueError, UnicodeError) as error:
                    with obs.bind(**request_fields):
                        obs.event('director.model_body_invalid', error_type=type(error).__name__,
                                  error_code='director_model_body_invalid', error_phase='input_validation',
                                  reason='invalid_request_body', request_sent=self.sent, status=400,
                                  side_effect_state='unknown' if self.sent else 'none', **exception_details(error))
                    try: self.reply(400, 'director_model_body_invalid')
                    except OSError: pass
                except Exception as error:
                    obs.event('director.model_relay_failed', model_request_id=self.request_id,
                              error_type=type(error).__name__, **exception_details(error), exception_site=exception_site(error))
                    try: self.reply(400, 'director_model_unavailable')
                    except OSError: pass

            def finish_turn(self, body, handoff):
                request = json.loads(body)
                text = {
                    'interaction': '请在上方卡片中确认或选择，收到你的回复后再继续。',
                    'original': '原片已发送，请查看上方消息。',
                    'job': '任务已提交，进度会更新到任务卡。',
                }[handoff]
                message = {"id": "msg_" + secrets.token_hex(12), "type": "message", "role": "assistant",
                           "model": request["model"], "content": [{"type": "text", "text": text}],
                           "stop_reason": "end_turn", "stop_sequence": None,
                           "usage": {"input_tokens": 0, "output_tokens": 0}}
                stream = request.get("stream") is True
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream" if stream else "application/json")
                self.send_header("Connection", "close")
                self.end_headers()
                if stream:
                    start = {**message, "content": [], "stop_reason": None}
                    for kind, fields in (
                        ("message_start", {"message": start}),
                        ("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}}),
                        ("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": text}}),
                        ("content_block_stop", {"index": 0}),
                        ("message_delta", {"delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                           "usage": {"output_tokens": 0}}),
                        ("message_stop", {}),
                    ):
                        self.wfile.write(f"event: {kind}\ndata: {json.dumps({'type': kind, **fields}, ensure_ascii=False)}\n\n".encode())
                else:
                    self.wfile.write(json.dumps(message, ensure_ascii=False).encode())
                self.wfile.flush()
                obs.event("turn.job_handoff", handoff_kind=handoff)

            def forward(self, body):
                incoming, outgoing = obs.Body(), obs.Body()
                incoming.add(body)
                headers = {'content-type': 'application/json', 'x-api-key': key, 'authorization': 'Bearer ' + key}
                if self.request_id: headers['x-client-request-id'] = self.request_id
                for name in ('anthropic-version', 'anthropic-beta', 'accept'):
                    if name in self.headers: headers[name] = self.headers[name]
                obs.capture('model.http', 'input', incoming.sample('application/json'), fields={'route': self.path})
                started, status, kind, connection = monotonic(), None, 'application/json', None
                state, code, terminal = 'unknown', 'director_model_outcome_unknown', False
                failure_reason = 'model_response_terminal_not_observed'
                boundary, received, total = StreamBoundary(), bytearray(), 0
                obs.event('model.http.start', route=self.path, model_request_id=self.request_id)
                try:
                    connection_type = http.client.HTTPSConnection if target.scheme == 'https' else http.client.HTTPConnection
                    options = {'context': ssl.create_default_context()} if target.scheme == 'https' else {}
                    connection = connection_type(target.hostname, target.port,
                        timeout=min(configured('DSH_PROXY_CONNECT_SECONDS'), self.remaining()), **options)
                    connection.connect()
                    self.wire = connection.sock
                    self.wire.settimeout(min(configured('DSH_PROXY_WRITE_SECONDS'), self.remaining()))
                    self.sent = True
                    connection.request('POST', target.path.rstrip('/') + self.path, body=body, headers=headers)
                    self.wire.settimeout(min(configured('DSH_PROXY_READ_SECONDS'), self.remaining()))
                    response = connection.getresponse()
                    status = response.status
                    provider_id = response.getheader('request-id') or response.getheader('x-request-id')
                    ledger.record_identity(self.request_id, provider_id)
                    if status >= 400:
                        known = status in {400, 401, 403, 404, 422, 429}
                        state = 'rejected' if known else 'unknown'
                        code = 'director_model_throttled' if status == 429 else 'director_model_rejected' if known else 'director_model_outcome_unknown'
                        failure_reason = 'upstream_http_rejected' if known else 'upstream_http_result_unconfirmed'
                        detail, total = self.upstream_error(response, provider_id)
                        self.reply(status if known else 400, code, detail if known else None)
                        return
                    kind = response.getheader('content-type', 'application/json')
                    is_sse = 'text/event-stream' in kind
                    self.send_response(status)
                    self.send_header('Content-Type', kind)
                    self.send_header('Connection', 'close')
                    if self.request_id: self.send_header('x-xiaobai-model-request-id', self.request_id)
                    self.end_headers()
                    self.response_started = True
                    while True:
                        self.remaining()
                        block = response.read1(65536)
                        if not block: break
                        total += len(block)
                        if total > configured('DSH_PROXY_MAX_RESPONSE_BYTES'):
                            raise ValueError('director_model_response_too_large')
                        outgoing.add(block)
                        if is_sse:
                            terminal = boundary.feed(block)
                            if terminal:
                                state, code = 'completed', None
                                # Commit before publishing message_stop: the SDK may immediately
                                # start its next model step on another relay connection.
                                ledger.finish(self.request_id, state, code)
                            self.wfile.write(block)
                            self.wfile.flush()
                            if terminal: break
                        else: received.extend(block)
                    if not is_sse:
                        try:
                            result = json.loads(received)
                            terminal = isinstance(result, dict) and (self.path.endswith('/count_tokens') or
                                result.get('type') == 'message' and bool(result.get('stop_reason')))
                        except (ValueError, UnicodeError): pass
                        if terminal:
                            state, code = 'completed', None
                            ledger.finish(self.request_id, state, code)
                        self.wfile.write(received)
                        self.wfile.flush()
                except Exception as error:
                    if not self.sent: state, code = 'rejected', 'director_model_preconnect_failed'
                    elif terminal: state, code = 'completed', None
                    failure_reason = ('model_connection_failed_before_send' if not self.sent else
                                      'model_result_completed_delivery_failed' if terminal else
                                      'model_transport_timeout_after_send' if isinstance(error, TimeoutError) else
                                      'model_connection_interrupted_after_send' if isinstance(error, (ConnectionError, http.client.RemoteDisconnected)) else
                                      'model_transport_failed_before_terminal_result')
                    obs.event('model.http.stream_error', model_request_id=self.request_id, error_type=type(error).__name__, **exception_details(error),
                              code=code, side_effect_state='none' if state == 'rejected' else 'completed' if terminal else 'unknown',
                              error_code=code or 'director_model_delivery_failed', error_phase='model_request',
                              reason=failure_reason, request_sent=self.sent,
                              response_bytes=total, exception_site=exception_site(error))
                    if not self.response_started:
                        try: self.reply(503 if state == 'rejected' else 400, code or 'director_model_delivery_failed')
                        except OSError: pass
                finally:
                    if connection: connection.close()
                    try: ledger.finish(self.request_id, state, code)
                    except Exception as error:
                        obs.event('director.model_settlement_failed', model_request_id=self.request_id,
                                  error_type=type(error).__name__, **exception_details(error), exception_site=exception_site(error))
                    obs.capture('model.http', 'output', outgoing.sample(kind), fields={'route': self.path, 'status': status})
                    obs.event('model.http.end', route=self.path, status=status, model_request_id=self.request_id,
                              error_phase='model_request' if code else None, reason=failure_reason if code else None,
                              side_effect_state='none' if state == 'rejected' else state, request_sent=self.sent,
                              outcome=state, error_code=code, response_bytes=total, duration_ms=round((monotonic() - started) * 1000))

        self.server = RelayServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_port}'
        self.thread = Thread(target=self.server.serve_forever, kwargs={'poll_interval': .1}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.abort_handlers()
        self.server.server_close()
        self.thread.join(timeout=1)

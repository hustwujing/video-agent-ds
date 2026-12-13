"""Stream model traffic and close turns that handed work to the queue."""
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
from threading import Thread
from time import perf_counter

import httpx

from shared import telemetry as obs
from shared.runtime_config import value as configured

REQUEST_LIMIT = configured("DSH_PROXY_MAX_REQUEST_BYTES")
ROUTES = {"/v1/messages", "/v1/messages/count_tokens"}


class Relay:
    def __init__(self, upstream, key, should_yield=None, session_route=None):
        self.key = secrets.token_urlsafe(32)
        fields = obs.context.get()
        guard = self.key

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                presented = self.headers.get("x-api-key", "") or self.headers.get("Authorization", "").removeprefix("Bearer ")
                if self.path not in ROUTES or not hmac.compare_digest(presented, guard):
                    self.send_error(404)
                    return
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    size = -1
                if not 0 <= size <= REQUEST_LIMIT:
                    self.send_error(413)
                    return
                body = self.rfile.read(size)
                with obs.bind(**fields):
                    routed = session_route(self.headers.get('X-Xiaobai-Session'), self.headers.get('X-Xiaobai-Lease'),
                                           self.headers.get('X-Xiaobai-Input')) if session_route else False
                    if session_route and routed is None:
                        self.send_error(409, 'Session model lease expired')
                        return
                    handed_off = (should_yield and should_yield()) or routed
                    if self.path == "/v1/messages" and handed_off:
                        self.finish_turn(body)
                        return
                    self.forward(body)

            def finish_turn(self, body):
                request = json.loads(body)
                text = "任务已提交，进度会更新到任务卡。"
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
                obs.event("turn.job_handoff")

            def forward(self, body):
                incoming, outgoing = obs.Body(), obs.Body()
                incoming.add(body)
                content_type = self.headers.get("Content-Type", "application/json")
                headers = {"content-type": content_type, "x-api-key": key, "authorization": "Bearer " + key}
                for name in ("anthropic-version", "anthropic-beta", "accept"):
                    if name in self.headers:
                        headers[name] = self.headers[name]
                obs.capture("model.http", "input", incoming.sample(content_type), fields={"route": self.path})
                start = perf_counter()
                status = 502
                kind = "application/json"
                sent = False
                obs.event("model.http.start", route=self.path)
                try:
                    timeout = httpx.Timeout(connect=configured("DSH_PROXY_CONNECT_SECONDS"), read=configured("DSH_PROXY_READ_SECONDS"),
                                            write=configured("DSH_PROXY_WRITE_SECONDS"), pool=configured("DSH_PROXY_POOL_SECONDS"))
                    with httpx.stream("POST", upstream.rstrip("/") + self.path, content=body,
                                      headers=headers, timeout=timeout) as response:
                        status = response.status_code
                        kind = response.headers.get("content-type", kind)
                        self.send_response(status)
                        self.send_header("Content-Type", kind)
                        self.send_header("Connection", "close")
                        self.end_headers()
                        sent = True
                        for block in response.iter_bytes():
                            outgoing.add(block)
                            self.wfile.write(block)
                            self.wfile.flush()
                except (httpx.HTTPError, OSError) as error:
                    if not sent:
                        try:
                            self.send_error(502)
                        except OSError:
                            pass
                    obs.event("model.http.stream_error", error_type=type(error).__name__)
                finally:
                    obs.capture("model.http", "output", outgoing.sample(kind),
                                fields={"route": self.path, "status": status})
                    obs.event("model.http.end", route=self.path, status=status,
                              duration_ms=round((perf_counter() - start) * 1000))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)

"""Translate native Harness model routes to Xiaobai's private gateway."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4


def atomic(path, data):
    pending = path.with_suffix(path.suffix + ".tmp")
    pending.write_bytes(data)
    pending.replace(path)


def server(gateway, harness, capability, issue, *, max_request_bytes=8 * 1024**2, timeout=125, activity=None):
    routes = {"responses"} if harness == "codex" else {"messages", "messages/count_tokens"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            identity=uuid4().hex
            route=urlsplit(self.path).path.lstrip('/').removeprefix('v1/')
            observable=route in routes and not route.endswith('count_tokens')
            def notify(status):
                if activity and observable:
                    try:activity(identity,'model',status)
                    except (OSError,RuntimeError,ValueError):pass
            notify('started')
            try:self.forward()
            finally:notify('finished')

        def forward(self):
            path = urlsplit(self.path).path.lstrip("/").removeprefix("v1/")
            if path not in routes:
                self.send_error(404)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                size = 0
            if not 0 < size <= max_request_bytes:
                self.send_error(413)
                return
            headers = {"Content-Type": "application/json", "Authorization": "Bearer " + capability}
            for name in ("anthropic-version", "anthropic-beta", "accept"):
                if name in self.headers:
                    headers[name] = self.headers[name]
            request = Request(f"{gateway}/v1/models/{harness}/v1/{path}",
                              data=self.rfile.read(size), headers=headers)
            try:
                upstream = build_opener(ProxyHandler({})).open(request, timeout=timeout)
            except HTTPError as error:
                upstream = error
            except (OSError, URLError):
                issue({"code": "model_request_unavailable"})
                self.send_error(502)
                return

            with upstream:
                status = upstream.status
                if status >= 400:
                    code = upstream.headers.get("x-xiaobai-model-error") or (
                        "model_throttled" if status == 429 else
                        "model_request_unavailable" if status >= 500 else "model_request_rejected")
                    issue({"code": code})
                    # A permanent task budget rejection cannot recover through native
                    # client rate-limit retries. Preserve the issue, stop retrying.
                    if status == 429 and code in {"model_budget_exhausted", "model_context_over_budget"}:
                        status = 400
                self.send_response(status)
                self.send_header("Content-Type", upstream.headers.get("Content-Type", "application/json"))
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    while chunk := upstream.read1(32 * 1024):
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except OSError:
                    pass

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)

"""Single-exchange HTTPS transport for the server-side media adapters."""

from concurrent.futures import Future
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import http.client
import socket
from threading import BoundedSemaphore, Thread
import math
import re
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from .http_deadline import connection_deadline
from .media_routes import MediaRoute
from .runtime_config import allocation, value
from .transfers import public_peer, remaining


# Timed-out lookups retain their slot until libc returns. No waiting queue.
_RESOLVERS = BoundedSemaphore(allocation("PROVIDER_INFLIGHT_LIMIT", "MEDIA_WORKER_COUNT")
                              if value("MEDIA_WORKER_COUNT") else 0)


def _address(host, deadline):
    if monotonic() >= deadline:
        raise TimeoutError()
    if not _RESOLVERS.acquire(blocking=False):
        raise OSError("media resolver busy")
    result = Future()

    def lookup():
        try:
            result.set_result(socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM))
        except Exception as error:
            result.set_exception(error)
        finally:
            _RESOLVERS.release()

    try:
        Thread(target=lookup, name="media-dns", daemon=True).start()
    except RuntimeError as error:
        _RESOLVERS.release()
        raise OSError("media resolver unavailable") from error
    records = result.result(timeout=remaining(deadline))
    if not records or any(not public_peer(item[4][0]) for item in records):
        raise OSError("media endpoint address denied")
    return records[0][4][0]


@contextmanager
def connection(url, deadline):
    # The hostname for SNI and certificate verification stays unchanged.
    target = urlsplit(url)
    address = _address(target.hostname, deadline)

    def connect(_host, timeout, source_address):
        return socket.create_connection((address, 443), min(timeout, remaining(deadline)), source_address)

    with closing(http.client.HTTPSConnection(target.hostname, 443, timeout=remaining(deadline))) as client:
        client._create_connection = connect
        yield client, target.path


@dataclass(frozen=True, slots=True, repr=False)
class Request:
    method: str
    path: str
    body: bytes | None = None
    content_type: str = "application/json"

    @property
    def response_limit(self) -> int:
        return 24_000_000 if self.path.startswith("/images/") else 1_000_000


@dataclass(frozen=True, slots=True, repr=False)
class Response:
    status: int
    body: bytes
    retry_after: int | None = None


@dataclass(frozen=True, slots=True, repr=False)
class HTTPS:
    """Trusted versioned endpoint root and secret resolved by the host, never by the caller's prompt."""

    route: MediaRoute
    root: str
    secret: str = field(repr=False)
    deadline: float
    submission_trace: str | None = None

    def __post_init__(self):
        if type(self.route) is not MediaRoute or type(self.root) is not str or len(self.root) > 2048:
            raise ValueError("生成服务绑定无效")
        url = urlsplit(self.root)
        if (url.scheme != "https" or not url.hostname or url.username is not None or url.port not in (None, 443)
                or url.query or url.fragment or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?::443)?(?:/[A-Za-z0-9_.-]+)*", self.root)
                or any(part in (".", "..") for part in url.path.split("/"))):
            raise ValueError("生成服务端点无效")
        if type(self.secret) is not str or not re.fullmatch(r"[!-~]{1,4096}", self.secret):
            raise ValueError("生成服务凭证无效")
        if type(self.deadline) not in (float, int) or not math.isfinite(self.deadline):
            raise ValueError("生成服务调用期限无效")
        if self.submission_trace is not None and (
                type(self.submission_trace) is not str or not re.fullmatch(
                    r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}", self.submission_trace)):
            raise ValueError("生成提交追踪号须为规范的 UUID v4")

    def send(self, route: MediaRoute, request: Request) -> Response:
        if self.route != route:
            raise ValueError("端点与生成路线不匹配")
        if (type(request) is not Request or request.method not in ("POST", "GET")
                or not re.fullmatch(r"/[A-Za-z0-9_-][A-Za-z0-9_./-]{0,255}", request.path)
                or any(part in (".", "..") for part in request.path.split("/"))):
            raise ValueError("生成请求路径无效")
        headers = {"Accept": "application/json", "Accept-Encoding": "identity"}
        # Correlation only. Never use this value as a task ID or as permission to retry.
        trace = self.submission_trace if request.method == "POST" else None
        if route.adapter.protocol == "pixverse_video":
            headers.update({"API-KEY": self.secret, "Ai-trace-id": trace or str(uuid4())})
        else:
            headers["Authorization"] = "Bearer " + self.secret
        if request.method == "POST":
            headers["Content-Type"] = request.content_type
            if route.adapter.protocol == "happywan_video":
                headers["X-DashScope-Async"] = "enable"
                if trace:
                    headers["X-DashScope-Custom-Data"] = trace
            elif route.adapter.protocol == "openai_image" and trace:
                headers["X-Client-Request-Id"] = trace

        # One connection. No proxy inheritance, redirects, retry or media download.
        if monotonic() >= self.deadline:
            raise TimeoutError()
        with connection(self.root + request.path, self.deadline) as (client, path):
            with connection_deadline(client, self.deadline) as observed:
                client.connect()
                remaining = self.deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError()
                client.sock.settimeout(remaining)
                client.request(request.method, path, body=request.body, headers=headers)
                with client.getresponse() as reply:
                    observed[0] = reply
                    wait = reply.getheader("Retry-After")
                    seconds = int(wait) if wait and re.fullmatch(r"[0-9]{1,5}", wait) else 0
                    length = reply.length
                    body = reply.read(request.response_limit + 1)
                    if length is not None and len(body) != length:
                        return Response(reply.status, b"")
                    return Response(reply.status, body, seconds if 0 < seconds <= 86400 else None)

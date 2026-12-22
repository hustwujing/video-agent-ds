"""Single-exchange HTTPS transport for the server-side media adapters."""

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field
import math
import re
import socket
import ssl
from threading import BoundedSemaphore, Thread
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from ipaddress import IPv4Address, IPv4Network

import h11

from .media_routes import MediaRoute
from .runtime_config import allocation, direct_slots, value
from .transfers import public_peer, remaining


# No queuing here. A stalled libc lookup retains only its bounded DNS slot.
_LIMIT = allocation("PROVIDER_INFLIGHT_LIMIT", "MEDIA_WORKER_COUNT") if value("MEDIA_WORKER_COUNT") else 0
_RESOLVERS = BoundedSemaphore(direct_slots()["dns"])
_CONNECTIONS = BoundedSemaphore(min(direct_slots()["network"], _LIMIT))
_HTTPS_PORT = 443
_HEADER_LIMIT = 65536
_BLOCK = 16384
_TLS = ssl.create_default_context()


_GATEWAY_RANGES = tuple(map(IPv4Network, ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16')))


def validate_gateway_ipv4(address):
    if type(address) is str and len(address) <= 15:
        ip = IPv4Address(address)
        if str(ip) == address and any(ip in network for network in _GATEWAY_RANGES):
            return address
    raise ValueError('invalid private gateway binding')


async def _resolve(host, port, deadline, *, slots=None):
    """Bounded DNS only. Each caller must validate every peer before connecting."""
    remaining(deadline)
    slots = _RESOLVERS if slots is None else slots
    if not slots.acquire(blocking=False):
        raise OSError("media resolver busy")
    result = Future()
    result.set_running_or_notify_cancel()

    def lookup():
        try:
            result.set_result(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except UnicodeError:
            result.set_exception(OSError("invalid media DNS name"))
        except Exception as error:
            result.set_exception(error)
        finally:
            slots.release()

    try:
        Thread(target=lookup, name="media-dns", daemon=True).start()
    except RuntimeError as error:
        slots.release()
        raise OSError("media resolver unavailable") from error
    async with asyncio.timeout(remaining(deadline)):
        return await asyncio.wrap_future(result)


async def _address(host, deadline, *, gateway_ipv4=None):
    records = await _resolve(host, _HTTPS_PORT, deadline)
    if gateway_ipv4 is not None:
        expected = validate_gateway_ipv4(gateway_ipv4)
        if not records or len(records) > 128 or any(item[4][0] != expected for item in records):
            raise OSError("media gateway address mismatch")
        return expected
    if not records or len(records) > 128 or any(not public_peer(item[4][0]) for item in records):
        raise OSError("media endpoint address denied")
    return records[0][4][0]


async def _receive(protocol, reader, deadline, on_headers, on_chunk, *, submitted):
    interim = 0
    while True:
        remaining(deadline)
        event = protocol.next_event()
        if event is h11.NEED_DATA:
            # h11 checks incomplete events only. Even the last read of a header
            # or chunk extension must fit the raw limit before normalization.
            space = _HEADER_LIMIT - len(protocol.trailing_data[0])
            if space <= 0:
                raise OSError("media response framing too large")
            # A synchronous generation can be silent until the full result is
            # ready. POST headers and body share _transfer's absolute timeout.
            async with asyncio.timeout(None if submitted else remaining(deadline)):
                protocol.receive_data(await reader.read(min(space, _BLOCK)))
        elif isinstance(event, (h11.Response, h11.InformationalResponse)):
            headers = list(event.headers)
            if len(headers) > 100 or sum(len(k) + len(v) + 4 for k, v in headers) + len(event.reason) > _HEADER_LIMIT:
                raise OSError("media response headers too large")
            if isinstance(event, h11.InformationalResponse):
                interim += 1
                if interim > 4 or event.status_code == 101:
                    raise OSError("unsupported media protocol switch")
                continue
            names = {key for key, _ in headers}
            if b"transfer-encoding" in names and b"content-length" in names:
                raise OSError("ambiguous media response length")
            on_headers(event.status_code, headers)
        elif isinstance(event, h11.Data):
            await on_chunk(bytes(event.data))
        elif isinstance(event, h11.EndOfMessage):
            if event.headers or protocol.trailing_data[0]:
                raise OSError("unexpected data after media response")
            return
        else:
            raise OSError("incomplete media response")


async def _transfer(url, method, headers, body, deadline, on_headers, on_chunk, *,
                    gateway_ipv4=None, before_post=None):
    if (type(url) is not str or not re.fullmatch(r"[!-~]{1,8192}", url)
            or "\\" in url or "#" in url or type(deadline) not in (float, int) or not math.isfinite(deadline)):
        raise OSError("invalid media endpoint")
    try:
        target = urlsplit(url)
        if (target.scheme != "https" or not target.hostname or target.port not in (None, 443)
                or not re.fullmatch(r"[a-zA-Z0-9.-]{1,253}(?::443)?", target.netloc)
                or target.path.startswith("//")):
            raise OSError("invalid media endpoint")
    except ValueError:
        raise OSError("invalid media endpoint") from None
    if not _CONNECTIONS.acquire(blocking=False):
        raise OSError("media transport busy")
    try:
        remaining(deadline)
        async with asyncio.timeout(deadline - monotonic()):
            ip = await _address(target.hostname, deadline, gateway_ipv4=gateway_ipv4)
            # A single numeric destination prevents a second lookup or address failover.
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            socket.inet_pton(family, ip)
            async with asyncio.timeout(remaining(deadline)):
                reader, writer = await asyncio.open_connection(
                    ip, _HTTPS_PORT, family=family, ssl=_TLS, server_hostname=target.hostname,
                    ssl_handshake_timeout=remaining(deadline), limit=_HEADER_LIMIT,
                )
            try:
                protocol = h11.Connection(h11.CLIENT, max_incomplete_event_size=_HEADER_LIMIT)
                resource = (target.path or "/") + ("?" + target.query if target.query else "")
                fields = {"Host": target.netloc, "Connection": "close", **headers}
                if method == "POST":
                    fields["Content-Length"] = str(len(body))
                initial = h11.Request(method=method, target=resource, headers=list(fields.items()))
                first = protocol.send(initial)
                remaining(deadline)
                # No await between checking the initial POST and queuing its
                # first bytes. An in-flight body/receipt keeps the transfer budget.
                if method == "POST" and before_post is not None:
                    before_post()
                writer.write(first)
                for offset in range(0, len(body), _BLOCK):
                    async with asyncio.timeout(remaining(deadline)):
                        writer.write(protocol.send(h11.Data(data=body[offset:offset + _BLOCK])))
                        await writer.drain()
                writer.write(protocol.send(h11.EndOfMessage()))
                async with asyncio.timeout(remaining(deadline)):
                    await writer.drain()
                await _receive(protocol, reader, deadline, on_headers, on_chunk, submitted=method == "POST")
                remaining(deadline)
            finally:
                # No pooling or TLS shutdown wait after success, cancellation or protocol failure.
                writer.transport.abort()
    except h11.ProtocolError:
        raise OSError("invalid media HTTP exchange") from None
    finally:
        _CONNECTIONS.release()


async def download(url: str, deadline: float, *, on_headers, on_chunk) -> None:
    """One credential-free GET after caller's host allowlist check. Caller enforces media limits."""
    await _transfer(url, "GET", {"Accept-Encoding": "identity"}, b"", deadline, on_headers, on_chunk)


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
    gateway_ipv4: str | None = None
    before_post: Callable[[], None] | None = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        if type(self.route) is not MediaRoute or type(self.root) is not str or len(self.root) > 2048:
            raise ValueError("生成服务绑定无效")
        if self.gateway_ipv4 is not None:
            validate_gateway_ipv4(self.gateway_ipv4)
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

    async def send(self, route: MediaRoute, request: Request) -> Response:
        if self.route != route:
            raise ValueError("端点与生成路线不匹配")
        if (type(request) is not Request or request.method not in ("POST", "GET")
                or type(request.path) is not str
                or type(request.content_type) is not str or not re.fullmatch(r"[ -~]{1,256}", request.content_type)
                or request.body is not None and (request.method != "POST"
                                                 or type(request.body) is not bytes or len(request.body) > 24_000_000)
                or not re.fullmatch(r"/[A-Za-z0-9_-][A-Za-z0-9_./-]{0,255}", request.path)
                or any(part in (".", "..") for part in request.path.split("/"))):
            raise ValueError("生成请求路径、类型或请求体无效")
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

        return await _exchange(self.root + request.path, request, headers, self.deadline,
                               gateway_ipv4=self.gateway_ipv4, before_post=self.before_post)


async def _exchange(url, request, headers, deadline, *, gateway_ipv4=None, before_post=None):
    status = retry = None
    data = bytearray()
    limit = request.response_limit

    def receive_headers(code, fields):
        nonlocal status, retry
        status = code
        waits = []
        for key, val in fields:
            if key == b"content-length" and (len(val) > 10 or int(val) > limit):
                raise OSError("media response exceeds limit")
            if key == b"retry-after":
                waits.append(val)
        if len(waits) == 1 and re.fullmatch(rb"[0-9]{1,5}", waits[0]) and 0 < int(waits[0]) <= 86400:
            retry = int(waits[0])

    async def receive_chunk(chunk):
        if len(data) + len(chunk) > limit:
            raise OSError("media response exceeds limit")
        data.extend(chunk)

    await _transfer(url, request.method, headers, request.body or b"", deadline, receive_headers, receive_chunk,
                    gateway_ipv4=gateway_ipv4, before_post=before_post)
    return Response(status, bytes(data), retry)

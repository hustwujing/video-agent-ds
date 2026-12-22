"""One signed, bounded exchange with the host's path-style private S3 origin."""

import asyncio
from contextlib import ExitStack
from datetime import datetime, timezone
from ipaddress import IPv4Address
import os
import re
import socket
import ssl
from time import monotonic
from urllib.parse import urlsplit

from botocore.auth import EMPTY_SHA256_HASH, S3SigV4Auth, SIGV4_TIMESTAMP
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
import h11

from . import local_store_auth
from .runtime_config import value
from .direct_local import run_local
from .direct_media_http import _receive, validate_gateway_ipv4
from .error_diagnostics import exception_details, report
from .objects import ObjectStore
from .transfers import remaining


_BLOCK = 128 * 1024
_TLS = ssl.create_default_context()


def _check(condition):
    if not condition:
        raise ValueError("invalid private object transfer")


def _signed(store, method, ref, *, attachment=False):
    """Build headers only. No presigned locator, request handler, credential refresh or SDK debug trace."""
    _check(type(store) is ObjectStore and store.profile is None and not store.prefix)
    _check(method in ("GET", "PUT") and set(ref) == {"sha256", "size"} and type(ref["size"]) is int)
    if attachment:
        _check(method == "PUT" and 0 <= ref["size"] <= value("MAX_UPLOAD_BYTES"))
    else:
        _check(0 < ref["size"] <= 50_000_000)
    _check(store.bucket == os.environ["XIAOBAI_S3_BUCKET"]
           and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", store.bucket))
    meta = store.client.meta
    origin = os.environ["XIAOBAI_S3_ENDPOINT"].removesuffix("/")
    _check(meta.endpoint_url.removesuffix("/") == origin and meta.config.signature_version == "s3v4"
           and meta.config.s3["addressing_style"] == "path")
    _check(re.fullmatch(r"https?://[0-9.]{7,15}(?::[1-9][0-9]{0,4})?", origin))
    target = urlsplit(origin)
    address = IPv4Address(target.hostname)
    _check(not (address.is_link_local or address.is_multicast or address.is_unspecified or address.is_reserved))
    if target.scheme == "http" and not address.is_loopback:
        validate_gateway_ipv4(target.hostname)
    _check(target.port is None or 1 <= target.port <= 65535)
    credentials = store.client._request_signer._credentials
    _check(type(credentials) is Credentials)
    path = "/" + store.bucket + "/" + ObjectStore.key(ref)
    return target, _signed_request(target, path, method, ref, credentials, meta.region_name,
                                   extra_headers=local_store_auth.headers(target))


def _signed_request(target, path, method, ref, credentials, region, *, if_match=None, extra_headers=()):
    """Sign one host-selected path on the already validated storage origin."""
    auth = S3SigV4Auth(credentials.get_frozen_credentials(), "s3", region)
    req = AWSRequest(method=method, url=target.geturl() + path, headers={"Host": target.netloc})
    if if_match is not None:
        req.headers["If-Match"] = if_match
    # add_auth() would log the canonical request, token and signature at DEBUG.
    # Use botocore's canonicalization and signing primitives with our pinned payload hash.
    req.context["timestamp"] = datetime.now(timezone.utc).strftime(SIGV4_TIMESTAMP)
    req.headers["X-Amz-Date"] = req.context["timestamp"]
    if auth.credentials.token:
        req.headers["X-Amz-Security-Token"] = auth.credentials.token
    req.headers["X-Amz-Content-SHA256"] = ref["sha256"] if method == "PUT" else EMPTY_SHA256_HASH
    if method == "PUT":
        req.headers["Content-Length"] = str(ref["size"])
    signature = auth.signature(auth.string_to_sign(req, auth.canonical_request(req)), req)
    auth._inject_signature_to_request(req, signature)
    headers = list(req.headers.items()) + [("Connection", "close"), ("Accept-Encoding", "identity")]
    headers.extend(extra_headers)
    return h11.Request(method=method, target=path, headers=headers)


def validate_storage(store):
    """Preflight the worker's original private store. No connections, locators, or secret diagnostics."""
    try:
        for method in ("PUT", "GET"):
            _signed(store, method, {"sha256": "0" * 64, "size": 1})
    except Exception:
        raise ValueError("invalid private storage configuration") from None


def _open(stack, path, put):
    file = stack.enter_context(path.open("rb" if put else "xb"))
    if not put:
        os.fchmod(file.fileno(), 0o600)
    return file


async def _send(protocol, writer, request, file, size, deadline, *, local=run_local):
    remaining(deadline)
    writer.write(protocol.send(request))
    while size:
        part = await local(file.read, min(_BLOCK, size))
        _check(part)
        async with asyncio.timeout(remaining(deadline)):
            writer.write(protocol.send(h11.Data(data=part)))
            await writer.drain()
        size -= len(part)
    async with asyncio.timeout(remaining(deadline)):
        writer.write(protocol.send(h11.EndOfMessage()))
        await writer.drain()


async def transfer(store, method, ref, path, deadline, *, attachment=False, local=run_local):
    """Private staging files only. Caller owns storage slot, whole-step timeout and full SHA-256 check."""
    status = None
    stage = "prepare"
    started = monotonic()
    put = method == "PUT"
    left = 0 if put else ref["size"]
    pending = bytearray()

    def headers(code, fields):
        nonlocal status
        status = code
        _check(code == 200)
        for key, value in fields:
            if key == b"content-length":
                _check(value == str(left).encode())
            if key == b"content-encoding":
                _check(value.lower() == b"identity")

    async def chunk(data):
        nonlocal left
        _check(len(data) <= left)
        pending.extend(data)
        left -= len(data)
        if len(pending) >= _BLOCK or not left:
            _check(await local(file.write, pending) == len(pending))
            pending.clear()

    stack = ExitStack()
    try:
        target, request = await local(_signed, store, method, ref, attachment=attachment)
        file = await local(_open, stack, path, put)
        protocol = h11.Connection(h11.CLIENT, max_incomplete_event_size=65536)
        stage = "connect"
        tls = target.scheme == "https"
        async with asyncio.timeout(remaining(deadline)):
            reader, writer = await asyncio.open_connection(
                target.hostname, target.port or (443 if tls else 80), family=socket.AF_INET,
                ssl=_TLS if tls else None, server_hostname=target.hostname if tls else None, limit=65536)
        try:
            stage = "send"
            await _send(protocol, writer, request, file, ref["size"] if put else 0, deadline, local=local)
            stage = "response"
            await _receive(protocol, reader, deadline, headers, chunk, submitted=False)
            _check(status == 200 and left == 0)
        finally:
            writer.transport.abort()
    except (asyncio.CancelledError, Exception) as error:
        report("media.storage_failed", storage_method=method, http_status=status, transport_phase=stage,
               elapsed_ms=round((monotonic() - started) * 1000), **exception_details(error))
        if isinstance(error, asyncio.CancelledError):
            raise
        if isinstance(error, TimeoutError):
            raise TimeoutError("private storage transfer timed out") from None
        raise OSError("private storage transfer failed") from None
    finally:
        await local(stack.close)

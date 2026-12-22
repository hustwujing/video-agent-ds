"""One signed, bounded exchange with the fixed BOSS origin."""

import asyncio
from contextlib import ExitStack
from datetime import datetime, timezone
import hashlib
import os
import re
import socket
from threading import BoundedSemaphore
from time import monotonic
from urllib.parse import urlsplit

from botocore.auth import EMPTY_SHA256_HASH, S3SigV4Auth, SIGV4_TIMESTAMP
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
import h11

from .runtime_config import OPTIONS, value
from .storage_budget import BOSS_ORIGIN
from .direct_local import run_local, workspace_io
from .direct_media_http import _receive
from .error_diagnostics import exception_details, report
from .objects import ObjectStore, WorkspaceTransferError
from .transfers import remaining


_BLOCK = 128 * 1024
_WORKSPACE_DNS = BoundedSemaphore(value("OBJECT_TRANSFER_CONCURRENCY"))


def _check(condition):
    if not condition:
        raise ValueError("invalid private object transfer")


def _signed(store, method, ref, *, attachment=False, workspace=None, page=None):
    """Build headers only. No presigned locator, request handler, credential refresh or SDK debug trace."""
    _check(type(store) is ObjectStore and store.profile is None and not store.prefix)
    _check(method in ("GET", "PUT") and set(ref) == {"sha256", "size"} and type(ref["size"]) is int)
    if workspace:
        _check(not attachment and 0 <= ref["size"] <= OPTIONS["MAX_UPLOAD_BYTES"][2])
    elif attachment:
        _check(method == "PUT" and 0 <= ref["size"] <= value("MAX_UPLOAD_BYTES"))
    else:
        _check(0 < ref["size"] <= 50_000_000)
    _check(store.bucket == os.environ["XIAOBAI_BOS_BUCKET"]
           and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", store.bucket))
    meta = store.client.meta
    origin = os.environ["XIAOBAI_BOS_ENDPOINT"].removesuffix("/")
    _check(meta.endpoint_url.removesuffix("/") == origin and meta.config.signature_version == "s3v4"
           and meta.config.s3["addressing_style"] == "path")
    _check(origin == BOSS_ORIGIN)
    target = urlsplit(origin)
    credentials = store.client._request_signer._credentials
    _check(type(credentials) is Credentials)
    if page is not None:
        _check(method == "GET" and workspace and type(page) is tuple and len(page) == 2
               and all(type(item) is int for item in page)
               and 0 <= page[0] <= page[1] < ref["size"] <= 8 * 1024**2
               and page[1] - page[0] < 524288)
    key = ObjectStore.key(ref)
    if workspace:
        _check(workspace == (store.bucket, key))
    path = "/" + store.bucket + "/" + key
    return target, _signed_request(target, path, method, ref, credentials, meta.region_name, page=page)


def _signed_request(target, path, method, ref, credentials, region, *, if_match=None, page=None):
    """Sign one host-selected path on the already validated storage origin."""
    auth = S3SigV4Auth(credentials.get_frozen_credentials(), "s3", region)
    req = AWSRequest(method=method, url=target.geturl() + path, headers={"Host": target.netloc})
    if page is not None:
        req.headers["Range"] = f"bytes={page[0]}-{page[1]}"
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


class _SourceChanged(ValueError):
    """No final block was sent under an incorrect content key."""


def _read_checked(file, size, digest, expected):
    block = file.read(min(_BLOCK, size))
    digest.update(block)
    if ((size and not block)
            or (len(block) == size and (file.read(1) or digest.hexdigest() != expected))):
        raise _SourceChanged("Workspace snapshot changed during publication")
    return block


async def _send(protocol, writer, request, file, size, deadline, *, local=run_local, expected=None):
    remaining(deadline)
    digest = hashlib.sha256() if expected else None
    if expected and not size:
        await local(_read_checked, file, 0, digest, expected)
    writer.write(protocol.send(request))
    while size:
        part = (await local(_read_checked, file, size, digest, expected) if expected
                else await local(file.read, min(_BLOCK, size)))
        _check(part)
        async with asyncio.timeout(remaining(deadline)):
            writer.write(protocol.send(h11.Data(data=part)))
            await writer.drain()
        size -= len(part)
    async with asyncio.timeout(remaining(deadline)):
        writer.write(protocol.send(h11.EndOfMessage()))
        await writer.drain()


def _store_chunk(file, digest, data):
    if file is not None:
        _check(file.write(data) == len(data))
    if digest is not None:
        digest.update(data)


async def transfer(store, method, ref, path, deadline, *, attachment=False, local=run_local, workspace=None, page=None):
    """Private staging files only. Caller owns storage slot, whole-step timeout and full SHA-256 check."""
    status = None
    stage = "prepare"
    started = monotonic()
    put = method == "PUT"
    left = 0 if put else ref["size"]
    pending = bytearray()
    digest = hashlib.sha256() if workspace and not put and page is None else None
    verify_only = workspace and not put and path is None

    def headers(code, fields):
        nonlocal status, stage
        status = code
        if page is None:
            _check(code == 200)
        else:
            _check(code == 206)
            expected = f"bytes {page[0]}-{page[1]}/{ref['size']}".encode()
            _check([v for k, v in fields if k == b"content-range"] == [expected])
        if workspace:
            tags = [v for k, v in fields if k == b"etag"]
            _check(len(tags) == 1 and re.fullmatch(rb'("[a-zA-Z0-9._-]{1,128}"|[a-zA-Z0-9._-]{1,128})', tags[0]))
            lengths = [v for k, v in fields if k == b"content-length"]
            if not put and len(lengths) == 1 and lengths[0] != str(left).encode():
                stage = "verify"
            _check(lengths == [str(left).encode()])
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
            await local(_store_chunk, file, digest, pending)
            pending.clear()

    stack = ExitStack()
    failed = False
    try:
        target, request = await local(_signed, store, method, ref, attachment=attachment,
                                       workspace=workspace, page=page)
        if page is not None:
            _check(not verify_only)
            left = page[1] - page[0] + 1
        file = None if verify_only else await local(_open, stack, path, put)
        protocol = h11.Connection(h11.CLIENT, max_incomplete_event_size=65536)
        stage = "connect"
        from .direct_bos import _destination
        async with asyncio.timeout(min(remaining(deadline), value("BOS_CONNECT_TIMEOUT"))):
            address = await _destination(target, 80, deadline, slots=_WORKSPACE_DNS if workspace else None)
            reader, writer = await asyncio.open_connection(address, 80, family=socket.AF_INET, limit=65536)
        try:
            stage = "send"
            await _send(protocol, writer, request, file, ref["size"] if put else 0, deadline, local=local,
                        expected=ref["sha256"] if workspace and put else None)
            stage = "response"
            end = min(deadline, monotonic() + value("BOS_READ_TIMEOUT")) if workspace and put else deadline
            await _receive(protocol, reader, end, headers, chunk, submitted=False)
            _check(status == (206 if page is not None else 200) and left == 0)
            if digest is not None:
                stage = "verify"
                _check(digest.hexdigest() == ref["sha256"])
        finally:
            writer.transport.abort()
    except (asyncio.CancelledError, Exception) as error:
        failed = True
        report("media.storage_failed", storage_method=method, http_status=status, transport_phase=stage,
               elapsed_ms=round((monotonic() - started) * 1000), **exception_details(error))
        if isinstance(error, (asyncio.CancelledError, _SourceChanged)):
            raise
        if workspace:
            uncertain = put and stage in ("send", "response") and (
                status is None or 200 <= status < 300 or status >= 500 or status == 408)
            raise WorkspaceTransferError(status=status, uncertain=uncertain, corrupt=stage == "verify") from error
        if isinstance(error, TimeoutError):
            raise TimeoutError("private storage transfer timed out") from None
        raise OSError("private storage transfer failed") from None
    finally:
        try:
            await local(stack.close)
        except Exception as close_error:
            report("media.storage_close_failed", storage_method=method, **exception_details(close_error))
            if not failed:
                if workspace and put:
                    raise WorkspaceTransferError(status=status, uncertain=True) from close_error
                raise


async def workspace_page(store, ref, path, deadline, page):
    """Signed script pack range. The caller must verify the frozen page digest."""
    ref = dict(ref)
    original = (store.bucket, ObjectStore.key(ref))
    async with workspace_io(deadline) as local:
        await transfer(store, "GET", ref, path, deadline, workspace=original, local=local, page=tuple(page))


async def workspace_transfer(store, method, ref, path):
    """One runtime object, one storage slot and deadline, one PUT at most.

    A response failure may follow a completed write. Only the entire original
    object under the same bucket, key, size and SHA-256 can settle that doubt.
    """
    ref = dict(ref)
    original = (store.bucket, ObjectStore.key(ref))
    deadline = monotonic() + value("TRANSFER_SECONDS")
    async with workspace_io(deadline) as local:
        try:
            await transfer(store, method, ref, path, deadline, workspace=original, local=local)
        except WorkspaceTransferError as error:
            if not error.uncertain:
                raise
            identity = dict(sha256=ref["sha256"], bytes=ref["size"])
            report("object.put.unknown", **identity, http_status=error.status, side_effect_state="unknown",
                   error_code="storage_write_failed", error_phase="storage_write", object_bytes=ref["size"],
                   reason="write_receipt_unconfirmed", **exception_details(error))
            try:
                remaining(deadline)
                await transfer(store, "GET", ref, None, deadline, workspace=original, local=local)
            except Exception as lookup:
                report("object.put.reconciliation_failed", **identity, side_effect_state="unknown",
                       **exception_details(lookup))
            else:
                report("object.put.reconciled", **identity, side_effect_state="completed")
                return
            raise

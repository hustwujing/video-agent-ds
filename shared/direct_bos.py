"""Host-only, single signed GET of a BOS original already authorized by InputScope."""
import asyncio
from contextlib import ExitStack
from hashlib import sha256
from math import isfinite
import os
from pathlib import Path
import re
import socket
import stat
from time import monotonic
from urllib.parse import urlsplit

from botocore.credentials import Credentials
import h11

from .direct_local import run_local, workspace_io
from .direct_media_http import _receive, _resolve, validate_gateway_ipv4
from .direct_storage import _BLOCK, _WORKSPACE_DNS, _send, _signed_request
from .error_diagnostics import exception_details, report
from .objects import ObjectStore, WorkspaceTransferError
from .runtime_config import value
from .storage_budget import BOSS_ORIGIN, require_shared_object_store
from .transfers import remaining


class VersionChanged(OSError):
    """The origin rejected the authorized version or returned different bytes."""


def _check(ok):
    if not ok:
        raise ValueError("invalid BOS original transfer")


def _prepare(ref, maximum):
    _check(type(ref) is dict and ref.get("storage") == "bos"
           and ref.keys() <= {"storage", "prefix", "object_id", "size", "etag", "sha256"}
           and type(ref.get("size")) is int and 0 < ref["size"] <= maximum)
    if "prefix" in ref:
        _check(type(ref["prefix"]) is str and len(ref["prefix"]) <= 512
               and re.fullmatch(r"[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*", ref["prefix"]))
    if "sha256" in ref:
        _check(type(ref["sha256"]) is str and re.fullmatch("[0-9a-f]{64}", ref["sha256"]))
    match = None
    if "object_id" in ref:
        etag = ref.get("etag")
        _check(type(etag) is str and re.fullmatch(r'"[A-Za-z0-9._-]{1,128}"|[A-Za-z0-9._-]{1,128}', etag))
        match = '"' + etag.strip('"') + '"'
    else:
        _check("etag" not in ref and "sha256" in ref)

    # Never consult an SDK credential chain or derive the origin from the object.
    require_shared_object_store()
    target = urlsplit(BOSS_ORIGIN)
    bucket = os.environ["XIAOBAI_BOS_BUCKET"]
    region = os.getenv("XIAOBAI_BOS_REGION", "updream")
    _check(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", bucket)
           and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", region))
    key, secret = os.environ["XIAOBAI_BOS_ACCESS_KEY_ID"], os.environ["XIAOBAI_BOS_SECRET_ACCESS_KEY"]
    _check(re.fullmatch(r"[A-Za-z0-9._-]{1,256}", key) and 0 < len(secret) <= 4096)
    path = "/" + bucket + "/" + ObjectStore.key(ref)
    request = _signed_request(target, path, "GET", ref, Credentials(key, secret), region, if_match=match)
    return target, request, match


async def _destination(target, port, deadline, *, slots=None):
    # DNS does not select a backup origin. Validate the entire answer and
    # connect to one numeric peer, keeping the configured Host.
    _check(target.geturl() == BOSS_ORIGIN and port == 80)
    records = await _resolve(target.hostname, port, deadline, **({"slots": slots} if slots is not None else {}))
    _check(0 < len(records) <= 128)
    peers = [record[4][0] for record in records]
    for ip in peers:
        validate_gateway_ipv4(ip)
    return peers[0]


def _stage(stack, path):
    _check(isinstance(path, Path) and path.parent.resolve(strict=True) == path.parent)
    parent = path.parent.stat()
    _check(stat.S_ISDIR(parent.st_mode) and parent.st_uid == os.geteuid() and not parent.st_mode & 0o077)
    file = path.open("xb")
    stack.callback(path.unlink, missing_ok=True)
    stack.callback(file.close)
    os.fchmod(file.fileno(), 0o600)
    return file


def _write(file, digest, block):
    _check(file.write(block) == len(block))
    digest.update(block)


async def fetch_bos(ref, path, deadline):
    """Write one verified original to a new private path. Caller owns the storage slot."""
    await _fetch(ref, path, deadline, run_local, workspace=False)


async def fetch_plan_attachment(ref, path, deadline):
    """A host plan may reference a larger original than any generation adapter admits."""
    async with workspace_io(deadline) as local:
        await _fetch(ref, path, deadline, local, workspace=True)


async def _fetch(ref, path, deadline, local, *, workspace):
    started = monotonic()
    stage, status = "prepare", None
    stack = ExitStack()
    try:
        _check(type(deadline) in (int, float) and isfinite(deadline))
        remaining(deadline)
        ref = ref.copy()
        maximum = value("MAX_UPLOAD_BYTES")
        target, request, match = await local(_prepare, ref, maximum if workspace else min(50_000_000, maximum))
        left = ref["size"]
        pending = bytearray()
        digest = sha256()

        def headers(code, fields):
            nonlocal status
            status = code
            if match and code == 412:
                raise VersionChanged("BOS original unavailable")
            _check(code == 200)
            lengths = [v for k, v in fields if k == b"content-length"]
            if workspace and len(lengths) == 1 and lengths[0] != str(left).encode():
                raise VersionChanged("BOS original unavailable")
            _check(lengths == [str(left).encode()])
            _check(all(v.lower() == b"identity" for k, v in fields if k == b"content-encoding"))
            if match:
                tags = [v for k, v in fields if k == b"etag"]
                # The private BOS endpoint returns a bare token on HEAD and GET.
                _check(len(tags) == 1 and re.fullmatch(rb'("[a-zA-Z0-9._-]{1,128}"|[a-zA-Z0-9._-]{1,128})', tags[0]))
                if tags[0] not in (match.encode(), match[1:-1].encode()):
                    raise VersionChanged("BOS original unavailable")

        async def chunk(data):
            nonlocal left
            _check(len(data) <= left)
            left -= len(data)
            pending.extend(data)
            if len(pending) >= _BLOCK or not left:
                await local(_write, file, digest, pending)
                pending.clear()

        file = await local(_stage, stack, path)
        stage = "dns"
        ip = await _destination(target, 80, deadline, slots=_WORKSPACE_DNS if workspace else None)
        stage = "connect"
        async with asyncio.timeout(min(remaining(deadline), value("BOS_CONNECT_TIMEOUT"))):
            reader, writer = await asyncio.open_connection(ip, 80, family=socket.AF_INET, limit=65536)
        try:
            protocol = h11.Connection(h11.CLIENT, max_incomplete_event_size=65536)
            stage = "send"
            await _send(protocol, writer, request, file, 0, deadline, local=local)
            stage = "response"
            await _receive(protocol, reader, deadline, headers, chunk, submitted=False)
        finally:
            writer.transport.abort()
        stage = "verify"
        _check(status == 200 and left == 0)
        if "sha256" in ref and digest.hexdigest() != ref["sha256"]:
            raise VersionChanged("BOS original unavailable")
        await local(file.close)
        remaining(deadline)
        stack.pop_all()
    except (asyncio.CancelledError, Exception) as error:
        try:
            await local(stack.close)
        except Exception as cleanup:
            report("media.bos_cleanup_failed", **exception_details(cleanup))
        report("media.bos_fetch_failed", storage_method="GET", http_status=status, transport_phase=stage,
               elapsed_ms=round((monotonic() - started) * 1000), **exception_details(error))
        if isinstance(error, asyncio.CancelledError):
            raise
        if workspace:
            raise WorkspaceTransferError(status=status, corrupt=isinstance(error, VersionChanged)) from error
        if isinstance(error, VersionChanged):
            raise
        if isinstance(error, TimeoutError):
            raise TimeoutError("BOS original timed out") from None
        raise OSError("BOS original unavailable") from None

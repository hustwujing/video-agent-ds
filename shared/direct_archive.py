"""Host-private result envelopes and verified media in the immutable object store.

No provider I/O, SQL or billing. The caller must commit the returned references
against the original scope before publication or settlement.
"""

import asyncio
from contextlib import contextmanager, ExitStack
from dataclasses import asdict
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
from threading import BoundedSemaphore
from time import monotonic

from . import storyboard_storage
from .direct_execution import Attempt
from .direct_local import limit_io, run_local, run_storage
from .direct_media import Result, _url
from .direct_outputs import CollectedOutput
from .direct_storage import transfer
from .error_diagnostics import exception_details, report
from .errors import Failure, OperationError
from .media_errors import Scope
from .media_routes import AcceptedRequest
from .runtime_config import allocation, value
from .storage_budget import require_data_path, require_space


_SLOTS = BoundedSemaphore(allocation("PROVIDER_INFLIGHT_LIMIT", "MEDIA_WORKER_COUNT")
                          if value("MEDIA_WORKER_COUNT") else 0)
_HEADER = 4096
_MAX_RESULT = 18_000_000 + _HEADER
_MAX_OUTPUT = 50_000_000
_REF = re.compile(r"v1\.([0-9a-f]{64})\.([1-9][0-9]{0,7})")


def _check(condition):
    if not condition:
        raise ValueError("invalid private artifact binding")


def _time(deadline):
    if monotonic() >= deadline:
        raise TimeoutError()


@contextmanager
def _workspace(store, directory, deadline, size):
    acquired = _SLOTS.acquire(blocking=False)
    try:
        if not acquired:
            raise OSError("archive busy")
        _check(type(deadline) in (float, int) and math.isfinite(deadline))
        deadline = min(deadline, monotonic() + value("TRANSFER_SECONDS"))
        _time(deadline)
        # v1 references intentionally carry no storage selector. Never allow a
        # public profile or a mismatch with the child process environment.
        _check(store.profile is None and not store.prefix and store.bucket == os.getenv("XIAOBAI_BOS_BUCKET"))
        _check(isinstance(directory, Path) and directory.resolve(strict=True) == directory)
        info = directory.stat()
        _check(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077)
        _check(type(size) is int and 0 < size <= min(_MAX_OUTPUT, value("MAX_UPLOAD_BYTES")))
        require_data_path(directory)
        require_space(directory, size * 2 + 65536)
        # The existing transfer helper has fixed request/response file names.
        # Isolate those as well as sensitive payloads on each invocation.
        with tempfile.TemporaryDirectory(dir=directory, prefix="archive-") as tmp:
            yield Path(tmp), deadline
    except (OSError, OperationError, ValueError, RuntimeError, TypeError, OverflowError, RecursionError) as error:
        _failure(error)
    finally:
        if acquired:
            _SLOTS.release()


class _DigestError(ValueError):
    pass


class ArchiveError(OperationError):
    """A bounded local reason. No exception text or remote response crosses this boundary."""
    def __init__(self, failure, error):
        super().__init__(failure)
        self.issue = ('timeout' if isinstance(error, TimeoutError) else
                      'digest' if isinstance(error, _DigestError) else
                      'network' if isinstance(error, ConnectionError) else 'storage')


def _failure(error):
    report("media.archive_failed", cause=error.failure.code if isinstance(error, OperationError)
           else type(error).__name__, **exception_details(error))
    raise ArchiveError(Failure(
        "artifact_collection_failed", "上游已生成，原产物保存或读取校验失败", "collection",
        "请保留排查编号核对原任务，避免重复生成", False, "completed",
    ), error) from None


def _fingerprint(record):
    return hashlib.sha256(json.dumps(asdict(record), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _header(scope, result):
    _check(type(scope) is Scope and type(result) is Result and result.state == "succeeded"
           and result.incident is None and result.issue is None and result.candidate_task_id is None)
    prior = result.accepted
    if prior is not None:
        _check(type(prior) is AcceptedRequest and prior.provider_task_id and prior.request_id == scope.request
               and prior.route.ref.version == scope.route_version and prior.route.adapter.role == "video")
    if type(result.artifact) is bytes:
        _check(prior is None and 0 < len(result.artifact) <= 18_000_000)
        encoding = "bytes"
    else:
        _check(_url(result.artifact))
        encoding = "url"
    _check(type(result.usage) is tuple and len(result.usage) <= 32
           and type(result.elapsed_ms) is int and 0 <= result.elapsed_ms < 2**63)
    for row in result.usage:
        _check(type(row) is tuple and len(row) == 2 and type(row[0]) is str
               and re.fullmatch("[a-z_]{1,48}", row[0]) and type(row[1]) is int and 0 <= row[1] < 2**63)
    data = dict(version=1, binding=_fingerprint(scope), accepted=_fingerprint(prior) if prior else None,
                kind=encoding, usage=result.usage, elapsed_ms=result.elapsed_ms)
    header = json.dumps(data, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    _check(len(header) <= _HEADER)
    return header


def _hash(path, size, deadline):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        _check(os.fstat(source.fileno()).st_size == size)
        left = size
        while left:
            _time(deadline)
            block = source.read(min(131072, left))
            _check(block)
            digest.update(block)
            left -= len(block)
        _check(not source.read(1))
    return digest.hexdigest()


def _fetch(store, path, ref, deadline):
    _time(deadline)
    returned = storyboard_storage.run(store, "get", path, ref=ref, deadline=deadline, purpose="plan_upload")
    _check(returned == ref and _hash(path, ref["size"], deadline) == ref["sha256"])
    _time(deadline)


def _publish(store, path, size, deadline, expected=None):
    ref = {"size": size, "sha256": _hash(path, size, deadline)}
    _check(expected is None or expected == ref["sha256"])
    _time(deadline)
    returned = storyboard_storage.run(store, "put", path, deadline=deadline, purpose="plan_upload")
    _check(returned == ref)
    path.unlink()
    # A successful PUT alone does not prove that this account can retrieve the object.
    _fetch(store, path.parent / "verified", ref, deadline)
    return ref


def _write_receipt(tmp, scope, result):
    header = _header(scope, result)
    data = result.artifact
    if type(data) is str:
        data = data.encode("ascii")
    _check(len(header) + len(data) <= value("MAX_UPLOAD_BYTES"))
    path = tmp / "receipt"
    with path.open("xb") as out:
        os.fchmod(out.fileno(), 0o600)
        out.write(header)
        out.write(data)
    return path, len(header) + len(data)


def _receipt_ref(attempt):
    _check(type(attempt) is Attempt and attempt.state == "completed" and type(attempt.result_ref) is str)
    match = _REF.fullmatch(attempt.result_ref)
    _check(match and int(match[2]) <= min(_MAX_RESULT, value("MAX_UPLOAD_BYTES")))
    return {"sha256": match[1], "size": int(match[2])}


def _read_receipt(path, attempt, end):
    with path.open("rb") as source:
        header = source.readline(_HEADER)
        _check(header.endswith(b"\n"))
        meta = json.loads(header)
        _check(type(meta) is dict and type(meta.get("usage")) is list and len(meta["usage"]) <= 32)
        _check(all(type(row) is list and len(row) == 2 for row in meta["usage"]))
        data = source.read(_MAX_RESULT + 1)
    if meta.get("kind") == "url":
        _check(len(data) <= 8192)
        data = data.decode("ascii")
    result = Result("succeeded", accepted=attempt.accepted, artifact=data,
                    elapsed_ms=meta.get("elapsed_ms"), usage=tuple(map(tuple, meta["usage"])))
    _check(header == _header(attempt.scope, result))
    _time(end)
    return result


def _stage_output(tmp, output, end):
    _check(type(output.sha256) is str and re.fullmatch("[0-9a-f]{64}", output.sha256))
    _check(stat.S_ISREG(output.path.lstat().st_mode))
    path = tmp / "media"
    fd = os.open(output.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source, path.open("xb") as target:
        before = os.fstat(fd)
        _check(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_uid == os.geteuid()
               and not before.st_mode & 0o077 and before.st_size == output.size_bytes)
        os.fchmod(target.fileno(), 0o600)
        left = before.st_size
        while left:
            _time(end)
            chunk = source.read(min(left, 131072))
            _check(chunk)
            target.write(chunk)
            left -= len(chunk)
        _check(before.st_ctime_ns == os.fstat(fd).st_ctime_ns)
    return path


def archive_result(store, directory: Path, scope: Scope, result: Result, *, deadline: float) -> str:
    """Store a successful private receipt, including a signed URL or binary image."""
    with _workspace(store, directory, deadline, min(_MAX_RESULT, value("MAX_UPLOAD_BYTES"))) as (tmp, end):
        path, size = _write_receipt(tmp, scope, result)
        ref = _publish(store, path, size, end)
        return f"v1.{ref['sha256']}.{ref['size']}"


def restore_result(store, directory: Path, attempt: Attempt, *, deadline: float) -> Result:
    """Read only an original completed attempt from the authenticated ledger."""
    with _workspace(store, directory, deadline, min(_MAX_RESULT, value("MAX_UPLOAD_BYTES"))) as (tmp, end):
        path = tmp / "receipt"
        _fetch(store, path, _receipt_ref(attempt), end)
        return _read_receipt(path, attempt, end)


def archive_output(store, output: CollectedOutput, *, deadline: float) -> dict:
    """Copy a private validated inode into isolated storage staging and verify the readback."""
    if type(output) is not CollectedOutput or not isinstance(output.path, Path):
        raise ValueError("expected collected output")
    with _workspace(store, output.path.parent, deadline, output.size_bytes) as (tmp, end):
        path = _stage_output(tmp, output, end)
        return _publish(store, path, output.size_bytes, end, output.sha256)


async def _remote(store, directory, deadline, size, operation, *args):
    try:
        _check(type(deadline) in (float, int) and math.isfinite(deadline))
        end = min(deadline, monotonic() + value("TRANSFER_SECONDS"))
        async with asyncio.timeout(end - monotonic()), limit_io("storage", end):
            stack = ExitStack()
            try:
                tmp, end = await run_local(stack.enter_context, _workspace(store, directory, end, size))
                result = await operation(store, tmp, end, *args)
            finally:
                await run_local(stack.close)
            _time(end)
            return result
    except OperationError:
        raise
    except Exception as error:
        _failure(error)


async def _download(store, path, ref, end):
    _time(end)
    await transfer(store, "GET", ref, path, end)
    if await run_local(_hash, path, ref["size"], end) != ref["sha256"]:
        raise _DigestError()


async def _upload(store, path, size, end, expected=None):
    _check(size <= value("MAX_UPLOAD_BYTES"))
    ref = {"size": size, "sha256": await run_local(_hash, path, size, end)}
    _check(expected is None or ref["sha256"] == expected)
    _time(end)
    await transfer(store, "PUT", ref, path, end)
    await run_local(path.unlink)
    await _download(store, path.parent / "verified", ref, end)
    return ref


async def _save_receipt(store, tmp, end, scope, result):
    path, size = await run_local(_write_receipt, tmp, scope, result)
    ref = await _upload(store, path, size, end)
    return f"v1.{ref['sha256']}.{ref['size']}"


async def _restore(store, tmp, end, attempt):
    path = tmp / "receipt"
    ref = _receipt_ref(attempt)
    await _download(store, path, ref, end)
    return await run_local(_read_receipt, path, attempt, end)


async def _save_output(store, tmp, end, output):
    path = await run_local(_stage_output, tmp, output, end)
    return await _upload(store, path, output.size_bytes, end, output.sha256)


async def async_archive_result(store, directory: Path, scope: Scope, result: Result, *, deadline: float) -> str:
    if not store.bucket:
        return await run_storage(archive_result, store, directory, scope, result, deadline=deadline)
    size = min(_MAX_RESULT, value("MAX_UPLOAD_BYTES"))
    return await _remote(store, directory, deadline, size, _save_receipt, scope, result)


async def async_restore_result(store, directory: Path, attempt: Attempt, *, deadline: float) -> Result:
    if not store.bucket:
        return await run_storage(restore_result, store, directory, attempt, deadline=deadline)
    size = min(_MAX_RESULT, value("MAX_UPLOAD_BYTES"))
    return await _remote(store, directory, deadline, size, _restore, attempt)


async def async_archive_output(store, output: CollectedOutput, *, deadline: float) -> dict:
    if not store.bucket:
        return await run_storage(archive_output, store, output, deadline=deadline)
    if type(output) is not CollectedOutput or not isinstance(output.path, Path):
        raise ValueError("expected collected output")
    return await _remote(store, output.path.parent, deadline, output.size_bytes, _save_output, output)

"""Collect one authorized direct-media receipt into a private Linux staging directory.

No task creation, provider credentials, archive writes or settlement. The caller
owns admission, durable identity, retention and the fenced handoff to storage.
"""

from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
from threading import BoundedSemaphore
from time import monotonic
from urllib.parse import urlsplit

from . import process
from .direct_media import DirectMediaAdapter, MediaIntent, Result
from .direct_media_http import download
from .direct_local import run_local
from .error_diagnostics import exception_details, report
from .errors import Failure, OperationError
from .media_routes import AcceptedRequest
from .runtime_config import allocation, value
from .storage_budget import require_data_path, require_space
from .transfers import remaining


_SLOTS = BoundedSemaphore(allocation("PROVIDER_INFLIGHT_LIMIT", "MEDIA_WORKER_COUNT")
                          if value("MEDIA_WORKER_COUNT") else 0)
_CHUNK = 128 * 1024
_MESSAGES = {
    "identity": "无法确认原任务的产物身份",
    "busy": "产物回收暂时繁忙",
    "timeout": "产物回收超时",
    "source": "产物来源不可用",
    "network": "产物下载中断",
    "too_large": "产物超过回收大小限制",
    "format": "产物格式或内容校验失败",
    "spec": "产物规格与确认要求不符",
    "digest": "产物摘要与原记录不符",
    "storage": "产物保存或读取失败",
}


class CollectionError(OperationError):
    """Private issue and HTTP status. Only failure.public() may reach a user."""

    def __init__(self, issue, http_status=None):
        self.issue = issue
        self.http_status = http_status
        identity = issue == "identity"
        super().__init__(Failure(
            "artifact_identity_unconfirmed" if identity else "artifact_collection_failed",
            ("" if identity else "上游已生成，") + _MESSAGES[issue], "collection",
            "请保留排查编号核对原任务，避免重复生成", False, "unknown" if identity else "completed",
        ))


@dataclass(frozen=True, slots=True, repr=False)
class CollectedOutput:
    path: Path
    sha256: str
    size_bytes: int
    content_type: str
    width: int
    height: int
    frames: int
    duration_us: int
    has_audio: bool


@dataclass(frozen=True, slots=True)
class _Spec:
    codec: str
    demuxer: str
    mime: str
    extension: str
    limit: int
    width: int
    height: int
    seconds: int = 0


def _spec(adapter, intent):
    if type(adapter) is not DirectMediaAdapter:
        raise CollectionError("identity")
    # Use the same exact combination as submission. No fresh provider request.
    try:
        adapter.prepare(intent)
    except ValueError:
        raise CollectionError("identity") from None
    name = adapter.route.ref.route_id
    maximum = value("MAX_UPLOAD_BYTES")
    if adapter.route.adapter.role == "image":
        width, height = map(int, intent.resolution.split("x"))
        if name == "openai-image":
            return _Spec("png", "png_pipe", "image/png", "png", min(maximum, 18_000_000), width, height)
        return _Spec("mjpeg", "jpeg_pipe", "image/jpeg", "jpg", min(maximum, 18_000_000), width, height)
    width, height = (864, 496) if name == "ark-video" else (854, 480)
    return _Spec("h264", "mov", "video/mp4", "mp4", min(maximum, 50_000_000), width, height, intent.duration_sec)


@contextmanager
def _budget(adapter, deadline, expected):
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise ValueError("产物回收期限无效")
    if expected is not None and (type(expected) is not str or not re.fullmatch("[0-9a-f]{64}", expected)):
        raise CollectionError("identity")
    if not _SLOTS.acquire(blocking=False):
        raise CollectionError("busy")
    started = monotonic()
    try:
        try:
            deadline = min(deadline, started + value("TRANSFER_SECONDS"))
            remaining(deadline)
            yield deadline
        except (TimeoutError, subprocess.TimeoutExpired):
            raise CollectionError("timeout") from None
        except OSError:
            raise CollectionError("storage") from None
    except CollectionError as error:
        report("media.collection_failed", issue=error.issue, http_status=error.http_status,
               request_id=adapter.scope.request if type(adapter) is DirectMediaAdapter else None,
               elapsed_ms=round((monotonic() - started) * 1000), **exception_details(error.__context__ or error))
        raise
    finally:
        _SLOTS.release()


@contextmanager
def _directory(directory):
    if not isinstance(directory, Path) or directory.resolve(strict=True) != directory:
        raise CollectionError("storage")
    parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(parent)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise CollectionError("storage")
        yield parent
    finally:
        os.close(parent)


def _url(url, hosts):
    if (type(hosts) is not frozenset or not 1 <= len(hosts) <= 32 or type(url) is not str
            or not re.fullmatch(r"[!-~]{1,8192}", url) or "\\" in url or "#" in url):
        raise CollectionError("source")
    try:
        target = urlsplit(url)
        if (target.scheme == "https" and target.hostname in hosts and target.port in (None, 443)
                and re.fullmatch(r"[a-zA-Z0-9.-]{1,253}(?::443)?", target.netloc)
                and not target.path.startswith("//")):
            return target
    except ValueError:
        pass
    raise CollectionError("source")


def _headers(status, pairs, spec):
    if status != 200:
        raise CollectionError("source", status)
    headers = {}
    for name, raw in pairs:
        if name in (b"content-type", b"content-length", b"content-encoding", b"transfer-encoding"):
            if name in headers:
                raise CollectionError("format")
            headers[name] = raw.decode("latin1").lower()
    mime = headers.get(b"content-type", "").partition(";")[0].strip()
    length = headers.get(b"content-length")
    transfer = headers.get(b"transfer-encoding")
    if (mime != spec.mime or headers.get(b"content-encoding", "identity") != "identity"
            or transfer is not None and (length is not None or transfer != "chunked")):
        raise CollectionError("format")
    if length is not None:
        if not re.fullmatch("[0-9]{1,16}", length) or int(length) > spec.limit:
            raise CollectionError("too_large")
        return int(length)


async def _download(url, hosts, out, spec, deadline):
    _url(url, hosts)
    count = 0
    length = None

    def on_headers(status, pairs):
        nonlocal length
        length = _headers(status, pairs, spec)

    async def on_chunk(chunk):
        nonlocal count
        remaining(deadline)
        count += len(chunk)
        if count > spec.limit:
            raise CollectionError("too_large")
        try:
            await run_local(out.write, chunk)
        except OSError:
            raise CollectionError("storage") from None

    try:
        await download(url, deadline, on_headers=on_headers, on_chunk=on_chunk)
    except TimeoutError:
        raise
    except (OSError, ValueError):
        raise CollectionError("network") from None
    if count == 0 or length is not None and count != length:
        raise CollectionError("network")


def _decode(fd, spec, deadline):
    # ffprobe decodes every frame for frame entries. Bound output even on malformed files.
    argv = [
        "prlimit", "--as=1073741824", "--", "ffprobe", "-v", "error", "-max_alloc", "67108864",
        "-protocol_whitelist", "file", "-threads", "1", "-max_pixels", "8294400",
        "-err_detect", "crccheck+explode", "-f", spec.demuxer, "-count_frames", "-show_entries",
        "frame=width,height,best_effort_timestamp_time:stream=codec_name,codec_type,width,height,"
        "avg_frame_rate,sample_aspect_ratio,nb_frames,nb_read_frames,duration:format=duration:"
        "format_tags=major_brand:stream_side_data=rotation",
        "-of", "json", f"/proc/self/fd/{fd}",
    ]
    try:
        remaining(deadline)
        proc = process.run(argv, stdin=subprocess.DEVNULL, pass_fds=(fd,),
                           env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, timeout=deadline - monotonic(),
                           output_limit=65536, on_stderr=lambda _: None)
        if proc.returncode or proc.stderr:
            raise CollectionError("format")
        data = json.loads(proc.stdout)
        if len(data["streams"]) != 1:
            raise CollectionError("spec")
        stream = data["streams"][0]
        frames = data["frames"]
        if (stream["codec_type"] != "video" or stream["codec_name"] != spec.codec
                or stream.get("sample_aspect_ratio", "1:1") != "1:1"
                or any(row.get("rotation", 0) for row in stream.get("side_data_list", []))
                or int(stream["nb_read_frames"]) != len(frames)
                or any((item["width"], item["height"]) != (spec.width, spec.height)
                       for item in [stream, *frames])):
            raise CollectionError("spec")
        if not spec.seconds:
            if len(frames) != 1:
                raise CollectionError("spec")
            return 1, 0
        # Preserve measured duration. The three probes all returned one extra frame.
        count = len(frames)
        container = data["format"]
        if container["tags"]["major_brand"] not in ("isom", "mp41", "mp42", "iso5", "iso6"):
            raise CollectionError("format")
        duration = Fraction(stream["duration"])
        if (count not in (24 * spec.seconds, 24 * spec.seconds + 1)
                or int(stream.get("nb_frames", count)) != count or Fraction(stream["avg_frame_rate"]) != 24
                or abs(duration - Fraction(count, 24)) > Fraction(1, 10**6)
                or abs(Fraction(container["duration"]) - duration) > Fraction(1, 1000)
                or any(abs(Fraction(item["best_effort_timestamp_time"]) - Fraction(i, 24)) > Fraction(1, 10**6)
                       for i, item in enumerate(frames))):
            raise CollectionError("spec")
        return count, round(duration * 10**6)
    except (KeyError, TypeError, ValueError, ZeroDivisionError, process.OutputLimitExceeded):
        raise CollectionError("format") from None


def _check_boxes(fd, size):
    # A decoder may ignore a truncated trailing MP4 index if frames are intact.
    offset = 0
    for _ in range(512):
        header = os.pread(fd, 16, offset)
        length = int.from_bytes(header[:4], "big")
        if length == 1:
            length = int.from_bytes(header[8:16], "big")
            if length < 16:
                raise CollectionError("format")
        if length < 8 or offset + length > size:
            raise CollectionError("format")
        offset += length
        if offset == size:
            return
    raise CollectionError("format")


def _inspect(file, path, spec, expected, deadline):
    fd = file.fileno()
    before = os.fstat(fd)
    if not 0 < before.st_size <= spec.limit:
        raise CollectionError("too_large" if before.st_size else "format")
    file.seek(0)
    digest = hashlib.sha256()
    left = before.st_size
    while left:
        remaining(deadline)
        chunk = file.read(min(left, _CHUNK))
        if not chunk:
            raise CollectionError("storage")
        left -= len(chunk)
        digest.update(chunk)
    sha256 = digest.hexdigest()
    if expected is not None and expected != sha256:
        raise CollectionError("digest")
    head = os.pread(fd, 12, 0)
    tail = os.pread(fd, 12, max(0, before.st_size - 12))
    if (spec.codec == "png" and (not head.startswith(b"\x89PNG\r\n\x1a\n") or tail != b"\0\0\0\0IEND\xaeB\x60\x82")
            or spec.codec == "mjpeg" and (not head.startswith(b"\xff\xd8\xff") or not tail.endswith(b"\xff\xd9"))
            or spec.codec == "h264" and head[4:8] != b"ftyp"):
        raise CollectionError("format")
    if spec.codec == "h264":
        _check_boxes(fd, before.st_size)
    frames, duration = _decode(fd, spec, deadline)
    remaining(deadline)
    if os.fstat(fd).st_ctime_ns != before.st_ctime_ns:
        raise CollectionError("storage")
    return CollectedOutput(path, sha256, before.st_size, spec.mime, spec.width, spec.height, frames, duration, False)


def _verify(parent, path, spec, expected, deadline):
    entry = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(entry.st_mode):
        raise CollectionError("storage")
    fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or info.st_mode & 0o077 or not os.path.samestat(info, entry)):
            raise CollectionError("storage")
        output = _inspect(file, path, spec, expected, deadline)
        if not os.path.samestat(info, os.stat(path.name, dir_fd=parent, follow_symlinks=False)):
            raise CollectionError("storage")
        return output


def verify_output(adapter: DirectMediaAdapter, intent: MediaIntent, path: Path, *,
                  deadline: float, expected_sha256: str) -> CollectedOutput:
    """Revalidate a private, digest-bound file offline. No call to a provider."""
    if expected_sha256 is None or not isinstance(path, Path):
        raise CollectionError("identity")
    with _budget(adapter, deadline, expected_sha256) as end, _directory(path.parent) as parent:
        return _verify(parent, path, _spec(adapter, intent), expected_sha256, end)


def _stage(stack, directory, adapter, spec, expected_sha256, end):
    parent = stack.enter_context(_directory(directory))
    key = json.dumps(asdict(adapter.scope), sort_keys=True).encode()
    path = directory / (hashlib.sha256(key).hexdigest() + "." + spec.extension)
    if expected_sha256 is not None:
        try:
            return _verify(parent, path, spec, expected_sha256, end)
        except FileNotFoundError:
            pass
    try:
        require_data_path(directory)
        require_space(directory, spec.limit)
    except (OperationError, RuntimeError):
        raise CollectionError("storage") from None
    fd = os.open(".", os.O_TMPFILE | os.O_RDWR, 0o600, dir_fd=parent)
    return parent, path, stack.enter_context(os.fdopen(fd, "w+b"))


def _finish(parent, path, file, spec, expected, end):
    file.flush()
    os.fsync(file.fileno())
    output = _inspect(file, path, spec, expected, end)
    try:
        os.link(f"/proc/self/fd/{file.fileno()}", path.name, dst_dir_fd=parent, follow_symlinks=True)
    except FileExistsError:
        return _verify(parent, path, spec, output.sha256, end)
    os.fsync(parent)
    return output


async def collect_output(adapter: DirectMediaAdapter, intent: MediaIntent, result: Result, directory: Path, *,
                         allowed_hosts: frozenset[str], deadline: float,
                         expected_sha256: str | None = None, before_verify=None) -> CollectedOutput:
    """One collection only. A trusted digest permits re-entry without downloading."""
    with _budget(adapter, deadline, expected_sha256) as end:
        spec = await run_local(_spec, adapter, intent)
        if (type(result) is not Result or result.state != "succeeded" or result.issue or result.incident
                or result.candidate_task_id or type(result.artifact) is not (bytes if spec.codec == "png" else str)):
            raise CollectionError("identity")
        prior = result.accepted
        if spec.seconds:
            if (type(prior) is not AcceptedRequest or prior.route != adapter.route
                    or prior.request_id != adapter.scope.request or not prior.provider_task_id):
                raise CollectionError("identity")
        elif prior is not None:
            raise CollectionError("identity")
        # Nothing visible until fsync and full validation, even on cancellation.
        stack = ExitStack()
        try:
            staged = await run_local(_stage, stack, directory, adapter, spec, expected_sha256, end)
            if isinstance(staged, CollectedOutput):
                return staged
            parent, path, file = staged
            if spec.codec == "png":
                if len(result.artifact) > spec.limit:
                    raise CollectionError("too_large")
                await run_local(file.write, result.artifact)
            else:
                await _download(result.artifact, allowed_hosts, file, spec, end)
            if before_verify is not None:
                await run_local(before_verify)
            return await run_local(_finish, parent, path, file, spec, expected_sha256, end)
        finally:
            await run_local(stack.close)

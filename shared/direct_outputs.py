"""Collect one authorized direct-media receipt into a private Linux staging directory.

No task creation, provider credentials, archive writes or settlement. The caller
owns admission, durable identity, retention and the fenced handoff to storage.
"""

import asyncio
from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass
from fractions import Fraction
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
from threading import BoundedSemaphore
from time import monotonic
from urllib.parse import urlsplit

from . import direct_clips, process
from .direct_media import DirectMediaAdapter, MediaIntent, Result
from .direct_media_http import download
from .direct_local import limit_io, run_local, run_sql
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
        self.validation_retry = None  # Host scheduling hint after a committed diagnostic only.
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
    audio_rates: tuple[int, ...] = ()
    inline: bool = False


def _spec(adapter, intent, recovered_edit=False):
    if type(adapter) is not DirectMediaAdapter:
        raise CollectionError("identity")
    # Use the same exact combination as submission. No fresh provider request.
    try:
        if recovered_edit or intent.mode == "batch_edit_image":
            if intent.mode not in ("edit_image", "batch_edit_image") or intent.reference_png is not None:
                raise CollectionError("identity")
            adapter.validate_profile(intent, reference_images=1)
        elif intent.mode in direct_clips.MODES:
            adapter.validate_profile(intent, reference_images=direct_clips.image_count(intent))
        else:
            adapter.prepare(intent)
    except ValueError:
        raise CollectionError("identity") from None
    name = adapter.route.ref.route_id
    maximum = value("MAX_UPLOAD_BYTES")
    if adapter.route.adapter.role == "image":
        width, height = map(int, intent.resolution.split("x"))
        if name == "openai-image" or intent.mode == "batch_edit_image":
            return _Spec("png", "png_pipe", "image/png", "png", min(maximum, 18_000_000), width, height,
                         inline=name == "openai-image")
        return _Spec("mjpeg", "jpeg_pipe", "image/jpeg", "jpg", min(maximum, 18_000_000), width, height)
    from . import direct_gesture
    width, height = (864, 496) if name == "ark-video" else (854, 480)
    if name == "happywan" and intent.mode == direct_gesture.MODE:
        width, height = 720, 1280
    rates = ()
    if intent.enable_audio:
        rates = (32000,) if name == "ark-video" else (48000,)
        if name == "ark-video" and intent.mode == "text_to_video" and intent.duration_sec == 5:
            rates = (32000, 44100)
    return _Spec("h264", "mov", "video/mp4", "mp4", min(maximum, 50_000_000), width, height, intent.duration_sec,
                 rates)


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


async def _capture(proc, deadline, *, output_limit=65536):
    """Read raw, non-blocking pipes with a single combined limit and no read-ahead."""
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    pipes = {proc.stdout, proc.stderr}
    stdout = bytearray()
    if type(output_limit) is not int or not 0 < output_limit <= 65536:
        raise ValueError("invalid media probe output limit")
    left = output_limit
    try:
        for pipe in pipes:
            os.set_blocking(pipe.fileno(), False)
            loop.add_reader(pipe.fileno(), ready.set)
        while pipes:
            await ready.wait()
            ready.clear()
            remaining(deadline)
            for pipe in tuple(pipes):
                try:
                    data = os.read(pipe.fileno(), left + 1)
                except BlockingIOError:
                    continue
                if not data:
                    loop.remove_reader(pipe.fileno())
                    pipes.remove(pipe)
                    continue
                left -= len(data)
                if left < 0 or pipe is proc.stderr:
                    # Any diagnostic from ffprobe -v error invalidates the file.
                    raise CollectionError("format")
                stdout.extend(data)
    finally:
        for pipe in pipes:
            loop.remove_reader(pipe.fileno())
    # Closed pipes alone do not prove termination.
    while proc.poll() is None:
        await asyncio.sleep(.005)
    if proc.returncode:
        raise CollectionError("format")
    return stdout


async def _kill_probe(proc):
    # This process only reads the private fd. No writes require a soft stop.
    process.kill_group(proc, signal.SIGKILL)
    cancelled = False
    while proc.poll() is None:
        try:
            await asyncio.sleep(.005)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError


async def _probe(argv, fd, deadline, *, output_limit=65536):
    proc = None

    def spawn():
        nonlocal proc
        remaining(deadline)
        # Store the handle before returning. run_local waits through repeated
        # cancellation, so even a cancellation during Popen reaches cleanup.
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, pass_fds=(fd,),
                                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                start_new_session=True, bufsize=0)

    async with limit_io("verify", deadline):
        remaining(deadline)
        try:
            async with asyncio.timeout(deadline - monotonic()):
                await run_local(spawn)
                if output_limit == 65536:
                    return await _capture(proc, deadline)
                return await _capture(proc, deadline, output_limit=output_limit)
        finally:
            if proc is not None:
                try:
                    if proc.returncode is None:
                        await _kill_probe(proc)
                finally:
                    proc.stdout.close()
                    proc.stderr.close()


def _compact_frames(raw):
    # ffprobe emits fields in section order, with an empty suffix for side data.
    frames = []
    for line in raw.decode("ascii").splitlines():
        if not line:
            continue
        fields = line.rstrip(",").split(",")
        if fields[0] == "video":
            kind, pts, width, height = fields
            frame = {"width": int(width), "height": int(height)}
        elif fields[0] == "audio":
            kind, pts = fields
            frame = {}
        else:
            raise CollectionError("format")
        frame.update(media_type=kind, best_effort_timestamp_time=pts)
        frames.append(frame)
    return frames


async def _measure(fd, spec, deadline):
    base = [
        "prlimit", "--as=1073741824", "--", "ffprobe", "-v", "error", "-max_alloc", "67108864",
        "-protocol_whitelist", "file", "-threads", "1", "-max_pixels", "8294400",
        "-err_detect", "crccheck+explode", "-f", spec.demuxer,
    ]
    file = f"/proc/self/fd/{fd}"
    streams = ("stream=codec_name,codec_type,channels,sample_rate,width,height,"
               "avg_frame_rate,sample_aspect_ratio,nb_frames,nb_read_frames,duration:format=duration:"
               "format_tags=major_brand:stream_side_data=rotation")
    frames = "frame=media_type,width,height,best_effort_timestamp_time"
    # Preserve the single pass for small artifacts. Large JSON per-frame reports
    # would exceed the existing 64 KiB limit even for an approved 22 s clip.
    separate = spec.seconds > 8 or bool(spec.audio_rates) and spec.seconds > 4
    entries = streams if separate else frames + ":" + streams
    args = [*base, "-count_frames", "-show_entries", entries, "-of", "json", file]
    data = json.loads(await _probe(args, fd, deadline))
    if separate:
        args = [*base, "-show_entries", frames + ":frame_side_data=", "-of", "csv=p=0", file]
        data["frames"] = _compact_frames(await _probe(args, fd, deadline))
    return data


async def _check_audio(fd, seconds, duration, deadline):
    args = ["prlimit", "--as=1073741824", "--", "ffmpeg", "-v", "error", "-nostdin",
            "-xerror", "-threads", "1", "-max_alloc", "67108864", "-protocol_whitelist", "file",
            "-f", "mov", "-enable_drefs", "0", "-use_absolute_path", "0",
            "-i", f"/proc/self/fd/{fd}", "-map", "0:a:0", "-filter_threads", "1"]
    if seconds <= 4:
        pcm = await _probe([*args, "-ac", "1", "-ar", "4000", "-f", "s16le", "pipe:1"], fd, deadline)
        if abs(len(pcm) - round(duration * 8000)) > 800 or not any(pcm):
            raise CollectionError("spec")
        return
    # Observe all samples of the same mono s16 PCM without piping the whole
    # recording. reset=0 keeps cumulative extrema and count across all blocks.
    filters = ("aresample=4000:osf=s16:ochl=mono,asetnsamples=n=4096:p=0,"
               "astats=metadata=1:reset=0:measure_perchannel=none:"
               "measure_overall=Number_of_samples+Min_level+Max_level,ametadata=print:file=-")
    stats = await _probe([*args, "-af", filters, "-f", "null", "-"], fd, deadline)
    final = stats.decode("ascii").splitlines()[-3:]
    levels = {}
    for line in final:
        match = re.fullmatch(r"lavfi\.astats\.Overall\.(Min_level|Max_level|Number_of_samples)=(-?[0-9]{1,9})\.000000", line)
        if not match:
            raise CollectionError("format")
        levels[match[1]] = int(match[2])
    low, high = levels["Min_level"], levels["Max_level"]
    if (not -32768 <= low <= high <= 32767 or low == high == 0
            or abs(levels["Number_of_samples"] - duration * 4000) > 400):
        raise CollectionError("spec")


async def _decode(fd, spec, deadline):
    try:
        data = await _measure(fd, spec, deadline)
        if len(data["streams"]) != 1 + int(bool(spec.audio_rates)):
            raise CollectionError("spec")
        stream = data["streams"][0]
        frames = data["frames"]
        if spec.audio_rates:
            audio = data["streams"][1]
            rate = int(audio["sample_rate"])
            samples = [frame for frame in frames if frame.get("media_type") == "audio"]
            frames = [frame for frame in frames if frame.get("media_type") == "video"]
            if (audio["codec_type"] != "audio" or audio["codec_name"] != "aac" or audio["channels"] != 2
                    or rate not in spec.audio_rates
                    or not samples or int(audio["nb_read_frames"]) != len(samples)
                    or abs(Fraction(samples[0]["best_effort_timestamp_time"])) > Fraction(1, rate)
                    or len(samples) + len(frames) != len(data["frames"])
                    or abs(Fraction(audio["duration"]) - Fraction(stream["duration"])) > Fraction(2048, rate)):
                raise CollectionError("spec")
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
                or abs(Fraction(container["duration"]) - max(duration, Fraction(audio["duration"])
                                                            if spec.audio_rates else duration)) > Fraction(1, 1000)
                or any(abs(Fraction(item["best_effort_timestamp_time"]) - Fraction(i, 24)) > Fraction(1, 10**6)
                       for i, item in enumerate(frames))):
            raise CollectionError("spec")
        if spec.audio_rates:
            await _check_audio(fd, spec.seconds, duration, deadline)
        return count, round(duration * 10**6)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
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


def _hash_file(file, spec, expected, deadline, existing):
    if not existing:
        file.flush()
        os.fsync(file.fileno())
    fd = file.fileno()
    before = os.fstat(fd)
    if (not stat.S_ISREG(before.st_mode) or before.st_uid != os.geteuid()
            or before.st_nlink != int(existing) or before.st_mode & 0o077):
        raise CollectionError("storage")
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
    return before, sha256


def _open_existing(stack, parent, path):
    entry = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(entry.st_mode):
        raise CollectionError("storage")
    fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    file = stack.enter_context(os.fdopen(fd, "rb"))
    info = os.fstat(fd)
    if not os.path.samestat(info, entry):
        raise CollectionError("storage")
    return file


def _confirm(parent, path, file, before, existing, deadline):
    remaining(deadline)
    fd = file.fileno()
    if os.fstat(fd).st_ctime_ns != before.st_ctime_ns:
        raise CollectionError("storage")
    if existing:
        if not os.path.samestat(before, os.stat(path.name, dir_fd=parent, follow_symlinks=False)):
            raise CollectionError("storage")
    else:
        try:
            os.link(f"/proc/self/fd/{fd}", path.name, dst_dir_fd=parent, follow_symlinks=True)
        except FileExistsError:
            return False
        os.fsync(parent)
    return True


async def _inspect(stack, parent, path, file, spec, expected, deadline, *, existing):
    before, sha256 = await run_local(_hash_file, file, spec, expected, deadline, existing)
    frames, duration = await _decode(file.fileno(), spec, deadline)
    if not await run_local(_confirm, parent, path, file, before, existing, deadline):
        # A concurrent writer won the one link. Recheck its bytes, never replace.
        winner = await run_local(_open_existing, stack, parent, path)
        return await _inspect(stack, parent, path, winner, spec, sha256, deadline, existing=True)
    return CollectedOutput(path, sha256, before.st_size, spec.mime, spec.width, spec.height, frames, duration, bool(spec.audio_rates))


async def _offline(adapter, intent, path, deadline, expected):
    with _budget(adapter, deadline, expected) as end:
        stack = ExitStack()
        try:
            parent = await run_local(stack.enter_context, _directory(path.parent))
            file = await run_local(_open_existing, stack, parent, path)
            spec = await run_local(_spec, adapter, intent)
            return await _inspect(stack, parent, path, file, spec, expected, end, existing=True)
        finally:
            await run_local(stack.close)


def verify_output(adapter: DirectMediaAdapter, intent: MediaIntent, path: Path, *,
                  deadline: float, expected_sha256: str) -> CollectedOutput:
    """Synchronous offline entry point for a private, digest-bound file."""
    if expected_sha256 is None or not isinstance(path, Path):
        raise CollectionError("identity")
    return asyncio.run(_offline(adapter, intent, path, deadline, expected_sha256))


def _stage(stack, directory, adapter, spec, expected_sha256):
    parent = stack.enter_context(_directory(directory))
    key = json.dumps(asdict(adapter.scope), sort_keys=True).encode()
    path = directory / (hashlib.sha256(key).hexdigest() + "." + spec.extension)
    if expected_sha256 is not None:
        try:
            file = _open_existing(stack, parent, path)
        except FileNotFoundError:
            pass
        else:
            return parent, path, file, True
    try:
        require_data_path(directory)
        require_space(directory, spec.limit)
    except (OperationError, RuntimeError):
        raise CollectionError("storage") from None
    fd = os.open(".", os.O_TMPFILE | os.O_RDWR, 0o600, dir_fd=parent)
    return parent, path, stack.enter_context(os.fdopen(fd, "w+b")), False


async def collect_output(adapter: DirectMediaAdapter, intent: MediaIntent, result: Result, directory: Path, *,
                         allowed_hosts: frozenset[str], deadline: float,
                         expected_sha256: str | None = None, before_verify=None, recovered_edit=False) -> CollectedOutput:
    """One collection only. A trusted digest permits re-entry without downloading."""
    with _budget(adapter, deadline, expected_sha256) as end:
        spec = await run_local(_spec, adapter, intent, recovered_edit)
        if (type(result) is not Result or result.state != "succeeded" or result.issue or result.incident
                or result.candidate_task_id or type(result.artifact) is not (bytes if spec.inline else str)):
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
            parent, path, file, existing = await run_local(_stage, stack, directory, adapter, spec, expected_sha256)
            if existing:
                return await _inspect(stack, parent, path, file, spec, expected_sha256, end, existing=True)
            if spec.inline:
                if len(result.artifact) > spec.limit:
                    raise CollectionError("too_large")
                await run_local(file.write, result.artifact)
            else:
                await _download(result.artifact, allowed_hosts, file, spec, end)
            if before_verify is not None:
                await run_sql(before_verify)
            return await _inspect(stack, parent, path, file, spec, expected_sha256, end, existing=False)
        finally:
            await run_local(stack.close)

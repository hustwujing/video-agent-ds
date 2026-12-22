"""Standalone helper API for code written by the sandbox Agent."""

from __future__ import annotations

import json
import hashlib
import inspect
import math
import os
import re
import struct
import subprocess
import sys
import tempfile
import time
from threading import Thread
from pathlib import Path
from typing import Any


def report_progress(message: str) -> bool:
    """Send a public work update (at most 160 characters), not reasoning or task status.

    Describe the next concrete action or an observed result, without code, paths,
    credentials or unverified claims. Report at meaningful changes, not per item.
    False means unavailable/limited; continue work without retrying the report.
    """
    import fcntl
    import stat
    try:
        from task_activity import report_text
    except ModuleNotFoundError:
        from shared.task_activity import report_text
    text = report_text(message)
    path = os.environ.get('XIAOBAI_TASK_REPORT', '')
    if not text or not path:
        return False
    record = (json.dumps({'text': text}, ensure_ascii=False) + '\n').encode()
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, 'ab', buffering=0) as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size + len(record) > 65536:
                return False
            return stream.write(record) == len(record)
    except OSError:
        return False


def load_context() -> dict[str, Any]:
    """Load the read-only editing context manifest injected by the sandbox."""
    ctx_path = os.environ.get("EDIT_CONTEXT_JSON", "").strip()
    if not ctx_path:
        raise RuntimeError("EDIT_CONTEXT_JSON is not set in environment")
    return json.loads(Path(ctx_path).read_text(encoding="utf-8"))


def input_files() -> list[dict[str, Any]]:
    """Return authorized staged files from the host's bounded input manifest."""
    context = load_context()
    result, seen = [], set()
    for group in ("inputs", "workspace_inputs", "uploads"):
        for item in context.get(group) or []:
            if not isinstance(item, dict):
                continue
            path = str(item.get("local_path") or "").strip()
            if path and path not in seen and Path(path).is_file():
                result.append(item)
                seen.add(path)
    return result


def require_input(*, ref: str | None = None, role: str | None = None, suffix: str | None = None) -> Path:
    """Select one authorized file by exact reference or an existing selector."""
    selectors = {key: value for key, value in {'ref': ref, 'role': role, 'suffix': suffix}.items() if value is not None}
    if any(not isinstance(value, str) or not value or len(value) > (1010 if key == 'ref' else 1000) for key, value in selectors.items()):
        raise ValueError("Input selectors must be nonempty bounded strings (ref: 1010 characters; role/suffix: 1000)")
    matches = []
    for item in input_files():
        path = Path(str(item['local_path']))
        roles = item.get('roles') or ([item.get('role')] if item.get('role') else [])
        source_ref = item.get('input_ref') or item.get('ref')
        if not source_ref and item.get('upload_id'):
            source_ref = 'asset:' + str(item['upload_id'])
        if not source_ref and item.get('path'):
            source_ref = 'workspace:' + str(item['path'])
        name = str(item.get('path') or item.get('filename') or path.name)
        if ref and ref != source_ref:
            continue
        if role and role not in roles:
            continue
        if suffix and not (name.endswith(suffix) or path.name.endswith(suffix)):
            continue
        matches.append(path)
    if len(matches) != 1:
        detail = json.dumps(selectors, ensure_ascii=False)[:1200]
        raise FileNotFoundError(f"edit_input_selector: matched {len(matches)} authorized files; selectors={detail}; "
                                "use an exact selected ref; role requires an explicit manifest binding")
    return matches[0]


def work_dir() -> Path:
    """Return the writable scratch working directory for temporary intermediate files."""
    raw = os.environ.get("WORK_DIR", "").strip()
    p = Path(raw) if raw else Path.cwd()
    p.mkdir(parents=True, exist_ok=True)
    return p


def artifact_path(name: str) -> Path:
    """Return a declared file delivery path. For scratch files use work_dir()."""
    if os.environ.get("EDIT_RESULT_MODE") == "text":
        raise ValueError("本次仅交付正文。临时文件请写入 work_dir()，最终正文用 finish_task 的 summary 提交。")
    root = os.environ.get("EDIT_ARTIFACT_DIR")
    if not root:
        raise RuntimeError("This editing runtime does not provide an artifact directory")
    if (not isinstance(name, str) or not name or len(name) > 120 or name.startswith(".")
            or name != name.strip() or any(ord(char) < 32 or char in "/\\" for char in name)):
        raise ValueError("Artifact name must be a single visible filename")
    return Path(root) / name


def _write_json(target: Path, value: dict[str, Any], limit: int) -> None:
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, default=os.fspath).encode()
    if len(data) > limit:
        raise ValueError(f"回执编码后共 {len(data)} 个 UTF-8 字节，上限 {limit}。请精简内容后重新提交回执。")
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
        name = Path(handle.name)
        handle.write(data)
    try:
        name.replace(target)
    finally:
        name.unlink(missing_ok=True)


def finish_task(status: str, summary: str = "", *, missing_inputs=None, deviations=None) -> None:
    """Seal the v2 task outcome. Missing dependencies must be reported as blocked."""
    from task_contract import validate_status
    value = validate_status({'status': status, 'summary': summary,
                             'missing_inputs': missing_inputs or [], 'deviations': deviations or []})
    if status == 'completed' and os.environ.get("EDIT_RESULT_MODE") == "text":
        if not summary.strip():
            raise ValueError("正文交付需要非空 summary，请提交实际结论。")
        root = os.environ.get("EDIT_ARTIFACT_DIR")
        if root:
            with os.scandir(root) as entries:
                if next(entries, None) is not None:
                    raise ValueError("正文交付目录必须为空。将本次生成的中间文件移至 work_dir()，再提交正文。")
    target = os.environ.get('XIAOBAI_TASK_RESULT_JSON')
    if not target:
        raise RuntimeError('This runtime has no structured task result channel')
    _write_json(Path(target), value, 8192)


def progress(message: str | float = "", *args, phase: str | None = None, percent: int | float | None = None) -> None:
    """Publish an editing phase and optional measured percentage."""
    if args:
        if len(args)!=1 or not isinstance(message,(int,float)) or not isinstance(args[0],str):
            raise TypeError('progress accepts progress(message, *, phase, percent) or progress(fraction, message)')
        if percent is not None:raise TypeError('percent must not be supplied twice')
        percent=float(message)*100 if 0<=float(message)<=1 else float(message);message=args[0]
    if percent is not None:
        if not isinstance(percent,(int,float)) or not 0<=float(percent)<=100:raise ValueError("Editing progress percentage is out of range")
        percent=int(round(float(percent)))
    target = os.environ.get("EDIT_PROGRESS_JSON")
    if target and phase in {"analyzing", "transforming", "rendering", "checking"}:
        _write_json(Path(target), {"phase": phase, "percent": percent}, 1024)
    if not message:
        return
    payload = json.dumps({"stage": "sandbox_code", "message": str(message)}, ensure_ascii=False)
    print(f"[PROGRESS] {payload}", file=sys.stderr, flush=True)


def _still_image_container(source: str) -> bool:
    try:
        path = Path(source)
        if not path.is_file():
            return False
        with path.open("rb") as image:
            header = image.read(128)
    except (OSError, ValueError):
        return False
    return (header[4:8] == b"ftyp" and
            any(header[offset:offset + 4] in {b"heic", b"heix", b"heim", b"heis", b"avif"}
                for offset in (8, *range(16, len(header), 4))))


def segment_filters(intervals: list[tuple[float, float]], *, output_fps: int | float | None = None) -> str:
    """Build -filter_complex for a single synced, zero-based video with audio.

    Supply 1..8 (start, end) pairs in seconds, in desired order. Choose
    frame-aligned cuts inside the source. Output labels [cutv] and [cuta]
    must both be mapped or filtered. No encoding, speed changes or padding.
    Set output_fps for a fixed frame rate before cutting (0.001 <= fps <= 240).
    Do not append an fps filter after concat: FFmpeg 5 can duplicate frames
    to the original end timestamp. Verify saved track durations and frame count.
    """
    if type(intervals) not in (list, tuple) or not 1 <= len(intervals) <= 8:
        raise ValueError("Expected one to eight source intervals")
    cuts = []
    for pair in intervals:
        if type(pair) not in (list, tuple) or len(pair) != 2:
            raise ValueError("Expected a start and end time")
        if not all(type(t) in (int, float) and 0 <= t <= 86400 for t in pair):
            raise ValueError("Use finite source seconds between 0 and 86400")
        start, end = (round(t * 1000000) for t in pair)
        if start >= end:
            raise ValueError("Each interval must span at least one microsecond")
        cuts.append(f"start={start}us:end={end}us")
    graph = []
    video = "[0:v:0]"
    if output_fps is not None:
        if type(output_fps) not in (float, int) or not 0.001 <= output_fps <= 240:
            raise ValueError("Expected a finite frame rate from 0.001 to 240")
        graph.append(f"{video}fps={output_fps:.9f}[cfr]")
        video = "[cfr]"
    size = len(cuts)
    for stream, prefix in (("v",""), ("a","a")):
        origin = video if stream == 'v' else '[0:a:0]'
        if size > 1:
            labels = "".join(f"[{stream}in{i}]" for i in range(size))
            graph.append(f"{origin}{prefix}split={size}{labels}")
        for i, bounds in enumerate(cuts):
            source = f"[{stream}in{i}]" if size > 1 else origin
            target = f"[{stream}out{i}]" if size > 1 else f"[cut{stream}]"
            graph.append(f"{source}{prefix}trim={bounds},{prefix}setpts=PTS-STARTPTS{target}")
    if size > 1:
        pairs = "".join(f"[vout{i}][aout{i}]" for i in range(size))
        graph.append(f"{pairs}concat=n={size}:v=1:a=1[cutv][cuta]")
    return ";".join(graph)


def run_ffmpeg(
    args: list[str],
    *,
    check: bool = True,
    timeout: float | None = None,
    duration_sec: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ffmpeg with `-y -hide_banner` and raise a readable error tail on failure."""
    normalized = [str(arg) for arg in args]
    looped_stills = [
        index + 3 for index in range(len(normalized) - 3)
        if normalized[index:index + 3] == ["-loop", "1", "-i"]
        and _still_image_container(normalized[index + 3])
    ]
    if not looped_stills:
        return _run_ffmpeg(normalized, check=check, timeout=timeout, duration_sec=duration_sec)
    with tempfile.TemporaryDirectory(dir=work_dir()) as directory:
        for index in looped_stills:
            target = Path(directory) / f"still-{index}.png"
            _run_ffmpeg(["-i", normalized[index], "-frames:v", "1", "-threads", "1", str(target)],
                        check=True, timeout=timeout, duration_sec=None)
            normalized[index] = str(target)
        return _run_ffmpeg(normalized, check=check, timeout=timeout, duration_sec=duration_sec)


def _run_ffmpeg(args, *, check, timeout, duration_sec):
    cmd = ["ffmpeg", "-y", "-hide_banner", *args]
    if duration_sec is None:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    else:
        if not math.isfinite(duration_sec) or duration_sec <= 0:
            raise ValueError("Output duration must be finite and positive")
        progress(phase="rendering")
        read_fd, write_fd = os.pipe()

        def publish_progress():
            with os.fdopen(read_fd, encoding="ascii", errors="replace") as source:
                percent = -1
                updated = 0.0
                for line in source:
                    key, _, value = line.strip().partition("=")
                    if key != "out_time_us" or not value.lstrip("-").isdigit():
                        continue
                    current = max(0, min(99, int(int(value) / 1_000_000 / duration_sec * 100)))
                    if current > percent and time.monotonic() - updated >= 1:
                        progress(phase="rendering", percent=current)
                        percent, updated = current, time.monotonic()

        with subprocess.Popen([*cmd[:3], "-progress", f"pipe:{write_fd}", "-nostats", *cmd[3:]],
                              pass_fds=(write_fd,), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True) as process:
            os.close(write_fd)
            reader = Thread(target=publish_progress, daemon=True)
            reader.start()
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
            finally:
                reader.join(timeout=2)
            res = subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)
    if check and res.returncode != 0:
        tail = (res.stderr or res.stdout or "").strip()[-1500:]
        raise RuntimeError(f"ffmpeg exited with code {res.returncode}:\n{tail}")
    return res


def _parse_fps(rate_str: str | None) -> float:
    if not rate_str or rate_str in ("0/0", "0"):
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            return round(float(num) / d, 3) if d > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(rate_str), 3)
    except ValueError:
        return 0.0


def _track_seconds(stream, key):
    if not stream:
        return None
    try:
        seconds = float(stream.get(key))
    except (ValueError, TypeError, OverflowError):
        return None
    if not math.isfinite(seconds) or (key == "duration" and seconds < 0):
        return None
    return seconds


def _positive_int(value):
    if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,17}", value):
        return int(value)
    if type(value) is int and 0 < value < 10**18:
        return value
    return None


def probe(path: str | Path, *, count_frames: bool = False) -> dict[str, Any]:
    """Read container duration_sec and first video/audio stream timestamps in seconds.

    Check video_start_seconds, video_duration_seconds, audio_start_seconds and
    audio_duration_seconds separately. None means absent or unmeasured.
    Set count_frames=True for decoded_video_frames (full scan, 20 s total).
    Use pixel_format and audio_sample_rate for the first tracks. Unmeasured values
    are None. Container duration and declared frame rate do not prove frame count.
    """
    p = Path(path).resolve()
    if not p.is_file():
        raise FileNotFoundError(f"Media file not found: {p}")
    if type(count_frames) is not bool:
        raise TypeError("count_frames must be a boolean")
    args = ["ffprobe", "-v", "error", "-max_streams", "64"]
    if count_frames:
        args.extend(["-threads", "1", "-count_frames"])
    args.extend(["-show_entries",
            "format=duration,size:stream=codec_type,codec_name,width,height,avg_frame_rate,"
            "r_frame_rate,sample_rate,channels,start_time,duration,pix_fmt,nb_read_frames",
            "-of", "json", str(p)])
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        result = subprocess.run(args, stdout=output, stderr=errors, stdin=subprocess.DEVNULL, timeout=20)
        if result.returncode:
            errors.seek(max(0, errors.tell()-400))
            tail = errors.read(400).decode(errors="replace")
            raise RuntimeError(f"ffprobe exited with code {result.returncode}: {tail}")
        if output.tell() > 65536:
            raise RuntimeError("ffprobe metadata exceeds 64 KiB")
        output.seek(0)
        raw = json.loads(output.read(65536))
    streams = raw.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = raw.get("format") or {}
    return {
        "path": str(p.resolve()),
        "duration_sec": round(float(fmt.get("duration") or 0.0), 3),
        "video_start_seconds": _track_seconds(v_stream, "start_time"),
        "video_duration_seconds": _track_seconds(v_stream, "duration"),
        "audio_start_seconds": _track_seconds(a_stream, "start_time"),
        "audio_duration_seconds": _track_seconds(a_stream, "duration"),
        "width": int(v_stream.get("width") or 0),
        "height": int(v_stream.get("height") or 0),
        "fps": _parse_fps(v_stream.get("avg_frame_rate")) or _parse_fps(v_stream.get("r_frame_rate")),
        "video_codec": v_stream.get("codec_name"),
        "decoded_video_frames": _positive_int(v_stream.get("nb_read_frames")) if count_frames else None,
        "pixel_format": v_stream.get("pix_fmt"),
        "audio_sample_rate": _positive_int((a_stream or {}).get("sample_rate")),
        "has_audio": a_stream is not None,
        "audio_codec": a_stream.get("codec_name") if a_stream else None,
        "size_bytes": int(fmt.get("size") or p.stat().st_size),
    }


def _text_font(text: str, deadline: float, cache: dict) -> Path:
    """Check the face actually opened by drawtext, including face zero of a TTC."""
    from remote_worker import probe_command

    needed = sorted({ord(c) for c in text if not c.isspace()}, reverse=True)
    for language in ("zh-cn", "ja", "ko", "en"):
        if language not in cache:
            _, name = probe_command(["fc-match", "-f", "%{file}", f":lang={language}:style=Bold"], deadline)
            cache[language] = None
            if name and Path(name).is_file():
                _, charset = probe_command(["fc-query", "--index", "0", "-f", "%{charset}", name], deadline)
                ranges = []
                for token in charset.split():
                    first, _, last = token.partition("-")
                    ranges.append((int(first, 16), int(last or first, 16)))
                cache[language] = (Path(name).resolve(), ranges)
        candidate = cache[language]
        if candidate is None:
            continue
        path, ranges = candidate
        missing = needed.copy()
        for start, end in ranges:
            if missing and missing[-1] < start:
                break
            while missing and missing[-1] <= end:
                missing.pop()
            if not missing:
                return path
    if time.monotonic() >= deadline:
        raise TimeoutError("Text font lookup exceeded its deadline")
    raise RuntimeError("No suitable Latin or CJK font covers all requested glyphs in the sandbox")


def _card_lines(temp: Path, font: str, size: float, text: str, available: int, deadline: float) -> list[str]:
    """Measure with the same drawtext face, size and shaping settings as the final pass."""
    paragraphs = text.expandtabs(4).split("\n")
    if len(paragraphs) > 64:
        raise ValueError("Text exceeds the 64 line budget")
    widths = {}
    glyphs = sorted(set("".join(paragraphs)))
    # Bound simultaneous FreeType faces and avoid user text in the filter graph.
    batch = min(32, max(1, int(4_194_304 / size ** 2)))
    for offset in range(0, len(glyphs), batch):
        group = glyphs[offset:offset + batch]
        probes = []
        for index, char in enumerate(group):
            name = f"measure-{index}.txt"
            (temp / name).write_text(char, encoding="utf-8")
            # The integer prefix identifies each measurement even if two widths match.
            probes.append(f"drawtext=fontfile={font}:textfile={name}:expansion=none:fontsize={size}:"
                          f"y='print({(index + 1) * 100000}+tw)'")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Text card layout exceeded its deadline")
        run = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-v", "info", "-filter_threads", "1",
                              "-f", "lavfi", "-i", "color=s=16x16:r=1:d=1", "-vf", ",".join(probes),
                              "-frames:v", "1", "-f", "null", "-"], cwd=temp, capture_output=True,
                             text=True, timeout=remaining, check=True)
        for value in re.findall(r"^(\d+)\.0+$", run.stderr, flags=re.MULTILINE):
            number, advance = divmod(int(value), 100000)
            if 1 <= number <= len(group):
                widths[group[number - 1]] = advance
        if any(c not in widths for c in group):
            raise RuntimeError("Unable to measure text with the selected font")
    lines = []
    for paragraph in paragraphs:
        if sum(widths[c] for c in paragraph) <= available:
            lines.append(paragraph)
            continue
        line, used = "", 0
        for token in re.findall(r"[A-Za-z0-9_@#%:/.\-]+|\s+|.", paragraph):
            advance = sum(widths[c] for c in token)
            if used + advance > available and line:
                lines.append(line.rstrip())
                line, used = "", 0
            if not line and token.isspace():
                continue
            for char in token:
                if widths[char] > available:
                    raise ValueError("Font is too large for the text card width")
                if used + widths[char] > available:
                    lines.append(line)
                    line, used = "", 0
                line += char
                used += widths[char]
        if line:
            lines.append(line.rstrip())
    return lines


def _card_background(path: Path, width: int, height: int, bounds: dict, color: str, size: float) -> None:
    """Write one rounded translucent plate for the measured lines, one RGBA row at a time."""
    px, py = max(14, round(size * .46)), max(8, round(size * .26))
    left, right = max(4, bounds["x1"] - px), min(width - 4, bounds["x2"] + 1 + px)
    top, bottom = max(4, bounds["y1"] - py), min(height - 4, bounds["y2"] + 1 + py)
    radius = min(12, max(4, round((bottom - top) * .22)), (right - left) // 2, (bottom - top) // 2)
    pixel = bytes.fromhex(color[1:]) + bytes([143])
    blank = bytes(width * 4)
    with path.open("wb") as output:
        for y in range(height):
            if not top <= y < bottom:
                output.write(blank)
                continue
            dy = max(0, radius - .5 - min(y - top, bottom - y - 1))
            inset = round(radius - math.sqrt(radius ** 2 - dy ** 2))
            output.write(blank[:4 * (left + inset)] + pixel * (right - left - 2 * inset)
                         + blank[4 * (right - inset):])


def _card_frame(temp: Path, inputs: list[str], filters: str, output: str, deadline: float) -> str:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Text card batch exceeded its 30 second deadline")
    result = subprocess.run(["ffmpeg", "-y", "-v", "error", "-filter_complex_threads", "1", *inputs,
                             "-filter_complex", filters, "-map", "[out]", "-frames:v", "1", "-threads", "1",
                             "-pix_fmt", "rgba", output], cwd=temp, capture_output=True, text=True,
                            timeout=remaining)
    if result.returncode:
        raise RuntimeError(f"Text card rendering failed ({result.returncode}): {result.stderr[-400:]}")
    return result.stdout


def caption_image(source: str | Path, text: str, name: str, *, position: str = "bottom") -> Path:
    """Render and validate a single PNG caption in the current sandbox."""
    if not text.strip() or position not in {"top", "center", "bottom"}:
        raise ValueError("Caption text is required. Position must be top, center or bottom.")
    target = artifact_path(name)
    if target.suffix.lower() != ".png":
        raise ValueError("The image caption output must have a .png extension.")
    info = probe(source)
    if not info["width"] or not info["height"]:
        raise ValueError("Could not determine the source image dimensions.")
    if len(text) > 4096:
        raise ValueError("Caption exceeds 4096 characters")
    font = _text_font(text, time.monotonic() + 5, {})
    vertical = {"top": "h*0.06", "center": "(h-th)/2", "bottom": "h-th-h*0.06"}[position]
    with tempfile.TemporaryDirectory(dir=work_dir()) as temp:
        content = Path(temp) / "caption.txt"
        content.write_text(text, encoding="utf-8")
        overlay = (f"drawtext=fontfile='{font}':textfile='{content}':expansion=none:"
                   f"fontcolor=white:fontsize={max(12, round(info['width'] * 0.083))}:borderw=3:"
                   f"bordercolor=black:x=(w-tw)/2:y={vertical}")
        progress(phase="rendering")
        run_ffmpeg(["-v", "error", "-i", source, "-vf", overlay,
                    "-frames:v", "1", "-threads", "1", target], timeout=30)
    progress(phase="checking")
    output = probe(target)
    if (output["width"], output["height"]) != (info["width"], info["height"]):
        raise RuntimeError("Caption output dimensions differ from the source image.")
    return target


def render_text_batch(specs: list[dict[str, Any]]) -> list[Path]:
    """Render bounded transparent CJK cards with the sandbox's FFmpeg and fonts.

    Each spec dict accepts:
      - output: str (target .png path)
      - width: int, height: int
      - text: str
      - fontSize: float (default 42)
      - primaryHex: str (default "#FFFFFF")
      - strokeHex: str (default "#000000")
      - strokeWidth: float (default 4.0)
      - align: "left" | "center" | "right" (default "center")
      - yPosition: "top" | "below_top_badge" | "top_banner" | "upper_mid" | "center" | "middle" | "bottom_banner" | "bottom"
      - boxBgHex: str | None (optional translucent background hex)
    """
    if not isinstance(specs, list) or not 1 <= len(specs) <= 32:
        raise ValueError("Text card batch must contain 1 to 32 specifications")
    scratch = work_dir().resolve()
    roots = [scratch]
    if os.environ.get("EDIT_ARTIFACT_DIR"):
        roots.append(Path(os.environ["EDIT_ARTIFACT_DIR"]).resolve())
    primary = Path(os.environ["OUTPUT_PATH"]).resolve() if os.environ.get("OUTPUT_PATH") else None
    normalized, outputs = [], set()
    pixels = characters = 0
    positions = {"center": "(h-th)/2", "middle": "(h-th)/2", "top": "h*0.04", "below_top_badge": "h*0.14", "top_banner": "h*0.07",
                 "upper_mid": "h*0.28", "bottom_banner": "h-th-h*0.10", "bottom": "h-th-h*0.05"}
    for sp in specs:
        out = Path(sp["output"]).resolve()
        if out != primary and not any(out.is_relative_to(root) for root in roots):
            raise PermissionError("Text card output escapes the work or delivery directory")
        width, height, text = sp["width"], sp["height"], sp["text"]
        if (type(width) is not int or type(height) is not int or not 16 <= width <= 4096
                or not 16 <= height <= 4096 or width * height > 8_388_608):
            raise ValueError("Text card dimensions exceed the supported pixel budget")
        if isinstance(text, str) and len(text) <= 4096:
            text = text.replace("\r\n", "\n").replace("\r", "\n")
        if (not isinstance(text, str) or not text.strip() or len(text) > 4096
                or any(ord(c) < 32 and c not in "\n\t" for c in text)):
            raise ValueError("Text card requires 1 to 4096 characters without control codes")
        pixels += width * height
        characters += len(text)
        if pixels > 67_108_864 or characters > 16384:
            raise ValueError("Text card batch exceeds its pixel or text budget")
        if out.suffix.lower() != ".png" or out in outputs:
            raise ValueError("Each text card must have a distinct PNG output")
        outputs.add(out)
        size, stroke = float(sp.get("fontSize", 42)), float(sp.get("strokeWidth", 4))
        if not math.isfinite(size) or not 8 <= size <= 1024 or not math.isfinite(stroke) or not 0 <= stroke <= 32:
            raise ValueError("Text font size or stroke width is outside the supported range")
        colors = [sp.get("primaryHex", "#FFFFFF"), sp.get("strokeHex", "#000000"), sp.get("boxBgHex")]
        if any(not isinstance(c, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", c) for c in colors if c is not None):
            raise ValueError("Text card colors must use #RRGGBB")
        if colors[0] is None or colors[1] is None:
            raise ValueError("Text and stroke colors are required")
        align, position = sp.get("align", "center"), sp.get("yPosition", "bottom")
        if align not in {"left", "center", "right"} or position not in positions:
            raise ValueError("Unsupported text card alignment or vertical position")
        margin = max(round(width * .06), math.ceil(stroke) + 4)
        normalized.append((out, width, height, text, size, stroke, colors, align, position, margin))
    deadline = time.monotonic() + 30
    cache = {}
    fonts = [_text_font(item[3], deadline, cache) for item in normalized]
    with tempfile.TemporaryDirectory(dir=scratch) as directory:
        temp = Path(directory)
        deliveries = []
        for card, (out, width, height, text, size, stroke, colors, align, position, margin) in enumerate(normalized):
            (temp / f"font-{card}").symlink_to(fonts[card])
            available = width - 2 * margin - 2 * math.ceil(stroke)
            lines = _card_lines(temp, f"font-{card}", size, text, available, deadline)
            if len(lines) > 64 or len(lines) * size * 1.5 + 2 * stroke > height * .8:
                raise ValueError("Text does not fit the card; reduce font size or split the text")
            horizontal = {"left": str(margin), "center": "(w-tw)/2", "right": f"w-tw-{margin}"}[align]
            block_height = (len(lines) - 1) * size * 1.5 + size
            anchor = positions[position].replace("th", str(block_height))
            vertical = f"max(h*0.04,min(h-{block_height}-h*0.04,{anchor}))"
            filters = []
            for index, line in enumerate(lines):
                if not line.strip():
                    continue
                filename = f"text-{index}.txt"
                (temp / filename).write_text(line, encoding="utf-8")
                overlay = (f"drawtext=fontfile=font-{card}:textfile={filename}:expansion=none:fontsize={size}:"
                           f"fontcolor={colors[0]}:bordercolor={colors[1]}:borderw={stroke}:"
                           f"x='{horizontal}':y='{vertical}+{index * size * 1.5}'")
                filters.append(overlay)
            staged = temp / f"card-{card}.png"
            canvas = f"color=c=black@0:s={width}x{height}:r=1:d=1,format=rgba"
            graph = ("[0:v]" + ",".join(filters) + ",split[out][a];"
                     "[a]alphaextract,bbox=min_val=1,metadata=mode=print:file=-,nullsink")
            metadata = _card_frame(temp, ["-f", "lavfi", "-i", canvas], graph, staged.name, deadline)
            bounds = {k: int(v) for k, v in re.findall(r"lavfi\.bbox\.([xy][12])=(\d+)", metadata)}
            if len(bounds) != 4:
                raise RuntimeError("Text card lacks visible glyphs")
            if colors[2]:
                _card_background(temp / "plate.rgba", width, height, bounds, colors[2], size)
                staged.replace(temp / "letters.png")
                _card_frame(temp, ["-f", "rawvideo", "-pixel_format", "rgba", "-video_size", f"{width}x{height}",
                                   "-i", "plate.rgba", "-i", "letters.png"],
                            "[0:v][1:v]overlay=format=rgb[out]", staged.name, deadline)
            with staged.open("rb") as stream:
                header = stream.read(26)
            if (header[:8] != b"\x89PNG\r\n\x1a\n" or len(header) != 26
                    or struct.unpack(">II", header[16:24]) != (width, height) or header[25] != 6):
                raise RuntimeError("Text renderer did not produce the requested RGBA PNG")
            deliveries.append((staged, out))
        for staged, out in deliveries:
            out.parent.mkdir(parents=True, exist_ok=True)
            staged.replace(out)
    return [item[0] for item in normalized]


def render_text_png(
    output_png: str | Path,
    width: int,
    height: int,
    text: str,
    *,
    font_size: float = 42,
    primary_hex: str = "#FFFFFF",
    stroke_hex: str = "#000000",
    stroke_width: float = 4.0,
    align: str = "center",
    y_position: str = "bottom",
    box_bg_hex: str | None = None,
) -> Path:
    """Render a single transparent PNG text overlay using FFmpeg drawtext and a CJK font."""
    paths = render_text_batch(
        [
            {
                "output": str(output_png),
                "width": width,
                "height": height,
                "text": text,
                "fontSize": font_size,
                "primaryHex": primary_hex,
                "strokeHex": stroke_hex,
                "strokeWidth": stroke_width,
                "align": align,
                "yPosition": y_position,
                "boxBgHex": box_bg_hex,
            }
        ]
    )
    return paths[0]


def measure_mask(mask: Any, *, box: tuple[int, int, int, int]) -> dict[str, int]:
    """Measure one decoded frame's 2-D NumPy bool mask [y,x], up to 16,777,216 pixels.

    box=(left,top,right,bottom) uses output coordinates, excluding right/bottom.
    inside counts true pixels in the box, missing_inside counts false ones.
    outside counts all true pixels outside. adjacent is the subset in the
    one-pixel outer ring (including corners), clipped to the image.
    The caller chooses the mask and checks the counts against the task.
    """
    import numpy as np

    if (type(mask) is not np.ndarray or mask.dtype != np.bool_ or mask.ndim != 2
            or not 0 < mask.size <= 16_777_216):
        raise ValueError("Expected one nonempty 2-D NumPy bool mask of at most 16777216 pixels")
    if (not isinstance(box, (tuple, list)) or len(box) != 4
            or any(isinstance(v, bool) or not isinstance(v, (int, np.integer)) for v in box)):
        raise ValueError("Expected integer (left, top, right, bottom) coordinates")
    left, top, right, bottom = map(int, box)
    height, width = mask.shape
    if not (0 <= left < right <= width and 0 <= top < bottom <= height):
        raise ValueError("Box must be nonempty and inside the decoded image")
    inside = int(np.count_nonzero(mask[top:bottom, left:right]))
    # Count views separately. Opposite axes have different lengths on a
    # non-square box, and counting edges individually can double-count corners.
    expanded = mask[max(0, top - 1):min(height, bottom + 1),
                    max(0, left - 1):min(width, right + 1)]
    return {
        "inside": inside,
        "missing_inside": (right - left) * (bottom - top) - inside,
        "outside": int(np.count_nonzero(mask)) - inside,
        "adjacent": int(np.count_nonzero(expanded)) - inside,
    }


def api_reference() -> dict[str, Any]:
    """Describe this exact sandbox helper bundle without executing user code."""
    functions = {}
    for name, function in sorted(globals().items()):
        if (not name.startswith("_") and inspect.isfunction(function)
                and function.__module__ == __name__):
            functions[name] = {"signature": name + str(inspect.signature(function)),
                               "description": inspect.getdoc(function) or ""}
    reference = {
        "module": "edit_kit",
        "sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "functions": functions,
        "usage": [
            "用 report_progress 简短主动通报当前动作或已观察到的结果；开始工作、主要步骤变化、验证结果时调用，可放在实际处理脚本中。不要循环播报，不输出推理/脚本/内部路径，不把通报当作完成回执。",
            "先用 load_context() 读取本任务 inputs、capabilities 和 helper_api；只处理已选输入，不能猜测路径或依赖。",
            "inputs 中的 input_ref/ref 是素材身份，local_path 是实际文件路径；require_input 返回 pathlib.Path。Path.replace 是移动文件，字符串替换须先 str(path)。",
            "任意类型附件都保留原字节；根据实际格式选处理方法，不能把所有输入当作图片或视频。",
            "中间文件写 work_dir()。仅 files 模式用 artifact_path(约定文件名)，text 模式交付目录必须为空。",
            "finish_task 的状态仅为 completed/blocked/failed，summary 引用实测，最多 3000 字符，完整回执最多 8192 个 UTF-8 字节。缺依赖或存在未授权偏离时报告 blocked。",
            "FFmpeg 调用显式传 timeout；render_text_batch 最多 32 张，每张最多 8388608 像素及 4096 字符，批次总计最多 67108864 像素及 16384 字符，30 秒期限。",
        ],
        "examples": {
            "report_progress": "edit_kit.report_progress('正在核对素材尺寸，随后调整排版。')",
            "reorder_video": "graph = edit_kit.segment_filters(intervals, output_fps=target_fps) + ';[cutv]scale=640:-2[v]'; args = ['-i', str(src), '-filter_complex', graph, '-map', '[v]', '-map', '[cuta]', str(target)]",
            "measure_mask": "stats = edit_kit.measure_mask(rgba[..., 3] > 0, box=(left, top, right, bottom))  # 单帧可见像素。视频按帧用符合任务颜色条件的二维布尔数组，分别核验各计数。",
            "verify_media": "info = edit_kit.probe(target, count_frames=True); frames = info['decoded_video_frames']; audio_seconds = info['audio_duration_seconds']",
            "select_input": "ctx = edit_kit.load_context(); src = edit_kit.require_input(ref=ctx['inputs'][0]['input_ref'])",
            "render_text_png": "card = edit_kit.render_text_png(output_png=edit_kit.work_dir() / 'title.png', width=720, height=1280, text='示例标题', font_size=48, primary_hex='#FFFFFF', stroke_hex='#000000', stroke_width=4, y_position='top')",
            "deliver_text": "edit_kit.finish_task('completed', summary='根据实际检查填写结论')",
            "deliver_file": "target = edit_kit.artifact_path('result.txt'); target.write_text('已验证的处理结果', encoding='utf-8'); edit_kit.finish_task('completed', summary='已读回并核验 result.txt')",
        },
    }
    mode = os.environ.get("EDIT_RESULT_MODE")
    if mode == "text":
        reference["examples"].pop("deliver_file")
    elif mode == "files":
        reference["examples"].pop("deliver_text")
    if len(functions) > 32 or len(json.dumps(reference, ensure_ascii=False).encode()) > 24576:
        raise RuntimeError("Sandbox helper reference exceeds its bounded budget")
    return reference

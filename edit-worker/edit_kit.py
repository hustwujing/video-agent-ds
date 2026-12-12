"""Standalone zero-dependency helper kit exposed to sandboxed editing scripts.

Mounted via PYTHONPATH inside `core/edit_script.py` without exposing any internal
`core.*` modules or credentials. Scripts may `import edit_kit` or invoke `ffmpeg`
directly via `subprocess`.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import time
from threading import Thread
from pathlib import Path
from typing import Any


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


def require_input(*, role: str | None = None, suffix: str | None = None) -> Path:
    """Select exactly one staged file; never search outside the input manifest."""
    matches = []
    for item in input_files():
        path = Path(str(item["local_path"]))
        roles = item.get("roles") or ([item.get("role")] if item.get("role") else [])
        name = str(item.get("path") or item.get("filename") or path.name)
        if role and role not in roles:
            continue
        if suffix and not (name.endswith(suffix) or path.name.endswith(suffix)):
            continue
        matches.append(path)
    if len(matches) != 1:
        raise FileNotFoundError(f"Expected one authorized input, found {len(matches)}")
    return matches[0]


def output_path() -> Path:
    """Return the designated output file path where the script must write its result."""
    raw = os.environ.get("OUTPUT_PATH", "").strip()
    if not raw:
        raise RuntimeError("No primary output was requested. Use artifact_path(name) or report(data).")
    return Path(raw)


def work_dir() -> Path:
    """Return the writable scratch working directory for temporary intermediate files."""
    raw = os.environ.get("WORK_DIR", "").strip()
    p = Path(raw) if raw else Path.cwd()
    p.mkdir(parents=True, exist_ok=True)
    return p


def artifact_path(name: str) -> Path:
    """Declare an additional delivery file by writing it inside the artifact directory."""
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
        raise ValueError("Editing report exceeds size limit")
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
        name = Path(handle.name)
        handle.write(data)
    try:
        name.replace(target)
    finally:
        name.unlink(missing_ok=True)


def report(result: dict[str, Any]) -> None:
    """Publish structured execution facts. Path values are serialized as strings."""
    target = os.environ.get("EDIT_REPORT_JSON")
    if not target or not isinstance(result, dict):
        raise ValueError("Editing report must be a JSON object")
    _write_json(Path(target), result, 8192)


def finish_task(status: str, summary: str = "", *, missing_inputs=None, deviations=None) -> None:
    """Seal the v2 task outcome. Missing dependencies must be reported as blocked."""
    from task_contract import validate_status
    value = validate_status({'status': status, 'summary': summary,
                             'missing_inputs': missing_inputs or [], 'deviations': deviations or []})
    target = os.environ.get('XIAOBAI_TASK_RESULT_JSON')
    if not target:
        raise RuntimeError('This runtime has no structured task result channel')
    _write_json(Path(target), value, 8192)


def run_dir() -> Path | None:
    """Return the active run directory (read inputs / outputs), or None in scratch mode."""
    raw = os.environ.get("RUN_DIR", "").strip()
    return Path(raw) if raw else None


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
    payload = json.dumps({"stage": "edit_script", "message": str(message)}, ensure_ascii=False)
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


def probe(path: str | Path) -> dict[str, Any]:
    """Probe a media file with ffprobe and return compact metadata."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Media file not found: {p}")
    r = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration,size:stream=codec_type,codec_name,width,height,avg_frame_rate,r_frame_rate,sample_rate,channels",
            "-of",
            "json",
            str(p),
        ],
        capture_output=True,
        text=True,
        timeout=20.0,
    )
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {p}: {r.stderr[-400:]}")
    raw = json.loads(r.stdout or "{}")
    streams = raw.get("streams") or []
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = raw.get("format") or {}
    return {
        "path": str(p.resolve()),
        "duration_sec": round(float(fmt.get("duration") or 0.0), 3),
        "width": int(v_stream.get("width") or 0),
        "height": int(v_stream.get("height") or 0),
        "fps": _parse_fps(v_stream.get("avg_frame_rate")) or _parse_fps(v_stream.get("r_frame_rate")),
        "video_codec": v_stream.get("codec_name"),
        "has_audio": a_stream is not None,
        "audio_codec": a_stream.get("codec_name") if a_stream else None,
        "size_bytes": int(fmt.get("size") or p.stat().st_size),
    }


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
    font = subprocess.run(["fc-match", "-f", "%{file}", "Noto Sans CJK SC:style=Bold"],
                          capture_output=True, text=True, check=True, timeout=5).stdout.strip()
    if not font or not Path(font).is_file():
        raise RuntimeError("No caption font is available in the sandbox.")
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
    """Render one or more transparent CJK PNG text overlay cards via cached CoreGraphics renderer.

    Each spec dict accepts:
      - output: str (target .png path)
      - width: int, height: int
      - text: str
      - fontSize: float (default 42)
      - primaryHex: str (default "#FFFFFF")
      - strokeHex: str (default "#000000")
      - strokeWidth: float (default 4.0)
      - align: "left" | "center" | "right" (default "center")
      - yPosition: "top" | "below_top_badge" | "top_banner" | "upper_mid" | "bottom_banner" | "bottom"
      - boxBgHex: str | None (optional pill background hex)
    """
    renderer = os.environ.get("RENDER_TEXT_BIN", "").strip()
    if not renderer or not Path(renderer).exists():
        raise RuntimeError("RENDER_TEXT_BIN is not available in this environment")
    normalized: list[dict[str, Any]] = []
    out_paths: list[Path] = []
    for sp in specs:
        out_p = Path(str(sp["output"]))
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_paths.append(out_p)
        normalized.append(
            {
                "output": str(out_p),
                "width": int(sp["width"]),
                "height": int(sp["height"]),
                "text": str(sp["text"]),
                "fontSize": float(sp.get("fontSize", 42)),
                "primaryHex": str(sp.get("primaryHex", "#FFFFFF")),
                "strokeHex": str(sp.get("strokeHex", "#000000")),
                "strokeWidth": float(sp.get("strokeWidth", 4.0)),
                "align": str(sp.get("align", "center")),
                "yPosition": str(sp.get("yPosition", "bottom")),
                "boxBgHex": sp.get("boxBgHex"),
            }
        )
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
        json.dump(normalized, tf, ensure_ascii=False)
        spec_file = Path(tf.name)
    try:
        r = subprocess.run([renderer, str(spec_file)], capture_output=True, text=True, timeout=30.0)
        if r.returncode != 0:
            raise RuntimeError(f"render_text failed ({r.returncode}): {r.stderr[-400:]}")
    finally:
        spec_file.unlink(missing_ok=True)
    return out_paths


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
    """Render a single transparent PNG text overlay card (works without FFmpeg drawtext/libass)."""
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

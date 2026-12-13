"""Standalone zero-dependency helper kit exposed to sandboxed editing scripts.

Mounted via PYTHONPATH inside `core/edit_script.py` without exposing any internal
`core.*` modules or credentials. Scripts may `import edit_kit` or invoke `ffmpeg`
directly via `subprocess`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def load_context() -> dict[str, Any]:
    """Load the read-only editing context manifest injected by the sandbox."""
    ctx_path = os.environ.get("EDIT_CONTEXT_JSON", "").strip()
    if not ctx_path:
        raise RuntimeError("EDIT_CONTEXT_JSON is not set in environment")
    return json.loads(Path(ctx_path).read_text(encoding="utf-8"))


def output_path() -> Path:
    """Return the designated output file path where the script must write its result."""
    raw = os.environ.get("OUTPUT_PATH", "").strip()
    if not raw:
        raise RuntimeError("OUTPUT_PATH is not set in environment")
    return Path(raw)


def work_dir() -> Path:
    """Return the writable scratch working directory for temporary intermediate files."""
    raw = os.environ.get("WORK_DIR", "").strip()
    p = Path(raw) if raw else Path.cwd()
    p.mkdir(parents=True, exist_ok=True)
    return p


def run_dir() -> Path | None:
    """Return the active run directory (read inputs / outputs), or None in scratch mode."""
    raw = os.environ.get("RUN_DIR", "").strip()
    return Path(raw) if raw else None


def progress(message: str | float = "", *args, phase: str | None = None, percent: int | float | None = None) -> None:
    """Emit progress; accepts message-first and common fraction-first forms."""
    if args:
        if len(args)!=1 or not isinstance(message,(int,float)) or not isinstance(args[0],str):
            raise TypeError('progress accepts progress(message, *, phase, percent) or progress(fraction, message)')
        if percent is not None:raise TypeError('percent must not be supplied twice')
        percent=float(message)*100 if 0<=float(message)<=1 else float(message);message=args[0]
    if percent is not None:
        if not isinstance(percent,(int,float)) or not 0<=float(percent)<=100:raise ValueError('progress percent must be 0..100')
        percent=int(round(float(percent)))
    payload = {"stage": "edit_script", "message": str(message)}
    if phase:payload['phase']=str(phase)
    if percent is not None:payload['percent']=percent
    payload = json.dumps(payload, ensure_ascii=False)
    print(f"[PROGRESS] {payload}", file=sys.stderr, flush=True)


def input_files() -> list[dict[str, Any]]:
    """Return authorized staged inputs with real sandbox-local paths."""
    context=load_context();result=[];seen=set()
    for group in ('inputs','workspace_inputs','uploads'):
        for item in context.get(group) or []:
            if not isinstance(item,dict):continue
            path=str(item.get('local_path') or '').strip()
            if path and path not in seen and Path(path).is_file():result.append(item);seen.add(path)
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
        source_ref = item.get('ref')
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


def run_ffmpeg(
    args: list[str],
    *,
    check: bool = True,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run ffmpeg with `-y -hide_banner` and raise a readable error tail on failure."""
    cmd = ["ffmpeg", "-y", "-hide_banner", *[str(a) for a in args]]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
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
    allowed_roots: list[Path] = []
    if os.environ.get("WORK_DIR", "").strip():
        allowed_roots.append(Path(os.environ["WORK_DIR"]).resolve())
    if os.environ.get("OUTPUT_PATH", "").strip():
        allowed_roots.append(Path(os.environ["OUTPUT_PATH"]).resolve().parent)
    if not allowed_roots:
        allowed_roots.append(Path.cwd().resolve())

    normalized: list[dict[str, Any]] = []
    out_paths: list[Path] = []
    for sp in specs:
        width = int(sp["width"])
        height = int(sp["height"])
        if width <= 0 or height <= 0:
            raise ValueError(f"Invalid render_text dimensions: {width}x{height} (must be > 0)")
        out_p = Path(str(sp["output"])).resolve()
        if not any(out_p == root or root in out_p.parents for root in allowed_roots):
            raise PermissionError(f"render_text output path escapes sandbox work/output directory: {out_p}")
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_paths.append(out_p)
        normalized.append(
            {
                "output": str(out_p),
                "width": width,
                "height": height,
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
    for out_p in out_paths:
        if not out_p.exists() or out_p.stat().st_size <= 0:
            raise RuntimeError(f"render_text did not produce a valid non-empty PNG at {out_p}")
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

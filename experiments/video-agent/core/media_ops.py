"""Local ✦0 media preprocessing, content-hash upload cache & QC contact sheet generator.

Uses only stdlib + ffmpeg/ffprobe + updream CLI (zero Pillow dependency).
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
import re
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any, Iterator

from shared import telemetry as obs
from shared.errors import Failure,OperationError,provider_failure,record

from .loader import LIBRARY_ROOT, TEMPLATES_ROOT, allowed_local_media_path,load_blueprint, load_json
from .orchestrator import RUNS_ROOT, _active_take, _run_state_lock, load_run_state, run_dir_of, save_run_state
from .uploads import get_upload


def _is_allowed_local_video_path(path: Path) -> bool:
    return allowed_local_media_path(path)


@contextmanager
def _upload_cache_lock(cache_path: Path) -> Iterator[None]:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = cache_path.with_suffix(".lock")
    fh = lock_file.open("a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_p = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp_p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_p, path)


def _run_cmd(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(args, capture_output=True, text=True)
    if check and proc.returncode != 0:
        obs.capture('media.command','output',{'stderr':proc.stderr[-600:]})
        raise OperationError(Failure('media_conversion_failed',f'媒体读取或转换失败（代码 {proc.returncode}）',
                                     'media_conversion','检查文件编码和完整性，或使用排查编号查看转换日志'))
    return proc


def probe_media(path: Path) -> dict[str, Any]:
    r = _run_cmd(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,width,height",
            "-of",
            "json",
            str(path),
        ]
    )
    data = json.loads(r.stdout)
    streams = data.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    raw_dur = data.get("format", {}).get("duration")
    try:
        dur = float(raw_dur) if raw_dur not in (None, "", "N/A") else 0.0
    except (TypeError, ValueError):
        dur = 0.0
    return {
        "duration_sec": round(dur, 3),
        "width": int(v_stream.get("width") or 0),
        "height": int(v_stream.get("height") or 0),
        "has_audio": a_stream is not None,
    }


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


MIN_REF_VIDEO_PIXELS = 407696
TARGET_UPSCALE_VIDEO_PIXELS = 480000


def strip_audio_lossless(
    src: Path,
    dst: Path,
    trim_ms: tuple[int, int] | None = None,
    strip_audio: bool = True,
    min_video_pixels: int = MIN_REF_VIDEO_PIXELS,
) -> dict[str, Any]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    info = probe_media(src)
    w, h = int(info.get("width") or 0), int(info.get("height") or 0)
    need_upscale = bool(min_video_pixels > 0 and w > 0 and h > 0 and (w * h) < min_video_pixels)
    scale_vf: str | None = None
    new_dims: list[int] | None = None
    if need_upscale:
        import math

        target_px = max(min_video_pixels, TARGET_UPSCALE_VIDEO_PIXELS)
        factor = math.sqrt(target_px / float(w * h))
        new_w = max(300, int(math.ceil((w * factor) / 2.0)) * 2)
        new_h = max(300, int(math.ceil((h * factor) / 2.0)) * 2)
        scale_vf = f"scale={new_w}:{new_h}:flags=lanczos"
        new_dims = [new_w, new_h]

    if trim_ms is None and not need_upscale:
        if not strip_audio:
            return {"src": str(src), "dst": str(src), "action": "keep_original_audio"}
        if not info["has_audio"]:
            return {"src": str(src), "dst": str(src), "action": "already_silent"}
        _run_cmd(["ffmpeg", "-y", "-i", str(src), "-an", "-c:v", "copy", "-movflags", "+faststart", str(dst)])
        return {"src": str(src), "dst": str(dst), "action": "stripped_audio"}

    cmd = ["ffmpeg", "-y"]
    if trim_ms is not None:
        start_s = trim_ms[0] / 1000.0
        cmd += ["-ss", f"{start_s:.3f}"]
    cmd += ["-i", str(src)]
    if trim_ms is not None:
        dur_s = max(0.1, (trim_ms[1] - trim_ms[0]) / 1000.0)
        cmd += ["-t", f"{dur_s:.3f}"]
    if scale_vf:
        cmd += ["-vf", scale_vf]
    cmd += [
        "-c:v",
        "libx264",
        "-crf",
        "18",
        "-preset",
        "fast",
        "-pix_fmt",
        "yuv420p",
    ]
    if strip_audio:
        cmd += ["-an"]
    else:
        cmd += ["-c:a", "aac", "-b:a", "192k"]
    cmd += ["-movflags", "+faststart", str(dst)]
    _run_cmd(cmd)
    action_parts = []
    if trim_ms is not None:
        action_parts.append("trimmed")
    if need_upscale:
        action_parts.append("upscaled")
    if strip_audio:
        action_parts.append("stripped")
    res: dict[str, Any] = {
        "src": str(src),
        "dst": str(dst),
        "action": "_and_".join(action_parts) or "reencoded",
    }
    if trim_ms is not None:
        res["trim_ms"] = list(trim_ms)
    if new_dims is not None:
        res["orig"] = [w, h]
        res["new"] = new_dims
    return res


def _image_has_alpha(src: Path) -> bool:
    """Return True when image pixel format carries an alpha channel (e.g. rgba/pal8/ya8)."""
    try:
        r = _run_cmd(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=pix_fmt",
                "-of",
                "default=nw=1:nk=1",
                str(src),
            ],
            check=False,
        )
        pfmt = (r.stdout or "").strip().lower()
        return any(tok in pfmt for tok in ("rgba", "bgra", "argb", "abgr", "yuva", "ya8", "ya16", "pal8", "gbrap"))
    except Exception:
        return False


def ensure_min_image_side(src: Path, dst: Path, min_side: int = 320) -> dict[str, Any]:
    """Ensure image width/height are >= min_side and flatten alpha (RGBA) onto clean white RGB."""
    info = probe_media(src)
    w, h = info["width"], info["height"]
    has_alpha = _image_has_alpha(src)
    needs_pad = w < min_side or h < min_side
    if not needs_pad and not has_alpha:
        return {"src": str(src), "dst": str(src), "width": w, "height": h, "action": "already_ok"}
    new_w = max(w, min_side) if needs_pad else max(2, w)
    new_h = max(h, min_side) if needs_pad else max(2, h)
    new_w += new_w % 2
    new_h += new_h % 2
    dst.parent.mkdir(parents=True, exist_ok=True)
    if has_alpha:
        # Composite transparent regions cleanly over white and export opaque RGB24
        pad_part = f"pad={new_w}:{new_h}:(ow-iw)/2:(oh-ih)/2:color=white@0" if needs_pad else f"scale={new_w}:{new_h}"
        _run_cmd(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(src),
                "-f",
                "lavfi",
                "-i",
                f"color=white:s={new_w}x{new_h}",
                "-filter_complex",
                f"[0:v]{pad_part}[fg];[1:v][fg]overlay=0:0:shortest=1,format=rgb24",
                "-frames:v",
                "1",
                str(dst),
            ]
        )
        action = "flattened_rgba_and_padded" if needs_pad else "flattened_rgba_to_rgb"
    else:
        _run_cmd(["ffmpeg", "-y", "-i", str(src), "-vf", f"pad={new_w}:{new_h}:(ow-iw)/2:(oh-ih)/2:color=white,format=rgb24", str(dst)])
        action = "padded_min_side"
    return {"src": str(src), "dst": str(dst), "orig": [w, h], "new": [new_w, new_h], "action": action}


def extract_tail_frame(src: Path, dst: Path, tail_offset_sec: float = 0.08) -> dict[str, Any]:
    """Extract the final clean still frame near the end of a generated clip (for sequential shot relay)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    offset = max(0.02, float(tail_offset_sec or 0.08))
    proc = _run_cmd(
        [
            "ffmpeg",
            "-y",
            "-sseof",
            f"-{offset:.3f}",
            "-i",
            str(src),
            "-frames:v",
            "1",
            str(dst),
        ],
        check=False,
    )
    if proc.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
        return extract_video_frame(src, dst, ratio=0.95)
    out_info = probe_media(dst)
    return {
        "src": str(src),
        "dst": str(dst),
        "tail_offset_sec": round(offset, 3),
        "width": out_info["width"],
        "height": out_info["height"],
    }


def extract_video_frame(
    src: Path,
    dst: Path,
    ratio: float = 0.5,
    timestamp_sec: float | None = None,
) -> dict[str, Any]:
    """Extract one high-resolution still frame from a source/generated clip as a style-reference anchor."""
    info = probe_media(src)
    dur = max(0.2, float(info.get("duration_sec") or 0.2))
    if timestamp_sec is not None:
        ts = max(0.05, min(dur - 0.05, float(timestamp_sec)))
    else:
        clamped_ratio = max(0.05, min(0.95, float(ratio)))
        ts = max(0.05, min(dur - 0.05, dur * clamped_ratio))
    dst.parent.mkdir(parents=True, exist_ok=True)
    _run_cmd(
        [
            "ffmpeg",
            "-y",
            "-ss",
            f"{ts:.3f}",
            "-i",
            str(src),
            "-frames:v",
            "1",
            str(dst),
        ]
    )
    out_info = probe_media(dst)
    return {
        "src": str(src),
        "dst": str(dst),
        "timestamp_sec": round(ts, 3),
        "width": out_info["width"],
        "height": out_info["height"],
    }


def _resolve_video_source_for_frame(state: dict[str, Any], source: str) -> tuple[Path, str]:
    """Resolve an original clip, active Take, library clip, upload or local video."""
    src_s = (source or "").strip()
    if not src_s:
        raise ValueError("A video source is required")

    # Explicit shot sources never substitute a different clip. Bare IDs retain original-first lookup.
    explicit = src_s.startswith(("original:", "generated:"))
    shot_id = src_s.partition(":")[2] if explicit else src_s
    for sh in state.get("video_shots", []):
        if sh.get("shot_id") != shot_id:
            continue
        if src_s.startswith("generated:"):
            # Runs predating Take history only store generated_local_path.
            selected = _active_take(sh).get("local_path") if sh.get("takes") else sh.get("generated_local_path")
            paths = [selected]
        elif src_s.startswith("original:"):
            paths = [sh.get("source_clip_local")]
        else:
            paths = [sh.get("source_clip_local"), sh.get("generated_local_path")]
        for lp in paths:
            if lp and Path(lp).is_file():
                return Path(lp), sh.get("title") or shot_id
        raise FileNotFoundError(f"No local video available for '{src_s}'")
    if explicit:
        raise FileNotFoundError(f"Shot '{shot_id}' not found in this run")

    # 2. User uploaded video
    if src_s.startswith("upload:"):
        uid = src_s.removeprefix("upload:").strip()
        u = get_upload(uid)
        lp = Path(u["local_path"])
        if not lp.exists():
            raise FileNotFoundError(f"Uploaded file missing on disk: {uid}")
        return lp, u.get("filename") or uid

    # 3. Blueprint library clip: 'blueprint:<bp_id>:<shot_id>' or '<bp_id>:<shot_id>' or '<bp_id>/<shot_id>'
    bp_spec = src_s.removeprefix("blueprint:").strip() if src_s.startswith("blueprint:") else src_s
    for sep in (":", "/"):
        if sep in bp_spec and not Path(src_s).exists():
            bp_id, sh_id = bp_spec.split(sep, 1)
            bp_id, sh_id = bp_id.strip(), sh_id.strip()
            if bp_id and sh_id:
                try:
                    bp = load_blueprint(bp_id)
                except FileNotFoundError:
                    bp = None
                if bp:
                    for sh in bp.get("shots", []):
                        if sh.get("shot_id") == sh_id:
                            lp = sh.get("clean_clip_local")
                            if lp and Path(str(lp)).exists():
                                return Path(str(lp)), f"{bp['title']}·{sh.get('title') or sh_id}"
                    raise FileNotFoundError(f"Blueprint '{bp_id}' shot '{sh_id}' has no local video clip")

    # 4. Direct existing file path (restricted to project media roots / temp dir)
    p = Path(src_s)
    if p.exists() and p.is_file():
        if not _is_allowed_local_video_path(p):
            raise ValueError(f"Blocked local file path outside allowed media directories: {source}")
        return p.resolve(), p.stem

    raise FileNotFoundError(f"Could not resolve video source for frame extraction: {source}")


def extract_run_style_frame(
    run_id: str | None,
    source: str,
    timestamp_sec: float | None = None,
    ratio: float = 0.5,
    frame_id: str | None = None,
    label: str | None = None,
) -> dict[str, Any]:
    """Extract a high-res reference still frame from a clip and register it on run_state['style_frames'].

    Also works BEFORE ``plan_init`` (when ``run_id`` is empty/None) by saving to ``runs/_scratch/style_frames/``
    so the director can visually inspect reference frames during early ideation without crashing.
    """
    rid = str(run_id or "").strip()
    is_scratch = not rid
    state: dict[str, Any] = {} if is_scratch else load_run_state(rid)
    src_path, default_label = _resolve_video_source_for_frame(state, source)
    if is_scratch:
        frames_dir = run_dir_of("_scratch") / "style_frames"
    else:
        frames_dir = run_dir_of(rid) / "style_frames"
    frames_dir.mkdir(parents=True, exist_ok=True)

    existing_ids = {f.get("frame_id") for f in state.get("style_frames", []) if isinstance(f, dict)}
    fid = (frame_id or "").strip()
    if not fid:
        idx = len(existing_ids) + 1
        prefix = "scratch_frame" if is_scratch else "frame"
        fid = f"{prefix}_{idx:02d}"
        while fid in existing_ids or (is_scratch and (frames_dir / f"{fid}.png").exists()):
            idx += 1
            fid = f"{prefix}_{idx:02d}"
    else:
        fid = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in fid)
        # Prevent cross-session silent overwrite when two sessions pass the same custom frame_id in _scratch!
        if is_scratch and (frames_dir / f"{fid}.png").exists():
            suffix_idx = 2
            while (frames_dir / f"{fid}_{suffix_idx}.png").exists():
                suffix_idx += 1
            fid = f"{fid}_{suffix_idx}"

    dst = frames_dir / f"{fid}.png"
    meta = extract_video_frame(src_path, dst, ratio=ratio, timestamp_sec=timestamp_sec)
    entry = {
        "frame_id": fid,
        "ref_token": f"scratch_frame:{fid}" if is_scratch else f"frame:{fid}",
        "scratch": is_scratch,
        "label": (label or "").strip() or f"{default_label} ({meta['timestamp_sec']}s)",
        "source": source,
        "source_video_path": str(src_path),
        "timestamp_sec": meta["timestamp_sec"],
        "width": meta["width"],
        "height": meta["height"],
        "local_path": str(dst.resolve()),
    }

    if not is_scratch:
        with _run_state_lock(rid):
            live = load_run_state(rid)
            frames = [f for f in live.get("style_frames", []) if isinstance(f, dict) and f.get("frame_id") != fid]
            frames.append(entry)
            live["style_frames"] = frames
            save_run_state(live)
    return entry


def trim_audio_for_ref(src: Path, dst: Path, max_sec: float) -> dict[str, Any]:
    """Trim a voice reference clip so combined Wan 3.0 audio_urls strictly stay within the 15s API limit."""
    info = probe_media(src)
    dur = float(info.get("duration_sec") or 0.0)
    if dur <= 0.0 or dur <= max_sec:
        return {"src": str(src), "dst": str(src), "duration_sec": dur, "action": "already_within_limit"}
    dst.parent.mkdir(parents=True, exist_ok=True)
    ext = src.suffix.lower()
    if ext == ".wav":
        cmd = ["ffmpeg", "-y", "-i", str(src), "-t", f"{max_sec:.2f}", "-c:a", "pcm_s16le", str(dst)]
    elif ext == ".mp3":
        cmd = ["ffmpeg", "-y", "-i", str(src), "-t", f"{max_sec:.2f}", "-c:a", "libmp3lame", "-q:a", "2", str(dst)]
    else:
        if dst.suffix.lower() not in (".m4a", ".mp4", ".aac"):
            dst = dst.with_suffix(".m4a")
        cmd = ["ffmpeg", "-y", "-i", str(src), "-t", f"{max_sec:.2f}", "-c:a", "aac", "-b:a", "192k", str(dst)]
    _run_cmd(cmd)
    out_info = probe_media(dst)
    return {
        "src": str(src),
        "dst": str(dst),
        "orig_duration_sec": dur,
        "duration_sec": out_info["duration_sec"],
        "action": "trimmed_for_wan_15s_limit",
    }


def _seed_existing_upload_cache() -> dict[str, dict[str, Any]]:
    """Pre-seed cache from verified feifan_unico_480p upload manifest to avoid duplicate uploads."""
    seed: dict[str, dict[str, Any]] = {}
    ref_file = TEMPLATES_ROOT / "runs" / "feifan_unico_480p" / "uploaded_assets.json"
    if not ref_file.exists():
        return seed
    try:
        data = load_json(ref_file)
        for group in ("images", "videos"):
            for _, item in data.get(group, {}).items():
                lp = item.get("local_path")
                url = item.get("url")
                if lp and url and Path(lp).exists():
                    seed[sha256_file(Path(lp))] = {
                        "url": url,
                        "asset_id": item.get("asset_id"),
                        "name": item.get("name"),
                        "local_path": lp,
                        "reused_from": "feifan_unico_480p",
                    }
    except Exception:
        pass
    return seed


def _safe_remote_asset_name(local_path: Path, digest: str, max_len: int = 64) -> str:
    """Build a short, collision-free asset name strictly under UpDream's 100-char limit."""
    ext = local_path.suffix.lower()[:12]
    stem = local_path.stem
    # Strip any existing leading hash or upl_ prefixes to avoid prefix snowballing
    import re
    stem = re.sub(r"^(?:[0-9a-f]{8,10}_|upl_[0-9a-f]{10}_)+", "", stem)
    stem = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "_", stem).strip("._") or "asset"
    prefix = f"{digest[:16]}_"
    budget = max(8, max_len - len(prefix) - len(ext))
    if len(stem) > budget:
        stem = stem[:budget].rstrip("._-")
    return f"{prefix}{stem}{ext}"


def _asset_failure(phase, *, completed=None, envelope=None, error=None, reason=''):
    """Keep original upload/query evidence without changing reconciliation or retry."""
    from shared.error_diagnostics import ResponseProbe, report
    from shared.provider import error_code, response_reason
    envelope = record(envelope)
    upstream = record(envelope.get('error'))
    probe = ResponseProbe()
    probe.phase = 'asset_' + phase
    fields = {}
    if completed is not None:
        probe.raw = completed.stdout
        fields['exit_code'] = completed.returncode
    status = upstream.get('http_status')
    if type(status) is int and 100 <= status <= 599:
        probe.status = status
    probe.provider_error(upstream)
    probe.phase = 'asset_' + phase
    report('provider.asset_' + phase + '.failed',
           error_code='provider_asset_' + phase + '_failed', error_phase='provider_input_transfer',
           reason=response_reason(envelope) or reason or 'asset_command_failed',
           upstream_error_code=error_code(upstream),
           backend_code=error_code({'code': record(upstream.get('details')).get('backend_code')}),
           diagnostic=probe.snapshot(error), **fields)


def _recover_uploaded_asset(project_id: str|None,name: str) -> dict[str,Any]|None:
    """Reconcile an upload whose response was lost by its deterministic remote name."""
    if not project_id:return None
    from shared.runtime_config import value
    for page in range(value('PROVIDER_ASSET_RECOVERY_PAGES')):
        cmd=['updream','--project',project_id,'asset','list','--limit','500','--offset',str(page*500)]
        try:
            proc=subprocess.run(cmd,capture_output=True,text=True,timeout=60)
        except Exception as error:
            _asset_failure('query', error=error)
            raise
        try:envelope=record(json.loads(proc.stdout))
        except (ValueError,TypeError) as error:
            _asset_failure('query', completed=proc, error=error, reason='invalid_json')
            return None
        if envelope.get('ok') is not True:
            _asset_failure('query', completed=proc, envelope=envelope, reason='invalid_envelope')
            return None
        data=record(envelope.get('data'));rows=data.get('items') or data.get('assets') or data.get('files') or []
        if not isinstance(rows,list):
            _asset_failure('query', completed=proc, reason='invalid_asset_list')
            return None
        for row in rows:
            if isinstance(row,dict) and row.get('name')==name and isinstance(row.get('url'),str) and row['url']:
                return row
        if len(rows)<500:return None
    raise OperationError(Failure('provider_asset_reconciliation_limit','参考素材上传状态需要进一步核对',
                                 'provider_input_transfer','使用排查编号检查 UpDream 项目素材列表',False,'unknown'))


def upload_asset_cached(
    local_path: Path,
    cache_path: Path,
    project_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    digest = sha256_file(local_path)
    with _upload_cache_lock(cache_path):
        cache: dict[str, Any] = load_json(cache_path) if cache_path.exists() else _seed_existing_upload_cache()
        if digest in cache:
            cached_url = str((cache[digest] or {}).get("url") or "").strip()
            is_poisoned = (
                not cached_url.startswith(("http://", "https://"))
                or (not dry_run and (".invalid" in cached_url or "dry-run.local" in cached_url))
            )
            if not is_poisoned:
                if not cache_path.exists():
                    _atomic_write_json(cache_path, cache)
                return {**cache[digest], "cache_hit": True, "sha256": digest}

    unique_name = _safe_remote_asset_name(local_path, digest)
    if dry_run:
        fake = {
            "url": f"https://dry-run.local/assets/{unique_name}",
            "asset_id": f"dry_{digest[:12]}",
            "name": unique_name,
            "local_path": str(local_path),
            "cache_hit": False,
            "dry_run": True,
            "sha256": digest,
        }
        return fake

    cmd = ["updream"]
    if project_id:
        cmd += ["--project", project_id]
    cmd += ["asset", "upload", str(local_path), "--name", unique_name]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except Exception as error:
        _asset_failure('upload', error=error)
        raise
    raw = proc.stdout.strip()
    parse_error = None
    try:
        env=record(json.loads(raw))
    except (json.JSONDecodeError,TypeError) as error:
        parse_error = error
        brace = raw.find("{")
        if brace > 0:
            try:
                env=record(json.loads(raw[brace:]));parse_error=None
            except (json.JSONDecodeError,TypeError) as error:
                env={};parse_error=error
        else:env={}
    if env.get('ok') is not True:
        _asset_failure('upload', completed=proc, envelope=env, error=parse_error,
                       reason='invalid_json' if parse_error else 'invalid_envelope')
        recovered=_recover_uploaded_asset(project_id,unique_name)
        if recovered:
            env={'ok':True,'data':{'asset':recovered}}
        else:
            failure=provider_failure(record(env.get('error')).get('code'))
            raise OperationError(Failure('provider_asset_upload_failed','生成参考素材上传失败','provider_input_transfer',
                failure.message+'。使用排查编号查看上传记录' if failure else '上游未返回有效的上传结果，使用排查编号查看上传记录'))
    data=record(env.get('data'));asset=record(data.get('asset')) or data
    if not isinstance(asset.get('url'),str) or not asset['url']:
        _asset_failure('receipt', completed=proc, reason='missing_asset_url')
        raise OperationError(Failure('provider_asset_receipt_invalid','上游未返回有效的参考素材地址',
                                     'provider_input_transfer','使用排查编号检查上传结果'))
    entry = {
        "url": asset["url"],
        "asset_id": str(asset.get("id", "")),
        "name": unique_name,
        "local_path": str(local_path),
        "sha256": digest,
    }
    with _upload_cache_lock(cache_path):
        live_cache: dict[str, Any] = load_json(cache_path) if cache_path.exists() else _seed_existing_upload_cache()
        live_cache[digest] = entry
        _atomic_write_json(cache_path, live_cache)
    return {**entry, "cache_hit": False}


def preprocess_run_media(
    run_id: str,
    shot_ids: list[str] | None = None,
    upload: bool = False,
    project_id: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run lossless audio strip + >=320px image check/upscale + optional cached updream upload."""
    state = load_run_state(run_id)
    rdir = run_dir_of(run_id)
    prep_dir = rdir / "preprocessed"
    cache_path = rdir.parent / "upload_cache.json"

    target_set = set(shot_ids) if shot_ids else None
    report: dict[str, Any] = {"run_id": run_id, "videos": [], "images": [], "missing_local_assets": []}

    # Preprocess design image refs too
    for d in state.get("design_image_stage", []):
        for ref in d.get("ref_images", []):
            lp = ref.get("local_path")
            if lp and Path(lp).exists():
                src = Path(lp)
                out_img = prep_dir / "images" / f"{sha256_file(src)[:10]}{src.suffix.lower() or '.png'}"
                res = ensure_min_image_side(src, out_img, min_side=320)
                ref["preprocessed_local"] = res["dst"]
                if upload:
                    up = upload_asset_cached(Path(res["dst"]), cache_path, project_id=project_id, dry_run=dry_run)
                    if not dry_run:
                        ref["uploaded_url"] = up["url"]
                    res["upload"] = up
                report["images"].append(res)
            else:
                https_u = ref.get("uploaded_url") or (
                    ref.get("cloud_asset_id") if str(ref.get("cloud_asset_id") or "").startswith("https://") else None
                )
                if https_u:
                    ref["uploaded_url"] = https_u
                    report["images"].append({"src": https_u, "dst": https_u, "action": "cloud_url_ready"})

    for shot in state["video_shots"]:
        if target_set and shot["shot_id"] not in target_set:
            continue
        if shot["shot_state"] != "generate":
            continue

        # 1. Source clip mute stripping (+ optional variant trim_source_ms + min pixel guard for sed2-5)
        clip_lp = shot.get("source_clip_local")
        if clip_lp and Path(clip_lp).exists():
            src = Path(clip_lp)
            pp = shot.get("preprocess_actions", {})
            need_mute = bool(pp.get("strip_source_audio", False))
            raw_trim = pp.get("trim_source_ms")
            trim_ms = (int(raw_trim[0]), int(raw_trim[1])) if (isinstance(raw_trim, (list, tuple)) and len(raw_trim) == 2) else None
            min_vid_px = int(pp.get("min_ref_video_pixels", MIN_REF_VIDEO_PIXELS))
            src_info = probe_media(src)
            will_upscale = bool(
                min_vid_px > 0
                and int(src_info.get("width") or 0) > 0
                and int(src_info.get("height") or 0) > 0
                and (int(src_info["width"]) * int(src_info["height"])) < min_vid_px
            )
            suffix = ""
            if need_mute:
                suffix += "_silent"
            if trim_ms:
                suffix += f"_{trim_ms[0]}_{trim_ms[1]}"
            if will_upscale:
                suffix += "_up"
            dst = prep_dir / "clips" / f"{shot['shot_id']}{suffix}.mp4"
            vres = strip_audio_lossless(
                src,
                dst,
                trim_ms=trim_ms,
                strip_audio=need_mute,
                min_video_pixels=min_vid_px,
            )
            shot["preprocessed_clip_local"] = vres["dst"]
            if upload:
                up = upload_asset_cached(Path(vres["dst"]), cache_path, project_id=project_id, dry_run=dry_run)
                if not dry_run:
                    shot["uploaded_clip_url"] = up["url"]
                vres["upload"] = up
            report["videos"].append({"shot_id": shot["shot_id"], **vres})
        elif shot.get("source_clip_asset_id"):
            report["missing_local_assets"].append({"shot_id": shot["shot_id"], "asset": shot["source_clip_asset_id"]})

        # 2. Ref images >= 320px
        min_px = int(shot.get("preprocess_actions", {}).get("min_ref_image_side_px", 320))
        for ref in shot.get("ref_images", []):
            if ref.get("stage_ref") and not ref.get("local_path") and not ref.get("uploaded_url"):
                continue
            lp = ref.get("local_path")
            if lp and Path(lp).exists():
                src = Path(lp)
                out_img = prep_dir / "images" / f"{sha256_file(src)[:10]}{src.suffix.lower() or '.png'}"
                ires = ensure_min_image_side(src, out_img, min_side=min_px)
                ref["preprocessed_local"] = ires["dst"]
                if upload:
                    up = upload_asset_cached(Path(ires["dst"]), cache_path, project_id=project_id, dry_run=dry_run)
                    if not dry_run:
                        ref["uploaded_url"] = up["url"]
                    ires["upload"] = up
                report["images"].append({"shot_id": shot["shot_id"], "role_tag": ref.get("role_tag"), **ires})
            elif ref.get("uploaded_url") or str(ref.get("cloud_asset_id") or "").startswith("https://"):
                https_u = ref.get("uploaded_url") or ref["cloud_asset_id"]
                ref["uploaded_url"] = https_u
                report["images"].append({"shot_id": shot["shot_id"], "role_tag": ref.get("role_tag"), "src": https_u, "dst": https_u, "action": "cloud_url_ready"})
            elif ref.get("cloud_asset_id"):
                report["missing_local_assets"].append({"shot_id": shot["shot_id"], "asset": ref["cloud_asset_id"]})

        # 3. Ref audios (supports both local files & verified HTTPS audio URLs; filter by speakers + Wan 3.0 <= 14.5s limit!)
        all_auds = list(shot.get("ref_audios", []))
        speakers_raw = [str(x).strip() for x in (shot.get("speakers") or []) if str(x).strip()]
        ready_auds: list[dict[str, Any]] = []
        for aud in all_auds:
            lp = aud.get("local_path")
            https_u = aud.get("uploaded_url") or (
                aud.get("cloud_asset_id") if str(aud.get("cloud_asset_id") or "").startswith("https://") else None
            )
            if lp and Path(lp).exists():
                ready_auds.append(aud)
            elif https_u:
                aud["uploaded_url"] = https_u
                ready_auds.append(aud)
            elif aud.get("cloud_asset_id"):
                report["missing_local_assets"].append({"shot_id": shot["shot_id"], "asset": aud["cloud_asset_id"]})

        # If LLM explicitly bound ref_audios for this shot, respect its exact selection without fuzzy speaker deactivation!
        # Otherwise, when speakers are declared, keep ONLY matching speaker voices so silent bystanders never leak.
        if speakers_raw and not shot.get("explicit_ref_audios"):
            speakers_low = {sp.lower() for sp in speakers_raw}
            bc_name_by_pid = {
                str(bc.get("pack_id") or "").strip().lower(): str(bc.get("canonical_name") or "").strip().lower()
                for bc in (state.get("bound_characters") or [])
                if isinstance(bc, dict) and bc.get("pack_id") and bc.get("canonical_name")
            }

            def _aud_matches_speakers(a: dict[str, Any]) -> bool:
                cn = str(a.get("canonical_name") or "").strip().lower()
                pid = str(a.get("pack_id") or "").strip().lower()
                acode = str(a.get("asset_code") or "").strip().lower()
                bc_cn = bc_name_by_pid.get(pid, "") if pid else ""
                if (cn and cn in speakers_low) or (pid and pid in speakers_low) or (acode and acode in speakers_low) or (bc_cn and bc_cn in speakers_low):
                    return True
                # Built-in template NPC audio (no pack_id, e.g. AUD_NPC_SELLER '水果摊老板') matches short/styled variants like '老板' or '绘本风水果摊老板'
                if not pid and acode and len(cn) >= 2:
                    if any(len(sp) >= 2 and (sp in cn or cn in sp) for sp in speakers_low):
                        return True
                return False

            matched_auds = [a for a in ready_auds if _aud_matches_speakers(a)]
            active_auds = matched_auds
            active_ids = {id(a) for a in active_auds}
            for a in all_auds:
                a["inactive_for_shot"] = id(a) not in active_ids
        else:
            active_auds = list(ready_auds)
            for a in all_auds:
                a["inactive_for_shot"] = False

        # Measure durations (local files can be trimmed; verified cloud HTTPS audios are already <= 5s)
        max_total_audio_sec = 14.5
        measured_local: list[tuple[dict[str, Any], Path, float]] = []
        cloud_dur_sum = 0.0
        for aud in active_auds:
            lp_a = aud.get("local_path")
            if lp_a and Path(lp_a).exists():
                src_a = Path(lp_a)
                try:
                    dur_a = float(probe_media(src_a).get("duration_sec") or aud.get("duration_sec") or 0.0)
                except Exception:
                    dur_a = float(aud.get("duration_sec") or 0.0)
                measured_local.append((aud, src_a, dur_a))
            else:
                cloud_dur_sum += float(aud.get("duration_sec") or 5.0)

        total_audio_sec = cloud_dur_sum + sum(d for _, _, d in measured_local)
        avail_for_local = max(1.0, max_total_audio_sec - cloud_dur_sum - 0.5)
        per_cap = (
            max(1.0, round(avail_for_local / max(1, len(measured_local)), 2))
            if total_audio_sec > max_total_audio_sec and len(measured_local) >= 1
            else None
        )
        for aud, src_a, dur_a in measured_local:
            eff_src = src_a
            if per_cap is not None and dur_a > per_cap:
                ext_a = src_a.suffix.lower() if src_a.suffix.lower() in (".wav", ".mp3") else ".m4a"
                trimmed_dst = prep_dir / "audio" / f"{sha256_file(src_a)[:10]}_{int(per_cap * 10)}ds{ext_a}"
                tres = trim_audio_for_ref(src_a, trimmed_dst, max_sec=per_cap)
                eff_src = Path(tres["dst"])
                aud["preprocessed_local"] = str(eff_src)
                aud["effective_duration_sec"] = tres.get("duration_sec", per_cap)
            if upload:
                up = upload_asset_cached(eff_src, cache_path, project_id=project_id, dry_run=dry_run)
                if not dry_run:
                    aud["uploaded_url"] = up["url"]

    def _ref_match_key(item: dict[str, Any]) -> tuple[str, ...]:
        return (
            str(item.get("stage_ref") or ""),
            str(item.get("local_path") or ""),
            str(item.get("upload_id") or ""),
            str(item.get("pack_id") or ""),
            str(item.get("cloud_asset_id") or ""),
            str(item.get("uploaded_url") or ""),
            str(item.get("role_tag") or ""),
        )

    def _find_matching_ref(src_list: list[dict[str, Any]], target_item: dict[str, Any], fallback_idx: int) -> dict[str, Any] | None:
        t_key = _ref_match_key(target_item)
        if any(t_key):
            # Match by strongest stable identifiers first
            for cand in src_list:
                if _ref_match_key(cand) == t_key:
                    return cand
            for field in ("stage_ref", "local_path", "upload_id", "cloud_asset_id", "uploaded_url"):
                val = target_item.get(field)
                if val:
                    for cand in src_list:
                        if cand.get(field) == val:
                            return cand
        if 0 <= fallback_idx < len(src_list):
            t_pid = target_item.get("pack_id")
            if t_pid is not None and src_list[fallback_idx].get("pack_id") == t_pid:
                return src_list[fallback_idx]
        return None

    with _run_state_lock(run_id):
        live = load_run_state(run_id)
        # Merge only preprocessed/uploaded fields by stable identity so concurrent ref edits never misalign URLs
        d_by_id = {d["design_id"]: d for d in state.get("design_image_stage", [])}
        for live_d in live.get("design_image_stage", []):
            src_d = d_by_id.get(live_d.get("design_id"))
            if not src_d:
                continue
            src_refs = src_d.get("ref_images", [])
            live_refs = live_d.get("ref_images", [])
            for idx_r, lr in enumerate(live_refs):
                matched = _find_matching_ref(src_refs, lr, idx_r)
                if matched:
                    for k in ("preprocessed_local", "uploaded_url"):
                        if matched.get(k):
                            lr[k] = matched[k]
        s_by_id = {s["shot_id"]: s for s in state.get("video_shots", [])}
        for live_s in live.get("video_shots", []):
            src_s = s_by_id.get(live_s.get("shot_id"))
            if not src_s:
                continue
            for k in ("preprocessed_clip_local", "uploaded_clip_url"):
                if src_s.get(k):
                    live_s[k] = src_s[k]
            for list_key in ("ref_images", "ref_audios"):
                src_list = src_s.get(list_key, [])
                live_list = live_s.get(list_key, [])
                for idx_i, li in enumerate(live_list):
                    matched = _find_matching_ref(src_list, li, idx_i)
                    if matched:
                        for fk in ("preprocessed_local", "uploaded_url", "inactive_for_shot", "effective_duration_sec"):
                            if fk in matched:
                                li[fk] = matched[fk]
        save_run_state(live)
    return report


def extract_qc_sheet(run_id: str, shot_ids: list[str] | None = None, include_designs: bool = True) -> dict[str, Any]:
    """Generate comparison contact sheet (locked refs vs generated design images, and/or source vs generated video 3-frame strips)."""
    state = load_run_state(run_id)
    rdir = run_dir_of(run_id)
    qc_dir = rdir / "qc"
    qc_dir.mkdir(parents=True, exist_ok=True)

    target_set = set(shot_ids) if shot_ids else None
    rows: list[tuple[str, Path]] = []

    for shot in state["video_shots"]:
        if target_set and shot["shot_id"] not in target_set:
            continue
        gen_lp = shot.get("generated_local_path")
        src_lp = shot.get("source_clip_local")
        if src_lp and Path(src_lp).exists():
            rows.append((f"{shot['shot_id']}_src", Path(src_lp)))
        if gen_lp and Path(gen_lp).exists():
            rows.append((f"{shot['shot_id']}_gen", Path(gen_lp)))

    # Collect generated design images alongside locked character reference images for visual consistency QC
    design_rows: list[tuple[str, list[Path], Path]] = []
    if include_designs:
        ref_cache_dir = qc_dir / "_ref_cache"

        def _resolve_ref_img_path(lp_val: str | None, url_val: str | None) -> Path | None:
            if lp_val and Path(str(lp_val)).exists():
                return Path(str(lp_val))
            u = str(url_val or "").strip()
            if u.startswith("https://"):
                try:
                    import urllib.request
                    from .web_research import validate_public_http_url
                    safe_u = validate_public_http_url(u)
                    ref_cache_dir.mkdir(parents=True, exist_ok=True)
                    h = hashlib.sha256(safe_u.encode("utf-8")).hexdigest()[:14]
                    ext = Path(safe_u.split("?", 1)[0]).suffix.lower()
                    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
                        ext = ".jpg"
                    dst_c = ref_cache_dir / f"ref_{h}{ext}"
                    if not dst_c.exists() or dst_c.stat().st_size == 0:
                        req = urllib.request.Request(safe_u, headers={"User-Agent": "UpDream-VideoAgent/1.0"})
                        with urllib.request.urlopen(req, timeout=8) as resp:
                            final_u = resp.geturl() if callable(getattr(resp, "geturl", None)) else ""
                            if final_u and final_u != safe_u:
                                validate_public_http_url(final_u)
                            dst_c.write_bytes(resp.read(10 * 1024 * 1024))
                    if dst_c.exists() and dst_c.stat().st_size > 0:
                        return dst_c
                except Exception:
                    return None
            return None

        bound_ref_paths: list[Path] = []
        for bc in state.get("bound_characters", []):
            p = _resolve_ref_img_path(bc.get("selected_view_local"), bc.get("selected_view_url"))
            if p and p not in bound_ref_paths:
                bound_ref_paths.append(p)
        explicit_design_target = bool(
            target_set and any(d.get("design_id") in target_set for d in state.get("design_image_stage", []))
        )
        # When the caller explicitly targeted completed video shots (and NO design IDs), keep the QC sheet focused on those video shots.
        skip_global_designs_for_video_qc = bool(target_set and rows and not explicit_design_target)
        for d in state.get("design_image_stage", []):
            if skip_global_designs_for_video_qc:
                break
            d_lp = d.get("local_path")
            if not (d_lp and Path(d_lp).exists()):
                continue
            bound_shots = set(d.get("bind_to_shots") or [])
            if target_set and (
                d.get("shot_id") not in target_set
                and d.get("design_id") not in target_set
                and not (bound_shots & target_set)
            ):
                continue
            ref_paths: list[Path] = []
            for r in d.get("ref_images", []):
                rp = _resolve_ref_img_path(
                    r.get("local_path"),
                    r.get("uploaded_url") or (r.get("cloud_asset_id") if str(r.get("cloud_asset_id") or "").startswith("https://") else None),
                )
                if rp and rp not in ref_paths:
                    ref_paths.append(rp)
            # Compare each generated ref/design image against its own actual source_refs (e.g. style frame,
            # character sheets, or both); only fall back to bound_ref_paths for non-scene designs with no source_refs.
            is_scene_design = str(d.get("layer_role") or "").strip().lower() == "scene" or "场景" in str(d.get("role_tag") or "")
            if not ref_paths and not is_scene_design:
                for bp_img in bound_ref_paths:
                    if bp_img not in ref_paths:
                        ref_paths.append(bp_img)
            design_rows.append((f"design_{d['design_id']}", ref_paths[:3], Path(d_lp)))

    if not rows and not design_rows:
        raise FileNotFoundError(f"No video or design image files available to extract QC sheet for run {run_id}")

    safe_tags = [re.sub(r"[^0-9A-Za-z_-]+", "_", str(s)).strip("_") for s in (shot_ids or [])[:3]]
    safe_tags = [t for t in safe_tags if t]
    tag = "_".join(safe_tags) if safe_tags else "all"
    out_jpg = (qc_dir / f"qc_sheet_{tag}.jpg").resolve()
    try:
        out_jpg.relative_to(qc_dir.resolve())
    except ValueError as exc:
        raise ValueError(f"Unsafe QC sheet output path blocked for shot_ids={shot_ids}") from exc

    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        strips: list[Path] = []
        row_labels: list[str] = []

        # 1. Design image rows: [ref_1 | ref_2 | generated_design] normalized to 960px wide
        for d_idx, (d_label, ref_imgs, gen_img) in enumerate(design_rows):
            tiles = [*ref_imgs, gen_img]
            tile_w = 960 // len(tiles)
            tile_h = 270 if len(tiles) <= 2 else 216
            scaled_tiles: list[Path] = []
            for t_i, img_p in enumerate(tiles):
                fp = tdir / f"d_{d_idx}_{t_i}.jpg"
                _run_cmd(
                    [
                        "ffmpeg",
                        "-y",
                        "-i",
                        str(img_p),
                        "-frames:v",
                        "1",
                        "-vf",
                        f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease,pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:color=black",
                        str(fp),
                    ]
                )
                scaled_tiles.append(fp)
            strip = tdir / f"d_{d_idx}_strip.jpg"
            if len(scaled_tiles) == 1:
                strip.write_bytes(scaled_tiles[0].read_bytes())
            else:
                hcmd = ["ffmpeg", "-y"]
                for st_p in scaled_tiles:
                    hcmd += ["-i", str(st_p)]
                hcmd += ["-filter_complex", f"hstack=inputs={len(scaled_tiles)}", str(strip)]
                _run_cmd(hcmd)
            strips.append(strip)
            row_labels.append(f"{d_label}(refs={len(ref_imgs)}+gen)")

        # 2. Video 3-frame (15%/50%/85%) strips, 3 * 320 = 960px wide (adaptive portrait/landscape height)
        for label, clip in rows:
            c_info = probe_media(clip)
            dur = max(0.2, float(c_info.get("duration_sec") or 0.2))
            cw = int(c_info.get("width") or 0)
            ch = int(c_info.get("height") or 0)
            tile_w = 320
            tile_h = 480 if (ch > cw and ch > 0) else 180
            frames: list[Path] = []
            for idx, frac in enumerate((0.15, 0.50, 0.85)):
                ts = max(0.05, min(dur - 0.05, dur * frac))
                fp = tdir / f"{label}_{idx}.jpg"
                _run_cmd(
                    [
                        "ffmpeg",
                        "-y",
                        "-ss",
                        f"{ts:.2f}",
                        "-i",
                        str(clip),
                        "-frames:v",
                        "1",
                        "-vf",
                        f"scale={tile_w}:{tile_h}:force_original_aspect_ratio=decrease,pad={tile_w}:{tile_h}:(ow-iw)/2:(oh-ih)/2:color=black",
                        str(fp),
                    ]
                )
                frames.append(fp)
            strip = tdir / f"{label}_strip.jpg"
            _run_cmd(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    str(frames[0]),
                    "-i",
                    str(frames[1]),
                    "-i",
                    str(frames[2]),
                    "-filter_complex",
                    "hstack=inputs=3",
                    str(strip),
                ]
            )
            strips.append(strip)
            row_labels.append(label)

        if len(strips) == 1:
            out_jpg.write_bytes(strips[0].read_bytes())
        else:
            cmd = ["ffmpeg", "-y"]
            for s in strips:
                cmd += ["-i", str(s)]
            cmd += ["-filter_complex", f"vstack=inputs={len(strips)}", str(out_jpg)]
            _run_cmd(cmd)

    entry = {
        "sheet_path": str(out_jpg.resolve()),
        "rows": row_labels,
        "design_images": [str(gen_img.resolve()) for _, _, gen_img in design_rows],
    }
    with _run_state_lock(run_id):
        live = load_run_state(run_id)
        live.setdefault("qc_sheets", []).append(entry)
        save_run_state(live)
    return entry

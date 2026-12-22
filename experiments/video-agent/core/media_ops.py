"""Local media preprocessing, frame extraction and QC. Never contact a provider."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from shared import telemetry as obs
from shared.errors import Failure, OperationError

from .loader import allowed_local_media_path, load_blueprint
from .orchestrator import _active_take, _run_state_lock, load_run_state, run_dir_of, save_run_state
from .uploads import get_upload


def _is_allowed_local_video_path(path: Path) -> bool:
    return allowed_local_media_path(path)


def _run_cmd(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    # FFmpeg may interpret a local file as a playlist with remote segments.
    command = [args[0], '-v', 'error']
    if args[0] == 'ffprobe':
        command.extend(['-protocol_whitelist', 'file'])
    for arg in args[1:]:
        if arg == '-i':
            command.extend(['-protocol_whitelist', 'file'])
        command.append(arg)
    proc = subprocess.run(command, capture_output=True, text=True, timeout=3600)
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


def _local(raw: str | None) -> Path | None:
    if not raw:
        return None
    path = Path(raw)
    if not path.is_absolute() or not path.is_file():
        return None
    if not allowed_local_media_path(path):
        raise ValueError("素材文件不在已授权的工作区内")
    return path


def preprocess_run_media(
    run_id: str,
    shot_ids: list[str] | None = None,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Prepare local derivatives only. A missing source is never resolved by URL."""
    state = load_run_state(run_id)
    original = hashlib.sha256(json.dumps(state, ensure_ascii=False).encode()).digest()
    prep_dir = run_dir_of(run_id) / "preprocessed"
    target_set = set(shot_ids) if shot_ids else None
    report = {"run_id": run_id, "videos": [], "images": [], "audios": [], "missing_local_assets": []}

    def prepare_images(row, identifier, minimum):
        for ref in row.get("ref_images", []):
            src = _local(ref.get("local_path"))
            if src is None:
                report["missing_local_assets"].append({**identifier, "asset": "image"})
                continue
            out_img = prep_dir / "images" / f"{sha256_file(src)}_{minimum}{src.suffix.lower() or '.png'}"
            result = ensure_min_image_side(src, out_img, min_side=minimum)
            ref["preprocessed_local"] = result["dst"]
            report["images"].append({**identifier, **result})

    for design in state.get("design_image_stage", []):
        prepare_images(design, {"design_id": design["design_id"]}, 320)

    for shot in state["video_shots"]:
        if target_set and shot["shot_id"] not in target_set:
            continue
        if shot["shot_state"] != "generate":
            continue
        identifier = {"shot_id": shot["shot_id"]}
        pp = shot.get("preprocess_actions", {})
        src = _local(shot.get("source_clip_local"))
        if src:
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
            report["videos"].append({**identifier, **vres})
        elif any(shot.get(k) for k in ("source_clip_local", "source_clip_asset_id", "uploaded_clip_url", "requires_source_video")):
            report["missing_local_assets"].append({**identifier, "asset": "video"})

        prepare_images(shot, identifier, int(pp.get("min_ref_image_side_px", 320)))
        for audio in shot.get("ref_audios", []):
            src = _local(audio.get("local_path"))
            if src is None:
                report["missing_local_assets"].append({**identifier, "asset": "audio"})
                continue
            info = probe_media(src)
            if not info["has_audio"]:
                raise ValueError("参考音频缺少声音轨道，请重新选择原件")
            report["audios"].append({**identifier, "duration_sec": info["duration_sec"]})

    if not dry_run:
        with _run_state_lock(run_id):
            live = load_run_state(run_id)
            if hashlib.sha256(json.dumps(live, ensure_ascii=False).encode()).digest() != original:
                raise ValueError("方案已变更，请重新选择需要处理的素材")
            save_run_state(state)
    return report


def extract_qc_sheet(run_id: str, shot_ids: list[str] | None = None, include_designs: bool = True) -> dict[str, Any]:
    """Generate comparison contact sheet (locked refs vs generated design images, and/or source vs generated video 3-frame strips)."""
    state = load_run_state(run_id)
    rdir = run_dir_of(run_id)
    qc_dir = rdir / "qc"
    qc_dir.mkdir(parents=True, exist_ok=True)

    target_set = set(shot_ids) if shot_ids else None
    rows: list[tuple[str, Path]] = []
    missing = []

    for shot in state["video_shots"]:
        if target_set and shot["shot_id"] not in target_set:
            continue
        gen_lp = _local(shot.get("generated_local_path"))
        src_lp = _local(shot.get("source_clip_local"))
        if src_lp:
            rows.append((f"{shot['shot_id']}_src", src_lp))
        elif any(shot.get(k) for k in ("source_clip_local", "source_clip_asset_id", "uploaded_clip_url")):
            missing.append({"shot_id": shot["shot_id"], "asset": "video"})
        if gen_lp:
            rows.append((f"{shot['shot_id']}_gen", gen_lp))

    design_rows: list[tuple[str, list[Path], Path]] = []
    if include_designs:
        explicit_design_target = bool(
            target_set and any(d.get("design_id") in target_set for d in state.get("design_image_stage", []))
        )
        # When the caller explicitly targeted completed video shots (and NO design IDs), keep the QC sheet focused on those video shots.
        skip_global_designs_for_video_qc = bool(target_set and rows and not explicit_design_target)
        for d in state.get("design_image_stage", []):
            if skip_global_designs_for_video_qc:
                break
            d_lp = _local(d.get("local_path"))
            if not d_lp:
                continue
            bound_shots = set(d.get("bind_to_shots") or [])
            if target_set and (
                d.get("shot_id") not in target_set
                and d.get("design_id") not in target_set
                and not (bound_shots & target_set)
            ):
                continue
            ref_paths: list[Path] = []
            refs = d.get("ref_images") or []
            if not refs and d.get("require_source_refs"):
                missing.append({"design_id": d["design_id"], "asset": "image"})
            elif not refs and d.get("layer_role") != "scene" and "场景" not in str(d.get("role_tag") or ""):
                refs = [{"local_path": bc.get("selected_view_local")} for bc in state.get("bound_characters", [])]
            for ref in refs:
                rp = _local(ref.get("local_path"))
                if rp is None:
                    missing.append({"design_id": d["design_id"], "asset": "image"})
                elif rp not in ref_paths:
                    ref_paths.append(rp)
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

    with tempfile.TemporaryDirectory(dir=qc_dir) as td:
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
        "missing_local_assets": missing,
        "design_images": [str(gen_img.resolve()) for _, _, gen_img in design_rows],
    }
    with _run_state_lock(run_id):
        live = load_run_state(run_id)
        live.setdefault("qc_sheets", []).append(entry)
        save_run_state(live)
    return entry

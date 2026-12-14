"""Read-only media metadata for delegating work to the sandbox Agent."""
from pathlib import Path
import json
import subprocess
from typing import Any
from .loader import WORKSPACE_ROOT
from .media_ops import probe_media
from .orchestrator import DEFAULT_VIDEO_RESOLUTION, audit_ref_sources, load_run_state, run_dir_of
from .uploads import list_uploads


def _safe_probe_media(path: str | Path | None) -> dict[str, Any] | None:
    if not path:
        return None
    p = Path(str(path))
    if not p.exists() or not p.is_file():
        return None
    try:
        return probe_media(p)
    except Exception:
        return None


def _parse_fps_for_file(path: Path) -> float:
    try:
        r = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=avg_frame_rate,r_frame_rate",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=10.0,
        )
        if r.returncode != 0:
            return 0.0
        streams = (json.loads(r.stdout or "{}").get("streams") or [])
        if not streams:
            return 0.0
        rate = streams[0].get("avg_frame_rate") or streams[0].get("r_frame_rate") or "0"
        if "/" in str(rate):
            num, den = str(rate).split("/", 1)
            return round(float(num) / float(den), 2) if float(den) > 0 else 0.0
        return round(float(rate), 2)
    except Exception:
        return 0.0


def build_edit_context(run_id: str | None = None, upload_ids: list[str] | None = None, workspace_index: list[str] | None = None) -> dict[str, Any]:
    """Describe selectable media; execution capabilities are measured inside the sandbox."""
    caps = {'source': 'sandbox', 'verified': False}
    state: dict[str, Any] | None = load_run_state(run_id) if run_id else None
    known=set(workspace_index or [])
    def available(value):
        if not value:return False
        path=Path(value)
        return path.is_file() or (path.is_relative_to(WORKSPACE_ROOT) and path.relative_to(WORKSPACE_ROOT).as_posix() in known)
    uploads_raw = list_uploads()
    uploads = [
        {
            "upload_id": u.get("upload_id"),
            "kind": u.get("kind") or u.get("media_type"),
            "media_type": u.get("kind") or u.get("media_type"),
            "filename": u.get("filename"),
            "role_tag": u.get("role_tag"),
            "note": u.get("note") or "",
            "local_path": u.get("local_path"),
            "width": u.get("width"),
            "height": u.get("height"),
            "duration_sec": u.get("duration_sec"),
        }
        for u in uploads_raw
        if available(u.get("local_path"))
    ]

    if not run_id:
        return {
            "run_id": None,
            "mode": "scratch_uploads",
            "shots": [],
            "active_shots": [],
            "bgm_path": None,
            "bgm_duration_sec": None,
            "subtitles": [],
            "post_outputs": [],
            "design_images": [],
            "style_frames": [],
            "bound_characters": [],
            "uploads": uploads,
            "capabilities": caps,
        }

    assert state is not None
    pa = state.get("post_assembly") or {}
    t_seq_map = {x["shot_id"]: x for x in pa.get("video_sequence", []) if isinstance(x, dict) and x.get("shot_id")}

    shots_out: list[dict[str, Any]] = []
    for idx, sh in enumerate(state.get("video_shots") or [], start=1):
        sid = sh["shot_id"]
        t_cfg = t_seq_map.get(sid, {})
        gen_raw = sh.get("generated_local_path")
        src_raw = sh.get("source_clip_local")
        gen_exists = available(gen_raw)
        src_exists = available(src_raw)

        if sh.get("shot_state") == "reuse_clean":
            preferred = str(Path(str(src_raw)).resolve()) if src_exists else (str(Path(str(gen_raw)).resolve()) if gen_exists else None)
        else:
            preferred = str(Path(str(gen_raw)).resolve()) if gen_exists else (str(Path(str(src_raw)).resolve()) if src_exists else None)

        pinfo = _safe_probe_media(preferred)
        fps = _parse_fps_for_file(Path(preferred)) if preferred else 0.0
        target_ms = t_cfg.get("target_duration_ms")
        target_sec = round(float(target_ms) / 1000.0, 3) if target_ms else float(sh.get("duration_sec") or 0.0)

        takes_clean = [
            {
                "version": tk.get("version"),
                "take_id": tk.get("take_id"),
                "local_path": tk.get("local_path"),
                "model": tk.get("model"),
                "duration_actual_sec": tk.get("duration_actual_sec"),
            }
            for tk in (sh.get("takes") or [])
            if tk.get("local_path") and available(tk["local_path"])
        ]
        shots_out.append(
            {
                "index": idx,
                "shot_id": sid,
                "title": sh.get("title") or sid,
                "shot_state": sh.get("shot_state"),
                "status": sh.get("status"),
                "importance": sh.get("importance"),
                "target_duration_sec": target_sec,
                "actual_duration_sec": pinfo["duration_sec"] if pinfo else sh.get("duration_actual_sec"),
                "preferred_video": preferred,
                "generated_video": str(Path(str(gen_raw)).resolve()) if gen_exists else None,
                "source_video": str(Path(str(src_raw)).resolve()) if src_exists else None,
                "source_trim_start_ms": t_cfg.get("source_trim_start_ms", sh.get("source_trim_start_ms")),
                "source_trim_end_ms": t_cfg.get("source_trim_end_ms", sh.get("source_trim_end_ms")),
                "width": pinfo["width"] if pinfo else None,
                "height": pinfo["height"] if pinfo else None,
                "fps": fps or None,
                "has_audio": pinfo["has_audio"] if pinfo else None,
                "dialogue_text": (sh.get("dialogue_text") or "").strip(),
                "takes": takes_clean,
            }
        )

    aligned = pa.get("aligned_audio_track") or {}
    bgm_raw = aligned.get("local_path")
    bgm_path = str(Path(str(bgm_raw)).resolve()) if available(bgm_raw) else None
    bgm_info = _safe_probe_media(bgm_path)

    post_outputs = [
        {
            "index": i,
            "preset_id": po.get("preset_id"),
            "preset_name": po.get("preset_name"),
            "source_type": po.get("source_type", "preset"),
            "output_video": po.get("output_video"),
            "width": po.get("width"),
            "height": po.get("height"),
            "duration_sec": po.get("duration_sec"),
        }
        for i, po in enumerate(state.get("post_outputs") or [], start=1)
        if po.get("output_video") and available(po["output_video"])
    ]

    design_images = [
        {
            "design_id": d.get("design_id"),
            "title": d.get("title"),
            "role_tag": d.get("role_tag"),
            "local_path": d.get("local_path"),
        }
        for d in (state.get("design_image_stage") or [])
        if d.get("local_path") and available(d["local_path"])
    ]

    style_frames = [
        {
            "frame_id": f.get("frame_id"),
            "label": f.get("label"),
            "local_path": f.get("local_path"),
        }
        for f in (state.get("style_frames") or [])
        if f.get("local_path") and available(f["local_path"])
    ]

    bound_characters = [
        {
            "pack_id": bc.get("pack_id"),
            "canonical_name": bc.get("canonical_name"),
            "selected_view_local": bc.get("selected_view_local"),
        }
        for bc in (state.get("bound_characters") or [])
    ]

    return {
        "run_id": run_id,
        "mode": "run",
        "run_dir": str(run_dir_of(run_id).resolve()),
        "blueprint_title": state.get("blueprint_title") or "",
        "aspect_ratio": state.get("aspect_ratio", "16:9"),
        "resolution": state.get("resolution", DEFAULT_VIDEO_RESOLUTION),
        "sound_mode": state.get("sound_mode", ""),
        "editing_preset_id": state.get("editing_preset_id") or "",
        "hook_title": state.get("hook_title") or "",
        "shots": shots_out,
        "audit_refs": audit_ref_sources([s for s in state["video_shots"] if s["shot_state"] == "generate"]),
        "active_shots": [s for s in shots_out if s["shot_state"] != "skip" and s["preferred_video"]],
        "bgm_path": bgm_path,
        "bgm_duration_sec": bgm_info["duration_sec"] if bgm_info else None,
        "duration_align_mode": pa.get("duration_align_mode"),
        "audio_mix_rule": pa.get("audio_mix_rule"),
        "sfx_cues": pa.get("sfx_cues") or [],
        "subtitles": state.get("subtitles") or [],
        "post_outputs": post_outputs,
        "design_images": design_images,
        "style_frames": style_frames,
        "bound_characters": bound_characters,
        "uploads": uploads,
        "capabilities": caps,
    }

"""User-submitted reference asset store (images, videos, audio).

Allows users to attach reference character sheets, scene/prop images, reference videos,
or voice/BGM audio files directly from the GUI or CLI, then bind them into any template
slot (e.g. ``Slot_B="upload:<upload_id>"``) or free-create run.
"""

from __future__ import annotations

import hashlib
import json
import mimetypes
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from .loader import RUNS_ROOT

UPLOADS_DIR = RUNS_ROOT / "uploads"
INDEX_PATH = UPLOADS_DIR / "index.json"

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _safe_filename(name: str, max_stem_len: int = 40) -> str:
    raw = Path(name or "asset").name
    suffix = Path(raw).suffix.lower()[:12]
    stem = Path(raw).stem
    # Strip duplicated upload/hash prefixes if re-uploaded from previous runs
    stem = re.sub(r"^(?:[0-9a-f]{8}_|upl_[0-9a-f]{10}_)+", "", stem)
    cleaned_stem = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "_", stem).strip("._")
    if not cleaned_stem:
        cleaned_stem = f"upload_{uuid.uuid4().hex[:6]}"
    if len(cleaned_stem) > max_stem_len:
        cleaned_stem = cleaned_stem[:max_stem_len].rstrip("._-")
    return f"{cleaned_stem}{suffix}"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _detect_kind(path: Path, mime_hint: str = "") -> str:
    ext = path.suffix.lower()
    if ext in IMAGE_EXTS or mime_hint.startswith("image/"):
        return "image"
    if ext in VIDEO_EXTS or mime_hint.startswith("video/"):
        return "video"
    if ext in AUDIO_EXTS or mime_hint.startswith("audio/"):
        return "audio"
    guessed, _ = mimetypes.guess_type(str(path))
    if guessed:
        if guessed.startswith("image/"):
            return "image"
        if guessed.startswith("video/"):
            return "video"
        if guessed.startswith("audio/"):
            return "audio"
    return "file"


def _probe_meta(path: Path) -> dict[str, Any]:
    try:
        r = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,width,height",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode != 0:
            return {"width": 0, "height": 0, "duration_sec": 0.0, "has_audio": False}
        data = json.loads(r.stdout)
        streams = data.get("streams", [])
        v_s = next((s for s in streams if s.get("codec_type") == "video"), {})
        a_s = next((s for s in streams if s.get("codec_type") == "audio"), None)
        dur = float(data.get("format", {}).get("duration") or 0.0)
        return {
            "width": int(v_s.get("width") or 0),
            "height": int(v_s.get("height") or 0),
            "duration_sec": round(dur, 3),
            "has_audio": a_s is not None,
        }
    except Exception:
        return {"width": 0, "height": 0, "duration_sec": 0.0, "has_audio": False}


def _load_index() -> dict[str, Any]:
    if not INDEX_PATH.exists():
        return {"items": []}
    try:
        return json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"items": []}


def _save_index(data: dict[str, Any]) -> None:
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    INDEX_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def register_upload_file(
    src_path: str | Path,
    filename: str | None = None,
    role_tag: str = "参考素材",
    note: str = "",
    mime_hint: str = "",
) -> dict[str, Any]:
    """Copy a local file into the uploads store and register its probed metadata."""
    src = Path(src_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Upload source not found: {src}")
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = _safe_filename(filename or src.name)
    digest = _sha256(src)
    upload_id = f"upl_{digest[:10]}"

    # Deduplicate by sha256 if already stored — still refresh display filename/role_tag if user renamed it
    idx = _load_index()
    for existing in idx["items"]:
        if existing.get("upload_id") == upload_id and Path(existing["local_path"]).exists():
            if filename:
                existing["filename"] = safe_name
            if role_tag and role_tag != "参考素材":
                existing["role_tag"] = role_tag
            if note:
                existing["note"] = note
            _save_index(idx)
            return existing

    # Store on disk with short deterministic name (<= 24 chars) so downstream upload --name never overflows 100 chars
    ext = Path(safe_name).suffix.lower() or src.suffix.lower() or ".bin"
    dst = UPLOADS_DIR / f"{upload_id}{ext}"
    if src != dst:
        shutil.copy2(src, dst)
    kind = _detect_kind(dst, mime_hint=mime_hint)
    meta = _probe_meta(dst)
    entry: dict[str, Any] = {
        "upload_id": upload_id,
        "filename": safe_name,
        "kind": kind,
        "role_tag": role_tag or ("角色参考图" if kind == "image" else ("参考视频" if kind == "video" else "参考音频")),
        "note": note,
        "local_path": str(dst.resolve()),
        "size_bytes": dst.stat().st_size,
        "sha256": digest,
        "created_at": _now_iso(),
        **meta,
    }
    idx["items"].insert(0, entry)
    _save_index(idx)
    return entry


def list_uploads() -> list[dict[str, Any]]:
    # A distributed worker may hydrate only the files it needs for this operation.
    return [it for it in _load_index().get("items", [])
            if it.get("local_path") and Path(it["local_path"]).is_file()]


def get_upload(upload_id: str) -> dict[str, Any]:
    clean_id = upload_id.removeprefix("upload:").strip()
    for it in list_uploads():
        if it.get("upload_id") == clean_id:
            return it
    raise FileNotFoundError(f"Uploaded asset not found: {upload_id}")


def delete_upload(upload_id: str) -> bool:
    clean_id = upload_id.removeprefix("upload:").strip()
    idx = _load_index()
    kept = []
    removed = False
    for it in idx.get("items", []):
        if it.get("upload_id") == clean_id:
            removed = True
            lp = Path(it.get("local_path", ""))
            if lp.exists() and str(lp.resolve()).startswith(str(UPLOADS_DIR.resolve())):
                try:
                    lp.unlink()
                except Exception:
                    pass
        else:
            kept.append(it)
    _save_index({"items": kept})
    return removed


def resolve_user_character_spec(spec: str | dict[str, Any]) -> dict[str, Any] | None:
    """Turn a user-uploaded slot spec (``upload:upl_xxx``, ``file:/abs/path``, or dict) into a normalized character pack.

    Returns ``None`` when ``spec`` is a normal library ``pack_id`` (e.g. ``char_unico``).
    """
    if isinstance(spec, str):
        s = spec.strip()
        if not (s.startswith("upload:") or s.startswith("file:") or s.startswith("/")):
            return None
        parts = [p.strip() for p in s.split(",") if p.strip()]
        uploads: list[dict[str, Any]] = []
        for p in parts:
            if p.startswith("upload:"):
                uploads.append(get_upload(p))
            else:
                fp = Path(p.removeprefix("file:")).resolve()
                uploads.append(register_upload_file(fp, role_tag="角色参考图"))
        return _pack_from_uploads(uploads)

    if isinstance(spec, dict) and (spec.get("upload_id") or spec.get("upload_ids") or spec.get("local_path")):
        ids: list[str] = []
        if spec.get("upload_id"):
            ids.append(str(spec["upload_id"]))
        for uid in spec.get("upload_ids") or []:
            ids.append(str(uid))
        uploads = [get_upload(uid) for uid in ids]
        if spec.get("local_path"):
            uploads.append(register_upload_file(spec["local_path"], role_tag="角色参考图"))
        return _pack_from_uploads(
            uploads,
            canonical_name=str(spec.get("name") or spec.get("canonical_name") or ""),
            appearance=str(spec.get("appearance") or spec.get("appearance_features") or ""),
            proportions=str(spec.get("proportions") or spec.get("absolute_proportions") or ""),
            visual_domain=str(spec.get("visual_domain") or "混合风格"),
        )
    return None


def _pack_from_uploads(
    uploads: list[dict[str, Any]],
    canonical_name: str = "",
    appearance: str = "",
    proportions: str = "",
    visual_domain: str = "混合风格",
) -> dict[str, Any]:
    img_items = [u for u in uploads if u["kind"] == "image"]
    aud_items = [u for u in uploads if u["kind"] == "audio"]
    if not img_items:
        raise ValueError("绑定到角色槽位的上传素材必须至少包含 1 张参考图片")
    first = img_items[0]
    raw_stem = Path(first["filename"]).stem
    # Strip trailing download timestamp suffixes like _1201_134027 for cleaner prompts
    stem_name = re.sub(r"_\d{4}_\d{6}$", "", raw_stem).strip("._-") or raw_stem
    name = canonical_name or first.get("note") or stem_name
    views = []
    default_tags = ["三视图", "正面", "侧面", "面部特写"]
    for i, u in enumerate(img_items):
        tag = u.get("role_tag") if u.get("role_tag") in ("三视图", "正面", "侧面", "背面", "面部特写", "常用表情") else default_tags[min(i, len(default_tags) - 1)]
        views.append(
            {
                "role_tag": tag,
                "path": u["filename"],
                "local_path": u["local_path"],
                "cloud_asset_id": f"upload://{u['upload_id']}",
                "desc": u.get("note") or f"{name}·{tag}",
                "upload_id": u["upload_id"],
            }
        )
    audios = [
        {
            "audio_id": u["upload_id"],
            "path": u["filename"],
            "local_path": u["local_path"],
            "cloud_asset_id": f"upload://{u['upload_id']}",
            "duration_sec": u.get("duration_sec", 0.0),
            "desc": u.get("note") or f"{name}参考干声",
            "upload_id": u["upload_id"],
        }
        for u in aud_items
    ]
    return {
        "schema_version": "template.character/user-upload",
        "pack_id": f"user_{first['upload_id']}",
        "entry_type": "单角色",
        "canonical_name": name,
        "aliases": [name, stem_name],
        "visual_domain": visual_domain,
        "safety_risk_tier": "low",
        "asset_readiness": "ready",
        "audio_readiness": "ready" if audios else "missing",
        "supports_dub_reshoot": bool(audios),
        "views": views,
        "appearance_features": appearance or f"严格以参考图中的角色外貌、发型、服饰与配色为准",
        "absolute_proportions": proportions or "严格遵循参考图的自然身形与头身比例，禁止随意拉伸或畸变",
        "preloaded_audio": audios,
        "persona_summary": f"自定义角色 {name}",
        "pack_dir": str(UPLOADS_DIR.resolve()),
        "has_local_media": True,
        "is_user_upload": True,
    }

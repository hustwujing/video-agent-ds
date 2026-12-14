"""User-submitted reference asset store (images, videos, audio).

Allows users to attach reference character sheets, scene/prop images, reference videos,
or voice/BGM audio files directly from the GUI or CLI, then bind them into any template
slot (e.g. ``Slot_B="upload:<upload_id>"``) or free-create run.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import mimetypes
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

from .loader import RUNS_ROOT

UPLOADS_DIR = RUNS_ROOT / "uploads"
INDEX_PATH = UPLOADS_DIR / "index.json"
INDEX_LOCK_PATH = UPLOADS_DIR / ".index.lock"
_THREAD_LOCK = threading.RLock()
MAX_INDEX_BYTES = 4 * 1024 * 1024
MAX_INDEX_ITEMS = 2048

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".jfif", ".webp", ".bmp", ".gif"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"}
AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}

_GENERIC_CAMERA_STEM_RE = re.compile(
    r"^(?:img|dsc|pxl|mvimg|screenshot|wx_camera|mmexport|wechatimg|photo|pic|image|url_asset|upload)[_\-\s0-9]*$",
    re.IGNORECASE,
)


@contextmanager
def _uploads_index_lock() -> Iterator[None]:
    """Process + thread safe lock guarding runs/uploads/index.json."""
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    with _THREAD_LOCK:
        with INDEX_LOCK_PATH.open("a+") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _safe_filename(name: str, max_stem_len: int = 40) -> str:
    raw = Path(name or "asset").name
    raw_suffix = Path(raw).suffix.lower()[:12]
    suffix = re.sub(r"[^a-z0-9.]", "", raw_suffix)
    if suffix and not suffix.startswith("."):
        suffix = f".{suffix}"
    if suffix == ".":
        suffix = ""
    stem = Path(raw).stem
    # Strip duplicated upload/hash prefixes if re-uploaded from previous runs
    stem = re.sub(r"^(?:[0-9a-f]{8}_|upl_[0-9a-f]{10,16}_)+", "", stem)
    cleaned_stem = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff._-]+", "_", stem).strip("._")
    if len(cleaned_stem) > max_stem_len:
        cleaned_stem = cleaned_stem[:max_stem_len].rstrip("._-")
    if not cleaned_stem:
        cleaned_stem = f"upload_{uuid.uuid4().hex[:6]}"
    return f"{cleaned_stem}{suffix}"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _detect_kind(path: Path, mime_hint: str = "") -> str:
    ext = path.suffix.lower()
    mime_l = (mime_hint or "").strip().lower()
    if ext in IMAGE_EXTS or mime_l.startswith("image/"):
        return "image"
    if ext in VIDEO_EXTS or mime_l.startswith("video/"):
        return "video"
    if ext in AUDIO_EXTS or mime_l.startswith("audio/"):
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
        with INDEX_PATH.open("rb") as stream:
            raw = stream.read(MAX_INDEX_BYTES + 1)
        if len(raw) > MAX_INDEX_BYTES:
            raise ValueError("Uploads index exceeds byte limit")
        data = json.loads(raw)
        _validate_index(data)
        return data
    except (ValueError, UnicodeError, OSError) as exc:
        # A read must never mutate authoritative metadata or make unbounded backups.
        raise RuntimeError("Uploads index cannot be read; original preserved") from exc


def _validate_index(data: dict[str, Any]) -> None:
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ValueError("Invalid uploads index structure")
    if len(data["items"]) > MAX_INDEX_ITEMS:
        raise ValueError("Uploads index exceeds item limit")
    seen = set()
    for item in data["items"]:
        if not isinstance(item, dict) or not isinstance(item.get("upload_id"), str) or not item["upload_id"]:
            raise ValueError("Invalid upload identity")
        if item["upload_id"] in seen:
            raise ValueError("Duplicate upload identity")
        seen.add(item["upload_id"])
        if not isinstance(item.get("local_path"), str) or not item["local_path"]:
            raise ValueError("Invalid upload path")
        scopes = item.get("conversation_ids", [])
        if not isinstance(scopes, list) or any(not isinstance(cid, str) for cid in scopes):
            raise ValueError("Invalid upload conversation scope")


def _save_index(data: dict[str, Any]) -> None:
    _validate_index(data)
    raw = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(raw) > MAX_INDEX_BYTES:
        raise ValueError("Uploads index exceeds byte limit")
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    tmp = INDEX_PATH.with_name(f".index.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_bytes(raw)
        tmp.replace(INDEX_PATH)
    finally:
        tmp.unlink(missing_ok=True)


def _ensure_cached(src: Path, dst: Path, digest: str) -> None:
    dst.relative_to(UPLOADS_DIR.resolve())
    if dst.exists():
        if not dst.is_file() or _sha256(dst) != digest:
            raise ValueError("Upload cache digest mismatch; original preserved")
        return
    tmp = UPLOADS_DIR / f".upload.{uuid.uuid4().hex}.tmp"
    try:
        shutil.copyfile(src, tmp)
        if _sha256(tmp) != digest:
            raise ValueError("Upload source changed during registration")
        tmp.replace(dst)
    finally:
        tmp.unlink(missing_ok=True)


def register_upload_file(
    src_path: str | Path,
    filename: str | None = None,
    role_tag: str = "参考素材",
    note: str = "",
    mime_hint: str = "",
    conversation_id: str = "",
) -> dict[str, Any]:
    """Copy a local file into the uploads store and register its probed metadata."""
    src = Path(src_path).resolve()
    if not src.exists() or not src.is_file():
        raise FileNotFoundError(f"Upload source file not found: {src}")
    UPLOADS_DIR.mkdir(parents=True, exist_ok=True)
    safe_name = _safe_filename(filename or src.name)
    digest = _sha256(src)
    conv_id = str(conversation_id or "").strip()
    if conv_id:
        conv_tag = hashlib.sha256(conv_id.encode("utf-8")).hexdigest()[:4]
        upload_id = f"upl_{digest[:10]}{conv_tag}"
    else:
        upload_id = f"upl_{digest[:10]}"

    with _uploads_index_lock():
        # Deduplicate strictly within the same conversation scope so sessions never overwrite each other's metadata
        idx = _load_index()
        for existing in idx["items"]:
            if existing.get("upload_id") == upload_id:
                if existing.get("sha256") != digest or str(existing.get("conversation_id") or "") != conv_id:
                    raise ValueError("Upload identity collision; original preserved")
                _ensure_cached(src, Path(existing["local_path"]).resolve(), digest)
                if filename:
                    existing["filename"] = safe_name
                if role_tag and role_tag != "参考素材":
                    existing["role_tag"] = role_tag
                if note:
                    existing["note"] = note
                if conv_id:
                    cids = list(existing.get("conversation_ids") or [])
                    if existing.get("conversation_id") and existing["conversation_id"] not in cids:
                        cids.append(existing["conversation_id"])
                    if conv_id not in cids:
                        cids.append(conv_id)
                    existing["conversation_id"] = conv_id
                    existing["conversation_ids"] = cids
                _save_index(idx)
                return existing

        if len(idx["items"]) >= MAX_INDEX_ITEMS:
            raise ValueError("Uploads index exceeds item limit")
        # Store on disk with short content-addressed name (<= 24 chars) so downstream upload --name never overflows 100 chars
        ext = Path(safe_name).suffix.lower() or src.suffix.lower() or ".bin"
        dst = (UPLOADS_DIR / f"upl_{digest[:10]}{ext}").resolve()
        _ensure_cached(src, dst, digest)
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
            "conversation_id": conv_id,
            "conversation_ids": [conv_id] if conv_id else [],
            "created_at": _now_iso(),
            **meta,
        }
        idx["items"].insert(0, entry)
        _save_index(idx)
        return entry


def list_uploads(conversation_id: str | None = None) -> list[dict[str, Any]]:
    with _uploads_index_lock():
        idx = _load_index()
        items = idx["items"]
    if conversation_id is not None and str(conversation_id).strip():
        target = str(conversation_id).strip()
        filtered: list[dict[str, Any]] = []
        for it in items:
            cids = set(it.get("conversation_ids") or [])
            if it.get("conversation_id"):
                cids.add(str(it["conversation_id"]))
            if target in cids:
                filtered.append(it)
        return filtered
    return items


def get_upload(upload_id: str, conversation_id: str | None = None) -> dict[str, Any]:
    clean_id = upload_id.removeprefix("upload:").strip()
    for it in list_uploads(conversation_id=conversation_id):
        if it["upload_id"] == clean_id:
            return it
    raise FileNotFoundError(f"Uploaded asset not found: {upload_id}")


def delete_upload(upload_id: str, conversation_id: str | None = None) -> bool:
    clean_id = upload_id.removeprefix("upload:").strip()
    target_conv = str(conversation_id or "").strip()
    uploads_root = UPLOADS_DIR.resolve()
    with _uploads_index_lock():
        idx = _load_index()
        kept: list[dict[str, Any]] = []
        removed_paths: list[Path] = []
        removed = False
        for it in idx.get("items", []):
            if it.get("upload_id") == clean_id:
                if target_conv:
                    cids = set(it.get("conversation_ids") or [])
                    if it.get("conversation_id"):
                        cids.add(str(it["conversation_id"]))
                    if target_conv not in cids:
                        kept.append(it)
                        continue
                removed = True
                if it.get("local_path"):
                    removed_paths.append(Path(str(it["local_path"])))
            else:
                kept.append(it)
        if removed:
            still_referenced = {
                str(Path(str(k["local_path"])).resolve())
                for k in kept
                if k.get("local_path")
            }
            for lp in removed_paths:
                try:
                    resolved = lp.resolve()
                    resolved.relative_to(uploads_root)
                except ValueError:
                    continue
                if str(resolved) in still_referenced:
                    continue
                if resolved.exists():
                    try:
                        resolved.unlink()
                    except Exception:
                        pass
            _save_index({"items": kept})
        return removed


def _validate_safe_upload_local_path(raw_path: str) -> Path:
    """Restrict local file path specs strictly to files already inside UPLOADS_DIR (block arbitrary disk reads)."""
    fp = Path(raw_path.removeprefix("file://").removeprefix("file:")).resolve()
    allowed_root = UPLOADS_DIR.resolve()
    try:
        fp.relative_to(allowed_root)
    except ValueError as exc:
        raise PermissionError(
            f"禁止直接读取上传目录之外的本机路径: {raw_path}（请先通过上传接口提交素材再传 upload:<upload_id>）"
        ) from exc
    return fp


def _is_bare_upload_id(token: str) -> bool:
    return bool(re.fullmatch(r"upl_[0-9a-f]{8,16}", (token or "").strip(), re.IGNORECASE))


def resolve_user_character_spec(
    spec: str | dict[str, Any],
    *,
    conversation_id: str | None = None,
) -> dict[str, Any] | None:
    """Turn a user-uploaded slot spec (``upload:upl_xxx``, bare ``upl_xxx``, or dict) into a normalized character pack.

    Returns ``None`` when ``spec`` is a normal library ``pack_id`` (e.g. ``char_unico``).
    Rejects arbitrary ``file:`` / absolute filesystem paths outside ``UPLOADS_DIR``.
    """
    if isinstance(spec, str):
        s = spec.strip()
        parts = [p.strip() for p in s.split(",") if p.strip()]
        if not parts:
            return None
        def _is_upload_token(tok: str) -> bool:
            return tok.startswith("upload:") or tok.startswith("file:") or tok.startswith("/") or _is_bare_upload_id(tok)
        if not all(_is_upload_token(p) for p in parts):
            return None
        uploads: list[dict[str, Any]] = []
        for p in parts:
            if p.startswith("upload:") or _is_bare_upload_id(p):
                uploads.append(get_upload(p, conversation_id=conversation_id))
            else:
                fp = _validate_safe_upload_local_path(p)
                uploads.append(register_upload_file(fp, role_tag="角色参考图", conversation_id=conversation_id or ""))
        return _pack_from_uploads(uploads)

    if isinstance(spec, dict) and (spec.get("upload_id") or spec.get("upload_ids") or spec.get("local_path")):
        ids: list[str] = []
        if spec.get("upload_id"):
            ids.append(str(spec["upload_id"]))
        for uid in spec.get("upload_ids") or []:
            ids.append(str(uid))
        uploads = [get_upload(uid, conversation_id=conversation_id) for uid in ids]
        if spec.get("local_path"):
            fp = _validate_safe_upload_local_path(str(spec["local_path"]))
            uploads.append(register_upload_file(fp, role_tag="角色参考图", conversation_id=conversation_id or ""))
        return _pack_from_uploads(
            uploads,
            canonical_name=str(spec.get("name") or spec.get("canonical_name") or ""),
            appearance=str(spec.get("appearance") or spec.get("appearance_features") or ""),
            proportions=str(spec.get("proportions") or spec.get("absolute_proportions") or ""),
            visual_domain=str(spec.get("visual_domain") or "混合风格"),
        )
    return None


def _clean_upload_display_name(first: dict[str, Any], canonical_name: str = "") -> str:
    """Derive a clean, secret-free human display name for an uploaded character pack."""
    if canonical_name and canonical_name.strip():
        return canonical_name.strip()[:40]
    raw_note = str(first.get("note") or "").strip()
    # NEVER promote URLs, tokens, query strings, or "来自直链 ..." into character names / prompts!
    if raw_note and not re.search(r"https?://|token=|sig=|auth=|secret|来自.*直链", raw_note, re.IGNORECASE) and len(raw_note) <= 24:
        return raw_note
    raw_stem = Path(str(first.get("filename") or "角色")).stem
    stem_name = re.sub(r"_\d{4}_\d{6}$", "", raw_stem).strip("._-") or raw_stem
    if _GENERIC_CAMERA_STEM_RE.fullmatch(stem_name) or len(stem_name) <= 1:
        return "自设角色"
    return stem_name[:32]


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
    stem_name = re.sub(r"_\d{4}_\d{6}$", "", raw_stem).strip("._-") or raw_stem
    name = _clean_upload_display_name(first, canonical_name=canonical_name)
    views = []
    default_tags = ["三视图", "正面", "侧面", "面部特写"]
    for i, u in enumerate(img_items):
        tag = u.get("role_tag") if u.get("role_tag") in ("三视图", "正面", "侧面", "背面", "面部特写", "常用表情") else default_tags[min(i, len(default_tags) - 1)]
        safe_note = str(u.get("note") or "").strip()
        if re.search(r"https?://|token=|sig=|auth=|secret", safe_note, re.IGNORECASE):
            safe_note = ""
        views.append(
            {
                "view_id": f"view_{u['upload_id']}",
                "role_tag": tag,
                "path": u["filename"],
                "local_path": u["local_path"],
                "cloud_asset_id": f"upload://{u['upload_id']}",
                "desc": safe_note or f"{name}·{tag}",
                "upload_id": u["upload_id"],
            }
        )
    audios = []
    for u in aud_items:
        safe_aud_note = str(u.get("note") or "").strip()
        if re.search(r"https?://|token=|sig=|auth=|secret", safe_aud_note, re.IGNORECASE):
            safe_aud_note = ""
        audios.append(
            {
                "audio_id": u["upload_id"],
                "path": u["filename"],
                "local_path": u["local_path"],
                "cloud_asset_id": f"upload://{u['upload_id']}",
                "duration_sec": u.get("duration_sec", 0.0),
                "desc": safe_aud_note or f"{name}参考干声",
                "upload_id": u["upload_id"],
            }
        )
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

"""Resolve source asset tokens in the isolated, exact-material CLI view."""
from pathlib import Path
import re
from typing import Any
from . import uploads, web_research
from .catalog import LocalCatalogProvider
from .loader import load_blueprint, load_character_pack, TEMPLATES_ROOT
from .orchestrator import load_run_state, run_dir_of


def _file(value: Any, extensions: set[str]) -> str | None:
    if value:
        path = Path(value).resolve()
        if path.suffix.lower() in extensions:
            return str(path)
    return None


def _url(value: Any) -> str | None:
    url = str(value or "").strip()
    return url if url.startswith(("https://", "http://")) else None


def _character(key: str) -> dict[str, Any]:
    pack_id, sep, variant = key.partition("#")
    pack = load_character_pack(pack_id)
    view = pack.get("primary_view") or {}
    if sep and variant != "default":
        variants = {v["variant_id"]: v for v in pack.get("style_variants", [])}
        if variant not in variants:
            raise ValueError(f"未知角色形态 {key}，请使用 default 或 {list(variants)}")
        views = variants[variant]["views"]
        view = next((v for v in views if v.get("local_path") or v.get("preview_url")), {})
    else:
        view = {
            "local_path": view.get("local_path") or pack.get("preview_local"),
            "preview_url": view.get("preview_url") or pack.get("preview_url"),
        }
    has_voice = pack.get("preloaded_audio_count") or any(
        a.get("local_path") or a.get("uploaded_url") for a in pack.get("preloaded_audio", [])
    )
    return {
        "label": pack["canonical_name"], "canonical_name": pack["canonical_name"],
        "image": view.get("local_path"), "image_url": view.get("preview_url"),
        "badge": "有干声" if has_voice else "",
        "audio": next((path for a in pack.get("preloaded_audio", [])
                       if (path := _file(a.get("local_path"), {".wav", ".mp3", ".m4a", ".ogg", ".flac"}))
                       and pack.get("pack_dir") and Path(path).is_relative_to(Path(pack["pack_dir"]).resolve())), None),
    }


def _blueprint(key: str) -> dict[str, Any]:
    bp = load_blueprint(key)
    demo = bp["reference_assets"].get("preview_demo") or {}
    video = bp.get("preview_video_local")
    # Demo cuts can be shorter than the full blueprint. Use only matching timing.
    duration = demo.get("duration_sec") or demo.get("demo_video_duration_sec")
    if demo.get("demo_video_local"):
        match = re.search(r"(\d+(?:\.\d+)?)\s*秒", demo.get("description") or "")
        if not duration and match:
            duration = float(match[1])
    elif video:
        duration = next((sh.get("duration_sec") for sh in bp["shots"] if sh.get("clean_clip_local") == video), None)
    return {"label": bp["title"], "image": demo.get("cover_local"), "video": video, "duration_sec": duration}


def _research_video(key: str) -> dict[str, Any]:
    record = web_research.load_research_record(key)
    token = record.get("cover_ref_token")
    cover = (web_research.resolve_research_image(token, require_local=False) or {}) if token else {}
    return {
        "label": record.get("title"), "owner": record.get("owner"), "platform": record.get("platform"),
        "subtitle": record.get("owner"), "duration_sec": record.get("duration_sec"),
        "image": cover.get("local_path"),
        "image_url": record.get("pic") or record.get("cover_url") or cover.get("image_url"),
        "video_url": record.get("video_url"), "source_url": record.get("url") or record.get("source_url"),
    }


def _frame(key: str, state: dict[str, Any], scratch: bool) -> dict[str, Any]:
    if not scratch:
        for frame in state.get("style_frames") or []:
            if frame.get("frame_id") == key and _file(frame.get("local_path"), uploads.IMAGE_EXTS):
                return {"label": frame.get("label") or key, "image": frame["local_path"]}
        raise ValueError('当前方案没有这个参考帧，请使用实际抽帧结果中的令牌')
    root = run_dir_of("_scratch") / "style_frames"
    path = (root / f"{key}.png").resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f"未找到参考帧 {key}，请核对 run_id 和 frame_id")
    return {"label": key, "image": str(path)}


def _style_media(value):
    if not value:
        return None
    path = Path(value)
    root = TEMPLATES_ROOT / 'shared_assets'
    path = (path if path.is_absolute() else root / path).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError('画风预览不属于当前绑定的共享素材或文件不存在')
    return str(path)


def _resolve_asset(
    token: str, state: dict[str, Any], conversation_id: str | None, catalog: LocalCatalogProvider | None
) -> dict[str, Any]:
    kind, _, key = token.partition(":")
    # load_blueprint also supports local directories for import. Gates accept IDs only.
    if not re.fullmatch(r"[\w.-]+(?:#[\w.-]+)?", key) or ".." in key or key == ".":
        raise ValueError(f"非法 ref_token {token}，请使用目录或检索结果中的 ID")
    try:
        if kind == "char":
            return _character(key)
        if kind == "blueprint":
            return _blueprint(key)
        if kind == "style" and catalog:
            style = catalog.get("style", key)
            return {
                "label": style["name"], "subtitle": style.get("prompt_desc"),
                "image": _style_media(style.get("preview_local")), "video": _style_media(style.get("preview_video_local")),
            }
        if kind == "research_img":
            # The director restores metadata only. Its caller verifies and
            # freezes this path against the authoritative workspace manifest.
            rec = web_research.resolve_research_image(token, require_local=False)
            if not rec:
                raise ValueError(f"未找到 {token}，请重新检索参考图")
            return {
                "label": rec.get("title"), "image": rec.get("local_path"),
                "image_url": rec.get("image_url") or rec.get("media_url"), "source_url": rec.get("source_url"),
            }
        if kind == "research_ref":
            return _research_video(key)
        if kind == "upload":
            rec = uploads.get_upload(key, conversation_id=conversation_id)
            if rec["kind"] not in ("image", "video"):
                raise ValueError(f"{token} 不是图片或视频")
            return {
                "label": rec["filename"], "filename": rec["filename"], "kind": rec["kind"],
                rec["kind"]: rec["local_path"], "duration_sec": rec.get("duration_sec"),
            }
        if kind in ("frame", "scratch_frame"):
            return _frame(key, state, kind == "scratch_frame")
    except (FileNotFoundError, KeyError) as exc:
        raise ValueError(f"未找到 {token}，请核对当前会话、目录或检索结果中的 ID") from exc
    raise ValueError(f"不支持的 ref_token {token}，请使用目录、上传、检索或抽帧令牌")


def resolve_assets(spec, *, conversation_id):
    options = spec.get('options', [])
    if not isinstance(options, list) or not 1 <= len(options) <= 12:
        raise ValueError('媒体选择卡片须包含 1–12 个选项')
    state = load_run_state(spec['run_id']) if spec.get('run_id') else {}
    if state.get('conversation_id') and state['conversation_id'] != conversation_id:
        raise ValueError('方案不属于当前对话')
    catalog = LocalCatalogProvider()
    result = {}
    for option in options:
        if not isinstance(option, dict) or not isinstance(option.get('id'), str):
            raise ValueError('选项结构无效')
        token = option.get('ref_token')
        if not isinstance(token, str) or len(token) > 160:
            raise ValueError('选项必须使用实际素材令牌')
        result[option['id']] = _resolve_asset(token, state, conversation_id, catalog)
    return result

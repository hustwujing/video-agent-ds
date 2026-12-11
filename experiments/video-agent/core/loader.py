"""Dual v1+v2 template, character, shared-asset & adapter-policy loader.

Strictly READ-ONLY against ``templates/``. Whenever formal v2 files or new fields
land in ``templates/``, this loader automatically prefers them over local
compatibility overlays in ``experiments/video-agent/overlays/``.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from shared.errors import Failure, OperationError

EXPERIMENT_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = EXPERIMENT_ROOT.parents[1]
TEMPLATES_ROOT = Path(os.environ.get('VIDEO_AGENT_TEMPLATES_ROOT',str(REPO_ROOT/'templates'))).resolve()
LIBRARY_ROOT = EXPERIMENT_ROOT / "library"
EXACT_MATERIAL_VIEW = bool(os.environ.get('VIDEO_AGENT_TEMPLATES_ROOT'))
OVERLAYS_ROOT = EXPERIMENT_ROOT / "overlays"
OWNER_ID = os.environ.get("VIDEO_AGENT_OWNER_ID", "")
if OWNER_ID and not re.fullmatch(r"[a-f0-9]{32}", OWNER_ID):
    raise ValueError("Invalid workspace identity")
WORKSPACE_ROOT = Path(os.environ["VIDEO_AGENT_WORKSPACES_DIR"]).resolve() / OWNER_ID if OWNER_ID else EXPERIMENT_ROOT
RUNS_ROOT = WORKSPACE_ROOT / "runs"

ASPECT_RATIO_MAP = {
    "16:9 横屏": "16:9",
    "9:16 竖屏": "9:16",
    "1:1 方形": "1:1",
    "4:3": "4:3",
    "4:3 复古": "4:3",
    "3:4": "3:4",
    "3:4 竖屏": "3:4",
    "21:9": "21:9",
    "21:9 电影": "21:9",
    "16:9": "16:9",
    "9:16": "9:16",
    "1:1": "1:1",
}

V1_VIEW_TAG_MAP = {
    "three_view": "三视图",
    "front": "正面",
    "side": "侧面",
    "back": "背面",
    "face_closeup": "面部特写",
    "expressions": "常用表情",
}

V1_DOMAIN_MAP = {
    "anime_2d": "二维动漫",
    "2d_french_picturebook": "二维绘本",
    "3d_cartoon": "三维卡通",
    "live_action": "写实真人",
}


def _verified_https_url(val: Any) -> str | None:
    s = str(val or "").strip()
    return s if s.startswith("https://") else None


def _format_persona_summary(persona: dict[str, Any] | None) -> str:
    """Only join non-empty persona fields; return '' when all fields are blank."""
    if not isinstance(persona, dict):
        return ""
    parts: list[str] = []
    pers = str(persona.get("personality") or "").strip()
    if pers:
        parts.append(f"性格：{pers}")
    cps = [str(x).strip() for x in (persona.get("catchphrases") or []) if str(x).strip()]
    if cps:
        parts.append(f"口癖：{' / '.join(cps)}")
    partners = [str(x).strip() for x in (persona.get("common_partners") or []) if str(x).strip()]
    if partners:
        parts.append(f"常见搭档：{'、'.join(partners)}")
    taboos = [str(x).strip() for x in (persona.get("taboos") or []) if str(x).strip()]
    if taboos:
        parts.append(f"禁忌：{'；'.join(taboos)}")
    return "；".join(parts)


def _infer_view_style_hint(view: dict[str, Any], default_domain: str) -> str:
    """Infer a concise human-readable style/form tag for a character view without touching templates/."""
    path_low = str(view.get("path") or "").lower()
    desc = str(view.get("desc") or "")
    if "style_2d" in path_low or any(k in desc for k in ("二维扁平", "二维绘本", "美式二维")):
        return "二维画风变体"
    if "chibi_three_view" in path_low or ("盲盒" in desc and ("Q版" in desc or "Q 版" in desc)):
        return "三维盲盒Q版"
    if "chibi" in path_low or "Q 版" in desc or "Q版" in desc or "小肥鱼" in desc:
        return "Q版形态"
    if "sailor" in path_low or "水手服" in desc:
        return "水手服形态"
    if "高靴" in desc or "短裙" in desc:
        return "短裙高靴造型"
    if "3D" in desc or "三维" in desc:
        return "三维卡通"
    if "真人" in desc or "写实" in desc or "影视" in desc:
        return "写实真人"
    return default_domain or "标准设定"


def _annotate_character_views(views: list[dict[str, Any]], default_domain: str) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Attach stable view_id, style_hint, and single canonical is_primary marker."""
    if not views:
        return [], None
    primary_idx = next(
        (i for i, v in enumerate(views) if v.get("role_tag") == "三视图" and (v.get("local_path") or v.get("preview_url"))),
        None,
    )
    if primary_idx is None:
        primary_idx = next((i for i, v in enumerate(views) if v.get("role_tag") == "三视图"), None)
    if primary_idx is None:
        primary_idx = next((i for i, v in enumerate(views) if v.get("local_path") or v.get("preview_url")), 0)

    annotated: list[dict[str, Any]] = []
    for i, v in enumerate(views):
        raw_path = str(v.get("path") or "")
        view_id = Path(raw_path).stem if raw_path else str(v.get("asset_id") or f"view_{i}")
        annotated.append(
            {
                **v,
                "view_id": view_id,
                "is_primary": i == primary_idx,
                "style_hint": _infer_view_style_hint(v, default_domain),
            }
        )
    return annotated, annotated[primary_idx]


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_runtime_json(path: Path) -> dict[str, Any]:
    try:
        return load_json(path)
    except (OSError,ValueError,KeyError,TypeError) as error:
        raise OperationError(Failure(
            "material_runtime_dependencies_unavailable", "系统创作基础素材暂不可用", "material_access",
            "使用排查编号检查 platform 与 shared_assets 的精确版本视图",
        )) from error


def _load_catalog_overrides() -> dict[str, Any]:
    p = OVERLAYS_ROOT / "catalog_overrides.json"
    return load_json(p) if p.exists() else {}


def load_adapter_policy() -> dict[str, Any]:
    base = _load_runtime_json(TEMPLATES_ROOT / "platform" / "model_adapter_policy.json")
    ov_path = OVERLAYS_ROOT / "adapter_overrides.json"
    ov = load_json(ov_path) if ov_path.exists() else {}
    merged = dict(base)
    for key in ("credit_estimates", "live_operation_constraints", "image_model_frontend_aliases"):
        if key in ov:
            merged[key] = ov[key]
    if isinstance(ov.get("image_routes"), dict):
        merged_img_routes = dict(base.get("image_routes") or {})
        merged_img_routes.update(ov["image_routes"])
        merged["image_routes"] = merged_img_routes
    if isinstance(ov.get("video_routes"), dict):
        merged_vid_routes = dict(base.get("video_routes") or {})
        merged_vid_routes.update(ov["video_routes"])
        merged["video_routes"] = merged_vid_routes
    return merged


def load_catalog_index() -> dict[str, Any] | None:
    p = TEMPLATES_ROOT / "catalog_index.json"
    return load_json(p) if p.exists() else None


def load_shared_assets() -> dict[str, dict[str, Any]]:
    shared_dir = TEMPLATES_ROOT / "shared_assets"
    styles = {s["style_id"]: s for s in _load_runtime_json(shared_dir / "styles.json")["styles"]}
    subtitles = {s["style_id"]: s for s in _load_runtime_json(shared_dir / "subtitles.json")["styles"]}
    audio_sfx = {s["asset_id"]: s for s in _load_runtime_json(shared_dir / "audio_sfx.json")["items"]}

    formal_presets = shared_dir / "editing_presets.json"
    overlay_presets = OVERLAYS_ROOT / "editing_presets.json"
    presets_src = formal_presets if formal_presets.exists() else overlay_presets
    editing_presets: dict[str, Any] = {}
    for raw_p in _load_runtime_json(presets_src)["presets"]:
        pid = raw_p["preset_id"]
        tp = raw_p.get("transition_policy", {})
        norm_tp = {
            "opening": tp.get("opening") or tp.get("intro", "淡入淡出"),
            "middle_default": tp.get("middle_default") or tp.get("middle", "硬切"),
            "climax_accent": tp.get("climax_accent") or tp.get("chorus_drop") or tp.get("climax_punchline") or tp.get("twist_cue") or tp.get("reveal_scare") or "硬切",
            "ending": tp.get("ending") or tp.get("outro", "淡入淡出"),
        }
        burn_default = raw_p.get("burn_subtitles_by_default")
        if burn_default is None:
            if "burn_subtitles" in raw_p:
                burn_default = bool(raw_p["burn_subtitles"])
            else:
                burn_default = pid not in ("edit_mv_beat_sync", "edit_clean_draft_fast")
        vfx = raw_p.get("visual_fx") or (
            {"vignette": True, "vhs_noise": True, "cctv_timestamp": True}
            if pid == "edit_suspense_cctv"
            else {"vignette": False, "vhs_noise": False, "cctv_timestamp": False}
        )
        editing_presets[pid] = {
            **raw_p,
            "tagline": raw_p.get("tagline") or raw_p.get("description", ""),
            "recommended_for": raw_p.get("recommended_for") or raw_p.get("applicable_categories", []),
            "transition_policy": norm_tp,
            "burn_subtitles_by_default": burn_default,
            "wrapper_mode": raw_p.get("wrapper_mode") or "none",
            "visual_fx": vfx,
        }
    return {
        "styles": styles,
        "subtitles": subtitles,
        "audio_sfx": audio_sfx,
        "editing_presets": editing_presets,
        "_sources": {
            "editing_presets": str(presets_src),
        },
    }


def _resolve_local_file(base_dir: Path, rel_or_abs: str | None) -> str | None:
    if not rel_or_abs:
        return None
    p = Path(rel_or_abs)
    if p.is_absolute():
        return str(p) if p.exists() else None
    cand = (base_dir / rel_or_abs).resolve()
    return str(cand) if cand.exists() else None


def _character_roots() -> list[Path]:
    roots = [TEMPLATES_ROOT / "characters"]
    if not EXACT_MATERIAL_VIEW and (LIBRARY_ROOT / "characters").exists():
        roots.append(LIBRARY_ROOT / "characters")
    return roots


def _blueprint_roots() -> list[Path]:
    roots = [TEMPLATES_ROOT / "blueprints"]
    if not EXACT_MATERIAL_VIEW and (LIBRARY_ROOT / "blueprints").exists():
        roots.append(LIBRARY_ROOT / "blueprints")
    return roots


def load_character_pack(pack_id: str, _visited: set[str] | None = None) -> dict[str, Any]:
    """Load a single character or squad pack (normalized to v2 schema) across templates/ & library/."""
    visited = set(_visited or ())
    cdir: Path | None = None
    for chars_dir in _character_roots():
        cand = chars_dir / pack_id
        if (cand / "manifest.json").exists():
            cdir = cand
            break
    if cdir is None:
        raise FileNotFoundError(f"Character/squad pack not found: {pack_id}")
    mp = cdir / "manifest.json"
    raw = load_json(mp)
    overrides = _load_catalog_overrides().get("characters", {}).get(pack_id, {})

    if raw.get("entry_type") == "多人小队":
        visited.add(raw["pack_id"])
        member_ids = list(raw.get("member_pack_ids", []))
        members_summary: list[dict[str, Any]] = []
        total_ready_audio = 0
        total_local_audio = 0
        any_dub = False
        first_preview: str | None = None
        first_preview_url: str | None = None
        ready_members = 0
        local_members = 0
        cloud_members = 0
        for mid in member_ids:
            if mid in visited:
                continue
            try:
                mpack = load_character_pack(mid, _visited=visited)
            except FileNotFoundError:
                continue
            m_has_local = bool(mpack.get("has_local_media"))
            m_has_cloud = bool(mpack.get("has_cloud_media"))
            m_has_ready = m_has_local or m_has_cloud
            if m_has_local:
                local_members += 1
            if m_has_cloud:
                cloud_members += 1
            if m_has_ready:
                ready_members += 1
            m_prev = (mpack.get("primary_view") or {}).get("local_path") or mpack.get("preview_local")
            m_prev_url = (mpack.get("primary_view") or {}).get("preview_url") or mpack.get("preview_url")
            if not first_preview and m_prev:
                first_preview = m_prev
            if not first_preview_url and m_prev_url:
                first_preview_url = m_prev_url
            m_local_auds = sum(1 for a in mpack.get("preloaded_audio", []) if a.get("local_path"))
            m_ready_auds = sum(1 for a in mpack.get("preloaded_audio", []) if a.get("local_path") or a.get("uploaded_url"))
            total_local_audio += m_local_auds
            total_ready_audio += m_ready_auds
            if mpack.get("supports_dub_reshoot") and m_ready_auds > 0:
                any_dub = True
            members_summary.append(
                {
                    "pack_id": mpack["pack_id"],
                    "canonical_name": mpack["canonical_name"],
                    "preview_local": m_prev,
                    "preview_url": m_prev_url,
                    "has_local_media": m_has_local,
                    "has_cloud_media": m_has_cloud,
                    "has_ready_media": m_has_ready,
                    "preloaded_audio_count": m_ready_auds,
                }
            )
        has_local_media = local_members > 0
        has_cloud_media = cloud_members > 0
        has_ready_media = ready_members > 0
        derived_readiness = (
            "ready"
            if (member_ids and ready_members == len(member_ids))
            else ("partial" if ready_members > 0 else "placeholder")
        )
        derived_audio_readiness = "ready" if total_ready_audio > 0 else "missing"
        raw_ar = raw.get("asset_readiness")
        eff_ar = derived_readiness if (not raw_ar or raw_ar == "inherited") else raw_ar
        raw_aud = raw.get("audio_readiness")
        eff_aud = derived_audio_readiness if (not raw_aud or raw_aud == "inherited") else raw_aud
        return {
            "schema_version": raw.get("schema_version", "template.character/v2"),
            "pack_id": raw["pack_id"],
            "entry_type": "多人小队",
            "canonical_name": raw["canonical_name"],
            "aliases": list(dict.fromkeys(raw.get("aliases", []) + overrides.get("aliases_extra", []))),
            "visual_domain": raw["visual_domain"],
            "safety_risk_tier": raw.get("safety_risk_tier", "low"),
            "asset_readiness": eff_ar,
            "audio_readiness": eff_aud,
            "supports_dub_reshoot": raw.get("supports_dub_reshoot", any_dub),
            "retrieval": raw.get("retrieval", {}),
            "member_pack_ids": member_ids,
            "members_summary": members_summary,
            "squad_dynamics": raw.get("squad_dynamics", ""),
            "preview_local": first_preview,
            "preview_url": first_preview_url,
            "has_local_media": has_local_media,
            "has_cloud_media": has_cloud_media,
            "has_ready_media": has_ready_media,
            "has_local_audio": total_local_audio > 0,
            "has_ready_audio": total_ready_audio > 0,
            "preloaded_audio_count": total_ready_audio,
            "pack_dir": str(cdir.resolve()),
        }

    if raw.get("schema_version") == "template.character/v1":
        domain = V1_DOMAIN_MAP.get(raw.get("visual_domain", ""), raw.get("visual_domain", "二维动漫"))
        views = []
        for v in raw.get("views", []):
            local_path = _resolve_local_file(cdir, v.get("path"))
            views.append(
                {
                    "role_tag": V1_VIEW_TAG_MAP.get(v["role_tag"], v["role_tag"]),
                    "orig_tag": v["role_tag"],
                    "path": v["path"],
                    "local_path": local_path,
                    "cloud_asset_id": f"local://{local_path}" if local_path else f"pending_upload://{pack_id}_{v['role_tag']}.png",
                    "desc": v["desc"],
                }
            )
        views, primary_view = _annotate_character_views(views, domain)
        va = raw["visual_anchors"]
        clean_props = overrides.get("clean_absolute_proportions", va["proportions_note"])
        return {
            "schema_version": "template.character/v2-compat",
            "pack_id": raw["pack_id"],
            "entry_type": "单角色",
            "canonical_name": raw["canonical_name"],
            "aliases": list(dict.fromkeys(raw.get("aliases", []) + overrides.get("aliases_extra", []))),
            "visual_domain": domain,
            "safety_risk_tier": "low" if raw.get("safety_tier") == "safe_original" else raw.get("safety_risk_tier", "low"),
            "views": views,
            "primary_view": primary_view,
            "preview_local": (primary_view or {}).get("local_path"),
            "appearance_features": va["short_prompt_desc"],
            "absolute_proportions": clean_props,
            "preloaded_audio": [],
            "persona_summary": raw.get("tagline", ""),
            "pack_dir": str(cdir.resolve()),
            "has_local_media": any(bool(v["local_path"]) for v in views),
        }

    # Standard v2 character (supports formal style_variants[] & verified HTTPS cloud_asset_id)
    domain = raw["visual_domain"]
    raw_style_variants = raw.get("style_variants") or []
    views = []
    for v in raw.get("views", []):
        local_path = _resolve_local_file(cdir, v.get("path"))
        https_url = _verified_https_url(v.get("cloud_asset_id"))
        v_entry = {
            "role_tag": v["role_tag"],
            "path": v.get("path", ""),
            "local_path": local_path,
            "cloud_asset_id": v.get("cloud_asset_id", ""),
            "preview_url": https_url,
            "desc": v.get("desc", ""),
            "variant_id": "default",
            "variant_label": f"默认（{domain}）",
            "variant_type": "默认主形态",
            "visual_domain": domain,
        }
        if v.get("asset_id"):
            v_entry["asset_id"] = v["asset_id"]
        if https_url:
            v_entry["uploaded_url"] = https_url
        views.append(v_entry)
    views, primary_view = _annotate_character_views(views, domain)
    if raw_style_variants:
        for v in views:
            v["style_hint"] = f"默认（{domain}）·{v['role_tag']}" if len(views) > 1 else f"默认（{domain}）"

    style_variants: list[dict[str, Any]] = []
    variant_views_flat: list[dict[str, Any]] = []
    for sv in raw_style_variants:
        sv_id = sv["variant_id"]
        sv_label = sv["label"]
        sv_type = sv["variant_type"]
        sv_dom = sv["visual_domain"]
        sv_raw_views = sv.get("views", [])
        sv_views: list[dict[str, Any]] = []
        for idx, svv in enumerate(sv_raw_views):
            local_path = _resolve_local_file(cdir, svv.get("path"))
            https_url = _verified_https_url(svv.get("cloud_asset_id"))
            raw_p = str(svv.get("path") or "")
            vid = Path(raw_p).stem if raw_p else str(svv.get("asset_id") or f"{sv_id}_{idx}")
            sv_entry = {
                "role_tag": svv["role_tag"],
                "path": raw_p,
                "local_path": local_path,
                "cloud_asset_id": svv.get("cloud_asset_id", ""),
                "preview_url": https_url,
                "desc": svv.get("desc", ""),
                "view_id": vid,
                "is_primary": False,
                "is_variant_primary": idx == 0,
                "variant_id": sv_id,
                "variant_label": sv_label,
                "variant_type": sv_type,
                "visual_domain": sv_dom,
                "style_hint": f"{sv_label}·{svv['role_tag']}" if len(sv_raw_views) > 1 else sv_label,
            }
            if https_url:
                sv_entry["uploaded_url"] = https_url
            sv_views.append(sv_entry)
        style_variants.append(
            {
                "variant_id": sv_id,
                "label": sv_label,
                "variant_type": sv_type,
                "visual_domain": sv_dom,
                "trigger_keywords": list(sv.get("trigger_keywords", [])),
                "appearance_features": sv.get("appearance_features"),
                "absolute_proportions": sv.get("absolute_proportions"),
                "views": sv_views,
            }
        )
        variant_views_flat.extend(sv_views)

    all_views = [*views, *variant_views_flat]

    audios = []
    for a in raw.get("preloaded_audio", []):
        local_path = _resolve_local_file(cdir, a.get("path"))
        https_url = _verified_https_url(a.get("cloud_asset_id"))
        a_entry = {**a, "local_path": local_path}
        if https_url:
            a_entry["uploaded_url"] = https_url
        audios.append(a_entry)
    va = raw["visual_anchors"]
    persona_summary = _format_persona_summary(raw.get("persona"))
    has_local_media = any(bool(v["local_path"]) for v in all_views)
    has_cloud_media = any(bool(v.get("preview_url")) for v in all_views)
    has_ready_media = has_local_media or has_cloud_media
    has_ready_audio = any(bool(a.get("local_path") or a.get("uploaded_url")) for a in audios)
    return {
        "schema_version": raw.get("schema_version", "template.character/v2"),
        "pack_id": raw["pack_id"],
        "entry_type": "单角色",
        "source_package": raw.get("source_package"),
        "canonical_name": raw["canonical_name"],
        "aliases": list(dict.fromkeys(raw.get("aliases", []) + overrides.get("aliases_extra", []))),
        "visual_domain": domain,
        "safety_risk_tier": raw.get("safety_risk_tier", "low"),
        "asset_readiness": raw.get("asset_readiness", "ready" if has_ready_media else "placeholder"),
        "audio_readiness": raw.get("audio_readiness", "ready" if has_ready_audio else ("placeholder" if audios else "missing")),
        "supports_dub_reshoot": raw.get("supports_dub_reshoot", bool(audios)),
        "retrieval": raw.get("retrieval", {}),
        "views": views,
        "all_views": all_views,
        "style_variants": style_variants,
        "primary_view": primary_view,
        "preview_local": (primary_view or {}).get("local_path"),
        "preview_url": (primary_view or {}).get("preview_url"),
        "appearance_features": va["appearance_features"],
        "absolute_proportions": va["absolute_proportions"],
        "preloaded_audio": audios,
        "persona_summary": persona_summary,
        "verified_facts": raw.get("verified_facts") or {},
        "pack_dir": str(cdir.resolve()),
        "has_local_media": has_local_media,
        "has_cloud_media": has_cloud_media,
        "has_ready_media": has_ready_media,
        "has_ready_audio": has_ready_audio,
    }


def expand_character_pack(pack_id: str) -> list[dict[str, Any]]:
    pack = load_character_pack(pack_id)
    if pack["entry_type"] == "多人小队":
        members: list[dict[str, Any]] = []
        for mid in pack["member_pack_ids"]:
            members.extend(expand_character_pack(mid))
        return members
    return [pack]


def load_all_characters() -> dict[str, dict[str, Any]]:
    index = load_catalog_index()
    if index is not None:
        return {c["pack_id"]: load_character_pack(c["pack_id"]) for c in index["characters_and_squads"]}
    result: dict[str, dict[str, Any]] = {}
    for chars_dir in _character_roots():
        if not chars_dir.exists():
            continue
        for cdir in sorted(chars_dir.iterdir()):
            if (cdir / "manifest.json").exists():
                pack = load_character_pack(cdir.name)
                result.setdefault(pack["pack_id"], pack)
    return result


def load_blueprint(blueprint_id_or_dir: str) -> dict[str, Any]:
    try:
        return _load_blueprint(blueprint_id_or_dir)
    except FileNotFoundError as error:
        if error.filename is None:
            raise
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise OperationError(Failure("blueprint_unavailable", "这份创作方案暂时无法使用",
                                 "input_validation", "可更换其他方案，或确认按原需求创建原创方案")) from None


def _load_blueprint(blueprint_id_or_dir: str) -> dict[str, Any]:
    """Load any blueprint (v1 or v2) normalized into a clean v2 runtime bundle across templates/ & library/."""
    target_dir: Path | None = None
    for bp_root in _blueprint_roots():
        if not bp_root.exists():
            continue
        for bdir in sorted(bp_root.iterdir()):
            mp = bdir / "manifest.json"
            if not mp.exists():
                continue
            if bdir.name == blueprint_id_or_dir:
                target_dir = bdir
                break
            try:
                raw_check = load_json(mp)
            except (OSError, ValueError):
                continue
            if isinstance(raw_check, dict) and raw_check.get("blueprint_id") == blueprint_id_or_dir:
                target_dir = bdir
                break
        if target_dir is not None:
            break
    if target_dir is None:
        cand = Path(blueprint_id_or_dir)
        if (cand / "manifest.json").exists():
            target_dir = cand
    if target_dir is None:
        raise FileNotFoundError(f"Blueprint not found: {blueprint_id_or_dir}")

    raw = load_json(target_dir / "manifest.json")
    bid = raw["blueprint_id"]
    ov = _load_catalog_overrides().get("blueprints", {}).get(bid, {})
    is_v1 = raw.get("schema_version") == "template.blueprint/v1"

    playbook_text = ""
    pb_file = raw.get("files", {}).get("playbook")
    if pb_file and (target_dir / pb_file).exists():
        playbook_text = (target_dir / pb_file).read_text(encoding="utf-8")

    timeline_raw = load_json(target_dir / raw["files"]["timeline"])
    if not isinstance(timeline_raw, dict) or not timeline_raw:
        raise ValueError("Invalid blueprint timeline")
    editing_ov = ov.get("editing", {})

    if is_v1:
        v2c = ov.get("v2_compat", {})
        shots_raw = load_json(target_dir / raw["files"]["shots"])
        shots_norm = []
        for s in shots_raw["shots"]:
            clip_local = _resolve_local_file(target_dir, s.get("clip_path"))
            rec_tags = [V1_VIEW_TAG_MAP.get(t, t) for t in s.get("recommended_char_views", ["three_view", "front"])]
            shots_norm.append(
                {
                    "shot_id": s["shot_id"],
                    "index": s["index"],
                    "title": s["title"],
                    "start_ms": s.get("start_ms", 0),
                    "end_ms": s.get("end_ms", s["duration_ms"]),
                    "duration_ms": s["duration_ms"],
                    "duration_sec": s["duration_sec"],
                    "generation_mode": "原片视觉换角",
                    "importance": "核心高光" if s["shot_id"] == "shot_07" else "常规动作",
                    "present_slots": s.get("present_slots", []),
                    "zero_cost_reuse_when_unreplaced": True,
                    "slot_anchors": s.get("slot_anchors", {}),
                    "recommended_char_views": rec_tags,
                    "action_and_continuity": f"{s.get('scene_desc', '')}。{s.get('action_preservation', '')}".strip("。"),
                    "clean_clip_cloud_asset_id": f"local://{clip_local}" if clip_local else "",
                    "clean_clip_local": clip_local,
                }
            )
        slot_types = v2c.get("slot_types", {})
        slots_norm = []
        for sl in raw.get("slots", []):
            st = slot_types.get(sl["slot_id"], {})
            slots_norm.append(
                {
                    "slot_id": sl["slot_id"],
                    "slot_type": st.get("slot_type", "主角"),
                    "role_name": sl["role_name"],
                    "original_anchor": sl["original_anchor"],
                    "default_action": st.get("default_action", "保留原片"),
                }
            )

        # Normalize v1 audio & timeline into v2 variant structure
        audio_tracks_norm: dict[str, Any] = {}
        for tid, tinfo in raw.get("audio_tracks", {}).items():
            alocal = _resolve_local_file(target_dir, tinfo.get("path"))
            audio_tracks_norm[tid] = {
                "asset_type": "完整对齐音轨",
                "title": tinfo.get("title", tid),
                "duration_ms": tinfo.get("duration_ms", 0),
                "cloud_asset_id": f"local://{alocal}" if alocal else "",
                "local_path": alocal,
            }

        t_vid_map = {t["shot_id"]: t for t in timeline_raw.get("tracks", {}).get("video", [])}
        tl_variants: dict[str, Any] = {}
        variants_norm: dict[str, Any] = {}
        for vid, vcfg in raw.get("variants", {}).items():
            seq = []
            for idx, sid in enumerate(vcfg["shot_ids"]):
                t_item = t_vid_map.get(sid, {})
                dur_ms = int(t_item.get("target_duration_ms", 5000))
                seq.append(
                    {
                        "shot_id": sid,
                        "target_duration_ms": dur_ms,
                        "transition_in": "淡入淡出" if idx == 0 else "硬切",
                        "transition_out": "淡入淡出" if idx == len(vcfg["shot_ids"]) - 1 else "硬切",
                    }
                )
            total_ms = sum(x["target_duration_ms"] for x in seq)
            bgm_key = vcfg.get("bgm_track", "bgm_primary")
            tl_variants[vid] = {
                "target_total_duration_ms": total_ms,
                "video_sequence": seq,
                "audio_mix": {
                    "mix_rule": "静音原视频声音",
                    "tracks": [
                        {
                            "track_type": "背景音乐",
                            "aligned_audio_track_id": bgm_key,
                            "start_ms": 0,
                            "volume_db": 0.0,
                            "fade_in_ms": 200,
                            "fade_out_ms": 1500,
                        }
                    ],
                },
            }
            variants_norm[vid] = {
                **vcfg,
                "aligned_audio_track_id": bgm_key,
                "timeline_variant_key": vid,
            }

        prompts_norm = {
            "shot_video": {"template": v2c["shot_video_prompt_template"]},
            "shot_qc_repair": {"template": v2c["qc_repair_prompt_template"]},
        }
        preview_sheet = _resolve_local_file(target_dir, raw.get("files", {}).get("preview_contact_sheet"))
        timeline_norm = {
            "schema_version": "template.timeline/v2-compat",
            "blueprint_id": bid,
            "duration_align_mode": "微变速卡点对齐",
            "speed_bounds": timeline_raw.get("timing_policy", {"min_speed_factor": 0.75, "max_speed_factor": 1.35}),
            "subtitle_style_ref": "sub_minimal_mv",
            "subtitle_position": "底部常规区",
            "default_editing_preset": editing_ov.get("default_editing_preset", "edit_mv_beat_sync"),
            "recommended_editing_presets": editing_ov.get(
                "recommended_editing_presets", ["edit_mv_beat_sync", "edit_douyin_hook_frame", "edit_clean_draft_fast"]
            ),
            "skip_shot_audio_policy": editing_ov.get("skip_shot_audio_policy", "trim_bgm_segment"),
            "variants": tl_variants,
        }
        return {
            "schema_version": "template.blueprint/v2-compat",
            "blueprint_id": bid,
            "dir_name": target_dir.name,
            "blueprint_dir": str(target_dir.resolve()),
            "title": raw["title"],
            "aliases": raw.get("aliases", []),
            "template_category": v2c.get("template_category", "纯视觉替换"),
            "source_video_mode": v2c.get("source_video_mode", "带原片切片"),
            "sound_mode": v2c.get("sound_mode", "纯音乐后期贴回"),
            "default_cross_style_bridge": v2c.get("default_cross_style_bridge", "保角色比例只融原片光影"),
            "base_visual_style": v2c.get("base_visual_style", "二维绘本"),
            "base_visual_style_desc": raw.get("visual_style_anchor", ""),
            "default_aspect_ratio": v2c.get("default_aspect_ratio", "16:9 横屏"),
            "referenced_character_ids": [],
            "safety_risk_tier": v2c.get("safety_risk_tier", "standard"),
            "slots": slots_norm,
            "variants": variants_norm,
            "reference_assets": {
                "aligned_audio_tracks": audio_tracks_norm,
                "preview_demo": {
                    "cover_local": preview_sheet,
                },
            },
            "shots": shots_norm,
            "beats": [],
            "world_assets": None,
            "prompts": prompts_norm,
            "timeline": timeline_norm,
            "playbook": playbook_text,
            "retrieval": ov.get("retrieval", {}),
            "has_local_media": any(bool(s.get("clean_clip_local")) for s in shots_norm),
            "is_index_only": False,
        }

    # Standard v2 blueprint
    prompts_raw = load_json(target_dir / raw["files"]["prompts"])["prompt_templates"]
    shots_norm = []
    if "shots" in raw["files"]:
        s_raw = load_json(target_dir / raw["files"]["shots"])["shots"]
        for s in s_raw:
            local_clip = _resolve_local_file(target_dir, s.get("clip_path"))
            shots_norm.append({**s, "clean_clip_local": local_clip})
    beats_norm = []
    if "beats" in raw["files"]:
        beats_norm = load_json(target_dir / raw["files"]["beats"])["beats"]
    world_norm = None
    if "world_assets" in raw["files"]:
        world_norm = load_json(target_dir / raw["files"]["world_assets"])

    # Merge optional editing overlays only where formal timeline lacks them
    timeline_norm = dict(timeline_raw)
    if "default_editing_preset" not in timeline_norm:
        timeline_norm["default_editing_preset"] = editing_ov.get("default_editing_preset", "edit_mv_beat_sync")
    if "recommended_editing_presets" not in timeline_norm:
        timeline_norm["recommended_editing_presets"] = editing_ov.get(
            "recommended_editing_presets", [timeline_norm["default_editing_preset"], "edit_douyin_hook_frame", "edit_clean_draft_fast"]
        )
    if "skip_shot_audio_policy" not in timeline_norm:
        timeline_norm["skip_shot_audio_policy"] = editing_ov.get("skip_shot_audio_policy", "keep_dialogue_flow")
    if "sfx_cues" not in timeline_norm and "sfx_cues" in editing_ov:
        timeline_norm["sfx_cues"] = editing_ov["sfx_cues"]
    if "variant_shot_duration_overrides" in editing_ov:
        timeline_norm.setdefault("variant_shot_duration_overrides", editing_ov["variant_shot_duration_overrides"])

    # Attach local paths for formal v2 audio tracks, scene_and_prop_kit, style_and_scene_refs, world_assets & preview covers
    ref_assets = json.loads(json.dumps(raw.get("reference_assets", {})))
    for t in ref_assets.get("aligned_audio_tracks", {}).values():
        if t.get("path") and not t.get("local_path"):
            lp = _resolve_local_file(target_dir, t["path"])
            if lp:
                t["local_path"] = lp
    for kit_item in ref_assets.get("scene_and_prop_kit", []):
        if kit_item.get("path") and not kit_item.get("local_path"):
            lp = _resolve_local_file(target_dir, kit_item["path"])
            if lp:
                kit_item["local_path"] = lp
        https_u = _verified_https_url(kit_item.get("cloud_asset_id"))
        if https_u and not kit_item.get("uploaded_url"):
            kit_item["uploaded_url"] = https_u
    for sref in ref_assets.get("style_and_scene_refs", []):
        if sref.get("path") and not sref.get("local_path"):
            lp = _resolve_local_file(target_dir, sref["path"])
            if lp:
                sref["local_path"] = lp
        https_u = _verified_https_url(sref.get("cloud_asset_id"))
        if https_u and not sref.get("uploaded_url"):
            sref["uploaded_url"] = https_u
    if isinstance(world_norm, dict):
        for sg in world_norm.get("permanent_scenes", []):
            for sv in sg.get("views", []):
                if sv.get("path") and not sv.get("local_path"):
                    lp = _resolve_local_file(target_dir, sv["path"])
                    if lp:
                        sv["local_path"] = lp
    prev_demo = ref_assets.get("preview_demo", {})
    if prev_demo.get("cover_path") and not prev_demo.get("cover_local"):
        clp = _resolve_local_file(target_dir, prev_demo["cover_path"])
        if clp:
            prev_demo["cover_local"] = clp
    if editing_ov.get("fallback_bgm_from_blueprint"):
        try:
            fb_bp = load_blueprint(editing_ov["fallback_bgm_from_blueprint"])
            fb_tracks = fb_bp["reference_assets"].get("aligned_audio_tracks", {})
            fb_local = next((t.get("local_path") for t in fb_tracks.values() if t.get("local_path")), None)
            if fb_local:
                for t in ref_assets.get("aligned_audio_tracks", {}).values():
                    t.setdefault("local_path", fb_local)
        except Exception:
            pass

    retrieval = raw.get("retrieval") or ov.get("retrieval", {})
    has_local = (
        any(bool(s.get("clean_clip_local")) for s in shots_norm)
        or any(bool(t.get("local_path")) for t in ref_assets.get("aligned_audio_tracks", {}).values())
    )
    return {
        "schema_version": raw.get("schema_version", "template.blueprint/v2"),
        "blueprint_id": bid,
        "dir_name": target_dir.name,
        "blueprint_dir": str(target_dir.resolve()),
        "title": raw["title"],
        "aliases": raw.get("aliases", []),
        "asset_readiness": raw.get("asset_readiness", "ready" if has_local else "placeholder"),
        "presentation_policy": raw.get("presentation_policy", {}),
        "min_intake_questions": raw.get("min_intake_questions", []),
        "template_category": raw["template_category"],
        "source_video_mode": raw["source_video_mode"],
        "sound_mode": raw["sound_mode"],
        "default_cross_style_bridge": raw["default_cross_style_bridge"],
        "base_visual_style": raw["base_visual_style"],
        "base_visual_style_desc": raw.get("base_visual_style_desc", ""),
        "default_aspect_ratio": raw["default_aspect_ratio"],
        "referenced_character_ids": raw.get("referenced_character_ids", []),
        "safety_risk_tier": raw.get("safety_risk_tier", "standard"),
        "slots": raw.get("slots", []),
        "variants": raw.get("variants", {}),
        "reference_assets": ref_assets,
        "shots": shots_norm,
        "beats": beats_norm,
        "world_assets": world_norm,
        "prompts": prompts_raw,
        "timeline": timeline_norm,
        "playbook": playbook_text,
        "retrieval": retrieval,
        "has_local_media": has_local,
        "is_index_only": False,
    }


def load_all_blueprints() -> dict[str, dict[str, Any]]:
    index = load_catalog_index()
    candidates = ([b["dir_name"] for b in index["blueprints"]] if index is not None else
                  [bdir.name for root in _blueprint_roots() if root.exists() for bdir in sorted(root.iterdir())
                   if (bdir / "manifest.json").exists()])
    result: dict[str, dict[str, Any]] = {}
    for candidate in candidates:
        try:
            bp = load_blueprint(candidate)
        except (FileNotFoundError, OperationError):
            continue
        result.setdefault(bp["blueprint_id"], bp)
    return result

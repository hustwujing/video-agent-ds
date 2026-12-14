"""Dual v1+v2 template, character, shared-asset & adapter-policy loader.

Strictly READ-ONLY against ``templates/``. Whenever formal v2 files or new fields
land in ``templates/``, this loader automatically prefers them over local
compatibility overlays in ``experiments/video-agent/overlays/``.
"""

from __future__ import annotations

import json
import functools
import os
import re
import tempfile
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


def _allowed_exact_material_roots() -> list[Path]:
    """Accept only package roots prevalidated and granted by owner_exec."""
    raw=os.environ.get('VIDEO_AGENT_ALLOWED_MATERIAL_ROOTS','')
    if not raw:return []
    cache=Path(os.environ.get('XIAOBAI_LIBRARY_CACHE_ROOT',
        str(Path(os.environ.get('XIAOBAI_DATA',REPO_ROOT/'.data'))/'material-library'))).resolve()
    roots=[]
    for value in raw.split(os.pathsep):
        if not value:continue
        try:root=Path(value).resolve(strict=True);relative=root.relative_to(cache)
        except (OSError,ValueError):continue
        if (root.is_dir() and len(relative.parts)==4 and re.fullmatch(r'process-\d+-[a-f0-9]{12}',relative.parts[0])
                and relative.parts[1]=='packages' and relative.parts[2].isdigit()
                and re.fullmatch(r'\d+-[a-f0-9]{64}',relative.parts[3])):
            roots.append(root)
    return roots


def allowed_local_media_path(path: Path) -> bool:
    """Mirror the online Landlock grant without allowing arbitrary cache paths."""
    try:resolved=path.resolve(strict=True)
    except OSError:return False
    roots=[RUNS_ROOT.resolve(),LIBRARY_ROOT.resolve(),TEMPLATES_ROOT.resolve(),Path(tempfile.gettempdir()).resolve()]
    if OWNER_ID:roots.append(WORKSPACE_ROOT.resolve())
    roots.extend(_allowed_exact_material_roots())
    return any(resolved==root or resolved.is_relative_to(root) for root in roots)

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
    """Infer a concise human-readable style/form tag strictly from manifest metadata and broad visual domains."""
    for meta_key in ("variant_label", "style_hint", "visual_domain", "variant_type"):
        val = str(view.get(meta_key) or "").strip()
        if val and val != "默认主形态":
            return val
    desc = str(view.get("desc") or "")
    if any(k in desc for k in ("Q版", "Q 版", "盲盒")):
        return "Q版形态"
    if any(k in desc for k in ("二维", "绘本", "扁平", "插画")):
        return "二维画风"
    if any(k in desc for k in ("3D", "三维")):
        return "三维卡通"
    if any(k in desc for k in ("真人", "写实", "影视")):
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
    if isinstance(ov.get("model_reference_limits"), dict):
        merged_fmap = dict(base.get("updream_field_map") or {})
        merged_limits = dict(merged_fmap.get("model_reference_limits") or {})
        merged_limits.update(ov["model_reference_limits"])
        merged_fmap["model_reference_limits"] = merged_limits
        merged["updream_field_map"] = merged_fmap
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
    styles = {s["style_id"]: s for s in load_json(shared_dir / "styles.json")["styles"]}
    subtitles = {s["style_id"]: s for s in load_json(shared_dir / "subtitles.json")["styles"]}
    audio_sfx = {s["asset_id"]: s for s in load_json(shared_dir / "audio_sfx.json")["items"]}

    formal_presets = shared_dir / "editing_presets.json"
    overlay_presets = OVERLAYS_ROOT / "editing_presets.json"
    merged_raw_by_id: dict[str, dict[str, Any]] = {}
    ordered_pids: list[str] = []

    def _deep_merge_dict(base: dict[str, Any], ov: dict[str, Any]) -> dict[str, Any]:
        out = dict(base)
        for k, v in ov.items():
            if isinstance(v, dict) and isinstance(out.get(k), dict):
                out[k] = _deep_merge_dict(out[k], v)
            else:
                out[k] = v
        return out

    sources_used: list[str] = []
    if formal_presets.exists():
        sources_used.append(str(formal_presets))
        for raw_p in load_json(formal_presets).get("presets", []):
            pid = raw_p["preset_id"]
            merged_raw_by_id[pid] = dict(raw_p)
            if pid not in ordered_pids:
                ordered_pids.append(pid)
    if overlay_presets.exists():
        sources_used.append(str(overlay_presets))
        for ov_p in load_json(overlay_presets).get("presets", []):
            pid = ov_p["preset_id"]
            if pid in merged_raw_by_id:
                merged_raw_by_id[pid] = _deep_merge_dict(merged_raw_by_id[pid], ov_p)
            else:
                merged_raw_by_id[pid] = dict(ov_p)
                ordered_pids.append(pid)

    editing_presets: dict[str, Any] = {}
    for pid in ordered_pids:
        raw_p = merged_raw_by_id[pid]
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
            "editing_presets": " + ".join(sources_used) if sources_used else str(overlay_presets),
        },
    }


def _resolve_local_file(base_dir: Path, rel_or_abs: str | None) -> str | None:
    if not rel_or_abs:
        return None
    p = Path(rel_or_abs)
    if p.is_absolute():
        if p.exists() and (p.resolve().is_relative_to(base_dir.resolve()) or allowed_local_media_path(p)):
            return str(p.resolve())
        return None
    for root in (base_dir, base_dir.parent, base_dir.parent.parent, base_dir.parent.parent.parent):
        cand = (root / rel_or_abs).resolve()
        if cand.exists() and (cand.is_relative_to(base_dir.resolve()) or allowed_local_media_path(cand)):
            return str(cand)
    return None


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


@functools.lru_cache(maxsize=1)
def _character_directory_index():
    result={};lib_root=(LIBRARY_ROOT/'characters').resolve()
    for root in _character_roots():
        if not root.exists():continue
        is_lib=root.resolve()==lib_root
        for directory in sorted(root.iterdir()):
            manifest=directory/'manifest.json'
            if not directory.is_dir() or not manifest.is_file():continue
            try:data=load_json(manifest);pack_id=str(data.get('pack_id') or directory.name)
            except Exception:continue
            result.setdefault(pack_id,[]).append((directory.resolve(),str(data.get('asset_readiness') or ''),is_lib))
    return result


def load_character_pack(pack_id: str, _visited: set[str] | None = None) -> dict[str, Any]:
    """Load a V2 character or squad pack across the exact material view.

    Prefers ``ready`` packs over ``placeholder`` packs, and ``library/characters/`` over ``templates/characters/``
    on ties so newly imported updates override older read-only packs.
    """
    if not pack_id or "/" in pack_id or "\\" in pack_id or ".." in pack_id:
        raise ValueError(f"Invalid character pack_id: {pack_id}")
    visited = set(_visited or ())
    candidates=list(_character_directory_index().get(pack_id,()))
    cdir: Path | None = None
    if candidates:
        candidates.sort(key=lambda x: (1 if x[1] == "ready" else 0, 1 if x[2] else 0), reverse=True)
        cdir = candidates[0][0]
    if cdir is None:
        raise FileNotFoundError(f"Character/squad pack not found: {pack_id}")
    mp = cdir / "manifest.json"
    raw = load_json(mp)
    if raw.get("schema_version") != "template.character/v2":
        raise ValueError(f"Character material must use template.character/v2: {pack_id}")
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


def expand_character_pack(pack_id: str, _visited: set[str] | None = None) -> list[dict[str, Any]]:
    visited = set(_visited or ())
    if pack_id in visited:
        return []
    visited.add(pack_id)
    pack = load_character_pack(pack_id, _visited=visited)
    if pack["entry_type"] == "多人小队":
        members: list[dict[str, Any]] = []
        for mid in pack["member_pack_ids"]:
            if mid not in visited:
                members.extend(expand_character_pack(mid, _visited=visited))
        return members
    return [pack]


def load_all_characters() -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    index = load_catalog_index()
    if index is not None:
        for c in index["characters_and_squads"]:
            try:
                pack = load_character_pack(c["pack_id"])
                result[pack["pack_id"]] = pack
            except FileNotFoundError:
                continue
    # Always merge library/characters (and any unindexed directories) even when catalog_index.json exists!
    lib_chars_root = (LIBRARY_ROOT / "characters").resolve()
    for chars_dir in _character_roots():
        if not chars_dir.exists():
            continue
        is_lib = chars_dir.resolve() == lib_chars_root
        for cdir in sorted(chars_dir.iterdir()):
            mp = cdir / "manifest.json"
            if not mp.exists():
                continue
            try:
                pid = str(load_json(mp).get("pack_id") or cdir.name)
                if pid not in result or is_lib:
                    pack = load_character_pack(pid)
                    result[pack["pack_id"]] = pack
            except Exception:
                continue
    return result


def _default_modes_for_layer_kind(kind: str, default_action: str = "") -> list[str]:
    table = {
        "primary_cast": ["replace_cast", "keep_original"],
        "supporting_cast": ["keep_original", "replace_cast", "remove_clean", "stylize_match"],
        "background_cast": ["keep_original", "remove_clean", "replace_group_sheet", "replace_cast"],
        "reaction_cutaway": ["keep_original", "stylize_match", "replace_cast", "skip"],
        "foreground_overlay": ["keep_original", "stylize_match", "replace_cast"],
        "rewritable_prop": ["keep_original", "rewrite_prop"],
        "fixed_prop": ["keep_original", "rewrite_prop"],
        "environment": ["keep_original", "replace_scene", "style_transfer_scene"],
    }
    modes = list(table.get(kind, ["keep_original", "replace_cast"]))
    if default_action == "保留原片" and "keep_original" in modes:
        modes.remove("keep_original")
        modes.insert(0, "keep_original")
    return modes


def _normalize_prompts_doc(raw_doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Normalize both v2 nested ``prompt_templates`` and v5 flat string/dict prompts into canonical map."""
    src = raw_doc.get("prompt_templates") if isinstance(raw_doc.get("prompt_templates"), dict) else raw_doc
    out: dict[str, dict[str, Any]] = {}
    skip_keys = {"schema_version", "blueprint_id", "standard_placeholder_whitelist", "compile_hydrate"}
    for k, v in (src or {}).items():
        if k in skip_keys:
            continue
        if isinstance(v, str):
            out[k] = {"type": k, "template": v}
        elif isinstance(v, dict) and isinstance(v.get("template"), str):
            out[k] = dict(v)
    # Canonical key aliases across v2 & v5 schemas
    alias_pairs = [
        ("shot_video_visual_replace", "shot_video_swap"),
        ("shot_video_visual_replace", "shot_video"),
        ("shot_video_dry_reshoot", "shot_video_dub_reshoot"),
        ("shot_video_swap", "shot_video"),
    ]
    for src_k, dst_k in alias_pairs:
        if src_k in out and dst_k not in out:
            out[dst_k] = out[src_k]
    return out


def _normalize_variants(raw_variants: Any) -> dict[str, dict[str, Any]]:
    """Normalize manifest ``variants`` whether stored as dict (v2) or list[dict] (v5)."""
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw_variants, dict):
        for vid, vcfg in raw_variants.items():
            if not isinstance(vcfg, dict):
                continue
            item = dict(vcfg)
            item.setdefault("title", item.get("label") or vid)
            item.setdefault("timeline_variant_key", vid)
            out[vid] = item
    elif isinstance(raw_variants, list):
        for vcfg in raw_variants:
            if not isinstance(vcfg, dict):
                continue
            vid = str(vcfg.get("variant_id") or vcfg.get("id") or "").strip()
            if not vid:
                continue
            item = dict(vcfg)
            item.setdefault("title", item.get("label") or vid)
            item.setdefault("timeline_variant_key", vid)
            out[vid] = item
    return out


def _normalize_slots(raw_slots: Any) -> list[dict[str, Any]]:
    """Normalize slot dicts across v2 (role_name/original_anchor) and v5 (label)."""
    out: list[dict[str, Any]] = []
    for sl in raw_slots or []:
        if not isinstance(sl, dict) or not sl.get("slot_id"):
            continue
        item = dict(sl)
        lbl = str(item.get("label") or item.get("role_name") or item["slot_id"]).strip()
        item.setdefault("role_name", lbl)
        item.setdefault("original_anchor", item.get("original_anchor") or lbl)
        item.setdefault("slot_type", "主角")
        item.setdefault("default_action", "等待替换")
        out.append(item)
    return out


def _hydrate_reference_assets_from_bundle(
    target_dir: Path,
    raw: dict[str, Any],
    timeline_raw: dict[str, Any],
) -> dict[str, Any]:
    """Hydrate ``reference_assets`` from manifest + optional v5 ``assets.json`` bundle registry."""
    ref_assets = json.loads(json.dumps(raw.get("reference_assets") or {}))
    ref_assets.setdefault("aligned_audio_tracks", {})
    ref_assets.setdefault("scene_and_prop_kit", [])
    ref_assets.setdefault("style_and_scene_refs", [])
    ref_assets.setdefault("preview_demo", {})

    assets_json_path = target_dir / "assets.json"
    if not assets_json_path.exists():
        return ref_assets

    try:
        adoc = load_json(assets_json_path)
    except Exception:
        return ref_assets

    logical = adoc.get("logical_assets") or []
    logical_by_id = {str(x.get("asset_id")): x for x in logical if isinstance(x, dict) and x.get("asset_id")}

    # 1. Hydrate aligned audio tracks (prefer dialogue-free background for rewrite variants if present)
    aligned_map = ref_assets["aligned_audio_tracks"]
    voicefree_by_variant: dict[str, str] = {}
    for aid, item in logical_by_id.items():
        p = str(item.get("path") or "")
        lp = _resolve_local_file(target_dir, p)
        if not lp:
            continue
        if aid.startswith("AUD_") or aid.startswith("BGM_"):
            aligned_map.setdefault(
                aid,
                {
                    "asset_type": "纯背景音轨" if "VOICEFREE" in aid or "BGM_" in aid else "完整对齐音轨",
                    "title": item.get("desc") or aid,
                    "path": p,
                    "local_path": lp,
                    "cloud_asset_id": f"local://{lp}",
                },
            )
            if "VOICEFREE" in aid:
                if "HIGHLIGHT" in aid:
                    voicefree_by_variant["highlight"] = lp
                else:
                    voicefree_by_variant["full"] = lp

    # Also ensure variant aligned_audio_track_id maps cleanly to dialogue-free background in rewrite templates
    for vid, vtl in (timeline_raw.get("variants") or {}).items():
        if not isinstance(vtl, dict):
            continue
        tid = str(vtl.get("aligned_audio_track_id") or "").strip()
        ap = str(vtl.get("aligned_audio_path") or "").strip()
        # Prefer voicefree background for Class 2B rewrite so original dialogue never bleeds into new dub!
        vf_lp = voicefree_by_variant.get("highlight" if "highlight" in vid else "full")
        if tid and tid not in aligned_map:
            lp = vf_lp or _resolve_local_file(target_dir, ap)
            if lp:
                aligned_map[tid] = {
                    "asset_type": "纯背景音轨" if vf_lp else "完整对齐音轨",
                    "title": f"{vid} 对齐音轨",
                    "path": ap,
                    "local_path": lp,
                    "cloud_asset_id": f"local://{lp}",
                }
        elif tid and vf_lp and raw.get("template_category") == "借壳改写":
            # Keep original track id pointing to voice-free background for clean rewrite assembly
            aligned_map[tid]["local_path"] = vf_lp
            aligned_map[tid]["asset_type"] = "纯背景音轨"

    # 2. Hydrate scene_and_prop_kit from SC_* / PR_* logical assets
    existing_codes = {k.get("asset_code") for k in ref_assets["scene_and_prop_kit"] if isinstance(k, dict)}
    for aid, item in logical_by_id.items():
        if aid in existing_codes:
            continue
        p = str(item.get("path") or "")
        lp = _resolve_local_file(target_dir, p)
        if not lp:
            continue
        if aid.startswith("PR_"):
            ref_assets["scene_and_prop_kit"].append(
                {
                    "asset_code": aid,
                    "asset_type": "固定配角或道具图",
                    "name": item.get("desc") or aid,
                    "path": p,
                    "local_path": lp,
                    "cloud_asset_id": f"local://{lp}",
                }
            )
            existing_codes.add(aid)
        elif aid.startswith("SC_"):
            ref_assets["scene_and_prop_kit"].append(
                {
                    "asset_code": aid,
                    "asset_type": "场景空镜底图",
                    "name": item.get("desc") or aid,
                    "path": p,
                    "local_path": lp,
                    "cloud_asset_id": f"local://{lp}",
                }
            )
            existing_codes.add(aid)

    # 3. Hydrate preview cover generically if missing (scan previews/ and assets/previews/)
    if not ref_assets["preview_demo"].get("cover_local"):
        for prev_dir in (target_dir / "previews", target_dir / "assets" / "previews"):
            if prev_dir.is_dir():
                cands = sorted(
                    p for p in prev_dir.iterdir()
                    if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp") and not p.name.startswith(".")
                )
                if cands:
                    clp = str(cands[0].resolve())
                    ref_assets["preview_demo"]["cover_local"] = clp
                    ref_assets["preview_demo"]["cover_path"] = str(cands[0].relative_to(target_dir))
                    break
        if not ref_assets["preview_demo"].get("cover_local"):
            for item in adoc.get("assets") or []:
                p = str(item.get("path") or "")
                if "/previews/" in p and p.lower().endswith((".jpg", ".jpeg", ".png")):
                    clp = _resolve_local_file(target_dir, p)
                    if clp:
                        ref_assets["preview_demo"]["cover_local"] = clp
                        ref_assets["preview_demo"]["cover_path"] = p
                        break

    return ref_assets


def _load_execution_policies(target_dir: Path) -> dict[str, Any]:
    """Load optional v5 ``execution/*.json`` policies (dialogue_timing, quality_policy, cast_contract)."""
    exec_dir = target_dir / "execution"
    if not exec_dir.exists():
        return {}
    out: dict[str, Any] = {}
    for key, fname in (
        ("dialogue_timing_policy", "dialogue_timing_policy.json"),
        ("quality_policy", "quality_policy_v4.json"),
        ("cast_contract", "generic_cast_contract.json"),
        ("execution_contract", "execution_contract.json"),
        ("audio_asset_policy", "audio_asset_policy.json"),
    ):
        fp = exec_dir / fname
        if fp.exists():
            try:
                out[key] = load_json(fp)
            except Exception:
                pass
    return out


def extract_v3_adaptability(
    raw: dict[str, Any],
    slots_norm: list[dict[str, Any]],
    shots_norm: list[dict[str, Any]],
    exec_policies: dict[str, Any],
) -> dict[str, Any]:
    """Declarative V3 adaptability reader (zero legacy inference).

    - Native ``template.blueprint/v3`` templates declare ``slots[].layer_kind``, ``supported_modes``,
      ``preservation_rule``, ``forbid_leak_rule``, ``world_spec``, ``cast_policy``,
      ``dialogue_timing_policy``, and per-shot ``motion_primitive`` / ``default_scene_detail`` /
      ``layer_directives`` / ``qc_must_keep`` directly as first-class schema fields.
    """
    bid = raw["blueprint_id"]
    if raw.get("schema_version") != "template.blueprint/v3":
        raise ValueError(f"Blueprint material must use template.blueprint/v3: {bid}")
    is_native_v3 = True
    cat = raw.get("template_category", "纯视觉替换")
    ret = raw.get("retrieval") or {}
    wspec = raw.get("world_spec") if isinstance(raw.get("world_spec"), dict) else {}
    cpol = raw.get("cast_policy") if isinstance(raw.get("cast_policy"), dict) else {}

    # 1. Build composable_layers purely from declarative slot schema
    composable_layers: dict[str, dict[str, Any]] = {}
    shot_ids_all = [s["shot_id"] for s in shots_norm]
    for sl in slots_norm:
        sid = sl["slot_id"]
        stype = str(sl.get("slot_type") or "")
        role = str(sl.get("role_name") or sl.get("label") or sid)
        appears = [s["shot_id"] for s in shots_norm if sid in (s.get("present_slots") or [])] or list(shot_ids_all)

        kind = str(sl.get("layer_kind") or "").strip()
        if not kind:
            # Strict structural fallback for legacy un-upgraded v1/v2 manifests (ZERO domain keyword guessing)
            if stype == "场景":
                kind = "environment"
            elif stype == "核心道具":
                kind = "fixed_prop" if sl.get("default_prop_kit_refs") else "rewritable_prop"
            elif stype == "主角":
                kind = "primary_cast"
            else:
                kind = "supporting_cast"

        modes = list(sl.get("supported_modes") or _default_modes_for_layer_kind(kind, str(sl.get("default_action") or "")))
        default_mode = str(sl.get("default_mode") or ("keep_original" if sl.get("default_action") == "保留原片" and "keep_original" in modes else modes[0]))
        req_mods = ["visual", "audio"] if (cat in ("借壳改写", "角色自由演绎") and kind in ("primary_cast", "supporting_cast")) else ["visual"]
        layer_entry: dict[str, Any] = {
            "kind": kind,
            "role_name": role,
            "required_modalities": req_mods,
            "supported_modes": modes,
            "default_mode": default_mode,
            "cross_style_default_mode": sl.get("cross_style_default_mode"),
            "appears_in_shots": appears,
            "optional_solo": bool(sl.get("optional_solo")),
            "nullable_when_cast_mode": sl.get("nullable_when_cast_mode"),
            "required_when_cast_mode": sl.get("required_when_cast_mode"),
            "single_mode_placeholder": sl.get("single_mode_placeholder"),
            "original_anchor": sl.get("original_anchor") or role,
            "preservation_rule": str(sl.get("preservation_rule") or "").strip(),
            "forbid_leak_rule": str(sl.get("forbid_leak_rule") or "").strip(),
            "default_prop_kit_refs": list(sl.get("default_prop_kit_refs") or []),
            "default_original_prop_name": sl.get("default_original_prop_name"),
        }
        composable_layers[sid] = layer_entry
        # Ensure normalized slot carries resolved layer_kind back for downstream consumers
        sl["layer_kind"] = kind

    # Structural safety net only for un-upgraded legacy blueprints missing an explicit environment slot
    if not any(v.get("kind") == "environment" for v in composable_layers.values()):
        composable_layers["Slot_Environment"] = {
            "kind": "environment",
            "role_name": "场景环境背景",
            "supported_modes": ["keep_original", "replace_scene", "style_transfer_scene"],
            "default_mode": "keep_original",
            "cross_style_default_mode": "replace_scene",
            "appears_in_shots": list(shot_ids_all),
        }

    # 2. World spec & leak guards (directly from manifest.world_spec on v3)
    base_style_desc = str(wspec.get("default_scene_env") or raw.get("base_visual_style_desc") or raw.get("base_visual_style") or "").strip()
    guards = [str(g).strip() for g in (wspec.get("scene_leak_guards") or []) if str(g).strip()]
    if not guards:
        guards = ["原片旧背景环境残留"]
    content_safety_directives = [str(x).strip() for x in (wspec.get("content_safety_directives") or []) if str(x).strip()]

    # 3. Dialogue timing policy (from manifest.dialogue_timing_policy or legacy execution/)
    raw_dtp = raw.get("dialogue_timing_policy") or exec_policies.get("dialogue_timing_policy") or {}
    dialogue_timing_policy: dict[str, Any] = {
        "cjk_chars_per_sec": float(raw_dtp.get("cjk_chars_per_sec", 4.2)),
        "en_words_per_sec": float(raw_dtp.get("en_words_per_sec", 2.4)),
        "breathing_buffer_sec": float(
            raw_dtp["breathing_buffer_sec"]
            if "breathing_buffer_sec" in raw_dtp
            else (
                round((float(raw_dtp.get("head_handle_ms", 200)) + float(raw_dtp.get("tail_handle_ms", 400))) / 1000.0 + 0.3, 2)
                if raw_dtp
                else 0.9
            )
        ),
        "min_shot_duration_sec": float(raw_dtp.get("min_shot_duration_sec", 3.0)),
        "max_shot_duration_sec": float(raw_dtp.get("max_shot_duration_sec", 12.0)),
        "auto_extend_duration": bool(raw_dtp.get("auto_extend_duration", True)),
    }

    # 4. Cast policy (directly from manifest.cast_policy on v3)
    qp = exec_policies.get("quality_policy") or {}
    if cpol:
        req_by_cm = dict(cpol.get("required_slots_by_cast_mode") or {})
        cast_mode_policy = {cm: {"required_slots": list(rslots)} for cm, rslots in req_by_cm.items()}
        cast_policy_norm = {
            "supported_cast_modes": list(cpol.get("supported_cast_modes") or list(req_by_cm.keys()) or ["multi"]),
            "default_cast_mode": str(cpol.get("default_cast_mode") or "multi"),
            "required_slots_by_cast_mode": req_by_cm,
            "distinct_primary_cast_in_multi": bool(cpol.get("distinct_primary_cast_in_multi", False)),
            "single_mode_instruction": str(cpol.get("single_mode_instruction") or "").strip(),
            "supports_dynamic_npc_slots": bool(cpol.get("supports_dynamic_npc_slots", False)),
        }
    else:
        cast_mode_policy = qp.get("cast_mode_policy") or {}
        req_by_cm = dict(ret.get("required_slots_by_cast_mode") or {})
        if not cast_mode_policy and req_by_cm:
            cast_mode_policy = {cm: {"required_slots": list(rslots)} for cm, rslots in req_by_cm.items()}
        if not req_by_cm and cast_mode_policy:
            req_by_cm = {cm: list(v.get("required_slots") or []) for cm, v in cast_mode_policy.items() if isinstance(v, dict)}
        if not req_by_cm:
            req_by_cm = {"multi": list(ret.get("required_slots") or [])}
        cast_policy_norm = {
            "supported_cast_modes": list(req_by_cm.keys()) or ["multi"],
            "default_cast_mode": "multi" if "multi" in req_by_cm else next(iter(req_by_cm.keys()), "multi"),
            "required_slots_by_cast_mode": req_by_cm,
            "distinct_primary_cast_in_multi": False,
            "single_mode_instruction": "",
            "supports_dynamic_npc_slots": bool(exec_policies.get("cast_contract")),
        }

    # 5. Per-shot primitives directly from v3 shots/beats
    shot_primitives: dict[str, dict[str, Any]] = {}
    cursor_ms = 0
    for s in shots_norm:
        sid = s["shot_id"]
        dur_ms = int(round(float(s.get("duration_ms") or (float(s.get("duration_sec") or 5.0) * 1000.0))))
        st_ms = int(round(float(s["start_ms"]))) if s.get("start_ms") is not None else cursor_ms
        en_ms = int(round(float(s["end_ms"]))) if s.get("end_ms") is not None else (st_ms + dur_ms)
        cursor_ms = en_ms
        present = list(s.get("present_slots") or [])
        has_bg_cast = any(composable_layers.get(sl, {}).get("kind") == "background_cast" for sl in present)
        is_cutaway = bool(present) and all(composable_layers.get(sl, {}).get("kind") == "reaction_cutaway" for sl in present)
        motion = str(s.get("motion_primitive") or s.get("action_and_continuity") or s.get("rewrite_beat_goal") or s.get("title") or "").strip()
        scene_det = str(s.get("default_scene_detail") or base_style_desc[:40] or "原片环境光影与背景").strip()
        must_keep = [str(x).strip() for x in (s.get("qc_must_keep") or []) if str(x).strip()] or [
            f"还原「{s.get('title') or sid}」的核心动作与镜位节奏"
        ]
        layer_dirs = s.get("layer_directives") if isinstance(s.get("layer_directives"), dict) else {}
        shot_primitives[sid] = {
            "timeline_start_ms": st_ms,
            "timeline_end_ms": en_ms,
            "beat_offsets_ms": list(s.get("beat_offsets_ms") or []),
            "motion_and_camera": motion,
            "default_scene_detail": scene_det,
            "has_dancers": has_bg_cast,
            "is_crowd_shot": is_cutaway,
            "layer_directives": layer_dirs,
            "must_keep": must_keep,
        }

    return {
        "schema_version": "template.blueprint/v3" if is_native_v3 else "template.blueprint/v2-legacy",
        "blueprint_id": bid,
        "is_native_v3": is_native_v3,
        "supports_world_adapt": bool(wspec.get("supports_world_adapt", True)),
        "default_scene_env": base_style_desc or "原片默认场景光影与环境",
        "scene_leak_guards_when_overridden": guards,
        "content_safety_directives": content_safety_directives,
        "composable_layers": composable_layers,
        "dialogue_timing_policy": dialogue_timing_policy,
        "cast_policy": cast_policy_norm,
        "cast_mode_policy": cast_mode_policy,
        "supports_dynamic_npc_slots": cast_policy_norm["supports_dynamic_npc_slots"],
        "shot_primitives": shot_primitives,
    }


def _resolve_preview_video(target_dir: Path, demo: dict[str, Any], shots: list[dict[str, Any]]) -> str | None:
    """Prefer the verified demonstration cut, then an existing source clip."""
    path = _resolve_local_file(target_dir, demo.get('demo_video_path'))
    demo['demo_video_local'] = path if path and Path(path).is_file() else None
    return demo['demo_video_local'] or next(
        (shot['clean_clip_local'] for shot in shots
         if shot.get('clean_clip_local') and Path(shot['clean_clip_local']).is_file()), None)


def load_blueprint(blueprint_id_or_dir: str) -> dict[str, Any]:
    """Load a strict V3 blueprint from the exact material view.

    If a ``ready`` blueprint in ``library/blueprints/`` shares the same ``blueprint_id`` as a
    ``placeholder`` blueprint in read-only ``templates/blueprints/``, prefer the ``ready`` library version.
    """
    lib_bp_root = (LIBRARY_ROOT / "blueprints").resolve()
    candidates: list[tuple[Path, str, bool]] = []
    for bp_root in _blueprint_roots():
        if not bp_root.exists():
            continue
        is_lib = bp_root.resolve() == lib_bp_root
        for bdir in sorted(bp_root.iterdir()):
            if not bdir.is_dir():
                continue
            mp = bdir / "manifest.json"
            if not mp.exists():
                continue
            try:
                raw_check = load_json(mp)
            except Exception:
                continue
            if bdir.name == blueprint_id_or_dir or raw_check.get("blueprint_id") == blueprint_id_or_dir:
                readiness = str(raw_check.get("asset_readiness") or "")
                candidates.append((bdir, readiness, is_lib))
    target_dir: Path | None = None
    if candidates:
        candidates.sort(key=lambda x: (1 if x[1] == "ready" else 0, 1 if x[2] else 0), reverse=True)
        target_dir = candidates[0][0]
    if target_dir is None:
        cand = Path(blueprint_id_or_dir)
        if (cand / "manifest.json").exists():
            target_dir = cand
    if target_dir is None:
        raise FileNotFoundError(f"Blueprint not found: {blueprint_id_or_dir}")

    raw = load_json(target_dir / "manifest.json")
    bid = raw["blueprint_id"]
    if raw.get("schema_version") != "template.blueprint/v3":
        raise ValueError(f"Blueprint material must use template.blueprint/v3: {bid}")
    ov = _load_catalog_overrides().get("blueprints", {}).get(bid, {})
    is_v1 = raw.get("schema_version") == "template.blueprint/v1"

    # Auto-discover standard blueprint files when manifest['files'] is omitted/partial (e.g. v5 bundles)
    files_cfg = dict(raw.get("files") or {})
    for fkey, cands in (
        ("playbook", ("PLAYBOOK.md", "README.md")),
        ("shots", ("shots.json",)),
        ("beats", ("beats.json",)),
        ("world_assets", ("world_assets.json",)),
        ("prompts", ("prompts.json",)),
        ("timeline", ("timeline.json",)),
    ):
        if not files_cfg.get(fkey):
            for cand_name in cands:
                if (target_dir / cand_name).exists():
                    files_cfg[fkey] = cand_name
                    break

    playbook_text = ""
    pb_file = files_cfg.get("playbook")
    if pb_file and (target_dir / pb_file).exists():
        playbook_text = (target_dir / pb_file).read_text(encoding="utf-8")

    timeline_raw = load_json(target_dir / files_cfg["timeline"]) if files_cfg.get("timeline") else {"variants": {}}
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
        adapt_v1 = extract_v3_adaptability(raw, slots_norm, shots_norm, {})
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
            "adaptability": adapt_v1,
            "execution_policies": {},
            "has_local_media": any(bool(s.get("clean_clip_local")) for s in shots_norm),
            "is_index_only": False,
        }

    # Standard v2 / v5+ blueprint normalization
    prompts_raw = (
        _normalize_prompts_doc(load_json(target_dir / files_cfg["prompts"]))
        if files_cfg.get("prompts") and (target_dir / files_cfg["prompts"]).exists()
        else {}
    )
    shots_norm = []
    if files_cfg.get("shots") and (target_dir / files_cfg["shots"]).exists():
        s_raw = load_json(target_dir / files_cfg["shots"]).get("shots", [])
        for idx_s, s in enumerate(s_raw, start=1):
            clip_rel = s.get("clip_path") or s.get("source_clip_path")
            local_clip = _resolve_local_file(target_dir, clip_rel)
            act_txt = str(s.get("action_and_continuity") or s.get("rewrite_beat_goal") or "").strip()
            auto_title = str(s.get("title") or "").strip()
            if not auto_title:
                cleaned_act = re.sub(r"\{\{[^}]+\}\}", "", act_txt).strip("，。；;：: ")
                auto_title = (cleaned_act[:20] if cleaned_act else f"第 {idx_s:02d} 镜")
            rec_views = s.get("recommended_char_views") or s.get("recommended_character_views") or ["三视图", "正面"]
            shot_item = {
                **s,
                "index": int(s.get("index") or idx_s),
                "title": auto_title,
                "recommended_char_views": rec_views,
                "action_and_continuity": act_txt or auto_title,
                "rewrite_beat_goal": str(s.get("rewrite_beat_goal") or act_txt or auto_title),
                "clean_clip_local": local_clip,
            }
            if local_clip and not shot_item.get("clean_clip_cloud_asset_id"):
                shot_item["clean_clip_cloud_asset_id"] = f"local://{local_clip}"
            shots_norm.append(shot_item)
    beats_norm = []
    if files_cfg.get("beats") and (target_dir / files_cfg["beats"]).exists():
        beats_norm = load_json(target_dir / files_cfg["beats"]).get("beats", [])
    world_norm = None
    if files_cfg.get("world_assets") and (target_dir / files_cfg["world_assets"]).exists():
        world_norm = load_json(target_dir / files_cfg["world_assets"])

    # Normalize v2/v5 timeline (fill missing audio_mix & target_duration_ms on v5 variants cleanly)
    timeline_norm = json.loads(json.dumps(timeline_raw))
    if "default_editing_preset" not in timeline_norm:
        if raw.get("template_category") == "借壳改写" and raw.get("sound_mode") == "用角色预装干声说新台词":
            default_ep = "edit_kichiku_punch"
        elif raw.get("template_category") == "角色自由演绎":
            default_ep = "edit_comic_drama_landscape"
        else:
            default_ep = "edit_mv_beat_sync"
        timeline_norm["default_editing_preset"] = editing_ov.get("default_editing_preset", default_ep)
    if "recommended_editing_presets" not in timeline_norm:
        timeline_norm["recommended_editing_presets"] = editing_ov.get(
            "recommended_editing_presets", [timeline_norm["default_editing_preset"], "edit_douyin_hook_frame", "edit_clean_draft_fast"]
        )
    if "skip_shot_audio_policy" not in timeline_norm:
        default_skip = "trim_bgm_segment" if raw.get("sound_mode") == "纯音乐后期贴回" else "keep_dialogue_flow"
        timeline_norm["skip_shot_audio_policy"] = editing_ov.get("skip_shot_audio_policy", default_skip)
    if "sfx_cues" not in timeline_norm and "sfx_cues" in editing_ov:
        timeline_norm["sfx_cues"] = editing_ov["sfx_cues"]
    if "variant_shot_duration_overrides" in editing_ov:
        timeline_norm.setdefault("variant_shot_duration_overrides", editing_ov["variant_shot_duration_overrides"])

    shot_dur_ms_map = {
        s["shot_id"]: int(round(float(s.get("duration_ms") or (float(s.get("duration_sec") or 5.0) * 1000.0))))
        for s in shots_norm
    }
    top_mix_rule = timeline_norm.get("mix_rule") or (
        "人声压低背景音" if raw.get("sound_mode") == "用角色预装干声说新台词" else "静音原视频声音"
    )
    top_ducking = timeline_norm.get("ducking_db", -12.0)
    for vid_tl, vcfg_tl in (timeline_norm.get("variants") or {}).items():
        if not isinstance(vcfg_tl, dict):
            continue
        for seq_item in vcfg_tl.get("video_sequence") or []:
            if "target_duration_ms" not in seq_item:
                t0 = seq_item.get("source_trim_start_ms")
                t1 = seq_item.get("source_trim_end_ms")
                if t0 is not None and t1 is not None and float(t1) > float(t0):
                    seq_item["target_duration_ms"] = int(round(float(t1) - float(t0)))
                else:
                    seq_item["target_duration_ms"] = shot_dur_ms_map.get(seq_item.get("shot_id", ""), 5000)
        if not isinstance(vcfg_tl.get("audio_mix"), dict):
            tr_list = []
            if vcfg_tl.get("aligned_audio_track_id"):
                tr_list.append(
                    {
                        "track_type": "背景音乐",
                        "aligned_audio_track_id": vcfg_tl["aligned_audio_track_id"],
                        "start_ms": 0,
                        "volume_db": -12.0 if top_mix_rule == "人声压低背景音" else 0.0,
                        "fade_in_ms": 200,
                        "fade_out_ms": 1000,
                    }
                )
            vcfg_tl["audio_mix"] = {
                "mix_rule": top_mix_rule,
                "ducking_db": top_ducking,
                "tracks": tr_list,
            }

    # Attach local paths for formal v2 + v5 assets.json audio tracks, scene_and_prop_kit, style_and_scene_refs & previews
    ref_assets = _hydrate_reference_assets_from_bundle(target_dir, raw, timeline_norm)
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

    retrieval = dict(raw.get("retrieval") or ov.get("retrieval", {}) or {})
    extra_trigs = ov.get("extra_trigger_scenarios") or []
    if extra_trigs:
        cur_trigs = list(retrieval.get("trigger_scenarios") or [])
        for t in extra_trigs:
            if t not in cur_trigs:
                cur_trigs.append(t)
        retrieval["trigger_scenarios"] = cur_trigs

    aliases = list(raw.get("aliases", []))
    for al in ov.get("extra_aliases") or []:
        if al not in aliases:
            aliases.append(al)

    slots_norm = _normalize_slots(raw.get("slots", []))
    exec_policies = _load_execution_policies(target_dir)
    adapt = extract_v3_adaptability(raw, slots_norm, shots_norm or beats_norm, exec_policies)

    variants = _normalize_variants(raw.get("variants", {}))

    # Attach non-destructive v3 shot_primitives & timeline offsets onto each normalized shot/beat
    shot_prims = adapt.get("shot_primitives") or {}
    for sh in [*shots_norm, *beats_norm]:
        sp = shot_prims.get(sh.get("shot_id"))
        if isinstance(sp, dict):
            sh["shot_primitive"] = sp
            if sp.get("timeline_start_ms") is not None and sh.get("start_ms") is None:
                sh["start_ms"] = int(sp["timeline_start_ms"])
            if sp.get("timeline_end_ms") is not None and sh.get("end_ms") is None:
                sh["end_ms"] = int(sp["timeline_end_ms"])
            if sp.get("beat_offsets_ms"):
                sh["beat_offsets_ms"] = list(sp["beat_offsets_ms"])

    has_local = (
        any(bool(s.get("clean_clip_local")) for s in shots_norm)
        or any(bool(t.get("local_path")) for t in ref_assets.get("aligned_audio_tracks", {}).values())
        or any(bool(k.get("local_path")) for k in ref_assets.get("scene_and_prop_kit", []))
    )
    return {
        "schema_version": raw.get("schema_version", "template.blueprint/v2"),
        "blueprint_id": bid,
        "dir_name": target_dir.name,
        "blueprint_dir": str(target_dir.resolve()),
        "title": raw["title"],
        "aliases": aliases,
        "asset_readiness": raw.get("asset_readiness", "ready" if has_local else "placeholder"),
        "presentation_policy": raw.get("presentation_policy", {}),
        "min_intake_questions": raw.get("min_intake_questions", []),
        "template_category": raw["template_category"],
        "source_video_mode": raw["source_video_mode"],
        "sound_mode": raw["sound_mode"],
        "default_cross_style_bridge": raw.get("default_cross_style_bridge") or raw.get("cross_style_fusion") or "保角色比例只融原片光影",
        "base_visual_style": raw.get("base_visual_style") or "混合风格",
        "base_visual_style_desc": raw.get("base_visual_style_desc") or raw.get("gameplay") or "",
        "default_aspect_ratio": raw.get("default_aspect_ratio") or "16:9 横屏",
        "referenced_character_ids": raw.get("referenced_character_ids", []),
        "safety_risk_tier": raw.get("safety_risk_tier", "standard"),
        "slots": slots_norm,
        "variants": variants,
        "reference_assets": ref_assets,
        "preview_video_local": _resolve_preview_video(target_dir, prev_demo, shots_norm),
        "shots": shots_norm,
        "beats": beats_norm,
        "world_assets": world_norm,
        "prompts": prompts_raw,
        "timeline": timeline_norm,
        "playbook": playbook_text,
        "retrieval": retrieval,
        "adaptability": adapt,
        "execution_policies": exec_policies,
        "has_local_media": has_local,
        "is_index_only": False,
    }


def load_all_blueprints() -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    index = load_catalog_index()
    if index is not None:
        for b in index["blueprints"]:
            bp = load_blueprint(b["blueprint_id"])
            result[bp["blueprint_id"]] = bp
    for bp_root in _blueprint_roots():
        if not bp_root.exists():
            continue
        for bdir in sorted(bp_root.iterdir()):
            mp = bdir / "manifest.json"
            if not mp.exists():
                continue
            raw_b = load_json(mp)
            bid = str(raw_b.get("blueprint_id") or bdir.name)
            existing = result.get(bid)
            if existing is None or (existing.get("asset_readiness") == "placeholder" and raw_b.get("asset_readiness") == "ready"):
                bp = load_blueprint(bid)
                result[bp["blueprint_id"]] = bp
    return result

"""Dynamic multi-stage template compiler & persistent Run State machine.

Fixes all gaps discovered from static ``compiled_plans/``:
1. Active-slot isolation: only characters bound to a shot's ``present_slots``
   appear in that shot's prompt (never leaks unreplaced ``referenced_character_ids``).
2. NPC asset binding: unreplaced NPC-only shots in Class 2B bind the blueprint's
   ``scene_and_prop_kit`` NPC assets instead of emitting empty ``ref_images``.
3. Short-clip fallback deduplication + variant timeline duration alignment.
4. Clean 1-based reference indexing (``[参考视频1]``, ``[参考图1..N]``, ``[参考音频1..N]``):
   zero ``pending_upload://`` or ``local://`` URIs leak into model prompts, while
   ``design_image`` and 4-direction ``scene_direction_view`` dependencies are
   explicitly tracked in ``ref_images`` via ``stage_ref``.
5. Full runtime state machine: 4-state Plan Mode (PLAN -> SMOKE -> BATCH -> POST),
   per-shot 3-state override (``generate`` / ``reuse_clean`` / ``skip``) with
   dynamic ✦0 cost recalculation, multi-stage patching (script / design / qc_repair),
   and editing preset switching at ✦0 cost.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import shutil
from shared import direct_design, run_state as state_io
from shared.generation_settings import shot_sound_mode
import time
import uuid
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from typing import Any, Iterator

from shared.errors import Failure,OperationError
from shared.settings import MAX_INPUT_FILES
from . import design_bindings, design_settings
from .confirmed_dialogue import writer_cues, writer_lines, writer_shot

from shared.generation_scope import RUN_STATE_SCHEMA, SHOOTING_RULESET

from .loader import (
    ASPECT_RATIO_MAP,
    RUNS_ROOT,
    allowed_local_media_path,
    expand_character_pack,
    load_adapter_policy,
    load_all_blueprints,
    load_all_characters,
    load_blueprint,
    load_json,
    load_shared_assets,
    load_style_presets,
)
from .subtitle_timing import _build_shot_subtitle_entries, _check_subtitle_entries, _extend_subtitles, _subtitle_origin
from .shot_compiler import (
    _strip_multiline_speaker_prefixes,
    build_qc_rubric,
    deduplicate_superseded_refs,
    estimate_dialogue_timing,
    image_binding_label,
    _BINDING_HEADER,
    needs_source_video,
    recompile_shot,
    slot_subject_kind,
    replace_dialogue_cues,
    validate_no_dialogue,
)
from .uploads import get_upload, resolve_user_character_spec

DEFAULT_VIDEO_RESOLUTION = "720p"

VALID_PHASES = ("PLAN", "SMOKE", "BATCH", "POST")
VALID_SHOT_STATES = ("generate", "reuse_clean", "skip")
VALID_DIALOGUE_MODES = ("spoken", "inner_monologue", "voiceover", "none")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _duration_bounds(duration_mode: str) -> tuple[int, int] | None:
    match = re.fullmatch(r"round_clamp_([0-9]+)_([0-9]+)", duration_mode)
    return (int(match[1]), int(match[2])) if match else None


def _calc_duration(duration_sec: float, duration_mode: str, low_credit: bool = False) -> int:
    if duration_mode == "auto_minus_one":
        if not low_credit:
            return -1
        duration_mode = "round_clamp_4_30"
    duration = int(round(duration_sec))
    bounds = _duration_bounds(duration_mode)
    if bounds:
        return max(bounds[0], min(bounds[1], duration))
    return max(4, duration)


def _canonical_primary_view(char: dict[str, Any]) -> dict[str, Any] | None:
    """Return the single canonical primary view (preferring three_view turnaround) for a character pack."""
    pv = char.get("primary_view")
    if isinstance(pv, dict) and pv:
        return pv
    views = char.get("views") or []
    if not views:
        return None
    for v in views:
        if v.get("is_primary"):
            return v
    for v in views:
        if v.get("role_tag") == "三视图" and (v.get("local_path") or v.get("uploaded_url") or v.get("preview_url")):
            return v
    for v in views:
        if v.get("role_tag") == "三视图":
            return v
    for v in views:
        if v.get("local_path") or v.get("uploaded_url") or v.get("preview_url"):
            return v
    return views[0]


def _match_explicit_view_selector(char: dict[str, Any], selector: str) -> dict[str, Any] | None:
    """Match an explicit view/variant selector (variant_id, variant_label, view_id, filename, relative path, role_tag, or style_hint)."""
    views = char.get("all_views") or char.get("views") or []
    if not views:
        return None
    sel = (selector or "").strip()
    if not sel:
        return None
    sel_low = sel.lower()
    if sel_low == "default":
        return _canonical_primary_view(char)
    sel_stem = Path(sel).stem.lower()
    # 1. Formal style_variants exact match by variant_id or label -> return that variant's primary view
    for sv in char.get("style_variants") or []:
        sv_id = str(sv.get("variant_id") or "").lower()
        sv_label = str(sv.get("label") or "").lower()
        if sel_low in (sv_id, sv_label) and sv.get("views"):
            return sv["views"][0]
    # 2. Exact match on view_id / path / filename / role_tag / style_hint
    for v in views:
        vid = str(v.get("view_id") or Path(str(v.get("path") or "")).stem).lower()
        vpath = str(v.get("path") or "").lower()
        vname = Path(vpath).name.lower() if vpath else ""
        rtag = str(v.get("role_tag") or "").lower()
        shint = str(v.get("style_hint") or "").lower()
        v_var = str(v.get("variant_id") or "").lower()
        if sel_low in (vid, vpath, vname, rtag, shint, v_var) or (sel_stem and sel_stem == vid):
            return v
    # 3. Substring match on variant trigger_keywords or view metadata
    for sv in char.get("style_variants") or []:
        kws = [str(k).lower() for k in sv.get("trigger_keywords") or [] if str(k).strip()]
        if any(k == sel_low or (len(sel_low) >= 2 and sel_low in k) or (len(k) >= 2 and k in sel_low) for k in kws):
            if sv.get("views"):
                return sv["views"][0]
    for v in views:
        hay = " ".join(
            [
                str(v.get("variant_id") or ""),
                str(v.get("variant_label") or ""),
                str(v.get("view_id") or ""),
                str(v.get("path") or ""),
                str(v.get("style_hint") or ""),
                str(v.get("desc") or ""),
            ]
        ).lower()
        if len(sel_low) >= 2 and sel_low in hay:
            return v
    return None


def _bound_locked_view(char: dict[str, Any] | None, bound: dict[str, Any]) -> dict[str, Any] | None:
    """Restore the selected variant before matching view names shared by outfits."""
    if not char:
        return None
    variant = bound.get("selected_variant_id") or "default"
    available = char.get("all_views") or char.get("views") or []
    if not available and variant == "default":
        return None
    views = [view for view in available
             if (view.get("variant_id") or "default") == variant]
    if not views:
        raise ValueError(f"角色 {char['pack_id']} 的原造型 {variant} 没有可恢复视角")
    for field, selected in (("path", "selected_view_path"), ("view_id", "selected_view_id")):
        if bound.get(selected):
            matches = [view for view in views if view.get(field) == bound[selected]]
            if len(matches) == 1:
                return matches[0]
    return next((view for view in views if view.get("is_primary") or view.get("is_variant_primary")), views[0])


def _select_locked_view(
    char: dict[str, Any],
    explicit_view: str | None = None,
    spec_text: str = "",
    target_visual_domain: str | None = None,
    bridge_mode: str | None = None,
    has_style_override: bool = False,
) -> dict[str, Any] | None:
    """Select and lock ONE single consistent variant/reference view for a character across the entire run.

    Priority:
    1. Explicit `#variant_id` / `#view_id` / `view` pin (`#default` forces primary);
    2. Explicit variant keyword in slot text matching formal `style_variants[].trigger_keywords` (or legacy fallback);
    3. Auto-match a formal `画风变体` whose `visual_domain == target_visual_domain` when blueprint aligns styles
       (never silently activates `形态/换装变体`);
    4. Canonical primary view (`default`).
    """
    all_views = char.get("all_views") or char.get("views") or []
    if not all_views:
        return None

    # 1. Explicit selector (`char_doubao#style_2d`, `char_dafeiyu#chibi`, `char_doubao#default`, or patch stage)
    if explicit_view:
        matched = _match_explicit_view_selector(char, explicit_view)
        if matched is not None:
            return matched
        avail_vars = ["default", *[str(sv.get("variant_id")) for sv in (char.get("style_variants") or []) if sv.get("variant_id")]]
        avail_vids = [str(v.get("view_id")) for v in all_views if v.get("view_id")]
        raise ValueError(
            f"角色 '{char.get('pack_id') or char.get('canonical_name')}' 不存在变体/视角 '{explicit_view}'，"
            f"可选变体={avail_vars}，可选视角={avail_vids}"
        )

    primary = _canonical_primary_view(char)
    style_variants = char.get("style_variants") or []

    # 2. Explicit variant keyword inside slot spec itself
    spec_low = (spec_text or "").strip().lower()
    if spec_low:
        if style_variants:
            best_sv: dict[str, Any] | None = None
            best_sv_score = 0
            for sv in style_variants:
                kws = [str(k).lower() for k in sv.get("trigger_keywords") or [] if str(k).strip()]
                lbl = str(sv.get("label") or "").lower()
                vid = str(sv.get("variant_id") or "").lower()
                score = 0
                for kw in kws:
                    if kw and kw in spec_low:
                        score += max(2, len(kw))
                if lbl and lbl in spec_low:
                    score += max(3, len(lbl))
                if vid and len(vid) >= 3 and vid in spec_low:
                    score += len(vid)
                if score > best_sv_score and sv.get("views"):
                    best_sv_score = score
                    best_sv = sv
            if best_sv is not None:
                return best_sv["views"][0]
        elif len(all_views) > 1:
            best_v: dict[str, Any] | None = None
            best_score = 0
            for v in all_views:
                if primary and v.get("path") == primary.get("path"):
                    continue
                v_tokens = [
                    str(v.get("view_id") or "").lower().strip(),
                    str(v.get("variant_id") or "").lower().strip(),
                    str(v.get("style_hint") or "").lower().strip(),
                    str(v.get("role_tag") or "").lower().strip(),
                ]
                score = sum(len(tok) for tok in v_tokens if len(tok) >= 2 and tok in spec_low)
                if score > best_score:
                    best_score = score
                    best_v = v
            if best_v is not None:
                return best_v

    # 3. Auto-match formal 画风变体 against blueprint target_visual_domain when style integration is desired
    if (
        style_variants
        and target_visual_domain
        and not has_style_override
        and bridge_mode not in ("保留角色原画风破次元贴入", "全片统一转成角色画风")
        and char.get("visual_domain") != target_visual_domain
    ):
        for sv in style_variants:
            if sv.get("variant_type") == "画风变体" and sv.get("visual_domain") == target_visual_domain and sv.get("views"):
                return sv["views"][0]

    # 4. Default canonical primary view (three_view turnaround)
    return primary


def _apply_locked_variant_metadata(char: dict[str, Any], locked: dict[str, Any] | None) -> None:
    """Synchronize active variant visual_domain / appearance_features / absolute_proportions onto bound char."""
    if not locked:
        return
    char["_locked_view"] = locked
    vid = locked.get("variant_id") or "default"
    char["active_variant_id"] = vid
    char["active_variant_label"] = locked.get("variant_label") or locked.get("style_hint") or f"默认（{char.get('visual_domain', '')}）"
    if vid != "default":
        for sv in char.get("style_variants") or []:
            if sv.get("variant_id") == vid:
                if sv.get("visual_domain"):
                    char["visual_domain"] = sv["visual_domain"]
                if sv.get("appearance_features"):
                    char["appearance_features"] = sv["appearance_features"]
                if sv.get("absolute_proportions"):
                    char["absolute_proportions"] = sv["absolute_proportions"]
                break


def _ensure_locked_view(char: dict[str, Any]) -> dict[str, Any] | None:
    """Return the run-locked view on a character dict, initializing to canonical primary view if unset."""
    locked = char.get("_locked_view")
    if isinstance(locked, dict) and locked:
        return locked
    locked = _select_locked_view(char)
    if locked is not None:
        _apply_locked_variant_metadata(char, locked)
    return locked


def _pick_views(char: dict[str, Any], rec_tags: list[str] | None = None, max_views: int = 1) -> list[dict[str, Any]]:
    """Return reference view(s) for a character from its single active variant bucket.

    Invariant: never mixes conflicting art styles/outfits/variants from the same pack into one generation call.
    When ``max_views > 1`` is requested, returns additional angles strictly from the SAME ``variant_id`` bucket.
    """
    _ = rec_tags
    views = char.get("views") or char.get("all_views") or []
    if not views:
        return []
    if char.get("schema_version") == "template.character/user-upload" and len(views) > 1 and max_views > 1:
        return list(views[:max_views])
    locked = _ensure_locked_view(char)
    from .catalog_adoptions import record
    record(char, locked or views[0])
    if not locked:
        return [views[0]]
    if max_views <= 1:
        return [locked]
    # Collect up to max_views strictly within the SAME active variant_id bucket
    active_vid = locked.get("variant_id") or "default"
    all_views = char.get("all_views") or views
    same_bucket = [
        v for v in all_views
        if (v.get("variant_id") or "default") == active_vid
        and v.get("path") != locked.get("path")
        and _is_concrete_ref(v)
    ]
    return [locked, *same_bucket[: max_views - 1]]


def _bound_char_summary(c: dict[str, Any]) -> dict[str, Any]:
    # These are normalized loader/upload/research/adhoc outputs, never raw tool
    # arguments. Uploaded characters have pack_dir too; it cannot prove catalog
    # origin. The library loader independently rejects non-v2 manifests.
    origin = c.get("schema_version")
    if origin not in {"template.character/v2", "template.character/user-upload",
                      "template.character/research-image", "template.character/adhoc"}:
        raise ValueError("角色缺少已校验的规范化来源")
    locked = _ensure_locked_view(c)
    from .catalog_adoptions import record
    record(c, locked)
    ready_auds = sum(1 for a in c.get("preloaded_audio", []) if a.get("local_path") or a.get("uploaded_url"))
    all_views = c.get("all_views") or c.get("views", [])
    return {
        "catalog_ref_token": ("char:" + c["pack_id"] + "#" + str(c.get("active_variant_id") or
            (locked.get("variant_id") if locked else None) or "default")) if origin == "template.character/v2" else None,
        "pack_id": c["pack_id"],
        "canonical_name": c["canonical_name"],
        "visual_domain": c["visual_domain"],
        "safety_risk_tier": c.get("safety_risk_tier", "low"),
        "has_local_media": c.get("has_local_media", False),
        "has_cloud_media": c.get("has_cloud_media", False),
        "has_ready_media": c.get("has_ready_media", c.get("has_local_media", False)),
        "preloaded_audio_count": ready_auds,
        "supports_native_dialogue": True,
        "voice_mode": "preloaded_dry_audio" if ready_auds > 0 else "model_native_voice",
        "selected_variant_id": c.get("active_variant_id") or (locked.get("variant_id") if locked else "default"),
        "selected_variant_label": c.get("active_variant_label") or (locked.get("variant_label") if locked else None),
        "selected_view_id": locked.get("view_id") if locked else None,
        "selected_view_role_tag": locked.get("role_tag") if locked else None,
        "selected_view_style_hint": locked.get("style_hint") if locked else None,
        "selected_view_path": locked.get("path") if locked else None,
        "selected_view_local": locked.get("local_path") if locked else None,
        "source_kind": (locked or {}).get("source_kind") or c.get("source_kind"),
        "selected_view_width": int((locked or {}).get("width") or c.get("width") or 0),
        "selected_view_height": int((locked or {}).get("height") or c.get("height") or 0),
        "direct_use_verified": c.get("direct_use_verified") is True,
        "selected_view_url": (locked.get("preview_url") or locked.get("uploaded_url")) if locked else None,
        "selected_view_desc": locked.get("desc", "") if locked else "",
        "appearance_features": c.get("appearance_features", ""),
        "absolute_proportions": c.get("absolute_proportions", ""),
        "style_variants": [
            {
                "variant_id": sv["variant_id"],
                "label": sv["label"],
                "variant_type": sv["variant_type"],
                "visual_domain": sv["visual_domain"],
                "trigger_keywords": sv.get("trigger_keywords", []),
            }
            for sv in c.get("style_variants", [])
        ],
        "available_views": [
            {
                "view_id": v.get("view_id"),
                "variant_id": v.get("variant_id", "default"),
                "variant_type": v.get("variant_type", "默认主形态"),
                "visual_domain": v.get("visual_domain", c.get("visual_domain")),
                "role_tag": v.get("role_tag"),
                "style_hint": v.get("style_hint"),
                "is_primary": bool(v.get("is_primary")),
                "desc": v.get("desc", ""),
            }
            for v in all_views
        ],
    }


def _clip_relative_trim_ms(trim_in: Any, trim_out: Any, shot_duration_ms: float) -> list[int] | None:
    """Return [start_ms, end_ms] ONLY when trim bounds are clip-relative (not cumulative timeline offsets)."""
    if trim_in is None or trim_out is None:
        return None
    try:
        ti = int(round(float(trim_in)))
        to = int(round(float(trim_out)))
        dur = float(shot_duration_ms or 0.0)
    except (TypeError, ValueError):
        return None
    if dur <= 0:
        return [ti, to] if (0 <= ti < to) else None
    if 0 <= ti < to <= (dur + 250.0) and (to - ti) < (dur - 150.0):
        return [ti, to]
    return None


_META_ANCHOR_BOILERPLATE_RE = re.compile(
    r"(?:仅按本次独立角色图|不默认沿用示范人物|按本次独立角色图和音色识别|运行时按用户世界定妆)"
)
_INTERNAL_BP_TITLE_PREFIX_RE = re.compile(r"^第[一二三四五六七八九十\d]+类[：:][^—\-–]*[—\-–]+\s*")


def _clean_public_title(raw_title: str) -> str:
    txt = _INTERNAL_BP_TITLE_PREFIX_RE.sub("", str(raw_title or "").strip()).strip()
    txt = re.sub(r"模板$", "", txt).strip()
    return txt or str(raw_title or "").strip()


def _substitute_slot_tokens(
    text: str,
    slot_chars: dict[str, list[dict[str, Any]]],
    slot_meta_map: dict[str, dict[str, Any]],
    slot_text_overrides: dict[str, str] | None = None,
    effective_topic: str = "",
    cast_mode: str = "multi",
) -> str:
    """Replace ``{{Slot_*}}`` tokens purely from declarative slot metadata (zero hardcoded slot names)."""
    out = str(text or "")
    for sl, clist in (slot_chars or {}).items():
        if clist:
            out = out.replace("{{" + sl + "}}", "与".join(c["canonical_name"] for c in clist))
    for sl, tval in (slot_text_overrides or {}).items():
        if tval:
            out = out.replace("{{" + sl + "}}", str(tval))
    for sl, smeta in (slot_meta_map or {}).items():
        tok = "{{" + sl + "}}"
        if tok not in out:
            continue
        lk = str(smeta.get("layer_kind") or "")
        if lk == "rewritable_prop":
            topic_s = str(effective_topic or "").strip()
            if topic_s and len(topic_s) <= 28 and not re.search(r"[。！？!?；;\n]", topic_s):
                out = out.replace(tok, topic_s)
            else:
                out = out.replace(tok, str(smeta.get("default_original_prop_name") or "开场关键道具"))
        elif cast_mode == "single" and smeta.get("nullable_when_cast_mode") == "single":
            out = out.replace(tok, str(smeta.get("single_mode_placeholder") or "规则/环境阻碍（单人模式无第二角色）"))
        elif lk == "supporting_cast" and not smeta.get("default_npc_kit_refs"):
            out = out.replace(tok, "同场同伴")
        else:
            lbl = str(smeta.get("role_name") or smeta.get("label") or sl)
            out = out.replace(tok, "同场同伴" if _META_ANCHOR_BOILERPLATE_RE.search(lbl) else lbl)
    out = re.sub(r"\{\{Slot_[^}]+\}\}", "指定角色", out)
    return out


def _render_template_strict(tpl: str, mapping: dict[str, str]) -> str:
    out = tpl
    for k, v in mapping.items():
        out = out.replace("{{" + k + "}}", v)
    leftover = re.findall(r"\{\{([^}]+)\}\}", out)
    if leftover:
        raise RuntimeError(f"Unresolved prompt placeholders: {sorted(set(leftover))}")
    return out


def _resolve_video_routes(
    policy: dict[str, Any],
    gen_mode: str,
    safety_tier: str,
    duration_sec: float,
    resolution: str,
    aspect_ratio: str,
    sound_mode: str,
    low_credit: bool = False,
) -> dict[str, Any]:
    # When 原片视觉换角 explicitly requests character dialogue / audio (enable_audio=True),
    # Wan 3.0 video_edit has supports_audio_url=false & sound=false; route through Wan 3.0 ref2v
    # which supports ref_videos + ref_images + audio_urls + sound=true cleanly!
    swap_with_audio = gen_mode == "原片视觉换角" and sound_mode in ("用角色预装干声说新台词", "原生配音")
    from .generation_models import require_video_capability
    require_video_capability(policy, gen_mode, duration_sec, resolution, aspect_ratio)
    route_mode = "定妆图生视频" if gen_mode == "文生视频" else gen_mode
    mode_routes = policy["video_routes"][route_mode]
    risk_bucket = "high_risk" if safety_tier in ("high_tactical_ip", "high_copyright_ip", "medium_live_action") else "standard"
    bucket = mode_routes[risk_bucket]
    short_thresh = float(policy["preprocess_rules"]["short_clip_threshold_sec"])
    is_short = gen_mode == "原片视觉换角" and duration_sec < short_thresh

    dedup_fb = policy.get("short_clip_dedup_fallback")
    low_cfg = policy.get("low_credit_explicit_duration", {})
    low_models = set(low_cfg.get("applies_to_models", ["sed2-5"]))
    low_fb_mode = low_cfg.get("fallback_duration_mode", "round_clamp_4_30")
    ref_limits = policy.get("updream_field_map", {}).get("model_reference_limits", {})
    resolved: dict[str, Any] = {}
    used_sigs: set[tuple[Any, ...]] = set()
    active_bucket = bucket["short_clip_chain"] if (is_short and "short_clip_chain" in bucket) else bucket
    is_unified = bool(policy.get("unified_video_model"))

    def _route_sig(r: dict[str, Any]) -> tuple[Any, ...]:
        if is_unified:
            ep = r.get("extra_params") or {}
            return (r["model"], r["generate_type"], ep.get("mode"), ep.get("prompt_extend"), ep.get("sound"))
        return (r["model"], r["generate_type"])

    for tier in ("primary", "fallback_1", "fallback_2"):
        if tier == "primary" and is_short and "short_clip_primary" in active_bucket:
            rc = active_bucket["short_clip_primary"]
        else:
            rc = active_bucket[tier]
        sig = _route_sig(rc)
        # Deduplicate short-clip primary == fallback_1 by promoting next distinct route
        if sig in used_sigs:
            alt = None
            for cand_tier in ("fallback_1", "fallback_2", "primary"):
                cand = active_bucket.get(cand_tier)
                if cand and _route_sig(cand) not in used_sigs:
                    alt = cand
                    break
            if alt is None and not is_unified and dedup_fb and _route_sig(dedup_fb) not in used_sigs:
                alt = dedup_fb
            if alt is not None:
                rc = alt
                sig = _route_sig(rc)
        used_sigs.add(sig)

        ar = "adaptive" if rc["aspect_ratio_mode"] == "adaptive" else aspect_ratio
        dur_mode = rc["duration_mode"]
        apply_low = bool(low_credit and dur_mode == "auto_minus_one" and rc["model"] in low_models)
        if apply_low:
            dur_mode = low_fb_mode
        params: dict[str, Any] = {
            "generate_type": "t2v" if gen_mode == "文生视频" else rc["generate_type"],
            "aspect_ratio": ar,
            "duration": _calc_duration(duration_sec, dur_mode, low_credit=apply_low),
            **rc.get("extra_params", {}),
        }
        if gen_mode == "文生视频":
            params.pop("keep_original_sound", None)
        field_map_eff = dict(rc.get("updream_field_map", {}))
        if swap_with_audio and rc["model"] in ("wan-3.0", "wan-3.0-enhanced", "happywan", "paiwo-v7"):
            params["generate_type"] = "ref2v"
            params["sound"] = True
            if rc["model"] in ("wan-3.0", "wan-3.0-enhanced"):
                params["keep_original_sound"] = False
            field_map_eff.setdefault("ref_videos", "ref_videos")
            field_map_eff.setdefault("ref_images", "ref_images")
            field_map_eff.setdefault("ref_audios", "audio_urls")
        if "resolution_map" in rc:
            params["resolution"] = rc["resolution_map"].get(resolution, resolution)
        if "mode_map" in rc:
            params["mode"] = rc["mode_map"].get(resolution, "std")
        resolved[tier] = {
            "model": rc["model"],
            "duration_mode": dur_mode,
            "params": params,
            "updream_field_map": field_map_eff,
            "reference_limits": ref_limits.get(rc["model"], {}),
            "routed_by": f"risk={risk_bucket}, short_clip={is_short}, low_credit={apply_low}, swap_audio={swap_with_audio}",
        }
    if swap_with_audio:
        # Prefer a video-reference route that accepts the requested voice track.
        tiers = ("primary", "fallback_1", "fallback_2")
        ordered = sorted(resolved.values(), key=lambda r: not (
            r["params"]["generate_type"] == "ref2v"
            and "ref_audios" in r["updream_field_map"]
            and r["reference_limits"].get("supports_audio_url")
        ))
        return dict(zip(tiers, ordered))
    return resolved


_PREFER_ROUTE_MODEL_ALIASES: dict[str, tuple[str, ...]] = {
    "pixverse": ("paiwo-v7",),
    "pixverse-v7": ("paiwo-v7",),
    "pixverse v7": ("paiwo-v7",),
    "拍我v7": ("paiwo-v7",),
    "wan3": ("wan-3.0-enhanced", "wan-3.0"),
    "wan-3": ("wan-3.0-enhanced", "wan-3.0"),
    "wan3.0": ("wan-3.0-enhanced", "wan-3.0"),
    "wan-3.0": ("wan-3.0-enhanced", "wan-3.0"),
    "wan3-enhanced": ("wan-3.0-enhanced",),
    "wan3.0-enhanced": ("wan-3.0-enhanced",),
    "wan-3.0-enhanced": ("wan-3.0-enhanced",),
    "seedance": ("sed2-5", "sed2", "sed2-fast"),
    "seedance2.5": ("sed2-5", "sed2", "sed2-fast"),
    "seedance-2.5": ("sed2-5", "sed2", "sed2-fast"),
    "sed2.5": ("sed2-5",),
    "kling": ("kling-v3-omni",),
    "kling-omni": ("kling-v3-omni",),
}


def _resolve_prefer_route(raw_route: str, routes: dict[str, Any]) -> str:
    """Resolve prefer_route accepting either a tier slot (primary/fallback_1/fallback_2) or a configured model name/alias."""
    pr = str(raw_route or "").strip()
    if pr in routes:
        return pr
    low = pr.lower()
    ordered_tiers = [t for t in ("primary", "fallback_1", "fallback_2") if t in routes] + [
        t for t in routes if t not in ("primary", "fallback_1", "fallback_2")
    ]
    for tier in ordered_tiers:
        model = str((routes.get(tier) or {}).get("model") or "").strip().lower()
        if model and model == low:
            return tier
    for cand_model in _PREFER_ROUTE_MODEL_ALIASES.get(low, ()):
        for tier in ordered_tiers:
            model = str((routes.get(tier) or {}).get("model") or "").strip().lower()
            if model == cand_model:
                return tier
    valid_desc = [
        f"{k} ({(routes.get(k) or {}).get('model')})" if (routes.get(k) or {}).get("model") else str(k)
        for k in ordered_tiers
    ]
    raise ValueError(f"非法 prefer_route='{pr}'，合法路由为: {valid_desc}")


def _is_concrete_ref(ref: dict[str, Any]) -> bool:
    """True when a ref image/audio resolves to a real local file, verified HTTPS/uploaded URL, or dynamic stage_ref."""
    if not isinstance(ref, dict):
        return False
    if ref.get("stage_ref"):
        return True
    if ref.get("uploaded_url"):
        return True
    if str(ref.get("cloud_asset_id") or "").strip().startswith("https://"):
        return True
    lp = ref.get("local_path")
    if lp and Path(str(lp)).exists():
        return True
    return False


def _style_bridge_text(
    bp: dict[str, Any],
    chars: list[dict[str, Any]],
    override_style: dict[str, Any] | None,
    world_style_override: dict[str, Any] | None = None,
) -> tuple[bool, str]:
    base_style = (world_style_override or {}).get("visual_domain") or bp["base_visual_style"]
    base_desc = (world_style_override or {}).get("desc") or bp["base_visual_style_desc"]
    bridge_mode = (world_style_override or {}).get("bridge_mode") or bp["default_cross_style_bridge"]
    cross_domain = any(c["visual_domain"] != base_style for c in chars)
    if override_style:
        return True, f"全片统一采用共享画风「{override_style['name']}」：{override_style['prompt_desc']}"
    if not cross_domain:
        return False, f"保持统一画风（{base_desc}）"
    if bridge_mode == "保留角色原画风破次元贴入":
        return True, (
            f"采用「保留角色原画风破次元贴入」策略：保留角色自身画风与轮廓辨识度，"
            f"仅让原场景光影与地面阴影自然映射在角色身上（底图基准：{base_desc}）"
        )
    if bridge_mode == "全片统一转成角色画风":
        doms = sorted({c["visual_domain"] for c in chars})
        return True, f"采用「全片统一转成角色画风」策略：全片场景与道具统一转为 {'/'.join(doms)} 画风并与角色视觉融为一体"
    return True, (
        f"采用「保角色比例只融原片光影」策略：场景保持{base_desc}，光影笔触自然过渡至角色，"
        "但以参考图为最高视觉依据，严禁拉长畸变角色自身比例"
    )


def _format_ref_image_binding(refs: list[dict[str, Any]]) -> str:
    """Render clean 1-based [参考图1..N] labels strictly matching concrete submittable refs."""
    concrete = [r for r in (refs or []) if _is_concrete_ref(r)]
    parts = []
    for i, r in enumerate(concrete, start=1):
        parts.append(f"[参考图{i}]（{image_binding_label(r, include_description=True)}）")
    return "、".join(parts)


def _format_ref_audio_binding(auds: list[dict[str, Any]]) -> str:
    concrete = [a for a in (auds or []) if _is_concrete_ref(a) and not a.get("inactive_for_shot")]
    parts = []
    for i, a in enumerate(concrete, start=1):
        name = a.get("canonical_name") or a.get("pack_id", "角色")
        desc = a.get("desc", "预装干声")
        parts.append(f"[参考音频{i}]（{name}干声：{desc}）")
    return "；".join(parts)


_IMAGE_TAG = re.compile(r"\[参考图(\d+)\]")
_AUDIO_TAG = re.compile(r"\[参考音频(\d+)\]")
_BGM_AUDIO_TAGS = ("bgm", "背景音乐", "完整对齐音轨", "配乐", "原曲", "背景音", "音乐轨")
_VOICE_AUDIO_TAGS = ("干声", "角色干声", "配音", "人声", "说话", "对白", "voice", "vocal", "dub")


def _classify_upload_audio_role(upload_rec: dict[str, Any], explicit_role: str = "") -> str:
    """Return 'bgm' | 'voice' | 'unknown' strictly from explicit role metadata (never guesses from filename)."""
    raw = f"{explicit_role or ''} {upload_rec.get('audio_role') or ''} {upload_rec.get('role_tag') or ''}".strip().lower()
    if any(k in raw for k in _BGM_AUDIO_TAGS):
        return "bgm"
    if any(k in raw for k in _VOICE_AUDIO_TAGS):
        return "voice"
    return "unknown"


def _validate_dialogue_mode(raw_mode: Any) -> str:
    m = str(raw_mode or "spoken").strip().lower()
    if m not in VALID_DIALOGUE_MODES:
        raise ValueError(f"非法 dialogue_mode='{raw_mode}'，合法候选项为 {list(VALID_DIALOGUE_MODES)}")
    return m


def _align_named_image_tags(body: str, refs: list[dict[str, Any]]) -> str:
    """Resolve explicit owner annotations in director text against the actual image list (strictly fails on conflict/out-of-range)."""
    names: dict[str, list[int]] = {}
    for index, ref in enumerate(refs, 1):
        for name in {ref.get("owner_name"), ref.get("label")} - {None, ""}:
            names.setdefault(str(name).strip(), []).append(index)

    mapping: dict[int, int] = {}
    for tag, name in re.findall(r"\[参考图(\d+)\]\s*[（(]([^，,·：:）)\n]+)", body):
        clean_nm = name.strip()
        targets = names.get(clean_nm, [])
        if len(targets) == 1:
            old = int(tag)
            if old in mapping and mapping[old] != targets[0]:
                raise ValueError(f"[参考图{old}] 同时指向两个素材，请按本镜绑定修正提示词")
            mapping[old] = targets[0]
    mentioned = {int(tag) for tag in _IMAGE_TAG.findall(body)}
    if mapping and not all(old == new for old, new in mapping.items()):
        # A complete cast list often leaves just one asset unnamed. Only infer that last index when uniquely determined.
        remaining = sorted(mentioned - mapping.keys())
        available = sorted(set(range(1, len(refs) + 1)) - set(mapping.values()))
        if len(mapping) == len(set(mapping.values())) and len(remaining) == len(available) == 1:
            mapping[remaining[0]] = available[0]
        elif set(remaining).intersection(mapping.values()):
            conflict_tags = sorted(set(remaining).intersection(mapping.values()))
            raise ValueError(
                f"提示词中 [参考图] 序号存在冲突（冲突编号={conflict_tags}），"
                f"请严格按当前实绑索引重写引用：{_format_ref_image_binding(refs)}"
            )
        body = _IMAGE_TAG.sub(lambda m: f"[参考图{mapping.get(int(m[1]), int(m[1]))}]", body)

    # Strictly validate all [参考图N] tags are in 1..len(refs)
    final_mentioned = sorted({int(tag) for tag in _IMAGE_TAG.findall(body)})
    out_of_range = [n for n in final_mentioned if n < 1 or n > len(refs)]
    if out_of_range:
        raise ValueError(
            f"提示词引用了越界参考图编号 {['[参考图' + str(n) + ']' for n in out_of_range]}，"
            f"当前本镜仅绑定 {len(refs)} 张参考图：{_format_ref_image_binding(refs) or '无'}"
        )
    return body


def _validate_prompt_audio_tags(body: str, auds: list[dict[str, Any]]) -> None:
    """Strictly validate all [参考音频N] tags in prompt body against currently active bound ref_audios."""
    mentioned = sorted({int(tag) for tag in _AUDIO_TAG.findall(body)})
    if not mentioned:
        return
    out_of_range = [n for n in mentioned if n < 1 or n > len(auds)]
    if out_of_range:
        raise ValueError(
            f"提示词引用了越界或未绑定的参考音频编号 {['[参考音频' + str(n) + ']' for n in out_of_range]}，"
            f"当前本镜仅绑定 {len(auds)} 条有效干声：{_format_ref_audio_binding(auds) or '无'}"
        )
    # Check named audio annotations when present: [参考音频N]（<name>干声）
    for tag_num, ann in re.findall(r"\[参考音频(\d+)\]\s*[（(]([^，,·：:）)\n]+)", body):
        idx = int(tag_num)
        if 1 <= idx <= len(auds):
            clean_ann = re.sub(r"(?:参考)?干声$", "", ann.strip()).strip()
            target_name = str(auds[idx - 1].get("canonical_name") or "").strip()
            other_names = {
                str(a.get("canonical_name") or "").strip()
                for i_a, a in enumerate(auds, 1)
                if i_a != idx and a.get("canonical_name")
            }
            if clean_ann and target_name and clean_ann != target_name and clean_ann in other_names:
                raise ValueError(
                    f"提示词中 [参考音频{idx}]（{ann.strip()}）与实绑音轨不匹配（[参考音频{idx}] 实际为 {target_name}），"
                    f"当前实绑干声：{_format_ref_audio_binding(auds)}"
                )


def _sync_design_prompt_refs(prompt_txt: str, refs: list[dict[str, Any]]) -> str:
    """Validate [参考图N] tags in a design image prompt and attach only a neutral binding header without mutating prose."""
    if direct_design.attachment(refs or []):
        # The host will load the selected PNG. Never interpolate its internal ID into the prompt.
        return _align_named_image_tags(_BINDING_HEADER.sub("", str(prompt_txt or "")).strip(), refs)
    concrete = [r for r in (refs or []) if _is_concrete_ref(r)]
    body = _align_named_image_tags(_BINDING_HEADER.sub("", str(prompt_txt or "")).strip(), concrete)
    if concrete:
        header = f"【当前实绑参考索引】\n- 参考图（按提交顺序严格对应）：{_format_ref_image_binding(concrete)}"
        return header + ("\n" + body if body else "")
    return body


def _pick_character_audio_entry(char_pack: dict[str, Any], audio_id: str | None = None) -> dict[str, Any] | None:
    """Pick a concrete preloaded audio from a character pack, honoring explicit audio_id strictly."""
    local_auds = [a for a in (char_pack.get("preloaded_audio") or []) if _is_concrete_ref(a)]
    if audio_id:
        sel = str(audio_id).strip()
        for a in local_auds:
            if str(a.get("audio_id") or "").strip() == sel or str(a.get("upload_id") or "").strip() == sel:
                return {"pack_id": char_pack["pack_id"], "canonical_name": char_pack["canonical_name"], **a}
        avail = [str(a.get("audio_id") or a.get("upload_id") or "") for a in local_auds]
        raise ValueError(
            f"角色 '{char_pack['pack_id']}'（{char_pack['canonical_name']}）未找到指定声线 audio_id='{sel}'，"
            f"可选 audio_id={avail}"
        )
    if local_auds:
        return {"pack_id": char_pack["pack_id"], "canonical_name": char_pack["canonical_name"], **local_auds[0]}
    return None


def _build_speaker_audios_for_shot(
    speakers: list[Any],
    candidate_packs: list[dict[str, Any]],
    existing_auds: list[dict[str, Any]] | None = None,
    speaker_audio_map: dict[str, str] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Resolve normalized speaker names and exact ref_audios strictly for the speaking characters of a shot.

    Co-starring characters who do NOT speak in this shot are NEVER included in ``ref_audios``.
    Supports ``'char_dafeiyu#aud_dafeiyu_dry_02'``, ``{'speaker': ..., 'audio_id': ...}``, or ``speaker_audio_map``.
    """
    sp_aud_map = {str(k).strip().lower(): str(v).strip() for k, v in (speaker_audio_map or {}).items() if str(v).strip()}
    all_chars_map = load_all_characters()
    pack_pool: list[dict[str, Any]] = []
    seen_pids: set[str] = set()
    for p in candidate_packs or []:
        pid = str(p.get("pack_id") or "")
        if pid and pid not in seen_pids:
            # Ensure full preloaded_audio from library if summary dict was passed, while preserving run-level custom canonical_name
            if not p.get("preloaded_audio") and pid in all_chars_map:
                base_p = dict(all_chars_map[pid])
                custom_nm = str(p.get("canonical_name") or "").strip()
                orig_nm = str(base_p.get("canonical_name") or "").strip()
                if custom_nm and custom_nm != orig_nm:
                    aliases_m = list(base_p.get("aliases") or [])
                    if orig_nm and orig_nm not in aliases_m:
                        aliases_m.append(orig_nm)
                    for al in (p.get("aliases") or []):
                        if al and al not in aliases_m:
                            aliases_m.append(al)
                    base_p["canonical_name"] = custom_nm
                    base_p["aliases"] = aliases_m
                pack_pool.append(base_p)
            else:
                pack_pool.append(p)
            seen_pids.add(pid)

    norm_speakers: list[str] = []
    out_auds: list[dict[str, Any]] = []
    seen_aud_keys: set[tuple[str, str]] = set()

    for raw_sp in speakers or []:
        explicit_aid: str | None = None
        if isinstance(raw_sp, dict):
            sp_name = str(raw_sp.get("speaker") or raw_sp.get("name") or raw_sp.get("pack_id") or "").strip()
            explicit_aid = str(raw_sp.get("audio_id") or raw_sp.get("voice_id") or "").strip() or None
        else:
            sp_raw = str(raw_sp or "").strip()
            if "#" in sp_raw:
                sp_name, explicit_aid = (x.strip() for x in sp_raw.split("#", 1))
            else:
                sp_name = sp_raw
        if not sp_name:
            continue
        if not explicit_aid:
            explicit_aid = sp_aud_map.get(sp_name.lower())

        # Match against candidate character packs first, then full library
        matched_pack: dict[str, Any] | None = None
        sp_low = sp_name.lower()
        for p in pack_pool:
            p_names = {
                str(p.get("pack_id") or "").lower(),
                str(p.get("canonical_name") or "").lower(),
                *(str(al).lower() for al in (p.get("aliases") or [])),
            } - {""}
            if sp_low in p_names:
                matched_pack = p
                break
        if matched_pack is None:
            for cid, ch in all_chars_map.items():
                c_names = {cid.lower(), str(ch.get("canonical_name") or "").lower(), *(str(al).lower() for al in (ch.get("aliases") or []))} - {""}
                if sp_low in c_names:
                    matched_pack = ch
                    break

        display_sp = str(matched_pack["canonical_name"]) if matched_pack else sp_name
        if display_sp not in norm_speakers:
            norm_speakers.append(display_sp)

        if not explicit_aid and matched_pack:
            explicit_aid = sp_aud_map.get(str(matched_pack.get("pack_id") or "").lower()) or sp_aud_map.get(display_sp.lower())

        # 1. Check existing non-library audios on this shot (e.g. user-uploaded voice or NPC kit audio)
        matched_existing: dict[str, Any] | None = None
        matched_pack_pid = str(matched_pack.get("pack_id") or "").lower() if matched_pack else ""
        for ex_a in existing_auds or []:
            if not _is_concrete_ref(ex_a):
                continue
            ex_names = {
                str(ex_a.get("pack_id") or "").lower(),
                str(ex_a.get("canonical_name") or "").lower(),
                str(ex_a.get("asset_code") or "").lower(),
                str(ex_a.get("upload_id") or "").lower(),
            } - {""}
            if sp_low in ex_names or display_sp.lower() in ex_names or (matched_pack_pid and matched_pack_pid in ex_names):
                if explicit_aid:
                    if str(ex_a.get("audio_id") or ex_a.get("upload_id") or ex_a.get("asset_code") or "").strip() == explicit_aid:
                        matched_existing = dict(ex_a)
                        matched_existing.pop("inactive_for_shot", None)
                        if matched_pack is not None and str(ex_a.get("pack_id") or "") == str(matched_pack.get("pack_id") or ""):
                            matched_existing["canonical_name"] = display_sp
                        break
                elif matched_pack is None or ex_a.get("kind") == "user_upload_audio" or (not ex_a.get("pack_id") and ex_a.get("asset_code")):
                    matched_existing = dict(ex_a)
                    matched_existing.pop("inactive_for_shot", None)
                    break

        if matched_existing is None and matched_pack is None and len(sp_low) >= 2:
            npc_cands: list[dict[str, Any]] = []
            for ex_a in existing_auds or []:
                if not _is_concrete_ref(ex_a) or ex_a.get("pack_id") or not ex_a.get("asset_code"):
                    continue
                ex_cn = str(ex_a.get("canonical_name") or "").strip().lower()
                if len(ex_cn) >= 2 and (sp_low in ex_cn or ex_cn in sp_low):
                    if not explicit_aid or str(ex_a.get("audio_id") or ex_a.get("asset_code") or "").strip() == explicit_aid:
                        npc_cands.append(ex_a)
            if len(npc_cands) == 1:
                matched_existing = dict(npc_cands[0])
                matched_existing.pop("inactive_for_shot", None)

        aud_entry: dict[str, Any] | None = matched_existing
        if aud_entry is None and matched_pack is not None:
            aud_entry = _pick_character_audio_entry(matched_pack, audio_id=explicit_aid)
        elif aud_entry is None and explicit_aid:
            # Explicit audio_id requested for unknown speaker pack
            raise ValueError(f"无法为说话人 '{sp_name}' 解析声线 audio_id='{explicit_aid}'")

        if aud_entry is not None:
            key = (str(aud_entry.get("pack_id") or aud_entry.get("canonical_name") or ""), str(aud_entry.get("audio_id") or aud_entry.get("local_path") or aud_entry.get("uploaded_url") or ""))
            if key not in seen_aud_keys:
                aud_entry.pop("inactive_for_shot", None)
                out_auds.append(aud_entry)
                seen_aud_keys.add(key)

    return norm_speakers, out_auds


_NON_SPEAKER_DLG_PREFIXES = frozenset({"台词", "对白", "旁白", "画外音", "内心独白", "字幕", "提示", "注意", "画面", "运镜", "镜头", "声音", "音效", "动作"})


def _extract_dialogue_speaker_prefixes(dialogue_text: str) -> list[str]:
    """Extract ordered unique character speaker names from '角色名：台词' lines."""
    found: list[str] = []
    for raw_ln in str(dialogue_text or "").splitlines():
        m_sp = re.match(r"^\s*([^：:\n]{1,18})[：:]\s*\S", raw_ln)
        if not m_sp:
            continue
        cand = re.sub(r"[（(][^）)]*[）)]\s*$", "", m_sp.group(1).strip()).strip()
        if (
            cand
            and len(cand) <= 12
            and cand not in _NON_SPEAKER_DLG_PREFIXES
            and not any(ch in cand for ch in "，。！？!?,. ")
            and cand not in found
        ):
            found.append(cand)
    return found


def _shot_blueprint_id(state: dict[str, Any] | None, shot_id: str | None = None) -> str:
    """Resolve the true blueprint_id of a shot, including segments inside a blended_plan."""
    if not isinstance(state, dict):
        return ""
    sid = str(shot_id or "").strip()
    if sid:
        for seg in state.get("segments") or []:
            if isinstance(seg, dict) and sid in (seg.get("shot_ids") or []):
                sbp = str(seg.get("blueprint_id") or "").strip()
                if sbp:
                    return sbp
    return str(state.get("blueprint_id") or "").strip()


def _all_run_blueprint_ids(state: dict[str, Any] | None) -> list[str]:
    """Return ordered unique non-free_create blueprint_ids referenced by a run (single or blended_plan)."""
    if not isinstance(state, dict):
        return []
    out: list[str] = []
    top_bp = str(state.get("blueprint_id") or "").strip()
    if top_bp and top_bp not in ("free_create", "blended_plan"):
        out.append(top_bp)
    for seg in state.get("segments") or []:
        if isinstance(seg, dict):
            sbp = str(seg.get("blueprint_id") or "").strip()
            if sbp and sbp not in ("free_create", "blended_plan") and sbp not in out:
                out.append(sbp)
    return out


def _audio_ref_token(aud: dict[str, Any]) -> str:
    """Build a canonical, LLM-friendly voice reference token for an audio asset."""
    if aud.get("upload_id"):
        return f"upload:{aud['upload_id']}"
    if aud.get("pack_id"):
        aid = str(aud.get("audio_id") or "").strip()
        return f"voice:{aud['pack_id']}#{aid}" if aid else f"voice:{aud['pack_id']}"
    if aud.get("asset_code"):
        return f"kit_audio:{aud['asset_code']}"
    return ""


def collect_available_voices(
    state: dict[str, Any],
    all_chars_map: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Collect every bindable dry voice in this run so the LLM can explicitly bind ref_audios."""
    cmap = all_chars_map if all_chars_map is not None else load_all_characters()
    voices: list[dict[str, Any]] = []
    seen_refs: set[str] = set()

    def _add_voice(ref_tok: str, item: dict[str, Any]) -> None:
        if not ref_tok or ref_tok in seen_refs:
            return
        seen_refs.add(ref_tok)
        voices.append({"ref": ref_tok, **item})

    # 1) Bound characters' preloaded dry audios (preserving custom canonical_name)
    for bc in state.get("bound_characters") or []:
        pid = str(bc.get("pack_id") or "").strip()
        if not pid:
            continue
        cpack = cmap.get(pid)
        if not cpack:
            continue
        owner = str(bc.get("canonical_name") or cpack.get("canonical_name") or pid)
        for aud in cpack.get("preloaded_audio") or []:
            if not _is_concrete_ref(aud):
                continue
            aid = str(aud.get("audio_id") or "").strip()
            tok = f"voice:{pid}#{aid}" if aid else f"voice:{pid}"
            _add_voice(
                tok,
                {
                    "pack_id": pid,
                    "audio_id": aid or None,
                    "owner": owner,
                    "duration_sec": aud.get("duration_sec"),
                    "desc": aud.get("desc") or f"{owner}预装干声",
                },
            )

    # 2) Active shots' non-library voices (built-in NPC audios & user uploaded voices)
    for sh in state.get("video_shots") or []:
        for aud in sh.get("ref_audios") or []:
            if not _is_concrete_ref(aud):
                continue
            tok = _audio_ref_token(aud)
            owner = str(aud.get("canonical_name") or aud.get("owner_name") or aud.get("asset_code") or aud.get("upload_id") or "干声")
            _add_voice(
                tok,
                {
                    "pack_id": aud.get("pack_id"),
                    "asset_code": aud.get("asset_code"),
                    "upload_id": aud.get("upload_id"),
                    "owner": owner,
                    "duration_sec": aud.get("duration_sec"),
                    "desc": aud.get("desc") or f"{owner}干声",
                },
            )

    # 3) Built-in blueprint NPC audio kits (even if currently detached from shots, so LLM can re-bind explicitly)
    for bp_id in _all_run_blueprint_ids(state):
        try:
            bp_obj = load_blueprint(bp_id)
            kit_by_code = {
                str(k.get("asset_code") or ""): k
                for k in ((bp_obj.get("reference_assets") or {}).get("scene_and_prop_kit") or [])
                if isinstance(k, dict) and k.get("asset_code")
            }
            for sm in bp_obj.get("slots") or []:
                role_nm = str(sm.get("role_name") or "固定配角").strip()
                for acode in sm.get("default_npc_audio_refs") or []:
                    kitem = kit_by_code.get(str(acode).strip())
                    if kitem and _is_concrete_ref(kitem):
                        _add_voice(
                            f"kit_audio:{acode}",
                            {
                                "asset_code": acode,
                                "owner": role_nm,
                                "duration_sec": kitem.get("duration_sec"),
                                "desc": kitem.get("desc") or kitem.get("name") or f"{role_nm}内置干声",
                            },
                        )
        except Exception:
            pass

    # 4) Uploaded voice files recorded in custom_refs
    for cr in state.get("custom_refs") or []:
        if isinstance(cr, dict) and cr.get("kind") == "audio" and cr.get("upload_id"):
            if _classify_upload_audio_role(cr) != "bgm":
                uid = str(cr["upload_id"])
                owner = str(cr.get("note") or Path(str(cr.get("filename") or uid)).stem)
                _add_voice(
                    f"upload:{uid}",
                    {
                        "upload_id": uid,
                        "owner": owner,
                        "duration_sec": cr.get("duration_sec"),
                        "desc": cr.get("note") or f"用户上传干声({cr.get('filename') or uid})",
                    },
                )
    return voices


def _image_ref_token(ref: dict[str, Any]) -> str:
    sr = str(ref.get("stage_ref") or "").strip()
    if sr:
        return sr if ":" in sr else f"design:{sr}"
    if ref.get("frame_id"):
        return f"frame:{ref['frame_id']}"
    if ref.get("pack_id"):
        return f"char:{ref['pack_id']}"
    if ref.get("upload_id"):
        return f"upload:{ref['upload_id']}"
    if ref.get("research_image_id"):
        return f"research_img:{ref['research_image_id']}"
    if ref.get("asset_code"):
        return f"kit:{ref['asset_code']}"
    return ""


def format_shot_ref_images(shot: dict[str, Any]) -> list[str]:
    """Return ordered 1-based '[参考图N] label (token)' labels for concrete ref_images on a shot."""
    out: list[str] = []
    concrete = [r for r in (shot.get("ref_images") or []) if _is_concrete_ref(r)]
    for idx, r in enumerate(concrete, start=1):
        label = str(r.get("owner_name") or r.get("label") or r.get("role_tag") or "参考图").strip()
        role = str(r.get("role_tag") or "").strip()
        if role and role not in label:
            label = f"{label}·{role}"
        tok = _image_ref_token(r)
        out.append(f"[参考图{idx}] {label} ({tok})" if tok else f"[参考图{idx}] {label}")
    return out


def format_shot_ref_videos(shot: dict[str, Any]) -> list[str]:
    """Return ordered 1-based '[参考视频N] ...' labels for concrete reference video clips on a shot."""
    clip_local = str(shot.get("source_clip_local") or "").strip()
    clip_asset = str(shot.get("source_clip_asset_id") or "").strip()
    clip_url = str(shot.get("uploaded_clip_url") or "").strip()
    if not (clip_local or clip_asset or clip_url):
        return []
    if clip_asset.startswith("upload://"):
        uid = clip_asset.removeprefix("upload://")
        return [f"[参考视频1] 用户上传参考视频 (upload:{uid})"]
    if clip_asset:
        return [f"[参考视频1] 原片参考切片 ({clip_asset})"]
    return ["[参考视频1] 原片参考切片"]


def format_shot_ref_audios(shot: dict[str, Any]) -> list[str]:
    """Return ordered 1-based '[参考音频N] owner (token)' labels for active ref_audios on a shot."""
    out: list[str] = []
    active = [a for a in (shot.get("ref_audios") or []) if _is_concrete_ref(a) and not a.get("inactive_for_shot")]
    for idx, a in enumerate(active, start=1):
        owner = str(a.get("canonical_name") or a.get("owner_name") or a.get("pack_id") or a.get("asset_code") or "干声").strip()
        tok = _audio_ref_token(a)
        out.append(f"[参考音频{idx}] {owner} ({tok})" if tok else f"[参考音频{idx}] {owner}")
    return out


def _resolve_audio_ref_specs(
    state: dict[str, Any],
    specs: list[Any],
    *,
    shot: dict[str, Any] | None = None,
    all_chars_map: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Resolve explicit LLM-supplied ref_audios specs into concrete audio dicts.

    Supported token forms:
      - 'voice:<pack_id>' / 'voice:<pack_id>#<audio_id>' / 'char:<pack_id>[#<audio_id>]' / '<pack_id>#<audio_id>'
      - 'kit_audio:<asset_code>' / 'kit:<asset_code>' / 'AUD_...'
      - 'upload:<upload_id>' / 'upl_...'
      - character pack_id / canonical_name / alias
      - concrete audio dict (validated for local_path containment)
    """
    cmap = all_chars_map if all_chars_map is not None else load_all_characters()
    bc_by_pid = {
        str(bc.get("pack_id") or "").strip(): bc
        for bc in (state.get("bound_characters") or [])
        if isinstance(bc, dict) and bc.get("pack_id")
    }
    existing_auds: list[dict[str, Any]] = []
    if isinstance(shot, dict):
        existing_auds.extend(a for a in (shot.get("ref_audios") or []) if _is_concrete_ref(a))
    for sh_all in state.get("video_shots") or []:
        for a in sh_all.get("ref_audios") or []:
            if _is_concrete_ref(a):
                existing_auds.append(a)

    resolved: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()

    def _append(entry: dict[str, Any]) -> None:
        clean = dict(entry)
        clean.pop("inactive_for_shot", None)
        key = (
            str(clean.get("pack_id") or clean.get("asset_code") or clean.get("upload_id") or clean.get("canonical_name") or ""),
            str(clean.get("audio_id") or clean.get("asset_code") or clean.get("upload_id") or clean.get("local_path") or clean.get("uploaded_url") or ""),
        )
        if key not in seen_keys:
            resolved.append(clean)
            seen_keys.add(key)

    def _pack_with_run_name(pid: str) -> dict[str, Any] | None:
        base = cmap.get(pid)
        if base is None:
            return None
        merged = dict(base)
        bc = bc_by_pid.get(pid)
        custom_nm = str((bc or {}).get("canonical_name") or "").strip()
        if custom_nm:
            merged["canonical_name"] = custom_nm
        return merged

    for raw in specs or []:
        if isinstance(raw, dict):
            if _is_concrete_ref(raw):
                lp_a = str(raw.get("local_path") or "").strip()
                if lp_a and not _is_allowed_local_ref_path(Path(lp_a)):
                    raise ValueError(f"Blocked audio local_path outside allowed directories: {lp_a}")
                _append(raw)
                continue
            raw_tok = str(raw.get("ref") or raw.get("audio_ref") or raw.get("voice") or "").strip()
            if not raw_tok and raw.get("pack_id"):
                aid_d = str(raw.get("audio_id") or raw.get("voice_id") or "").strip()
                raw_tok = f"voice:{raw['pack_id']}#{aid_d}" if aid_d else f"voice:{raw['pack_id']}"
            if not raw_tok:
                raise ValueError(f"Unrecognized ref_audio dict: {raw!r}")
        else:
            raw_tok = str(raw or "").strip()
        if not raw_tok:
            continue

        # 1) Uploaded dry voice: upload:<id> or upl_...
        if raw_tok.startswith(("upload:", "upl_")):
            uid_q = raw_tok.removeprefix("upload:").strip()
            existing_up = next((a for a in existing_auds if str(a.get("upload_id") or "") == uid_q), None)
            if existing_up is not None:
                _append(existing_up)
                continue
            u_a = get_upload(raw_tok)
            _append(
                {
                    "kind": "user_upload_audio",
                    "upload_id": u_a["upload_id"],
                    "audio_id": u_a["upload_id"],
                    "canonical_name": str(u_a.get("note") or u_a.get("role_tag") or Path(u_a["filename"]).stem),
                    "local_path": u_a["local_path"],
                    "cloud_asset_id": f"upload://{u_a['upload_id']}",
                    "duration_sec": u_a.get("duration_sec", 0.0),
                    "desc": u_a.get("note") or u_a["filename"],
                }
            )
            continue

        # 2) Built-in blueprint kit audio: kit_audio:<code|AUD_...>, kit:<code|AUD_...>, or bare AUD_...
        if raw_tok.startswith(("kit_audio:", "kit:")) or raw_tok.upper().startswith("AUD_"):
            acode = raw_tok.removeprefix("kit_audio:").removeprefix("kit:").strip()
            ex_k = next((a for a in existing_auds if str(a.get("asset_code") or "").strip() == acode), None)
            if ex_k is not None:
                _append(ex_k)
                continue
            found_k: dict[str, Any] | None = None
            for bp_id in _all_run_blueprint_ids(state):
                try:
                    bp_obj = load_blueprint(bp_id)
                    kit_by_code = {
                        str(k.get("asset_code") or ""): k
                        for k in ((bp_obj.get("reference_assets") or {}).get("scene_and_prop_kit") or [])
                        if isinstance(k, dict) and k.get("asset_code")
                    }
                    kitem = kit_by_code.get(acode)
                    if kitem and _is_concrete_ref(kitem):
                        role_nm = next(
                            (
                                str(sm.get("role_name") or "").strip()
                                for sm in (bp_obj.get("slots") or [])
                                if acode in (sm.get("default_npc_audio_refs") or [])
                            ),
                            "",
                        ) or str(kitem.get("name") or acode)
                        found_k = {"canonical_name": role_nm, "asset_code": acode, **kitem}
                        break
                except Exception:
                    pass
            if found_k is not None:
                _append(found_k)
                continue
            raise ValueError(f"Unrecognized kit_audio reference: {raw_tok!r}")

        # 3) Character pack voice: voice:<pack_id>[#<audio_id>] or char:<pack_id>[#<audio_id>] or <pack_id>#<audio_id>
        is_explicit_voice_prefix = raw_tok.startswith(("voice:", "char:"))
        cleaned_v = raw_tok.removeprefix("voice:").removeprefix("char:").strip()
        explicit_aid: str | None = None
        if "#" in cleaned_v:
            target_key, explicit_aid = (x.strip() for x in cleaned_v.split("#", 1))
        else:
            target_key = cleaned_v

        pack_match = _pack_with_run_name(target_key)
        if pack_match is None:
            # Try matching bound_characters & full library by canonical_name / alias
            tk_low = target_key.lower()
            for bpid, bc in bc_by_pid.items():
                if tk_low in {bpid.lower(), str(bc.get("canonical_name") or "").lower()}:
                    pack_match = _pack_with_run_name(bpid)
                    break
            if pack_match is None:
                for cid, ch in cmap.items():
                    c_names = {cid.lower(), str(ch.get("canonical_name") or "").lower(), *(str(al).lower() for al in (ch.get("aliases") or []))} - {""}
                    if tk_low in c_names:
                        pack_match = _pack_with_run_name(cid)
                        break

        if pack_match is not None:
            picked = _pick_character_audio_entry(pack_match, audio_id=explicit_aid)
            if picked is not None:
                _append(picked)
                continue
            if is_explicit_voice_prefix or explicit_aid:
                raise ValueError(f"角色 '{pack_match['pack_id']}'（{pack_match['canonical_name']}）无可用预装干声，请省略或传 ref_audios=[] 走原生配音")
            continue

        # 4) Fallback match existing shot/run non-library audio by canonical_name / asset_code / upload_id
        tk_low = target_key.lower()
        ex_m = next(
            (
                a for a in existing_auds
                if tk_low in {
                    str(a.get("canonical_name") or "").lower(),
                    str(a.get("asset_code") or "").lower(),
                    str(a.get("upload_id") or "").lower(),
                } - {""}
            ),
            None,
        )
        if ex_m is not None:
            _append(ex_m)
            continue

        raise ValueError(f"无法解析参考干声标识: {raw_tok!r}（请从 available_voices 中选择有效 ref，或传 [] 走模型原生配音）")

    return resolved


def _collect_shot_present_pack_ids(shot: dict[str, Any], state: dict[str, Any] | None = None) -> list[str]:
    """Return ordered unique character pack_ids / CH_NPC_* codes present in a shot, including redrawn/superseded ones."""
    designs_by_id = {
        str(d.get("design_id") or ""): d
        for d in ((state or {}).get("design_image_stage") or [])
        if isinstance(d, dict) and d.get("design_id")
    }
    found: list[str] = []

    def _add(val: Any) -> None:
        s = str(val or "").strip()
        if s and s not in found:
            found.append(s)

    for r in shot.get("ref_images", []) or []:
        _add(r.get("pack_id"))
        _add(r.get("replaces_pack_id"))
        for rp in (r.get("replaces_pack_ids") or []):
            _add(rp)
        acode = str(r.get("asset_code") or "").strip()
        if acode.startswith("CH_NPC_"):
            _add(acode)
        sr = str(r.get("stage_ref") or "")
        if sr.startswith("design:"):
            d_obj = designs_by_id.get(sr.removeprefix("design:")) or {}
            _add(d_obj.get("replaces_pack_id"))
            for rp in (d_obj.get("replaces_pack_ids") or []):
                _add(rp)
    for r in shot.get("superseded_ref_images", []) or []:
        _add(r.get("pack_id"))
        acode = str(r.get("asset_code") or "").strip()
        if acode.startswith("CH_NPC_"):
            _add(acode)
    spec = shot.get("shot_spec")
    if isinstance(spec, dict) and isinstance(spec.get("slot_bindings"), dict):
        for entries in spec["slot_bindings"].values():
            for ent in entries or []:
                _add(ent.get("pack_id"))
    return found


def _candidate_packs_for_shot(
    shot: dict[str, Any],
    state: dict[str, Any] | None,
    all_chars_map: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build candidate character packs for a shot, preserving superseded/redrawn packs and run-level renamed canonical names."""
    cmap = all_chars_map if all_chars_map is not None else load_all_characters()
    bc_by_pid = {
        str(bc.get("pack_id") or "").strip(): bc
        for bc in ((state or {}).get("bound_characters") or [])
        if str(bc.get("pack_id") or "").strip()
    }
    ordered_pids = _collect_shot_present_pack_ids(shot, state)
    for bpid in bc_by_pid:
        if bpid not in ordered_pids:
            ordered_pids.append(bpid)
    cand_packs: list[dict[str, Any]] = []
    for pid in ordered_pids:
        base = cmap.get(pid)
        bc = bc_by_pid.get(pid)
        if base is not None:
            merged = dict(base)
            custom_nm = str((bc or {}).get("canonical_name") or "").strip()
            orig_nm = str(base.get("canonical_name") or "").strip()
            if custom_nm and custom_nm != orig_nm:
                aliases_m = list(base.get("aliases") or [])
                if orig_nm and orig_nm not in aliases_m:
                    aliases_m.append(orig_nm)
                merged["canonical_name"] = custom_nm
                merged["aliases"] = aliases_m
            cand_packs.append(merged)
        elif bc is not None:
            cand_packs.append(dict(bc))
    return cand_packs


def _backfill_shot_audios_from_present_chars(
    shot: dict[str, Any],
    state: dict[str, Any] | None = None,
    all_chars_map: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Backfill concrete preloaded dry audios for all characters present in a shot (including redrawn/superseded ones and template NPCs)."""
    if (shot.get("dialogue_mode") or (shot.get("shot_spec") or {}).get("dialogue_mode")) == "none":
        return
    cmap = all_chars_map if all_chars_map is not None else load_all_characters()
    bc_by_pid = {
        str(bc.get("pack_id") or "").strip(): bc
        for bc in ((state or {}).get("bound_characters") or [])
        if str(bc.get("pack_id") or "").strip()
    }
    present_ids = _collect_shot_present_pack_ids(shot, state)
    existing_pids = {str(a.get("pack_id") or "").strip() for a in (shot.get("ref_audios") or []) if _is_concrete_ref(a)}
    existing_acodes = {str(a.get("asset_code") or "").strip() for a in (shot.get("ref_audios") or []) if _is_concrete_ref(a)}
    for ep_id in present_ids:
        if ep_id in existing_pids:
            continue
        ep_pack = cmap.get(ep_id)
        if not ep_pack:
            continue
        local_auds = [a for a in (ep_pack.get("preloaded_audio") or []) if _is_concrete_ref(a)]
        if local_auds:
            cname = str((bc_by_pid.get(ep_id) or {}).get("canonical_name") or ep_pack["canonical_name"])
            shot.setdefault("ref_audios", []).append(
                {"pack_id": ep_id, "canonical_name": cname, **local_auds[0]}
            )
            existing_pids.add(ep_id)

    # Also restore built-in template NPC dry audio (e.g. AUD_NPC_SELLER) if an unreplaced CH_NPC_* (or its stylized design) is present
    present_npc_codes = {x for x in present_ids if x.startswith("CH_NPC_")}
    bp_id = _shot_blueprint_id(state, shot.get("shot_id"))
    if present_npc_codes and bp_id and bp_id not in ("free_create", "blended_plan"):
        try:
            bp_obj = load_blueprint(bp_id)
            kit_by_code = {
                str(k.get("asset_code") or ""): k
                for k in ((bp_obj.get("reference_assets") or {}).get("scene_and_prop_kit") or [])
                if isinstance(k, dict) and k.get("asset_code")
            }
            slot_bindings = ((shot.get("shot_spec") or {}).get("slot_bindings") or {}) if isinstance(shot.get("shot_spec"), dict) else {}
            for smeta in bp_obj.get("slots") or []:
                sl_id = str(smeta.get("slot_id") or "")
                if sl_id in slot_bindings:
                    continue
                slot_npcs = {str(x).strip() for x in (smeta.get("default_npc_kit_refs") or [])}
                if not (slot_npcs & present_npc_codes):
                    continue
                for acode in smeta.get("default_npc_audio_refs") or []:
                    if acode in existing_acodes:
                        continue
                    kitem = kit_by_code.get(acode)
                    if kitem and _is_concrete_ref(kitem):
                        shot.setdefault("ref_audios", []).append(
                            {"canonical_name": smeta.get("role_name", "固定配角"), "asset_code": acode, **kitem}
                        )
                        existing_acodes.add(acode)
        except Exception:
            pass


def _sync_non_spec_audio_binding_text(shot: dict[str, Any]) -> None:
    """Keep template-baked audio binding lines in Class 3 / Class 2C prompts aligned with live ref_audios and voiceless speakers."""
    p = str(shot.get("prompt") or "")
    if not p:
        return
    auds = [a for a in shot.get("ref_audios", []) if _is_concrete_ref(a) and not a.get("inactive_for_shot")]
    declared_sps = [str(s).strip() for s in (shot.get("speakers") or []) if str(s).strip()]
    voiced_names = {
        str(a.get("canonical_name") or "").strip().lower()
        for a in auds
        if str(a.get("canonical_name") or "").strip()
    }
    voiced_pids = {str(a.get("pack_id") or "").strip().lower() for a in auds if str(a.get("pack_id") or "").strip()}
    voiceless_sps = [
        sp for sp in declared_sps
        if sp.lower() not in voiced_names and sp.lower() not in voiced_pids
    ]
    aud_str = _format_ref_audio_binding(auds)

    if re.search(r"(?m)^- 角色预装干声绑定：[^\n]*$", p):
        if auds and voiceless_sps:
            rep_line = (
                f"- 角色预装干声绑定：{aud_str}（严格按说话人匹配各自音色与精准口型同步）；"
                f"{'、'.join(voiceless_sps)} 无预装干声，请由模型原生自然配音清晰说出对应台词与精准口型同步"
            )
        elif auds:
            rep_line = f"- 角色预装干声绑定：{aud_str}（严格按说话人匹配各自音色与精准口型同步）"
        elif voiceless_sps:
            rep_line = f"- 角色预装干声绑定：{'、'.join(voiceless_sps)} 无预装干声，请由模型原生自然配音清晰说出对应台词与精准口型同步"
        else:
            rep_line = "- 角色预装干声绑定：AI 自动匹配角色自然对白声线（精准口型同步）"
        p = re.sub(r"(?m)^- 角色预装干声绑定：[^\n]*$", lambda _m: rep_line, p)

    if re.search(r"\n?【角色原生配音绑定】\n[^\n]*", p):
        if auds and voiceless_sps:
            rep_blk = (
                f"\n【角色原生配音绑定】\n角色说话音色严格对齐 {aud_str}；"
                f"{'、'.join(voiceless_sps)} 无预装干声，请由模型原生自然配音清晰说出对应台词。"
            )
        elif auds:
            rep_blk = f"\n【角色原生配音绑定】\n角色说话音色严格对齐 {aud_str}。"
        elif voiceless_sps:
            rep_blk = f"\n【角色原生配音绑定】\n本镜说话人 {'、'.join(voiceless_sps)} 无预装干声，请由模型原生自然配音清晰说出对应台词。"
        else:
            rep_blk = ""
        p = re.sub(r"\n?【角色原生配音绑定】\n[^\n]*", lambda _m: rep_blk, p)

    shot["prompt"] = p


def _sync_shot_ref_index_block(shot: dict[str, Any], state: dict[str, Any] | None = None) -> None:
    """Keep a clean, exact 1-based [参考视频1] / [参考图1..N] / [参考音频1..N] binding header synced on shot['prompt'].

    When a shot carries a structured ``shot_spec`` and is NOT locked by ``custom_prompt_override``,
    delegates to ``recompile_shot`` so every mutation produces a contradiction-free, exact-indexed prompt
    and fresh ``qc_rubric``.
    """
    validate_no_dialogue(shot)
    if (shot.get("dialogue_mode") or (shot.get("shot_spec") or {}).get("dialogue_mode")) == "none" and not shot.get("explicit_ref_audios"):
        shot["ref_audios"] = []
    deduplicate_superseded_refs(shot, state)
    if isinstance(shot.get("shot_spec"), dict) and not shot.get("custom_prompt_override"):
        recompile_shot(shot, state)
        return
    if isinstance(shot.get("shot_spec"), dict):
        shot["qc_rubric"] = build_qc_rubric(shot, shot["shot_spec"], state)
    elif not shot.get("custom_prompt_override"):
        _sync_non_spec_audio_binding_text(shot)
    has_clip = bool(shot.get("source_clip_local") or shot.get("source_clip_asset_id") or shot.get("uploaded_clip_url"))
    refs = [r for r in shot.get("ref_images", []) if _is_concrete_ref(r)]
    auds = [a for a in shot.get("ref_audios", []) if _is_concrete_ref(a) and not a.get("inactive_for_shot")]
    p = shot.get("prompt") or ""
    p = _align_named_image_tags(_BINDING_HEADER.sub("", p).strip(), refs)
    _validate_prompt_audio_tags(p, auds)
    lines: list[str] = []
    if has_clip:
        lines.append("- 参考视频（按提交顺序严格对应）：[参考视频1]（原片动作/运镜/节奏参考切片）")
    if refs:
        lines.append(f"- 参考图（按提交顺序严格对应）：{_format_ref_image_binding(refs)}")
    if auds:
        lines.append(f"- 参考音频（按提交顺序严格对应）：{_format_ref_audio_binding(auds)}")
    if lines:
        block = "【当前实绑参考索引】\n" + "\n".join(lines)
        p = block + ("\n" + p if p else "")
    shot["prompt"] = p


def _build_shot_spec_for_template(
    bp: dict[str, Any],
    shot: dict[str, Any],
    active_slots: list[tuple[str, list[dict[str, Any]]]],
    kept_slots: list[str],
    *,
    mode: str,
    sound_mode: str,
    style_bridge_desc: str,
    slot_meta_map: dict[str, dict[str, Any]] | None = None,
    core_prop_name: str = "",
    is_rewrite_prop: bool = False,
    dialogue_goal: str = "",
    world_style_override: dict[str, Any] | None = None,
    cast_mode: str = "multi",
    slot_text_overrides: dict[str, str] | None = None,
    scene_override_desc: str = "",
) -> dict[str, Any]:
    """Build a structured, scene-agnostic ``shot_spec`` from blueprint shot + v3 adaptability overlay."""
    adapt = bp.get("adaptability") or {}
    prim = shot.get("shot_primitive") or (adapt.get("shot_primitives") or {}).get(shot["shot_id"]) or {}
    smeta_map = slot_meta_map or {sl["slot_id"]: sl for sl in bp.get("slots", []) if isinstance(sl, dict) and sl.get("slot_id")}
    comp_layers = adapt.get("composable_layers") or {}

    slot_bindings: dict[str, list[dict[str, Any]]] = {}
    for sl, clist in active_slots:
        anchor = (shot.get("slot_anchors") or {}).get(sl) or (smeta_map.get(sl) or {}).get("role_name") or sl
        slot_bindings[sl] = [
            {
                "pack_id": c["pack_id"],
                "name": c["canonical_name"],
                "anchor": anchor,
                "features": c.get("appearance_features", ""),
                "proportions": c.get("absolute_proportions", ""),
            }
            for c in clist
        ]

    kept_slot_labels: dict[str, str] = {}
    kept_descs: list[str] = []
    for sl in kept_slots:
        smeta_sl = smeta_map.get(sl) or {}
        if smeta_sl.get("layer_kind") == "supporting_cast" and not smeta_sl.get("default_npc_kit_refs"):
            continue
        raw_lbl = str((shot.get("slot_anchors") or {}).get(sl) or "").strip()
        if raw_lbl and _META_ANCHOR_BOILERPLATE_RE.search(raw_lbl):
            raw_lbl = str(smeta_sl.get("role_name") or "").strip()
        lbl = raw_lbl or str(smeta_sl.get("role_name") or sl)
        if not lbl or _META_ANCHOR_BOILERPLATE_RE.search(lbl) or lbl.startswith(("可选配角", "本次配角")):
            continue
        kept_slot_labels[sl] = lbl
        kept_descs.append(lbl)

    present = list(shot.get("present_slots") or [])
    layer_kinds = _blueprint_slot_kinds(bp)
    foreground_overlays = [
        {
            "slot_id": sl,
            "role_name": (comp_layers.get(sl) or {}).get("role_name") or (smeta_map.get(sl) or {}).get("role_name") or sl,
            "anchor": (shot.get("slot_anchors") or {}).get(sl) or (smeta_map.get(sl) or {}).get("original_anchor") or sl,
            "preservation_rule": (comp_layers.get(sl) or {}).get("preservation_rule") or (smeta_map.get(sl) or {}).get("preservation_rule") or "",
            "forbid_leak_rule": (comp_layers.get(sl) or {}).get("forbid_leak_rule") or (smeta_map.get(sl) or {}).get("forbid_leak_rule") or "",
        }
        for sl in present
        if (comp_layers.get(sl) or {}).get("kind") == "foreground_overlay" and sl not in slot_bindings
    ]
    bg_cast_slots = [sl for sl in present if (comp_layers.get(sl) or {}).get("kind") == "background_cast"]
    has_dancers = bool(prim.get("has_dancers")) or bool(bg_cast_slots)
    bg_cast_forbid_leaks = [
        str((comp_layers.get(sl) or {}).get("forbid_leak_rule") or "").strip()
        for sl in bg_cast_slots
        if str((comp_layers.get(sl) or {}).get("forbid_leak_rule") or "").strip()
    ]
    is_crowd_shot = bool(prim.get("is_crowd_shot")) or (
        bool(present) and all((comp_layers.get(sl) or {}).get("kind") == "reaction_cutaway" for sl in present)
    )
    single_mode_nullable_slots = [
        sl_id for sl_id, lv in comp_layers.items() if lv.get("nullable_when_cast_mode") == "single"
    ]
    single_mode_placeholders = {
        sl_id: str(lv.get("single_mode_placeholder") or "规则/环境阻碍")
        for sl_id, lv in comp_layers.items()
        if lv.get("nullable_when_cast_mode") == "single"
    }
    audio_enabled = sound_mode == "用角色预装干声说新台词" or mode == "多图配干声重拍"
    motion_text = prim.get("motion_and_camera") or shot.get("motion_primitive") or (
        shot.get("rewrite_beat_goal") if (is_rewrite_prop and mode == "多图配干声重拍" and shot.get("rewrite_beat_goal"))
        else shot.get("action_and_continuity") or ""
    )
    layer_directives = prim.get("layer_directives") or shot.get("layer_directives") or {}
    cpol = adapt.get("cast_policy") or {}

    spec: dict[str, Any] = {
        "blueprint_id": bp["blueprint_id"],
        "shot_id": shot["shot_id"],
        "mode": mode,
        "cast_mode": cast_mode,
        "present_slots": present,
        "layer_kinds": layer_kinds,
        "slot_bindings": slot_bindings,
        "slot_text_overrides": dict(slot_text_overrides or {}),
        "foreground_overlays": foreground_overlays,
        "kept_slot_labels": kept_slot_labels,
        "kept_forbidden_desc": "；".join(kept_descs) if kept_descs else "",
        "motion_and_camera": motion_text,
        "default_scene_detail": prim.get("default_scene_detail") or shot.get("default_scene_detail") or "",
        "default_scene_env": adapt.get("default_scene_env") or bp.get("base_visual_style_desc") or "",
        "scene_leak_guards": list(adapt.get("scene_leak_guards_when_overridden") or []),
        "content_safety_directives": list(adapt.get("content_safety_directives") or []),
        "scene_mode": "replace_scene" if scene_override_desc else "keep_original",
        "scene_override_desc": scene_override_desc,
        "style_mode": "cross_style_full" if world_style_override else "original_preserve",
        "target_style_name": (world_style_override or {}).get("title") or "",
        "target_style_desc": (world_style_override or {}).get("desc") or "",
        "style_bridge_desc": style_bridge_desc,
        "has_dancers": has_dancers,
        "background_cast_forbid_leaks": bg_cast_forbid_leaks,
        "backup_dancers_mode": "keep_original",
        "backup_dancers_label": "",
        "is_crowd_shot": is_crowd_shot,
        "crowd_mode": "keep_original",
        "crowd_label": "",
        "layer_directives": layer_directives,
        "single_mode_nullable_slots": single_mode_nullable_slots,
        "single_mode_placeholders": single_mode_placeholders,
        "core_prop_name": core_prop_name,
        "is_rewrite_prop": is_rewrite_prop,
        "audio_enabled": audio_enabled,
        "dialogue_goal": dialogue_goal,
        "base_must_keep": list(prim.get("must_keep") or shot.get("qc_must_keep") or []),
    }
    if cast_mode == "single":
        spec["custom_instructions"] = (
            str(cpol.get("single_mode_instruction") or "").strip()
            or "单人演绎模式：画面中仅允许出现已绑定主角与道具，严禁凭空生成未绑定的第二名人物或画外对手。"
        )
    return spec


def _invalidate_downstream_shots(state: dict[str, Any], design_id: str, reason: str) -> list[str]:
    """Mark any already-completed video shots AND chained designs depending on ``design:<design_id>`` as stale."""
    invalidated: list[str] = []
    visited_designs: set[str] = set()
    queue: list[str] = [design_id]
    while queue:
        cur_did = queue.pop(0)
        if cur_did in visited_designs:
            continue
        visited_designs.add(cur_did)
        stage_key = f"design:{cur_did}"
        # 1) Invalidate chained design_image_stage items that reference this design
        for d_other in state.get("design_image_stage", []):
            odid = str(d_other.get("design_id") or "")
            if not odid or odid == cur_did:
                continue
            uses_cur = any(r.get("stage_ref") == stage_key for r in d_other.get("ref_images", []))
            if uses_cur:
                for r in d_other.get("ref_images", []):
                    if r.get("stage_ref") == stage_key:
                        r.pop("uploaded_url", None)
                        r.pop("local_path", None)
                if d_other.get("status") == "completed":
                    d_other["status"] = "pending"
                    d_other.pop("result_url", None)
                    d_other.pop("local_path", None)
                queue.append(odid)
        # 2) Invalidate dependent video shots
        for sh in state.get("video_shots", []):
            deps = _collect_shot_design_deps(sh, state)
            uses_design = cur_did in deps or any(r.get("stage_ref") == stage_key for r in sh.get("ref_images", []))
            if uses_design and sh.get("status") == "completed":
                sh["status"] = "pending_repair"
                sh["needs_regen"] = True
                sh["stale_reason"] = reason
                if sh["shot_id"] not in invalidated:
                    invalidated.append(sh["shot_id"])
    return invalidated


def _collect_shot_design_deps(shot: dict[str, Any], state: dict[str, Any] | None = None) -> list[str]:
    """Collect direct AND transitive ``design:<id>`` dependencies in topological order (parents before children)."""
    direct: list[str] = []
    seen_direct: set[str] = set()
    for d in [shot.get("depends_on_design_id"), *(shot.get("depends_on_design_ids") or [])]:
        if isinstance(d, str) and d and d not in seen_direct:
            direct.append(d)
            seen_direct.add(d)
    for r in shot.get("ref_images", []):
        sr = r.get("stage_ref")
        if isinstance(sr, str) and sr.startswith("design:"):
            did = sr.removeprefix("design:")
            if did and did not in seen_direct:
                direct.append(did)
                seen_direct.add(did)
    if state is None:
        return direct
    designs_by_id = {
        d["design_id"]: d
        for d in (state.get("design_image_stage") or [])
        if isinstance(d, dict) and d.get("design_id")
    }
    ordered: list[str] = []
    visited: set[str] = set()

    def _visit(did: str) -> None:
        if did in visited:
            return
        visited.add(did)
        d_obj = designs_by_id.get(did) or {}
        for ref in d_obj.get("ref_images") or []:
            sr = ref.get("stage_ref")
            if isinstance(sr, str) and sr.startswith("design:"):
                parent = sr.removeprefix("design:")
                if parent and parent in designs_by_id:
                    _visit(parent)
        for sp in d_obj.get("source_ref_specs") or []:
            if isinstance(sp, str) and sp.startswith("design:"):
                parent = sp.removeprefix("design:").strip()
                if parent and parent in designs_by_id:
                    _visit(parent)
        ordered.append(did)

    for did in direct:
        _visit(did)
    return ordered


def _set_shot_design_deps(shot: dict[str, Any], deps: list[str]) -> None:
    uniq = list(dict.fromkeys(d for d in deps if d))
    shot["depends_on_design_ids"] = uniq
    shot["depends_on_design_id"] = uniq[0] if uniq else None


def estimate_plan_credits(state: dict[str, Any], policy: dict[str, Any] | None = None) -> dict[str, Any]:
    policy = policy or load_adapter_policy(state.get('generation_settings'))
    ce = policy.get("credit_estimates", {})
    img_cost = int(ce.get("image_per_task", 25))
    vid_per_sec = ce.get("video_per_sec_by_resolution", {"480p": 75, "720p": 140, "1080p": 240})
    rate = int(vid_per_sec.get(state.get("resolution", DEFAULT_VIDEO_RESOLUTION), 140))

    design_tasks = [d for d in state.get("design_image_stage", []) if not d.get("optional") or d.get("enabled", True)]
    design_pending = [d for d in design_tasks if d.get("status") != "completed"]
    design_est = sum(design_settings.estimated_credits(d, policy, img_cost) for d in design_pending)

    gen_shots = [s for s in state.get("video_shots", []) if s["shot_state"] == "generate"]
    reuse_shots = [s for s in state.get("video_shots", []) if s["shot_state"] == "reuse_clean"]
    skip_shots = [s for s in state.get("video_shots", []) if s["shot_state"] == "skip"]
    pending_gen = [s for s in gen_shots if s.get("status") != "completed"]

    smoke_shot = next((s for s in gen_shots if s.get("is_hero_smoke_shot")), gen_shots[0] if gen_shots else None)
    smoke_est = int(round(float(smoke_shot["duration_sec"]) * rate)) if (smoke_shot and smoke_shot.get("status") != "completed") else 0
    full_video_est = sum(int(round(float(s["duration_sec"]) * rate)) for s in pending_gen)
    total_est = design_est + full_video_est
    saved_by_zero_cost = sum(int(round(float(s["duration_sec"]) * rate)) for s in (reuse_shots + skip_shots))

    return {
        "resolution": state.get("resolution", DEFAULT_VIDEO_RESOLUTION),
        "rate_per_video_sec": rate,
        "image_per_task": img_cost,
        "image_per_task_by_resolution": dict(ce.get("image_per_task_by_resolution", {})),
        "design_image_pending": len(design_pending),
        "design_image_credits": design_est,
        "smoke_shot_id": smoke_shot["shot_id"] if smoke_shot else None,
        "smoke_test_credits": smoke_est,
        "pending_generate_shots": len(pending_gen),
        "full_video_credits": full_video_est,
        "total_estimated_credits": total_est,
        "saved_zero_cost_credits": saved_by_zero_cost,
        "spent_credits": int(state.get("credits_spent", 0)),
        "budget_cap": int(state.get("budget_cap", ce.get("default_experiment_budget_cap", 5000))),
        "exceeds_budget_cap": (int(state.get("credits_spent", 0)) + total_est) > int(
            state.get("budget_cap", ce.get("default_experiment_budget_cap", 5000))
        ),
    }


def _shot_has_compiled_script(shot: dict[str, Any]) -> bool:
    spec=shot.get('shot_spec') if isinstance(shot.get('shot_spec'),dict) else {}
    mode=str(shot.get('dialogue_mode') or spec.get('dialogue_mode') or '').strip().lower()
    if spec.get('audio_enabled') is False or mode=='none':return True
    if str(shot.get('dialogue_text') or '').strip():return True
    lines=shot.get('dialogue_lines') or spec.get('dialogue_lines') or []
    return any(isinstance(line,dict) and str(line.get('text') or line.get('dialogue') or '').strip() for line in lines)


def _script_text(raw: Any) -> str:
    """Remove generation-only bindings from copy intended for the creator."""
    text = re.sub(r"\[参考(?:视频|图|音频)\d+\]", "", str(raw or ""))
    text = re.sub(r"(?:blueprint_id|pack_id)\s*[:=：]?\s*|(?:bp|char)_[\w-]+|\{\{[^}]*\}\}", "", text)
    return text.strip()


def _script_cast_member(char: dict[str, Any], index: int) -> dict[str, Any]:
    pid = char.get("pack_id") or ""
    variant = char.get("selected_variant_id")
    if pid.startswith("user_"):
        token = "upload:" + pid.removeprefix("user_")
    elif pid.startswith("research_"):
        token = "research_img:" + pid.removeprefix("research_")
    elif not pid or pid.startswith("adhoc_"):
        token = ""
    else:
        token = f"char:{pid}" + (f"#{variant}" if variant and variant != "default" else "")
    return {
        "name": _script_text(char.get("canonical_name")) or f"角色 {index}",
        "role": _script_text(char.get("role")) or ("主角" if index == 1 else "出镜角色"),
        "ref_token": token,
        "local_path": char.get("selected_view_local") or char.get("preview_local"),
        "url": char.get("selected_view_url") or char.get("preview_url"),
    }


def build_default_script_doc(state: dict[str, Any], override: dict[str, Any] | None = None) -> dict[str, Any]:
    """Keep authored copy, deriving the cast, active shots and timing from the live plan."""
    override = override or {}
    specs = override.get("video_specs") or {}
    cast = [_script_cast_member(c, i) for i, c in enumerate(state.get("bound_characters") or [], 1)]
    outline = []
    for shot in state.get("video_shots") or []:
        if shot.get("shot_state") == "skip":
            continue
        row = _build_readable_shot(shot, state, len(outline) + 1)
        action = row["visual"]
        if action.startswith("生成 ") or "预装干声" in action:
            action = row["title"]
        if writer_shot(state, row['shot_id']) and shot.get('shot_state') == 'generate':
            action = (_BINDING_HEADER.sub('', shot.get('prompt') or '') if shot.get('custom_prompt_override')
                      else (shot.get('shot_spec') or {}).get('raw_prompt') or shot.get('raw_prompt') or action)
        dialogue = shot.get("dialogue_text", row["dialogue"])
        outline.append({
            "shot_id": row["shot_id"], "index": row["index"],
            "title": _script_text(row["title"]), "duration_sec": row["duration_sec"],
            "action": _script_text(action),
            "dialogue": str(dialogue or ""),
            "speakers": [_script_text(name) for name in row["speakers"]],
        })

    topic = _script_text(state.get("topic"))
    short_topic = re.split(r"[。！？\n；]", topic, maxsplit=1)[0] if len(topic) > 32 else topic
    if len(short_topic) > 32:
        short_topic = re.split(r"[，,、]", short_topic, maxsplit=1)[0][:32]
    raw_title = override.get("title") or short_topic or state.get("hook_title") or state.get("blueprint_title")
    title = (str(override['title']) if override.get('title') else
             _clean_public_title(_script_text(raw_title)).replace("模板", "").strip()) or "视频"
    if not override.get("title") and not title.endswith("剧本"):
        title += "剧本"
    category = state.get("template_category")
    task_type, highlight = {
        "纯视觉替换": ("视觉换角", "保留原片动作和节奏，让新角色带来反差。"),
        "借壳改写": ("剧情改写", "沿用熟悉的剧情节奏，让新的情境带出反转。"),
        "角色自由演绎": ("对白漫剧", "通过角色的对话和反应推进情节。"),
        "多段融合方案": ("多段串烧", "用统一画风串起不同场景，让转场形成节奏变化。"),
    }.get(category, ("片段视频", "用连贯的镜头动作呈现选题。"))
    if category == "纯视觉替换" and "热舞" in title:
        task_type = "热舞换角"
    if state.get("blueprint_id") == "free_create" and outline:
        highlight = " → ".join(r["title"] for r in outline[:3] if r["title"]) or highlight
    highlights = override.get("highlights") or []
    if isinstance(highlights, str):
        highlights = [highlights]
    highlights = [h for h in map(_script_text, highlights) if h][:5] or [highlight]
    style = ((state.get("world_adaptation") or {}).get("target_style_name")
             or state.get("style_name") or (state.get("world_anchor") or {}).get("base_visual_style")
             or state.get("style_bridge_desc") or "自然风格")
    return {
        "title": title,
        "concept_direction": (str(override.get("concept_direction") or "").strip() or topic or title.removesuffix("剧本"))[:1000],
        "highlights": highlights,
        "video_specs": {
            "task_type": _script_text(specs.get("task_type")) or task_type,
            "aspect_ratio": state.get("aspect_ratio") or "16:9",
            "duration_sec": round(sum(r["duration_sec"] for r in outline), 3),
            "style_name": _script_text(specs.get("style_name")) or _script_text(style),
            "tone": _script_text(override.get("tone", specs.get("tone"))),
        },
        "cast_list": cast,
        "shots_outline": outline,
    }


def _sync_script(state: dict[str, Any], edits: dict[str, Any]) -> None:
    current = state.get("script_doc") or {}
    merged = {**current, **edits}
    merged["video_specs"] = {**(current.get("video_specs") or {}), **(edits.get("video_specs") or {})}
    state["script_doc"] = build_default_script_doc(state, merged)


def _repair_beats(shot: dict, change: dict, visual: str, dialogue: str | None) -> None:
    """Retain timing only when the original spoken turns can still be identified."""
    if 'beats' in change:
        return
    prompt = str(change.get('prompt') or change.get('raw_prompt') or '').strip()
    if not (prompt or visual) and dialogue is None:
        return
    beats = shot.get('beats') or (shot.get('shot_spec') or {}).get('beats') or []
    speaking = [beat for beat in beats if isinstance(beat, dict) and str(beat.get('dialogue') or '').strip()]
    lines = [line.strip() for line in (dialogue or '').splitlines() if line.strip()]
    if prompt and not visual and dialogue is None and speaking and all(str(b['dialogue']) in prompt for b in speaking):
        beats = [{key:b[key] for key in ('t','dialogue','speaker') if key in b} for b in speaking]
    elif prompt or visual or not speaking or (lines and len(lines) != len(speaking)):
        beats = None
    else:
        for beat, line in zip(speaking, lines or [''] * len(speaking)):
            beat['dialogue'] = line
            prefix = re.match(r'^([^：:\n]{1,12})[：:]\s*.+$', line)
            if prefix:
                beat['speaker'] = prefix[1].strip()
            else:
                beat.pop('speaker', None)
    _set_shot_directing_fields(shot, {'beats':beats})


def _set_writer_action(shot: dict, visual: str) -> None:
    cues = writer_cues(shot, shot.get('dialogue_text') or '')
    raw = visual if any(cue in visual for cue in cues) else ' '.join([visual, *cues])
    shot['custom_prompt_override'] = False
    _set_shot_directing_fields(shot, {'raw_prompt': raw})


def _set_shot_dialogue(shot: dict[str, Any], dialogue: str, *, writer: bool = False,
                       before: dict | None = None) -> None:
    old = str(shot.get("dialogue_text") or "")
    shot["dialogue_text"] = dialogue
    spec = shot.get("shot_spec") or {}
    if not old or spec.get("dialogue_goal") in (None, '', old):
        spec["dialogue_goal"] = dialogue
    if old == dialogue and not (writer and before and before.get('dialogue_mode') != shot.get('dialogue_mode')):
        return
    raw = spec.get('raw_prompt') or shot.get('raw_prompt')
    if raw and dialogue:
        spec['dialogue_patched'] = True
    if writer or 'dialogue_refs' in shot or 'confirmed_dialogue' in shot:
        source = shot.get('prompt') if shot.get('custom_prompt_override') else raw
        if source:
            from .confirmed_dialogue import rewrite_dialogue
            updated = rewrite_dialogue(shot, source, old, dialogue, before=before)
            if shot.get('custom_prompt_override'):
                shot['prompt'] = updated
            else:
                _set_shot_directing_fields(shot, {'raw_prompt':updated})
            for name in ('motion_and_camera', 'visual_action_override'):
                if spec.get(name) == source:spec[name] = updated
            if shot.get('visual_summary') == source:shot['visual_summary'] = updated
            return
    if not old:
        return
    if raw and not shot.get('custom_prompt_override'):
        _set_shot_directing_fields(shot, {'raw_prompt':replace_dialogue_cues(raw, old, dialogue, sound_only=False)})
    for key in ("voice_direction", "prompt"):
        if key == "prompt" and not shot.get("custom_prompt_override"):
            continue
        if shot.get(key):
            shot[key] = replace_dialogue_cues(shot[key], old, dialogue, sound_only=(key == "voice_direction"))


_SHOT_OPTIONS = ("native_bgm", "native_subtitles", "requires_source_video")


def _set_shot_options(shot: dict[str, Any], values: dict[str, Any]) -> None:
    for key in _SHOT_OPTIONS:
        if key not in values:
            continue
        value = values[key]
        if value is None:
            shot.pop(key, None)
        elif isinstance(value, bool):
            shot[key] = value
        else:
            raise ValueError(f"{key} 请使用 true、false 或 null")
    if "continue_from_shot" in values:
        cfs = values["continue_from_shot"]
        if cfs is None or not str(cfs).strip():
            shot.pop("continue_from_shot", None)
        else:
            shot["continue_from_shot"] = str(cfs).strip()


def _set_shot_directing_fields(shot: dict[str, Any], values: dict[str, Any]) -> bool:
    """Apply optional structured directing fields (blocking / beats) onto shot and shot_spec. Returns True if mutated."""
    mutated = False
    if "blocking" in values:
        blk = values["blocking"]
        if blk is None or (isinstance(blk, (str, dict, list)) and not blk):
            shot.pop("blocking", None)
            if isinstance(shot.get("shot_spec"), dict):
                shot["shot_spec"].pop("blocking", None)
        else:
            shot["blocking"] = blk
            if isinstance(shot.get("shot_spec"), dict):
                shot["shot_spec"]["blocking"] = blk
        mutated = True
    if "beats" in values:
        bts = values["beats"]
        if bts is None or (isinstance(bts, list) and not bts):
            shot.pop("beats", None)
            if isinstance(shot.get("shot_spec"), dict):
                shot["shot_spec"].pop("beats", None)
        elif isinstance(bts, list):
            shot["beats"] = list(bts)
            if isinstance(shot.get("shot_spec"), dict):
                shot["shot_spec"]["beats"] = list(bts)
        mutated = True
    if 'raw_prompt' in values:
        from shared.runtime_config import value
        raw = values['raw_prompt']
        if raw is not None and (not isinstance(raw, str) or len(raw.encode()) > value('SCRIPT_WRITER_FIELD_BYTES')):
            raise ValueError('分镜原文类型无效或超过字节上限')
        raw = (raw or '').strip()
        for target in (shot, shot.get('shot_spec')):
            if not isinstance(target, dict):continue
            if raw:target['raw_prompt'] = raw
            else:target.pop('raw_prompt', None)
        if not raw:shot.pop('raw_prompt_binding', None)
        mutated = True
    return mutated


def _set_voice_direction(shot: dict[str, Any], values: dict[str, Any]) -> None:
    if "voice_direction" not in values and "audio_prompt" not in values:
        return
    new = str(values.get("voice_direction", values.get("audio_prompt")) or "").strip()
    old = str(shot.pop("voice_direction", "") or "").strip()
    if old and old != new and shot.get("custom_prompt_override"):
        shot["prompt"] = shot["prompt"].replace(old, new)
    if new:
        shot["voice_direction"] = new
    if isinstance(shot.get('shot_spec'), dict):
        shot['shot_spec']['voice_direction_patched'] = True


def _edit_script_dialogue(state: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    # Only copy dialogue by shot ID. Ignore changes to routes, timing and references.
    shots = {sh["shot_id"]: sh for sh in state["video_shots"]}
    original = {r["shot_id"]: r["dialogue"] for r in (state.get("script_doc") or {}).get("shots_outline", [])}
    subtitle_updates = {}
    for row in rows:
        if "dialogue" not in row:
            continue
        sid = row.get("shot_id")
        if sid not in shots:
            raise ValueError(f"未知剧本镜头 {sid}，请使用当前分镜的 shot_id")
        dialogue = row["dialogue"]
        if dialogue == original.get(sid):
            continue
        shot = shots[sid]
        if shot.get('shot_state') != 'generate':
            raise ValueError('复用或跳过的镜头不能只改台词；请先在对话中调整该镜头的拍摄方式')
        previous = original.get(sid, '')
        writer = writer_shot(state, sid)
        if writer:
            old_lines = writer_lines(shot, previous)
            lines = writer_lines(shot, dialogue)
            remaining = list(dict.fromkeys(line['speaker'] for line in lines))
            if set(remaining) - set(shot.get('speakers') or []):
                raise ValueError('更换说话人请先修改分镜与声音绑定')
        else:
            speakers = list(shot.get('speakers') or _extract_dialogue_speaker_prefixes(previous))
            requested = _extract_dialogue_speaker_prefixes(dialogue)
            if (requested and set(requested) != set(speakers)) or (dialogue.strip() and not requested and len(speakers) > 1):
                raise ValueError('台词编辑不能含糊改变说话人与声音绑定，请在对话中明确调整角色与演绎')
            lines = []
            for line in dialogue.splitlines():
                if not line.strip():continue
                match = re.match(r'^\s*([^：:\n]+)[：:]\s*(.*)$', line)
                speaker = match.group(1).strip() if match and match.group(1).strip() in speakers else ''
                lines.append({'speaker': speaker or (speakers[0] if len(speakers) == 1 else ''),
                              'text': match.group(2) if speaker else line})
            # Manual director prose must not retain contradictory old dialogue.
            # When the old copy is not identifiable, leave the plan untouched and
            # ask for an explicit rewrite through the existing script tool.
            if not shot.get('shot_spec') or shot.get('custom_prompt_override'):
                prompt = shot.get('prompt') or ''
                if not previous or previous not in prompt:
                    raise ValueError('该镜头的独立演绎提示词无法直接替换台词，请在对话中同步修改台词与演绎')
                shot['prompt'] = prompt.replace(previous, dialogue)
        if previous and previous in str(shot.get('voice_direction') or ''):
            shot['voice_direction'] = shot['voice_direction'].replace(previous, dialogue)
        _set_shot_dialogue(shot, dialogue, writer=writer)
        if writer:
            removed = set(shot.get('speakers') or []) - set(remaining)
            if removed and not shot.get('explicit_ref_audios'):
                shot['ref_audios'] = [ref for ref in shot.get('ref_audios') or []
                                      if ref.get('canonical_name') not in removed]
            shot['speakers'] = remaining
            _repair_beats(shot, {}, '', dialogue)
        shot['dialogue_lines'] = lines
        if isinstance(shot.get('shot_spec'), dict):
            shot['shot_spec']['dialogue_lines'] = lines
        shot.pop('dialogue_timing', None)
        current = [cue.get("text") for cue in state.get("subtitles") or [] if cue.get("shot_id") == sid]
        previous_text = [cue["text"] for cue in _build_shot_subtitle_entries(sid, previous, 0, 60000)]
        if writer:
            previous_text = [line['text'] for line in old_lines]
        if (not writer and current == [previous] and previous_text != current and len(lines) == 1
                and len(_build_shot_subtitle_entries(sid, lines, 0, 60000)) == 1):
            # Older workspaces store one labelled subtitle with the original timing.
            next(cue for cue in state['subtitles'] if cue.get('shot_id') == sid)['text'] = dialogue
        elif not current or current == [previous] or current == previous_text:
            subtitle_updates[sid] = lines
        if shot.get("shot_spec") and not shot.get("custom_prompt_override"):
            recompile_shot(shot, state)
        if shot.get('status') == 'completed' or shot.get('takes'):
            shot['status'] = 'pending_repair'
            shot['needs_regen'] = True
            shot['stale_reason'] = '剧本台词已修改，原成品保留为历史版本，需确认后重拍或明确选择旧版'


    if subtitle_updates:
        _sync_shot_subtitles(state, subtitle_updates)


def _sync_shot_subtitles(state, updates, *, previous_windows=None):
    """Preserve all untouched cues and move them by the shot time offset."""
    windows = _shot_windows(state)
    grouped = {}
    for cue in state.get('subtitles') or []:
        grouped.setdefault(cue.get('shot_id'), []).append(cue)
    result = []
    for shot in state['video_shots']:
        sid = shot['shot_id']
        if sid not in windows and sid not in (previous_windows or {}):
            _extend_subtitles(result, grouped.get(sid, []))
            continue
        start, end = windows[sid] if sid in windows else (0, round(1000 * float(shot["duration_sec"])))
        if sid in updates:
            beats = shot.get('beats') or (shot.get('shot_spec') or {}).get('beats')
            pad = min(250, (end - start) // 4)
            _extend_subtitles(result, _build_shot_subtitle_entries(sid, updates[sid], start + pad, end - pad, beats))
            continue
        old = (previous_windows or {}).get(sid)
        group = grouped.get(sid, [])
        if previous_windows is not None and not old and group:
            old = (0, end - start)
        _extend_subtitles(result, _move_subtitles(group, old, (start, end)) if old else group)
    _extend_subtitles(result, grouped.get(None, []))
    state['subtitles'] = result


def _shot_windows(state: dict[str, Any]) -> dict[str, tuple[int, int]]:
    windows = {}
    cursor = 0
    for shot in state["video_shots"]:
        if shot["shot_state"] != "skip":
            end = cursor + round(1000 * float(shot["duration_sec"]))
            windows[shot["shot_id"]] = (cursor, end)
            cursor = end
    return windows


def _sync_edited_durations(state: dict[str, Any], before: dict[str, tuple[int, int]],
                           previous_subs: list[dict[str, Any]]) -> None:
    after = _shot_windows(state)
    if before == after:
        return
    shots = {sh["shot_id"]: sh for sh in state["video_shots"]}
    for index, row in enumerate(state.get("script_output") or []):
        sid = row.get("shot_id") or row.get("beat_id") or row.get("scene_id")
        if not sid and index < len(shots):  # Legacy free_create scripts omitted shot_id.
            sid = state["video_shots"][index]["shot_id"]
            row["shot_id"] = sid
        if sid in shots:
            row["duration_sec"] = shots[sid]["duration_sec"]
    for row in (state.get("post_assembly") or {}).get("video_sequence") or []:
        sid = row.get("shot_id")
        if sid in after:
            row["target_duration_ms"] = after[sid][1] - after[sid][0]
    # Newly rebuilt cues already use the edited timeline.
    previous_ids = {id(cue) for cue in previous_subs}
    groups = {}
    for cue in state.get("subtitles") or []:
        sid = cue.get("shot_id")
        if id(cue) in previous_ids and sid in before and sid in after:
            groups.setdefault(sid, []).append(cue)
    for sid, group in groups.items():
        for cue, moved in zip(group, _move_subtitles(group, before[sid], after[sid])):
            cue.update(moved)


def _move_subtitles(group, old, new):
    """Retain authored offsets, gaps and the default edge padding after timeline edits."""
    start, end = new
    duration = old[1] - old[0]
    if not group or duration <= 0:
        return group
    timed = [cue for cue in group if cue.get("start_ms") is not None and cue.get("end_ms") is not None]
    origin = _subtitle_origin(timed, old[0], duration)
    if origin is None:
        origin = old[0]
    result = []
    for cue in group:
        moved = dict(cue)
        if (cue.get("start_ms"), cue.get("end_ms")) == (origin + 250, origin + duration - 250) and end - start > 500:
            moved.update(start_ms=start + 250, end_ms=end - 250)
        else:
            for key in ("start_ms", "end_ms"):
                if cue.get(key) is not None:
                    offset = max(0, min(duration, int(cue[key]) - origin))
                    moved[key] = start + round(offset * (end - start) / duration)
        result.append(moved)
    return result


def _refresh_shot_timing(state: dict[str, Any]) -> None:
    """Check authored durations and regenerate dialogue advice from the current shots."""
    timing_policy = {}
    blueprint_id = state.get("blueprint_id")
    if blueprint_id and blueprint_id != "free_create":
        try:
            timing_policy = (load_blueprint(blueprint_id).get("adaptability") or {}).get("dialogue_timing_policy") or {}
        except FileNotFoundError:
            pass  # Blended plans and historical runs need no blueprint to estimate speech.

    policy = None
    warnings = []
    for shot in state.get("video_shots", []):
        if shot.get("shot_state") != "generate":
            shot.pop("dialogue_timing", None)
            continue
        routes = shot.get("adapter_routes") or {}
        primary = routes.get("primary") or {}
        duration = float(shot.get("duration_sec") or 0)
        if primary and "duration_mode" not in primary and shot.get("dialogue_text"):
            # Recover duration capabilities for persisted plans created before they were stored.
            policy = policy or load_adapter_policy(state.get('generation_settings'))
            refreshed = _resolve_video_routes(
                policy, shot.get("generation_mode") or "定妆图生视频",
                state.get("effective_safety_risk_tier", "standard"), duration,
                state.get("resolution", DEFAULT_VIDEO_RESOLUTION), state.get("aspect_ratio", "16:9"),
                state.get("sound_mode", "纯音乐后期贴回"),
            )
            for tier, route in routes.items():
                current = refreshed.get(tier) or {}
                if current.get("model") == route.get("model"):
                    route["duration_mode"] = current.get("duration_mode")
        bounds = _duration_bounds(primary.get("duration_mode") or "")
        if shot.get("duration_explicit") and bounds and not bounds[0] <= duration <= bounds[1]:
            raise ValueError(
                f"镜头 {shot['shot_id']} 要求 {duration:g} 秒，本次生成支持 {bounds[0]}～{bounds[1]} 秒。"
                "请调整镜长或拆镜。"
            )
        if not shot.get("dialogue_text"):
            shot.pop("dialogue_timing", None)
            continue
        cfg = dict(timing_policy)
        if bounds:
            cfg["min_shot_duration_sec"], cfg["max_shot_duration_sec"] = bounds
        timing = estimate_dialogue_timing(shot["dialogue_text"], duration, cfg)
        shot["dialogue_timing"] = timing
        if timing["warning"]:
            warnings.append({"shot_id": shot["shot_id"], **timing})
    if warnings:
        state["dialogue_timing_warnings"] = warnings
    else:
        state.pop("dialogue_timing_warnings", None)


def _infer_research_visual_domain(rec: dict[str, Any] | None) -> str:
    """Resolve a research_img's visual domain from persisted retrieval metadata (zero character-name hardcoding)."""
    if not isinstance(rec, dict):
        return ""
    vdom = str(rec.get("visual_domain") or "").strip()
    if vdom and vdom != "混合风格":
        return vdom
    sh = str(rec.get("style_hint") or "").strip().lower()
    tt = str(rec.get("task_type") or "").strip().lower()
    sk = str(rec.get("source_kind") or "").strip().lower()
    if sh == "photo" or tt == "real_photo":
        return "写实真人"
    if sh in ("anime", "illustration", "concept_art"):
        return "二维动漫"
    if tt == "character_art" and sh != "photo" and sk != "bilibili_cover":
        return "二维动漫"
    if sk in ("bwiki_art", "bilibili_opus_art"):
        return "二维动漫"
    return ""


_CONCRETE_VISUAL_DOMAINS = {"写实真人", "二维动漫", "二维绘本", "三维卡通"}


_NEGATED_STYLE_CLAUSE_RE = re.compile(
    r"(?:禁止|不要用?|别用?|不用|勿用|杜绝|不混入|不采用|排除|避免|严禁|而非|而不是|非(?!凡|常))[^，,。；;、\n]*"
)
_STYLE_TRANSITION_TOKEN = re.compile(
    r"(?P<start>[从由把将])|(?P<end>改为|转为|换成|切换为|替换为|改成|变成)|[，,。；;\n]"
)
_MIXED_STYLE_CUE_RE = re.compile(
    r"(?:破次元|混搭|混合画风|混合风格|各自原画风|保留原画风|跨次元)"
)


def _extract_positive_style_text(text: str) -> tuple[str, bool]:
    """Strip negated clauses and transition sources; return (positive_text, is_mixed)."""
    raw = re.sub(r"二次元(?:动漫)?", "二维动漫", str(text or "").strip().casefold())
    if not raw:
        return "", False
    # One pass even for an incomplete instruction with many prefixes.
    parts = []
    cursor = 0
    start = None
    for token in _STYLE_TRANSITION_TOKEN.finditer(raw):
        if token.lastgroup == "start":
            if start is None:
                start = token.start()
        else:
            if token.lastgroup == "end" and start is not None:
                parts.extend((raw[cursor:start], " "))
                cursor = token.end()
            start = None
    parts.append(raw[cursor:])
    cleaned = "".join(parts)
    cleaned = _NEGATED_STYLE_CLAUSE_RE.sub("", cleaned).strip()
    if _MIXED_STYLE_CUE_RE.search(cleaned):
        return "", True
    return cleaned, False


def _resolve_run_target_visual_domain(state: dict[str, Any]) -> tuple[str, str]:
    """Return (target_visual_domain, target_style_display_name) for cross-style character checks."""
    wa = state.get("world_anchor") or {}
    wad = state.get("world_adaptation") or {}
    t_dom = str(wa.get("target_visual_domain") or "").strip()
    t_name = str(wad.get("target_style_name") or wa.get("base_visual_style") or t_dom).strip()
    if not t_dom and t_name:
        positive, is_mixed = _extract_positive_style_text(t_name)
        if positive and not is_mixed:
            styles_map = load_style_presets()
            matched_domains = {dom for dom in _CONCRETE_VISUAL_DOMAINS if dom in positive}
            for sid, st_obj in styles_map.items():
                dom = str(st_obj.get("visual_domain") or "").strip()
                if dom not in _CONCRETE_VISUAL_DOMAINS:
                    continue
                st_name = str(st_obj.get("name") or "").strip().casefold()
                if (sid and sid.casefold() in positive) or (st_name and st_name in positive):
                    matched_domains.add(dom)
            if len(matched_domains) == 1:
                t_dom = next(iter(matched_domains))
    if not t_dom or t_dom == "混合风格":
        return "", t_name
    return t_dom, t_name or t_dom


def _parse_strict_bool(val: Any, field_name: str, default: bool = False) -> bool:
    """Parse strict boolean flags without letting non-empty strings like 'false' evaluate to True."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes"):
            return True
        if low in ("false", "0", "no", ""):
            return False
    raise ValueError(f"参数 '{field_name}' 必须是布尔值 (true/false)")


def _ref_research_pack_id(ref: dict[str, Any]) -> str:
    """Resolve canonical `research_<id>` key for any raw (non-design) research_img reference."""
    if not isinstance(ref, dict) or ref.get("stage_ref"):
        return ""
    pid = str(ref.get("pack_id") or "").strip()
    if pid.startswith("research_"):
        return pid
    rid = str(ref.get("research_image_id") or "").strip()
    if rid:
        return f"research_{rid}"
    tok = str(ref.get("ref_token") or "").strip()
    if tok.startswith("research_img:"):
        bare = tok.removeprefix("research_img:").strip()
        if bare:
            return f"research_{bare}"
    return ""


def _is_non_character_research_ref(ref: dict[str, Any], bound_by_pid: dict[str, dict[str, Any]]) -> bool:
    """Return True only when a direct research_img ref is explicitly tagged as a non-character asset (scene/prop/style)."""
    r_pid = _ref_research_pack_id(ref)
    if r_pid and r_pid in bound_by_pid:
        return False
    if str(ref.get("source_kind") or "").strip() == "bilibili_cover":
        return False
    ttype = str(ref.get("task_type") or "").strip().lower()
    if ttype == "character_art":
        return False
    lrole = str(ref.get("layer_role") or "").strip().lower()
    if lrole in ("scene", "style", "prop"):
        return True
    if ttype in ("scene_env", "prop_weapon", "style_ref"):
        return True
    role_tag = str(ref.get("role_tag") or "").strip()
    return any(k in role_tag for k in ("场景", "空镜", "道具", "画风"))


def _probe_local_image_dimensions(local_path: str) -> tuple[int, int]:
    """Read (width, height) from image file header without external dependencies."""
    p = Path(local_path) if local_path else None
    if not p or not _is_allowed_local_ref_path(p) or not p.is_file():
        return (0, 0)
    try:
        from .media_crawler import parse_image_dimensions

        with p.open("rb") as fh:
            head = fh.read(65536)
        w, h = parse_image_dimensions(head)
        if w > 0 and h > 0:
            return (int(w), int(h))
    except (OSError, ValueError):
        pass
    return (0, 0)


def _match_style_id(styles: dict[str, Any], *hints: str) -> str:
    """Prefer an unambiguous positive preset/domain match; leave mixed/negated/custom styles open."""
    for hint in hints:
        text, is_mixed = _extract_positive_style_text(hint)
        if is_mixed:
            return ""
        if not text:
            continue
        matched_domains = {
            style.get("visual_domain")
            for sid, style in styles.items()
            if style.get("visual_domain") in _CONCRETE_VISUAL_DOMAINS
            and (
                sid.casefold() in text
                or (style.get("name") and style["name"].casefold() in text)
                or style["visual_domain"] in text
            )
        }
        if len(matched_domains) >= 2:
            return ""
        for sid, style in styles.items():
            if sid.casefold() in text or (style.get("name") and style["name"].casefold() in text):
                return sid
        for sid, style in styles.items():
            domain = style.get("visual_domain")
            if domain in _CONCRETE_VISUAL_DOMAINS and domain in text:
                return sid
    return ""


def _rename_bound_character_in_state(
    state: dict[str, Any],
    bc: dict[str, Any],
    old_name: str,
    new_name: str,
) -> None:
    """Propagate a character rename across bound_characters, shot_spec, refs, speakers, dialogue, beats, voice_direction, and subtitles."""
    pid = str(bc.get("pack_id") or "").strip()
    if not old_name or not new_name or old_name == new_name:
        return

    def _rewrite_auto_desc(raw: Any) -> str:
        s = str(raw or "")
        if not s or old_name not in s:
            return s
        for tmpl_old, tmpl_new in (
            (f"参考图 {old_name} ", f"参考图 {new_name} "),
            (f"参考图 {old_name}的", f"参考图 {new_name}的"),
            (f"参考图{old_name}的", f"参考图{new_name}的"),
            (f"{old_name}外部参考图", f"{new_name}外部参考图"),
            (f"外部参考角色 {old_name}", f"外部参考角色 {new_name}"),
        ):
            s = s.replace(tmpl_old, tmpl_new)
        return s

    speaker_prefix_pat = re.compile(
        rf"(^|\n|(?:台词|对白|旁白|说话人)\s*[：:]\s*|[/／]\s*|[（(；;，,、]\s*)(\s*){re.escape(old_name)}(\s*[：:])"
    )
    is_ascii_word = bool(re.fullmatch(r"[A-Za-z0-9_]+", old_name))
    if is_ascii_word:
        voice_mention_pat = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(old_name)}(?![A-Za-z0-9_])")
    elif len(old_name) >= 2:
        voice_mention_pat = re.compile(re.escape(old_name))
    else:
        voice_mention_pat = re.compile(
            rf"(^|[\n（(；;，,、/／：:\s]){re.escape(old_name)}(?=[：:）)声语音腔调的用以为，,；;。\s]|$)"
        )

    def _rewrite_speaker_prefix(raw: Any) -> str:
        s = str(raw or "")
        if not s or old_name not in s:
            return s
        return speaker_prefix_pat.sub(lambda m: f"{m.group(1)}{m.group(2)}{new_name}{m.group(3)}", s)

    def _rewrite_voice_direction(raw: Any) -> str:
        # Match the original once. The new display name may itself contain
        # the old name, e.g. 小风 -> 新小风.
        s = str(raw or "")
        if not s or old_name not in s:
            return s
        if is_ascii_word or len(old_name) >= 2:
            return voice_mention_pat.sub(lambda _m: new_name, s)
        return voice_mention_pat.sub(lambda m: f"{m.group(1)}{new_name}", s)

    bc["canonical_name"] = new_name
    if isinstance(bc.get("aliases"), list):
        bc["aliases"] = [new_name if str(a).strip() == old_name else a for a in bc["aliases"]]
    if bc.get("appearance_features"):
        bc["appearance_features"] = _rewrite_auto_desc(bc["appearance_features"])
    if bc.get("selected_view_desc"):
        bc["selected_view_desc"] = _rewrite_auto_desc(bc["selected_view_desc"])
    if bc.get("persona_summary"):
        bc["persona_summary"] = _rewrite_auto_desc(bc["persona_summary"])

    for entries in (state.get("storyboard_slot_bindings") or {}).values():
        for entry in entries:
            if entry.get("pack_id") == pid:
                entry["name"] = new_name
                if entry.get("features"):
                    entry["features"] = _rewrite_auto_desc(entry["features"])

    for sh_nm in state.get("video_shots", []):
        sp_nm = sh_nm.get("shot_spec")
        if isinstance(sp_nm, dict):
            for entries_nm in (sp_nm.get("slot_bindings") or {}).values():
                for e_nm in entries_nm or []:
                    if e_nm.get("pack_id") == pid or e_nm.get("name") == old_name:
                        e_nm["name"] = new_name
                        if e_nm.get("features"):
                            e_nm["features"] = _rewrite_auto_desc(e_nm["features"])
            if sp_nm.get("dialogue_goal"):
                sp_nm["dialogue_goal"] = _rewrite_speaker_prefix(sp_nm["dialogue_goal"])
            if sp_nm.get("voice_direction"):
                sp_nm["voice_direction"] = _rewrite_voice_direction(sp_nm["voice_direction"])
            for beat in sp_nm.get("beats") or []:
                if isinstance(beat, dict):
                    if str(beat.get("speaker") or "").strip() in (old_name, pid):
                        beat["speaker"] = new_name
                    if beat.get("dialogue"):
                        beat["dialogue"] = _rewrite_speaker_prefix(beat["dialogue"])
        for aud_nm in sh_nm.get("ref_audios", []):
            if aud_nm.get("pack_id") == pid or aud_nm.get("canonical_name") == old_name:
                aud_nm["canonical_name"] = new_name
        if sh_nm.get("speakers"):
            sh_nm["speakers"] = [
                new_name if str(sp_x).strip() in (old_name, pid) else sp_x
                for sp_x in sh_nm["speakers"]
            ]
        if sh_nm.get("dialogue_text"):
            sh_nm["dialogue_text"] = _rewrite_speaker_prefix(sh_nm["dialogue_text"])
        if sh_nm.get("voice_direction"):
            sh_nm["voice_direction"] = _rewrite_voice_direction(sh_nm["voice_direction"])
        for beat in sh_nm.get("beats") or []:
            if isinstance(beat, dict):
                if str(beat.get("speaker") or "").strip() in (old_name, pid):
                    beat["speaker"] = new_name
                if beat.get("dialogue"):
                    beat["dialogue"] = _rewrite_speaker_prefix(beat["dialogue"])
        for r_nm in [*(sh_nm.get("ref_images") or []), *(sh_nm.get("superseded_ref_images") or [])]:
            matches_ref = (
                r_nm.get("pack_id") == pid
                or (pid.startswith("research_") and _ref_research_pack_id(r_nm) == pid)
            )
            if matches_ref:
                if r_nm.get("owner_name") == old_name:
                    r_nm["owner_name"] = new_name
                if r_nm.get("label") == old_name:
                    r_nm["label"] = new_name
                if r_nm.get("character_name") == old_name:
                    r_nm["character_name"] = new_name
                if r_nm.get("desc"):
                    r_nm["desc"] = _rewrite_auto_desc(r_nm["desc"])
        if sh_nm.get("custom_prompt_override") and sh_nm.get("prompt"):
            sh_nm["prompt"] = _rewrite_speaker_prefix(sh_nm["prompt"])

    for sub in state.get("subtitles") or []:
        if isinstance(sub, dict) and sub.get("text"):
            sub["text"] = _rewrite_speaker_prefix(sub["text"])


def character_requirements(state: dict[str, Any]) -> dict[str, Any]:
    """Compute current per-shot adaptation needs without editing or persisting a plan."""
    shots = state.get("video_shots") or []
    bound_by_pid = {str(bc["pack_id"]): bc for bc in state.get("bound_characters") or [] if bc.get("pack_id")}
    style_frame_tokens = [f"frame:{sf['frame_id']}" for sf in state.get("style_frames") or [] if sf.get("frame_id")]
    cross_style_character_warnings: list[str] = []
    cross_style_unadapted_characters: list[dict[str, Any]] = []
    research_character_redraw_warnings: list[str] = []
    research_character_redraw_targets: list[dict[str, Any]] = []
    wad_obj = state.get("world_adaptation") or {}
    keep_orig_char_style = _parse_strict_bool(wad_obj.get("keep_original_character_style"),"keep_original_character_style")
    allow_raw_research = _parse_strict_bool(wad_obj.get("allow_raw_research_characters"),"allow_raw_research_characters")
    enforce_cross_style = (
        state.get("blueprint_id") == "free_create"
        or str(wad_obj.get("style_mode") or "") == "cross_style_full"
    )
    designs_by_id = {
        str(d.get("design_id") or ""): d
        for d in (state.get("design_image_stage") or [])
        if isinstance(d, dict) and d.get("design_id")
    }

    def _shot_replaced_pack_ids(sh: dict[str, Any]) -> set[str]:
        # Trust ONLY designs currently bound on sh["ref_images"] (never stale bind_to_shots entries).
        out: set[str] = set()
        for r in sh.get("ref_images") or []:
            sr = str(r.get("stage_ref") or "")
            if sr.startswith("design:") and sr[7:] in designs_by_id and designs_by_id[sr[7:]].get("enabled") is not False:
                d_obj = designs_by_id.get(sr.removeprefix("design:")) or {}
                rep1 = r.get("replaces_pack_id") or d_obj.get("replaces_pack_id")
                if rep1:
                    out.add(str(rep1))
                for rp in (r.get("replaces_pack_ids") or d_obj.get("replaces_pack_ids") or []):
                    if rp:
                        out.add(str(rp))
        return out

    shot_replaced_map = {
        str(s.get("shot_id") or ""): _shot_replaced_pack_ids(s)
        for s in shots
        if s.get("shot_state") == "generate"
    }

    def _ref_matches_pack_id(r: dict[str, Any], pid: str) -> bool:
        if r.get("stage_ref"):
            return False
        if str(r.get("pack_id") or "").strip() == pid:
            return True
        if pid.startswith("research_") and _ref_research_pack_id(r) == pid:
            return True
        return False

    target_vdom, target_style_label = _resolve_run_target_visual_domain(state)
    frame_hint = style_frame_tokens[0] if style_frame_tokens else ""

    # Collect active unreplaced research character refs across ALL generate shots (both bound_characters and direct refs)
    research_by_pid: dict[str, dict[str, Any]] = {}
    for s in shots:
        if s.get("shot_state") != "generate":
            continue
        sid = str(s.get("shot_id") or "")
        replaced_for_shot = shot_replaced_map.get(sid, set())
        for r in s.get("ref_images") or []:
            r_pid = _ref_research_pack_id(r)
            if not r_pid or r_pid in replaced_for_shot:
                continue
            if _is_non_character_research_ref(r, bound_by_pid):
                continue
            bc = bound_by_pid.get(r_pid)
            entry = research_by_pid.setdefault(
                r_pid,
                {"bc": bc, "shot_ids": [], "refs": []},
            )
            if sid not in entry["shot_ids"]:
                entry["shot_ids"].append(sid)
            entry["refs"].append(r)

    if enforce_cross_style and target_vdom and not keep_orig_char_style:
        checked_cross_pids: set[str] = set()
        for bc in state.get("bound_characters") or []:
            pid = str(bc.get("pack_id") or "").strip()
            if not pid or not bc.get("has_ready_media"):
                continue
            checked_cross_pids.add(pid)
            c_dom = str(bc.get("visual_domain") or "").strip()
            if not c_dom or c_dom == "混合风格" or c_dom == target_vdom:
                continue
            raw_shots = [
                s["shot_id"]
                for s in shots
                if s.get("shot_state") == "generate"
                and pid not in shot_replaced_map.get(str(s.get("shot_id") or ""), set())
                and any(_ref_matches_pack_id(r, pid) for r in (s.get("ref_images") or []))
            ]
            if not raw_shots:
                continue
            cname = str(bc.get("canonical_name") or pid)
            src_tok = (
                f"research_img:{pid.removeprefix('research_')}"
                if pid.startswith("research_")
                else f"char:{pid}"
            )
            cross_style_unadapted_characters.append(
                {
                    "pack_id": pid,
                    "canonical_name": cname,
                    "source_visual_domain": c_dom,
                    "target_visual_domain": target_vdom,
                    "target_style_name": target_style_label,
                    "source_ref_token": src_tok,
                    "shot_ids": raw_shots,
                }
            )
            sf_part = f", style_frame_refs=['{frame_hint}']" if frame_hint else ""
            src_list = f"['{src_tok}', '{frame_hint}']" if frame_hint else f"['{src_tok}']"
            research_mix_note = (
                "（注意：破次元仅豁免跨画风转绘，多外部角色同框或需去杂底/改造型时仍须用 add_ref_image 走图生图定妆）"
                if pid.startswith("research_")
                else ""
            )
            cross_style_character_warnings.append(
                f"角色「{cname}」当前参考图画风为「{c_dom}」，与本片目标画风「{target_style_label}（{target_vdom}）」不一致且在镜头 {', '.join(raw_shots)} 尚未绑定跨画风人物定妆资产。"
                f"请先调用 plan_patch(stage='world_adapt', payload={{target_style_name:'{target_style_label}', stylize_characters:true{sf_part}}}) "
                f"或 add_ref_image(replaces_pack_id='{pid}', source_refs={src_list}, bind_to_shots={raw_shots!r}) 生成目标画风人物定妆图（图生图锁脸）；"
                f"仅当用户明确要求破次元混搭时才调用 world_adapt(keep_original_character_style=true) 保留原画风{research_mix_note}。"
            )
        # Also check direct (unbound) character research_img refs on shots for cross-style mismatch!
        for r_pid, entry in research_by_pid.items():
            if r_pid in checked_cross_pids:
                continue
            r0 = entry["refs"][0] if entry["refs"] else {}
            c_dom = str(r0.get("visual_domain") or _infer_research_visual_domain(r0) or "").strip()
            if not c_dom or c_dom == "混合风格" or c_dom == target_vdom:
                continue
            raw_shots = list(entry["shot_ids"])
            if not raw_shots:
                continue
            cname = str(r0.get("label") or r0.get("owner_name") or r_pid)
            src_tok = f"research_img:{r_pid.removeprefix('research_')}"
            cross_style_unadapted_characters.append(
                {
                    "pack_id": r_pid,
                    "canonical_name": cname,
                    "source_visual_domain": c_dom,
                    "target_visual_domain": target_vdom,
                    "target_style_name": target_style_label,
                    "source_ref_token": src_tok,
                    "shot_ids": raw_shots,
                }
            )
            sf_part = f", style_frame_refs=['{frame_hint}']" if frame_hint else ""
            src_list = f"['{src_tok}', '{frame_hint}']" if frame_hint else f"['{src_tok}']"
            cross_style_character_warnings.append(
                f"直接引用的外部角色「{cname}」（{src_tok}）画风为「{c_dom}」，与本片目标画风「{target_style_label}（{target_vdom}）」不一致且在镜头 {', '.join(raw_shots)} 尚未绑定跨画风人物定妆资产。"
                f"请先调用 add_ref_image(replaces_pack_id='{r_pid}', source_refs={src_list}, bind_to_shots={raw_shots!r}) 生成目标画风人物定妆图（图生图锁脸）；"
                "仅当用户明确要求破次元混搭时才调用 world_adapt(keep_original_character_style=true) 保留原画风（注意：破次元仅豁免跨画风转绘，多外部角色同框或需去杂底/改造型时仍须用 add_ref_image 走图生图定妆）。"
            )

    # Web-searched character reference images default to img2img character design ("定妆"),
    # preventing mixed-style fanart, watermarks, busy backgrounds, video covers, or low-res
    # padded inputs from going straight into video generation unless verified clean or opted out.
    cross_style_shot_pairs = {
        (str(x.get("pack_id") or ""), sid)
        for x in cross_style_unadapted_characters
        for sid in (x.get("shot_ids") or [])
    }

    total_active_research_chars = len(research_by_pid)
    if research_by_pid and not allow_raw_research:
        for pid, entry in research_by_pid.items():
            bc = entry["bc"] or {}
            raw_shots = [sid for sid in entry["shot_ids"] if (pid, sid) not in cross_style_shot_pairs]
            if not raw_shots:
                continue
            r0 = entry["refs"][0] if entry["refs"] else {}
            src_kind = str(bc.get("source_kind") or r0.get("source_kind") or "").strip()
            img_w = int(bc.get("selected_view_width") or r0.get("width") or 0)
            img_h = int(bc.get("selected_view_height") or r0.get("height") or 0)
            local_p = str(bc.get("selected_view_local") or r0.get("local_path") or "")
            if (img_w <= 0 or img_h <= 0) and local_p:
                img_w, img_h = _probe_local_image_dimensions(local_p)
            min_side = min(img_w, img_h) if (img_w > 0 and img_h > 0) else 0
            # Explicit direct_use_verified exempts a single non-cover, non-low-res image
            if (
                bc.get("direct_use_verified") is True
                and total_active_research_chars == 1
                and src_kind != "bilibili_cover"
                and (min_side == 0 or min_side >= 320)
            ):
                continue
            reasons: list[str] = []
            if src_kind == "bilibili_cover":
                reasons.append("来源为视频封面（易含旁人/大字/界面杂元素）")
            if min_side > 0 and min_side < 320:
                reasons.append(f"分辨率偏低（{img_w}×{img_h}，自动补边易带白边/糊脸）")
            if total_active_research_chars >= 2:
                reasons.append(f"同片含 {total_active_research_chars} 位网络检索外部角色，原图画风/线稿/光影易不统一")
            if not reasons:
                if src_kind == "bwiki_art" and min_side >= 512:
                    reasons.append(f"网络检索高清 Wiki 立绘（{img_w}×{img_h}）默认先图生图定妆；如已核验单人纯底无水印且画风一致，可传 direct_use_verified=true 或 allow_raw_research_characters=true 直用")
                else:
                    reasons.append("网络检索原图默认先图生图定妆，以去除复杂背景/水印并统一本片画风")
            cname = str(bc.get("canonical_name") or r0.get("label") or r0.get("owner_name") or pid)
            src_tok = f"research_img:{pid.removeprefix('research_')}" if pid.startswith("research_") else f"char:{pid}"
            eff_style_name = target_style_label or str((state.get("world_anchor") or {}).get("base_visual_style") or "").strip()
            research_character_redraw_targets.append(
                {
                    "pack_id": pid,
                    "canonical_name": cname,
                    "source_ref_token": src_tok,
                    "source_kind": src_kind or "web_image",
                    "width": img_w,
                    "height": img_h,
                    "reasons": reasons,
                    "shot_ids": raw_shots,
                }
            )
            sf_part = f", style_frame_refs=['{frame_hint}']" if frame_hint else ""
            style_part = f"target_style_name:'{eff_style_name}', " if eff_style_name else ""
            src_list = f"['{src_tok}', '{frame_hint}']" if frame_hint else f"['{src_tok}']"
            if keep_orig_char_style:
                research_character_redraw_warnings.append(
                    f"外部检索角色「{cname}」（{src_tok}）在镜头 {', '.join(raw_shots)} 尚未规划图生图定妆（原因：{'；'.join(reasons)}；保留原画风破次元仅豁免跨画风转绘，不豁免多外角画风统一、改造型与纯底清洗）。"
                    f"请先调用 add_ref_image(replaces_pack_id='{pid}', source_refs=['{src_tok}'], bind_to_shots={raw_shots!r}) 生成保留原画风的纯净棚拍底统一角色定妆图（多外角同框可先建母图再在派生图 source_refs 传入 ['{src_tok}', 'design:<母图id>'] 统一画风）；"
                    "仅当确认原图已高清无水印、单人纯底且画风造型均一致（或用户明确要求直用原图）时，才调用 world_adapt(allow_raw_research_characters=true) 直接使用。"
                )
            else:
                research_character_redraw_warnings.append(
                    f"外部检索角色「{cname}」（{src_tok}）在镜头 {', '.join(raw_shots)} 尚未规划图生图定妆（原因：{'；'.join(reasons)}）。"
                    f"请先调用 plan_patch(stage='world_adapt', payload={{{style_part}stylize_characters:true{sf_part}}}) "
                    f"或 add_ref_image(replaces_pack_id='{pid}', source_refs={src_list}, bind_to_shots={raw_shots!r}) 生成干净统一的定妆图；"
                    "仅当确认原图已高清无水印、单人纯底且画风一致（或用户明确要求保留原图）时，才调用 world_adapt(allow_raw_research_characters=true) 直接使用。"
                )
    return {
        "cross_style_character_warnings": cross_style_character_warnings,
        "cross_style_unadapted_characters": cross_style_unadapted_characters,
        "research_character_redraw_warnings": research_character_redraw_warnings,
        "research_character_redraw_targets": research_character_redraw_targets,
    }


def _recompute_summary(state: dict[str, Any]) -> dict[str, Any]:
    if state.get("blueprint_id") == "free_create":
        speaking = [sh for sh in state["video_shots"] if sh.get("shot_state") == "generate"
                    and (sh.get("shot_spec") or {}).get("audio_enabled")]
        if speaking:
            has_voice = any(_is_concrete_ref(a) and not a.get("inactive_for_shot")
                            for sh in speaking for a in sh.get("ref_audios", []))
            state["sound_mode"] = "用角色预装干声说新台词" if has_voice else "原生配音"
        elif state.get("sound_mode") == "原生配音":
            state["sound_mode"] = "纯音乐后期贴回"
    _sync_script(state, {})
    shots = state.get("video_shots", [])
    gen_cnt = sum(1 for s in shots if s["shot_state"] == "generate")
    reuse_cnt = sum(1 for s in shots if s["shot_state"] == "reuse_clean")
    skip_cnt = sum(1 for s in shots if s["shot_state"] == "skip")
    done_cnt = sum(1 for s in shots if s["shot_state"] == "generate" and s.get("status") == "completed")
    smoke_id = next((s["shot_id"] for s in shots if s.get("is_hero_smoke_shot") and s["shot_state"] == "generate"), None)
    if smoke_id is None:
        smoke_id = next((s["shot_id"] for s in shots if s["shot_state"] == "generate"), None)
    active_ms = sum(int(round(float(s["duration_sec"]) * 1000)) for s in shots if s["shot_state"] != "skip")
    bound_by_pid = {str(bc.get("pack_id") or ""): bc for bc in state.get("bound_characters", []) if bc.get("pack_id")}
    style_frame_tokens = [
        f"frame:{sf['frame_id']}" for sf in (state.get("style_frames") or []) if sf.get("frame_id")
    ]
    non_char_cues = ("场景", "空镜", "道具", "首帧", "关键帧", "群像", "伴舞", "合图", "合影", "背景", "双人", "多人", "画风")
    design_source_warnings: list[str] = []
    for d in state.get("design_image_stage", []):
        if d.get("status") not in ("pending", "pending_repair") or (d.get("ref_images") or []):
            continue
        lrole = str(d.get("layer_role") or "").strip().lower()
        rt_title = f"{d.get('role_tag') or ''} {d.get('title') or ''}"
        if lrole in ("scene", "style", "prop") or any(k in rt_title for k in non_char_cues):
            continue
        rpid = str(d.get("replaces_pack_id") or "").strip()
        bc = bound_by_pid.get(rpid) if rpid else None
        if bc and bc.get("has_ready_media"):
            src_hint = (
                f"research_img:{rpid.removeprefix('research_')}"
                if rpid.startswith("research_")
                else f"char:{rpid}"
            )
            design_source_warnings.append(
                f"{d['design_id']}（{d.get('title') or bc.get('canonical_name') or rpid}）对应角色已有参考图（{src_hint}），当前未传 source_refs 走纯文生图；建议用 update_ref_image 传入 source_refs 走图生图锁脸。"
            )
        elif style_frame_tokens:
            design_source_warnings.append(
                f"{d['design_id']}（{d.get('title') or '角色定妆'}）当前未传 source_refs（纯文生图）；如该角色有网络/上传参考图或需对齐原片画风，建议通过 update_ref_image 传入 research_img:<id> / {style_frame_tokens[0]} 走图生图。"
            )

    missing_ref_vid_sids = [
        sh["shot_id"] for sh in shots if sh["shot_state"] == "generate" and needs_source_video(sh)
        and not (sh.get("source_clip_local") or sh.get("source_clip_asset_id") or sh.get("uploaded_clip_url"))
    ]
    missing_ref_vid_warnings: list[str] = []
    if missing_ref_vid_sids:
        ownership = str((state.get("research_reference") or {}).get("media_ownership") or "")
        ext_hint = "（当前外部参考仅有拆解支架、无本地原片切片）" if ownership == "external_reference_only" else ""
        missing_ref_vid_warnings.append(
            f"镜头 {', '.join(missing_ref_vid_sids)} 标记了沿用原片但未绑定本地参考视频{ext_hint}："
            "请立即用 plan_patch_stage(stage='script') 设为 requires_source_video=false 并补全独立景别/动作/运镜，或绑定本地参考切片，切勿拖到试拍阶段再返工。"
        )

    directing_warnings: list[str] = []
    if state.get("blueprint_id") == "free_create" and not (state.get("world_anchor") or {}).get("has_source_clips"):
        active_gen = [sh for sh in shots if sh.get("shot_state") == "generate"]
        for sh in active_gen:
            dur_s = float(sh.get("duration_sec") or 0)
            pr_s = str(sh.get("prompt") or "")
            has_tc = bool(re.search(r"\d+\s*[-~～]\s*\d+\s*s", pr_s))
            if dur_s >= 6.0 and not sh.get("beats") and not has_tc:
                directing_warnings.append(
                    f"{sh['shot_id']}({dur_s:g}s) 建议补充时间码节拍 beats（起幅→中段变化→落幅），避免视频模型站桩摆拍。"
                )
            pslots = sh.get("present_slots") or []
            if len(pslots) >= 2 and not sh.get("blocking") and not sh.get("custom_prompt_override"):
                directing_warnings.append(
                    f"{sh['shot_id']} 为多人同框（{len(pslots)}人）建议补充 blocking（前景/后景、画左/画右、视线落点）。"
                )
        if (
            len(active_gen) >= 4
            and sum(float(sh.get("duration_sec") or 0) for sh in active_gen) <= 40.0
            and not any(sh.get("continue_from_shot") for sh in active_gen)
            and all(float(sh.get("duration_sec") or 0) <= 10.0 for sh in active_gen)
        ):
            directing_warnings.append(
                f"当前 {len(active_gen)} 镜短切总时长 <=40s，同场景连续戏建议合并为“1 镜首拍锚点 + 1 条带时间码的连续多镜长段（continue_from_shot='shot_01'）”，连贯性更稳。"
            )

    state["summary"] = {
        "total_shots": len(shots),
        "generate_shots": gen_cnt,
        "completed_generate_shots": done_cnt,
        "reuse_clean_shots": reuse_cnt,
        "skip_shots": skip_cnt,
        "design_image_tasks": len(state.get("design_image_stage", [])),
        "has_script_stage": state.get("script_stage") is not None,
        "script_filled": bool(state.get("script_stage")) and all(
            _shot_has_compiled_script(shot) for shot in shots if shot.get('shot_state')=='generate'),
        "hero_smoke_shot_id": smoke_id,
        "active_duration_ms": active_ms,
        "video_cover_refs": list(dict.fromkeys(
            r.get("ref_token") or _image_ref_token(r) for sh in shots if sh["shot_state"] == "generate"
            for r in sh.get("ref_images", []) if r.get("source_kind") == "bilibili_cover"
        )),
        "missing_reference_video_shot_ids": missing_ref_vid_sids,
        "missing_reference_video_warnings": missing_ref_vid_warnings,
        "directing_warnings": directing_warnings,
        "design_source_warnings": design_source_warnings,
        **character_requirements(state),
    }
    state["budget"] = estimate_plan_credits(state)
    state["updated_at"] = _now_iso()
    return state


def run_dir_of(run_id: str) -> Path:
    rid = str(run_id or "").strip()
    if not rid or "/" in rid or "\\" in rid or "\x00" in rid or rid in (".", "..") or ".." in rid:
        raise ValueError(f"Invalid run_id: {run_id!r}")
    root = RUNS_ROOT.resolve()
    cand = (root / rid).resolve()
    try:
        cand.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Run path escapes RUNS_ROOT: {run_id!r}") from exc
    return RUNS_ROOT / rid


def _is_allowed_local_ref_path(path: Path) -> bool:
    """Restrict local reference paths to project media roots or system temp dir (blocks arbitrary host reads)."""
    return allowed_local_media_path(path)


@contextmanager
def _run_state_lock(run_id: str) -> Iterator[None]:
    """Process- and thread-safe exclusive lock on run_state.json read-modify-write transitions."""
    rdir = run_dir_of(run_id)
    rdir.mkdir(parents=True, exist_ok=True)
    lock_path = rdir / ".state.lock"
    with lock_path.open("a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def save_run_state(state: dict[str, Any]) -> Path:
    rdir = run_dir_of(state["run_id"])
    rdir.mkdir(parents=True, exist_ok=True)
    sp = rdir / "run_state.json"
    return state_io.write(sp, state, recovery=bool(os.getenv('XIAOBAI_MEDIA_JOB_ID')))


def load_run_state(run_id: str) -> dict[str, Any]:
    sp = run_dir_of(run_id) / "run_state.json"
    if not sp.exists():
        raise FileNotFoundError(f"Run state not found: {run_id}")
    state=load_json(sp)
    if state.get("schema_version")!=RUN_STATE_SCHEMA or state.get("shooting_ruleset")!=SHOOTING_RULESET:
        raise ValueError("历史拍摄方案尚未完成 V6 离线转换，原素材与成片保留，请联系管理员完成迁移")
    return state


def list_runs() -> list[dict[str, Any]]:
    if not RUNS_ROOT.exists():
        return []
    out: list[dict[str, Any]] = []
    for d in sorted(RUNS_ROOT.iterdir(), reverse=True):
        sp = d / "run_state.json"
        if sp.exists():
            try:
                st = load_json(sp)
                if st.get("schema_version")!=RUN_STATE_SCHEMA or st.get("shooting_ruleset")!=SHOOTING_RULESET:
                    continue
                out.append(
                    {
                        "run_id": st["run_id"],
                        "blueprint_id": st["blueprint_id"],
                        "blueprint_title": st["blueprint_title"],
                        "template_category": st["template_category"],
                        "variant_id": st["variant_id"],
                        "phase": st.get("phase", "PLAN"),
                        "resolution": st.get("resolution", DEFAULT_VIDEO_RESOLUTION),
                        "editing_preset_id": st.get("editing_preset_id"),
                        "updream_project_id": st.get("updream_project_id"),
                        "updream_project_url": st.get("updream_project_url"),
                        "conversation_id": st.get("conversation_id"),
                        "summary": st.get("summary", {}),
                        "budget": st.get("budget", {}),
                        "updated_at": st.get("updated_at"),
                        "outputs": st.get("post_outputs", []),
                    }
                )
            except Exception:
                continue
    return out


def _attach_locked_views(
    chars: list[dict[str, Any]],
    explicit_view: str | None = None,
    spec_text: str = "",
    target_visual_domain: str | None = None,
    bridge_mode: str | None = None,
    has_style_override: bool = False,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in chars:
        cc = dict(c)
        locked = _select_locked_view(
            cc,
            explicit_view=explicit_view,
            spec_text=spec_text,
            target_visual_domain=target_visual_domain,
            bridge_mode=bridge_mode,
            has_style_override=has_style_override,
        )
        if locked is not None:
            _apply_locked_variant_metadata(cc, locked)
        cc["_has_explicit_view_pin"] = bool(explicit_view)
        out.append(cc)
    return out


def _make_adhoc_text_character(name: str, appearance: str = "", proportions: str = "", visual_domain: str = "混合风格") -> dict[str, Any]:
    clean_name = str(name or "").strip()[:32] or "原创角色"
    adhoc_id = f"adhoc_{uuid.uuid4().hex[:8]}"
    return {
        "schema_version": "template.character/adhoc",
        "pack_id": adhoc_id,
        "entry_type": "单角色",
        "canonical_name": clean_name,
        "aliases": [clean_name],
        "visual_domain": visual_domain or "混合风格",
        "safety_risk_tier": "low",
        "asset_readiness": "adhoc_text",
        "audio_readiness": "missing",
        "supports_dub_reshoot": False,
        "views": [],
        "appearance_features": (appearance or clean_name).strip(),
        "absolute_proportions": (proportions or "自然合理的角色身形与头身比例，保持全片外观一致").strip(),
        "preloaded_audio": [],
        "persona_summary": f"显式原创角色：{clean_name}",
        "has_local_media": False,
        "is_adhoc": True,
    }


_GENERIC_RESEARCH_IMAGE_TITLES = {
    "网页角色参考图",
    "外部角色参考图",
    "外部参考图",
    "联网参考图",
    "B站参考封面",
    "参考图",
}


def _make_research_image_character(ref_token: str, canonical_name: str = "", appearance: str = "", visual_domain: str = "", *, direct_use_verified: bool = False) -> dict[str, Any]:
    from .web_research import resolve_research_image

    rec = resolve_research_image(ref_token)
    if rec is None:
        raise ValueError(f"未找到联网检索参考图 '{ref_token}'，请确认 ref_token 来自 reference_discover 的 preview_images")
    img_id = str(rec["image_id"])
    width, height = int(rec.get("width") or 0), int(rec.get("height") or 0)
    if min(width,height) <= 0:
        width, height = _probe_local_image_dimensions(rec["local_path"])
    # A search result title identifies the source, not the depicted character.
    char_hint = str(rec.get("character_name") or "").strip()
    cname = str(canonical_name or char_hint or f"外部角色_{img_id[:6]}").strip()[:32]
    explicit_vdom = str(visual_domain or "").strip()
    eff_vdom = (
        explicit_vdom
        if explicit_vdom and explicit_vdom != "混合风格"
        else _infer_research_visual_domain(rec)
    ) or "混合风格"
    view = {
        "view_id": f"research_{img_id}",
        "source_kind": rec.get("source_kind"),
        "research_image_id": img_id,
        "width": width, "height": height,
        "role_tag": "外部角色参考图",
        "path": Path(rec["local_path"]).name,
        "local_path": rec["local_path"],
        "ref_token": f"research_img:{img_id}",
        "desc": f"{cname}外部参考图",
        "label": cname,
        "is_primary": True,
    }
    return {
        "schema_version": "template.character/research-image",
        "pack_id": f"research_{img_id}",
        "entry_type": "单角色",
        "canonical_name": cname,
        "aliases": [cname],
        "visual_domain": eff_vdom,
        "source_kind": rec.get("source_kind"), "direct_use_verified": direct_use_verified,
        "safety_risk_tier": "low",
        "asset_readiness": "ready",
        "audio_readiness": "missing",
        "supports_dub_reshoot": False,
        "views": [view],
        "primary_view": view,
        "appearance_features": (appearance or f"严格以参考图 {cname} 的外貌、发型、服饰与配色为准").strip(),
        "absolute_proportions": "严格遵循参考图的自然身形与头身比例，禁止随意拉伸或畸变",
        "preloaded_audio": [],
        "persona_summary": f"外部参考角色 {cname}",
        "has_local_media": True,
        "has_ready_media": True,
        "is_research_image": True,
    }


def _resolve_slot_character_flexible(
    spec: Any,
    target_visual_domain: str | None = None,
    bridge_mode: str | None = None,
    has_style_override: bool = False,
) -> list[dict[str, Any]]:
    """Resolve user uploads, research_img refs, explicit adhoc declarations, or library pack_ids/aliases.

    Strict parameter validation: never silently fabricates an ad-hoc character when a misspelled pack_id
    or unknown string is passed. For intentional text-only original characters, declare explicitly via
    ``'adhoc:<name>'`` or ``{'name': '...', 'adhoc': True, 'appearance': '...'}``.
    """
    user_char = resolve_user_character_spec(spec)
    if user_char is not None:
        return _attach_locked_views([user_char])

    explicit_view: str | None = None
    raw_text = ""
    if isinstance(spec, dict):
        # 1) Explicit research_img reference
        r_tok = str(spec.get("research_img") or spec.get("ref_token") or "").strip()
        if r_tok.startswith("research_img:"):
            rc = _make_research_image_character(
                r_tok,
                canonical_name=str(spec.get("name") or spec.get("canonical_name") or ""),
                appearance=str(spec.get("appearance") or spec.get("appearance_features") or ""),
                visual_domain=str(spec.get("visual_domain") or ""),
                direct_use_verified=_parse_strict_bool(spec.get("direct_use_verified"), "direct_use_verified"),
            )
            return _attach_locked_views([rc])
        # 2) Explicit ad-hoc text character declaration
        # A bare name + appearance describes an original character, even on a catalog name collision.
        described = set(spec) == {"name", "appearance"} and bool(str(spec.get("appearance") or "").strip())
        if described or spec.get("adhoc") or spec.get("text_only") or spec.get("is_adhoc"):
            nm = str(spec.get("name") or spec.get("canonical_name") or spec.get("character") or "").strip()
            if not nm:
                raise ValueError("显式原创文本角色必须提供非空 'name'")
            return [
                _make_adhoc_text_character(
                    nm,
                    appearance=str(spec.get("appearance") or spec.get("appearance_features") or nm),
                    proportions=str(spec.get("proportions") or spec.get("absolute_proportions") or ""),
                    visual_domain=str(spec.get("visual_domain") or "混合风格"),
                )
            ]
        raw_text = str(spec.get("pack_id") or spec.get("id") or spec.get("character") or spec.get("name") or "").strip()
        explicit_view = str(spec.get("variant") or spec.get("variant_id") or spec.get("view") or spec.get("view_id") or spec.get("view_path") or "").strip() or None
    else:
        raw_text = str(spec or "").strip()

    if not raw_text:
        return []

    # Catalog results are sometimes echoed back with an explicit entity-type
    # prefix. Treat these as the same stable ID instead of making the director
    # spend user-visible turns guessing the accepted spelling.
    for prefix in ('char:','catalog:character:','material:character:','character:','character/'):
        if raw_text.startswith(prefix):
            raw_text=raw_text[len(prefix):].strip()
            break

    if raw_text.startswith("research_img:"):
        return _attach_locked_views([_make_research_image_character(raw_text)])

    if raw_text.startswith(("adhoc:", "text:")):
        adhoc_body = raw_text.split(":", 1)[1].strip()
        if not adhoc_body:
            raise ValueError(f"显式原创角色声明缺少角色名/外貌描述: '{raw_text}'")
        # The free-text form often combines a quoted name, role and appearance.
        prefix = re.split(r"——|[：:，,（(\n]", adhoc_body, maxsplit=1)[0].strip()
        quoted = re.search(r"[「『“](.{1,32}?)[」』”]", prefix)
        name = quoted.group(1) if quoted else prefix
        return [_make_adhoc_text_character(name or adhoc_body, appearance=adhoc_body)]

    # Support explicit variant/view pin syntax: "char_doubao#style_2d" or "char_doubao@views/style_2d.png"
    lookup = raw_text
    if not explicit_view:
        for sep in ("#", "@"):
            if sep in raw_text:
                left, right = raw_text.split(sep, 1)
                if left.strip() and right.strip():
                    lookup = left.strip()
                    explicit_view = right.strip()
                    break

    kw_args = dict(
        explicit_view=explicit_view,
        spec_text=lookup,
        target_visual_domain=target_visual_domain,
        bridge_mode=bridge_mode,
        has_style_override=has_style_override,
    )
    try:
        return _attach_locked_views(expand_character_pack(lookup), **kw_args)
    except FileNotFoundError:
        pass

    # Exact case-insensitive pack_id / canonical_name / alias match across loaded library characters
    s_low = lookup.lower()
    all_chars = load_all_characters()
    for cid, ch in all_chars.items():
        names = [cid, ch.get("canonical_name", ""), *ch.get("aliases", [])]
        if any(n and n.lower() == s_low for n in names):
            return _attach_locked_views(expand_character_pack(cid), **kw_args)

    # Allow variant-prefixed natural Chinese form like "水手服奶蛙" / "Q版大肥鱼" ONLY when:
    # - input is NOT a misspelled pack_id (char_*/squad_*),
    # - len(s_low) >= 2 and an exact character name/alias (len >= 2) is contained in s_low (NEVER reverse s_low in nl!),
    # - AND the remaining modifier matches a declared variant trigger/label on that character pack.
    if len(s_low) >= 2 and not s_low.startswith(("char_", "squad_")):
        best_cid: str | None = None
        best_len = 0
        for cid, ch in all_chars.items():
            names = [ch.get("canonical_name", ""), *ch.get("aliases", [])]
            sv_kws = {
                str(k).lower().strip()
                for sv in (ch.get("style_variants") or [])
                for k in [sv.get("variant_id"), sv.get("label"), *(sv.get("trigger_keywords") or [])]
                if str(k or "").strip()
            }
            for n in names:
                nl = n.lower().strip()
                if len(nl) >= 2 and nl in s_low and len(s_low) > len(nl):
                    modifier = s_low.replace(nl, "").strip(" ·_-的")
                    if modifier and any(kw and (kw in modifier or modifier in kw) for kw in sv_kws):
                        if len(nl) > best_len:
                            best_len = len(nl)
                            best_cid = cid
        if best_cid:
            return _attach_locked_views(expand_character_pack(best_cid), **kw_args)

    avail_ids = sorted(all_chars.keys())
    sample_hint = ", ".join(avail_ids[:20]) + (f" ... (共 {len(avail_ids)} 个)" if len(avail_ids) > 20 else "")
    if lookup.startswith(("char_","squad_")):
        raise OperationError(Failure('material_reference_unbound','选中的角色素材没有绑定到当前任务',
                                     'material_access','重新读取角色详情并核对精确素材版本'))
    raise ValueError(
        f"未找到角色 '{raw_text}'。合法角色包 ID 包括: [{sample_hint}]；"
        "如需绑定用户上传素材请传 'upload:<upload_id>'，外部检索参考图请传 'research_img:<id>'，"
        "确需纯文字无图原创角色请显式声明 'adhoc:<角色名与外观>' 或 {\"name\": \"...\", \"adhoc\": true}。"
    )


def _resolve_blueprint_flexible(blueprint_id: str) -> dict[str, Any] | None:
    """Resolve blueprint by exact ID, directory name, title, or exact alias; raise ValueError on unknown ID."""
    raw = str(blueprint_id or "").strip()
    if not raw or raw == "free_create":
        return None
    try:
        return load_blueprint(raw)
    except FileNotFoundError:
        pass
    q = raw.lower()
    all_bps = load_all_blueprints()
    for bp in all_bps.values():
        cands = [bp["blueprint_id"], bp["dir_name"], bp["title"], *bp.get("aliases", [])]
        if any(c and c.lower().strip() == q for c in cands):
            return bp
    avail = sorted(all_bps.keys())
    raise ValueError(
        f"未知 blueprint_id='{raw}'。合法模板 ID 为: {avail}（自由无模板创作请传 'free_create' 或留空）"
    )


def _blueprint_slot_kinds(bp: dict[str, Any]) -> dict[str, str]:
    layers = (bp.get("adaptability") or {}).get("composable_layers") or {}
    kinds = {slot_id: str(layer.get("kind") or "") for slot_id, layer in layers.items()}
    for meta in bp.get("slots") or []:
        slot_id = meta["slot_id"]
        kinds[slot_id] = str(kinds.get(slot_id) or meta.get("layer_kind")
                            or {"场景": "environment", "核心道具": "rewritable_prop", "道具": "fixed_prop"}.get(meta.get("slot_type"), ""))
    return kinds


def _non_character_slot_input(spec: Any, subject_kind: str) -> tuple[str, list[dict[str, Any]]]:
    """Resolve visual references and descriptions without constructing a character pack."""
    description = ""
    tokens: list[str] = []
    if isinstance(spec, str):
        text = spec.strip()
        if text.startswith("upload:") or re.fullmatch(r"upl_[0-9a-f]{8,16}", text, re.I):
            tokens = [text]
        elif text.startswith(("char_", "squad_", "research_img:", "file:", "/")):
            raise ValueError("道具/场景槽请提供文字描述或 upload_id，不接受人物包或文件路径；拟人角色请使用人物槽")
        else:
            description = text.removeprefix("adhoc:").removeprefix("text:").strip()
    elif isinstance(spec, dict):
        if any(key in spec for key in ("pack_id", "character", "research_img", "ref_token", "local_path", "id")):
            raise ValueError("道具/场景槽请提供 name/description/appearance 或 upload_id/upload_ids，不接受人物绑定字段")
        parts = []
        for key in ("name", "canonical_name", "description", "appearance", "appearance_features"):
            if key not in spec:
                continue
            if not isinstance(spec[key], str):
                raise ValueError(f"道具/场景槽的 {key} 必须是文字")
            text = spec[key].strip()
            if text and text not in parts:
                parts.append(text)
        description = "，".join(parts)
        if "upload_ids" in spec:
            if not isinstance(spec["upload_ids"], list):
                raise ValueError("道具/场景槽的 upload_ids 必须是附件 ID 列表")
            tokens = list(spec["upload_ids"])
        if spec.get("upload_id"):
            tokens.insert(0, spec["upload_id"])
    else:
        raise ValueError("道具/场景槽必须是文字或包含 name/description/upload_id 的对象")
    if len(description) > 4096 or len(tokens) > MAX_INPUT_FILES:
        raise ValueError(f"道具/场景槽描述最多 4096 字，每槽最多 {MAX_INPUT_FILES} 个附件引用")
    if not description and not tokens:
        raise ValueError("道具/场景槽缺少文字描述或上传引用")
    uploads = []
    for token in tokens:
        if not isinstance(token, str) or not token.strip():
            raise ValueError("道具/场景槽的上传引用必须是非空附件 ID")
        upload = dict(get_upload(token))
        if upload.get("kind") != "image":
            raise ValueError("道具/场景外观参考需要图片；其他类型附件请通过对应文件处理工具使用")
        upload["role_tag"] = "场景参考图" if subject_kind == "scene" else "道具参考图"
        if not any(item["upload_id"] == upload["upload_id"] for item in uploads):
            uploads.append(upload)
    return description, uploads


def init_run_plan(
    blueprint_id: str = "",
    variant_id: str = "",
    slot_args: dict[str, Any] | None = None,
    topic: str = "",
    resolution: str = DEFAULT_VIDEO_RESOLUTION,
    style_id: str = "",
    editing_preset_id: str = "",
    budget_cap: int = 5000,
    low_credit: bool = False,
    max_shots: int | None = None,
    run_id: str = "",
    hook_title: str = "",
    custom_refs: list[str] | None = None,
    aspect_ratio: str = "",
    enable_audio: bool | None = None,
    segments: list[dict[str, Any]] | None = None,
    world_anchor_segment: int | None = None,
    updream_project_id: str = "",
    updream_project_url: str = "",
    updream_project_name: str = "",
    conversation_id: str = "",
    research_ref_id: str = "",
    script_shots: list[dict[str, Any]] | None = None,
    hero_smoke_shot: str = "",
    script_doc: dict[str, Any] | None = None,
    _world_style_override: dict[str, Any] | None = None,
    _borrow_structure_only: bool = False,
    _locked_views_override: dict[str, str] | None = None,
    _persist: bool = True,
    staging_bible: dict[str, Any] | str | None = None,
    generation_settings: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compile a clean, dynamic Stage-1 execution state (single blueprint, free_create, or multi-segment blend)."""
    if script_doc is not None:
        from shared.script_contract import validate_edits
        validate_edits(script_doc)
        if 'shots_outline' in script_doc:
            raise ValueError('立项时请用 script_shots 编写实际分镜，script_doc 仅描述创作概要')
    slot_args = dict(slot_args or {})
    custom_ref_ids = [str(x).strip() for x in (custom_refs or []) if str(x).strip()]
    resolved_custom_uploads: list[dict[str, Any]] = []
    resolved_custom_frames: list[dict[str, Any]] = []
    for uid in custom_ref_ids:
        if uid.startswith(("scratch_frame:", "frame:")):
            fid = uid.split(":", 1)[1].strip()
            fp = run_dir_of("_scratch") / "style_frames" / f"{fid}.png"
            if not fp.exists():
                raise FileNotFoundError(f"Scratch style frame not found: {uid}")
            resolved_custom_frames.append(
                {
                    "kind": "style_frame",
                    "frame_id": fid,
                    "ref_token": f"frame:{fid}",
                    "scratch_token": f"scratch_frame:{fid}",
                    "stage_ref": f"scratch_frame:{fid}",
                    "role_tag": "原片风格参考帧",
                    "owner_name": f"抽帧({fid})",
                    "local_path": str(fp.resolve()),
                    "desc": f"预抽画风参考帧({fid})",
                    "from_custom_ref": True,
                }
            )
        elif uid.startswith("research_img:"):
            from .web_research import resolve_research_image

            rec = resolve_research_image(uid)
            if rec is None:
                raise FileNotFoundError(f"Research reference image not found: {uid}")
            resolved_custom_frames.append(
                {
                    "kind": "research_image",
                    "source_kind": rec.get("source_kind"),
                    **{key: rec[key] for key in ("task_type","style_hint","visual_domain","width","height") if key in rec},
                    "frame_id": f"rimg_{rec['image_id']}",
                    "research_image_id": rec["image_id"],
                    "ref_token": rec["ref_token"],
                    "role_tag": "外部角色参考图",
                    "owner_name": rec.get("title") or rec["image_id"],
                    "local_path": rec["local_path"],
                    "desc": rec.get("title") or f"外部参考图({rec['image_id']})",
                    "from_custom_ref": True,
                }
            )
        else:
            resolved_custom_uploads.append(get_upload(uid))
    policy = load_adapter_policy(generation_settings)
    shared = load_shared_assets()
    rid = run_id or f"run_{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    norm_ar_override = ASPECT_RATIO_MAP.get(aspect_ratio.strip(), aspect_ratio.strip()) if aspect_ratio else ""
    eff_project_id = str(updream_project_id or "").strip() or os.environ.get("VIDEO_AGENT_UPDREAM_PROJECT_ID", "").strip()
    eff_project_url = str(updream_project_url or "").strip() or os.environ.get("VIDEO_AGENT_UPDREAM_PROJECT_URL", "").strip()
    eff_project_name = str(updream_project_name or "").strip()
    eff_conv_id = str(conversation_id or "").strip() or os.environ.get("VIDEO_AGENT_CONVERSATION_ID", "").strip()

    if segments and isinstance(segments, list) and len(segments) >= 1:
        st_blend = _init_blended_plan(
            run_id=rid,
            segments=segments,
            default_slot_args=slot_args,
            default_topic=topic,
            resolution=resolution,
            style_id=style_id,
            editing_preset_id=editing_preset_id,
            budget_cap=budget_cap,
            low_credit=low_credit,
            hook_title=hook_title,
            custom_refs=custom_ref_ids,
            aspect_ratio=norm_ar_override,
            enable_audio=enable_audio,
            world_anchor_segment=world_anchor_segment,
            policy=policy,
            shared=shared,
            hero_smoke_shot=hero_smoke_shot,
            _persist=False,
        )
        _sync_script(st_blend, script_doc or {})
        if eff_project_id:
            st_blend["updream_project_id"] = eff_project_id
        if eff_project_url:
            st_blend["updream_project_url"] = eff_project_url
        if eff_project_name:
            st_blend["updream_project_name"] = eff_project_name
        if eff_conv_id:
            st_blend["conversation_id"] = eff_conv_id
        if _persist:
            save_run_state(st_blend)
        return st_blend

    bp = _resolve_blueprint_flexible(blueprint_id)
    if bp is None:
        st_free = _init_free_create_plan(
            run_id=rid,
            topic=topic,
            resolution=resolution,
            style_id=style_id,
            editing_preset_id=editing_preset_id,
            budget_cap=budget_cap,
            max_shots=max_shots or 0,
            hook_title=hook_title,
            policy=policy,
            shared=shared,
            custom_uploads=resolved_custom_uploads,
            custom_frames=resolved_custom_frames,
            slot_args=slot_args,
            aspect_ratio=norm_ar_override,
            enable_audio=enable_audio,
            world_style_override=_world_style_override,
            research_ref_id=research_ref_id,
            script_shots=script_shots,
            hero_smoke_shot=hero_smoke_shot,
            script_doc=script_doc,
            staging_bible=staging_bible,
            _persist=False,
        )
        if eff_project_id:
            st_free["updream_project_id"] = eff_project_id
        if eff_project_url:
            st_free["updream_project_url"] = eff_project_url
        if eff_project_name:
            st_free["updream_project_name"] = eff_project_name
        if eff_conv_id:
            st_free["conversation_id"] = eff_conv_id
        _sync_script(st_free, script_doc or {})
        if _persist:
            save_run_state(st_free)
        return st_free

    variants = bp["variants"]
    if variant_id:
        if variant_id not in variants:
            raise ValueError(
                f"模板 '{bp['blueprint_id']}' 不存在 variant_id='{variant_id}'，合法候选项为: {list(variants.keys())}"
            )
    else:
        variant_id = next(iter(variants.keys()))
    variant = variants[variant_id]
    timeline = bp["timeline"]
    tl_variant = timeline["variants"][variant["timeline_variant_key"]]
    tl_seq_map = {item["shot_id"]: item for item in tl_variant["video_sequence"]}
    slot_meta_map = {s["slot_id"]: s for s in bp.get("slots", [])}
    slot_kinds = _blueprint_slot_kinds(bp)
    aspect_ratio_eff = norm_ar_override or ASPECT_RATIO_MAP.get(bp["default_aspect_ratio"], "16:9")
    sound_mode = variant.get("sound_mode_override", bp["sound_mode"])
    default_preset = timeline.get("default_editing_preset") or "edit_mv_beat_sync"
    if enable_audio is True and sound_mode == "纯音乐后期贴回":
        sound_mode = "用角色预装干声说新台词"
    elif enable_audio is False and sound_mode == "用角色预装干声说新台词":
        sound_mode = "纯音乐后期贴回"
        default_preset = "edit_mv_beat_sync"
        tl_variant = {**tl_variant, "audio_mix": {**tl_variant["audio_mix"], "mix_rule": "静音原视频声音"}}
    if style_id:
        if style_id not in shared["styles"]:
            raise ValueError(f"未知 style_id='{style_id}'，合法候选项为: {sorted(shared['styles'].keys())}")
        override_style = shared["styles"][style_id]
    else:
        override_style = None

    # Validate explicit editing_preset_id strictly; default to blueprint preset only when omitted
    if editing_preset_id:
        if editing_preset_id not in shared["editing_presets"]:
            raise ValueError(
                f"未知 editing_preset_id='{editing_preset_id}'，合法候选项为: {sorted(shared['editing_presets'].keys())}"
            )
        chosen_preset_id = editing_preset_id
    else:
        chosen_preset_id = default_preset
        if chosen_preset_id not in shared["editing_presets"]:
            chosen_preset_id = next(iter(shared["editing_presets"].keys()))

    # Resolve slot characters WITHOUT polluting unreplaced slots with referenced_character_ids
    # Supports library pack_ids (with `#variant_id` pin), auto-matching 画风变体 to effective visual domain,
    # Chinese aliases, user uploads, and ad-hoc text characters
    target_vdom = (_world_style_override or {}).get("visual_domain") or bp.get("base_visual_style")
    bridge_mode = (_world_style_override or {}).get("bridge_mode") or bp.get("default_cross_style_bridge")
    slot_chars: dict[str, list[dict[str, Any]]] = {}
    slot_text_overrides: dict[str, str] = {}
    explicit_slots: set[str] = set()
    for sid, spec in slot_args.items():
        if spec is None or (isinstance(spec, str) and not spec.strip()):
            continue
        explicit_slots.add(sid)
        subject_kind = slot_subject_kind(sid, {"layer_kinds": slot_kinds})
        if subject_kind != "character":
            description, uploads = _non_character_slot_input(spec, subject_kind)
            if description:
                slot_text_overrides[sid] = description
            for upload in uploads:
                if not any(x.get("upload_id") == upload["upload_id"] and x.get("role_tag") == upload["role_tag"] for x in resolved_custom_uploads):
                    resolved_custom_uploads.append(upload)
            continue
        resolved_c = _resolve_slot_character_flexible(
            spec,
            target_visual_domain=target_vdom,
            bridge_mode=bridge_mode,
            has_style_override=bool(override_style),
        )
        if resolved_c:
            slot_chars[sid] = resolved_c
    for slot in bp.get("slots", []):
        sid = slot["slot_id"]
        if sid not in slot_chars and slot.get("default_character_ref"):
            if slot_subject_kind(sid, {"layer_kinds": slot_kinds}) != "character":
                raise ValueError(f"非人物槽 {sid} 不能配置 default_character_ref，请使用道具或场景默认定义")
            slot_chars[sid] = _resolve_slot_character_flexible(
                slot["default_character_ref"],
                target_visual_domain=target_vdom,
                bridge_mode=bridge_mode,
                has_style_override=bool(override_style),
            )
    initial_scene_override_desc = ""
    for sid_txt, tval in slot_text_overrides.items():
        if slot_subject_kind(sid_txt, {"layer_kinds": slot_kinds}) == "scene":
            initial_scene_override_desc = tval
            break
    aspect_ratio = aspect_ratio_eff

    # Apply run-wide default variant pins ONLY for characters without an explicit per-segment/per-slot `#variant` pin!
    if _locked_views_override:
        for clist in slot_chars.values():
            for c in clist:
                if c.get("_has_explicit_view_pin"):
                    continue
                pin_sel = _locked_views_override.get(c["pack_id"])
                if pin_sel:
                    matched_v = _match_explicit_view_selector(c, pin_sel)
                    if matched_v is not None:
                        _apply_locked_variant_metadata(c, matched_v)

    # Collect bound characters ONLY from active slot_chars (+ referenced_character_ids ONLY for Class 3)
    # Also enforce a single shared locked view & variant metadata per pack_id across all slots in this run.
    bound_chars: list[dict[str, Any]] = []
    locked_by_pack: dict[str, dict[str, Any]] = {}
    for clist in slot_chars.values():
        for c in clist:
            cid = c["pack_id"]
            if cid not in locked_by_pack:
                _ensure_locked_view(c)
                locked_by_pack[cid] = c
                bound_chars.append(c)
            elif locked_by_pack[cid].get("_locked_view"):
                _apply_locked_variant_metadata(c, locked_by_pack[cid]["_locked_view"])
    if bp["template_category"] == "角色自由演绎":
        for ref_id in bp.get("referenced_character_ids", []):
            for c in _attach_locked_views(
                expand_character_pack(ref_id),
                target_visual_domain=target_vdom,
                bridge_mode=bridge_mode,
                has_style_override=bool(override_style),
            ):
                cid = c["pack_id"]
                if _locked_views_override and cid in _locked_views_override:
                    mv = _match_explicit_view_selector(c, _locked_views_override[cid])
                    if mv is not None:
                        _apply_locked_variant_metadata(c, mv)
                if cid not in locked_by_pack:
                    locked_by_pack[cid] = c
                    bound_chars.append(c)

    # Safety tier
    risk_order = {"low": 0, "standard": 1, "medium_live_action": 2, "high_tactical_ip": 3, "high_copyright_ip": 3}
    effective_risk = bp.get("safety_risk_tier", "standard")
    for c in bound_chars:
        cr = c.get("safety_risk_tier", "low")
        if risk_order.get(cr, 0) > risk_order.get(effective_risk, 0):
            effective_risk = cr

    cross_domain, style_bridge_desc = _style_bridge_text(bp, bound_chars, override_style, world_style_override=_world_style_override)
    cat = bp["template_category"]
    need_strip_audio = sound_mode in policy["preprocess_rules"]["auto_strip_audio_for_sound_modes"] or (
        sound_mode == "用角色预装干声说新台词"
    )

    # Map timeline target durations per shot_id (fixes trouble_maker shot_08 9s vs 4s conflict!)
    tl_dur_by_shot = {item["shot_id"]: float(item["target_duration_ms"]) / 1000.0 for item in tl_variant["video_sequence"]}
    dur_overrides = timeline.get("variant_shot_duration_overrides", {}).get(variant_id, {})

    prompts_cfg = bp["prompts"]
    script_stage: dict[str, Any] | None = None
    design_image_stage: list[dict[str, Any]] = []
    video_shots: list[dict[str, Any]] = []
    missing_assets: list[dict[str, Any]] = []

    all_char_desc = "；".join(f"{c['canonical_name']}（{c['appearance_features']}）" for c in bound_chars) or "原片默认主角"
    all_char_props = "；".join(f"{c['canonical_name']}：{c['absolute_proportions']}" for c in bound_chars) or "保持原片自然身形比例"
    persona_lines = [f"- {c['canonical_name']}：{c['persona_summary']}" for c in bound_chars if str(c.get("persona_summary") or "").strip()]
    all_persona = "\n".join(persona_lines) or "未预置角色人设卡（请结合本次主题与角色视觉设定自然演绎，勿强行编造固定口癖）"

    adapt_cfg = bp.get("adaptability") or {}
    comp_layers_bp = {sid: {**((adapt_cfg.get("composable_layers") or {}).get(sid) or {}), "kind": kind}
                      for sid, kind in slot_kinds.items()}
    cast_policy_bp = adapt_cfg.get("cast_policy") or {}
    cast_mode_policy = adapt_cfg.get("cast_mode_policy") or {}
    req_by_cast = dict(cast_policy_bp.get("required_slots_by_cast_mode") or (bp.get("retrieval") or {}).get("required_slots_by_cast_mode") or {})
    supported_cast_modes = list(cast_policy_bp.get("supported_cast_modes") or list(req_by_cast.keys()) or ["multi"])
    nullable_in_single_slots = {
        sl_id for sl_id, lv in comp_layers_bp.items() if lv.get("nullable_when_cast_mode") == "single"
    }
    # Count ONLY declared primary_cast slots (metadata-driven, zero hardcoded slot_id prefixes!)
    def _is_primary_cast_slot(sl_id: str) -> bool:
        cl_kind = str((comp_layers_bp.get(sl_id) or {}).get("kind") or "").strip()
        if cl_kind:
            return cl_kind == "primary_cast"
        sm = slot_meta_map.get(sl_id)
        if sm is None:
            # Undeclared dynamic extra slot (when supports_dynamic_npc_slots=True) is supporting cast, not primary
            return False
        sm_kind = str(sm.get("layer_kind") or "").strip()
        if sm_kind:
            return sm_kind == "primary_cast"
        return str(sm.get("slot_type") or "") not in ("配角", "群演", "伴舞", "观众", "场景", "核心道具", "道具")

    core_cast_slots = [sl_id for sl_id in slot_chars if _is_primary_cast_slot(sl_id)]
    cast_mode = str(cast_policy_bp.get("default_cast_mode") or "multi")
    if (
        "single" in supported_cast_modes
        and len(core_cast_slots) <= 1
        and len(slot_chars) >= 1
        and (bool(nullable_in_single_slots) or cast_mode == "single")
        and all(ns not in slot_chars for ns in nullable_in_single_slots)
    ):
        cast_mode = "single"
    elif "multi" in supported_cast_modes and (len(core_cast_slots) >= 2 or any(ns in slot_chars for ns in nullable_in_single_slots)):
        cast_mode = "multi"

    missing_gaps: list[str] = []
    req_slots_eff = list(req_by_cast.get(cast_mode) or (bp.get("retrieval") or {}).get("required_slots") or [])
    for req_slot in req_slots_eff:
        smeta_r = slot_meta_map.get(req_slot, {})
        lk_r = str((comp_layers_bp.get(req_slot) or {}).get("kind") or smeta_r.get("layer_kind") or "")
        if smeta_r.get("nullable_when_cast_mode") == cast_mode:
            continue
        if lk_r in ("rewritable_prop", "fixed_prop") or smeta_r.get("slot_type") == "核心道具":
            has_prop = bool(
                req_slot in slot_text_overrides
                or req_slot in slot_chars
                or smeta_r.get("default_prop_kit_refs")
                or smeta_r.get("default_action") == "保留原片"
                or topic
            )
            if not has_prop:
                missing_gaps.append(f"缺少必填道具槽位 {req_slot}")
        elif lk_r == "environment" or smeta_r.get("slot_type") == "场景":
            has_scene = bool(
                req_slot in slot_text_overrides
                or req_slot in slot_chars
                or smeta_r.get("default_action") == "AI 新生成"
            )
            if not has_scene:
                missing_gaps.append(f"缺少必填场景槽位 {req_slot}")
        elif req_slot not in slot_chars:
            missing_gaps.append(f"缺少必填角色槽位 {req_slot}")

    if cast_mode == "multi" and cast_policy_bp.get("distinct_primary_cast_in_multi"):
        primary_bound = [
            (sl_id, {c["pack_id"] for c in slot_chars[sl_id]})
            for sl_id in req_slots_eff
            if (comp_layers_bp.get(sl_id) or {}).get("kind") == "primary_cast" and sl_id in slot_chars
        ]
        for idx_a in range(len(primary_bound)):
            for idx_b in range(idx_a + 1, len(primary_bound)):
                sl_a, pids_a = primary_bound[idx_a]
                sl_b, pids_b = primary_bound[idx_b]
                if pids_a and pids_a == pids_b:
                    missing_gaps.append(f"多人模式下 {sl_a} 与 {sl_b} 不可绑定同一角色")

    def _record_missing(entry: dict[str, Any]) -> None:
        key = (entry.get("shot_id"), entry.get("asset_code"), entry.get("asset_type"), entry.get("name"))
        if not any((x.get("shot_id"), x.get("asset_code"), x.get("asset_type"), x.get("name")) == key for x in missing_assets):
            missing_assets.append(entry)

    # ----------------- CLASS 1: 纯视觉替换 -----------------
    if cat == "纯视觉替换":
        shots_map = {s["shot_id"]: s for s in bp["shots"]}
        shot_ids = list(variant["shot_ids"])
        if max_shots and max_shots > 0:
            # Preserve exact chronological narrative order without scrambling the ending shot
            shot_ids = shot_ids[:max_shots]

        for shot_pos, sid in enumerate(shot_ids, start=1):
            shot = shots_map[sid]
            tl_item = tl_seq_map.get(sid, {})
            trim_in = tl_item.get("source_trim_start_ms")
            trim_out = tl_item.get("source_trim_end_ms")
            shot_dur_ms = float(shot.get("duration_ms") or (float(shot.get("duration_sec") or 5.0) * 1000.0))
            rel_trim = _clip_relative_trim_ms(trim_in, trim_out, shot_dur_ms)
            eff_dur = (
                (float(trim_out) - float(trim_in)) / 1000.0
                if (trim_in is not None and trim_out is not None and float(trim_out) > float(trim_in))
                else float(dur_overrides.get(sid, tl_dur_by_shot.get(sid, shot["duration_sec"])))
            )
            target_dur = round(eff_dur, 3)
            present = set(shot["present_slots"])
            active_slots = [(sl, slot_chars[sl]) for sl in sorted(slot_chars.keys()) if sl in present]

            if not active_slots and shot.get("zero_cost_reuse_when_unreplaced", True):
                kept_slots_reuse = list(shot["present_slots"])
                reuse_spec = _build_shot_spec_for_template(
                    bp,
                    shot,
                    [],
                    kept_slots_reuse,
                    mode="原片视觉换角",
                    sound_mode=sound_mode,
                    style_bridge_desc=style_bridge_desc,
                    world_style_override=_world_style_override,
                )
                reuse_entry = {
                    "shot_id": sid,
                    "index": shot["index"],
                    "title": shot["title"],
                    "duration_sec": target_dur,
                    "timeline_start_ms": shot.get("start_ms"),
                    "timeline_end_ms": shot.get("end_ms"),
                    "beat_offsets_ms": list(shot.get("beat_offsets_ms") or []),
                    "source_trim_start_ms": trim_in,
                    "source_trim_end_ms": trim_out,
                    "importance": shot["importance"],
                    "generation_mode": "原片视觉换角",
                    "shot_state": "reuse_clean",
                    "status": "reused",
                    "is_hero_smoke_shot": False,
                    "source_clip_asset_id": shot.get("clean_clip_cloud_asset_id"),
                    "source_clip_local": shot.get("clean_clip_local"),
                    "ref_images": [],
                    "ref_audios": [],
                    "shot_spec": reuse_spec,
                    "prompt": "",
                    "reason": f"本镜出场槽位 {shot['present_slots']} 未命中替换槽位，自动 ✦0 复用母版干净切片",
                    "attempts": [],
                }
                recompile_shot(reuse_entry)
                video_shots.append(reuse_entry)
                continue

            img_refs: list[dict[str, Any]] = []
            aud_refs: list[dict[str, Any]] = []
            ref_lines: list[str] = []
            char_feats: list[str] = []
            char_props: list[str] = []
            idx = 1
            for sl, clist in active_slots:
                anchor = shot["slot_anchors"].get(sl, sl)
                for c in clist:
                    views = [v for v in _pick_views(c, shot.get("recommended_char_views", ["三视图", "正面"])) if _is_concrete_ref(v)]
                    if views:
                        tags_str = "、".join(f"[参考图{idx + i}]（{c['canonical_name']}·{v['role_tag']}：{v['desc']}）" for i, v in enumerate(views))
                        idx += len(views)
                        for v in views:
                            img_refs.append({"pack_id": c["pack_id"], "owner_name": c["canonical_name"], **v})
                        ref_lines.append(f"- 将「{anchor}」替换为 {tags_str} 中的「{c['canonical_name']}」")
                    else:
                        ref_lines.append(f"- 将「{anchor}」替换为「{c['canonical_name']}」（{c['appearance_features']}）")
                    if sound_mode == "用角色预装干声说新台词":
                        local_auds = [a for a in (c.get("preloaded_audio") or []) if _is_concrete_ref(a)]
                        if local_auds:
                            aud_refs.append({"pack_id": c["pack_id"], "canonical_name": c["canonical_name"], **local_auds[0]})
                    char_feats.append(f"{c['canonical_name']}（{c['appearance_features']}）")
                    char_props.append(f"{c['canonical_name']}：{c['absolute_proportions']}")

            has_local_clip = bool(shot.get("clean_clip_local") and Path(str(shot["clean_clip_local"])).exists())
            if not has_local_clip:
                _record_missing(
                    {
                        "shot_id": sid,
                        "asset_type": "原片切片",
                        "name": f"{bp['title']}·{sid}",
                        "reason": "本地缺少该原片切片，无法直接做原片视觉换角",
                    }
                )

            replaced_set = {sl for sl, _ in active_slots}
            kept_slots = [sl for sl in shot["present_slots"] if sl not in replaced_set]
            forbidden_list = "；".join(shot["slot_anchors"].get(sl, sl) for sl in kept_slots) or "背景舞台、灯光、道具与其余路人"

            action_text = shot["action_and_continuity"]
            for sl, clist in active_slots:
                action_text = action_text.replace("{{" + sl + "}}", "与".join(c["canonical_name"] for c in clist))
            for sl in kept_slots:
                action_text = action_text.replace("{{" + sl + "}}", shot["slot_anchors"].get(sl, sl))

            # If structure-borrow mode has no local source clip, compile cleanly as omni-reference ref2v
            use_clip_mode = has_local_clip or not _borrow_structure_only
            eff_gen_mode = "原片视觉换角" if use_clip_mode else ("多图配干声重拍" if sound_mode == "用角色预装干声说新台词" else "定妆图生视频")

            routes = _resolve_video_routes(policy, eff_gen_mode, effective_risk, target_dur, resolution, aspect_ratio, sound_mode, low_credit=low_credit)
            shot_spec = _build_shot_spec_for_template(
                bp,
                shot,
                active_slots,
                kept_slots,
                mode=eff_gen_mode,
                sound_mode=sound_mode,
                style_bridge_desc=style_bridge_desc,
                slot_meta_map=slot_meta_map,
                world_style_override=_world_style_override,
                cast_mode=cast_mode,
                slot_text_overrides=slot_text_overrides,
                scene_override_desc=initial_scene_override_desc,
            )
            shot_entry = {
                "shot_id": sid,
                "index": shot["index"],
                "title": shot["title"],
                "duration_sec": target_dur,
                "timeline_start_ms": shot.get("start_ms"),
                "timeline_end_ms": shot.get("end_ms"),
                "beat_offsets_ms": list(shot.get("beat_offsets_ms") or []),
                "source_trim_start_ms": trim_in,
                "source_trim_end_ms": trim_out,
                "importance": shot["importance"],
                "generation_mode": eff_gen_mode,
                "shot_state": "generate",
                "status": "pending",
                "is_hero_smoke_shot": sid == variant.get("hero_smoke_shot_id"),
                "depends_on_design_id": None,
                "depends_on_design_ids": [],
                "preprocess_actions": {
                    "strip_source_audio": need_strip_audio if use_clip_mode else False,
                    "trim_source_ms": rel_trim if use_clip_mode else None,
                    "min_ref_image_side_px": policy["preprocess_rules"]["min_ref_image_side_px"],
                },
                "source_clip_asset_id": shot.get("clean_clip_cloud_asset_id") if use_clip_mode else None,
                "source_clip_local": shot.get("clean_clip_local") if use_clip_mode else None,
                "ref_images": img_refs,
                "ref_audios": aud_refs if sound_mode == "用角色预装干声说新台词" else [],
                "shot_spec": shot_spec,
                "prompt": "",
                "adapter_routes": routes,
                "attempts": [],
            }
            # Compile deterministically from structured shot_spec (concise, zero-contradiction, exact indices + qc_rubric)
            recompile_shot(shot_entry)
            video_shots.append(shot_entry)

    # ----------------- CLASS 2B: 带原片借壳改写 -----------------
    elif cat == "借壳改写" and bp["source_video_mode"] == "带原片切片":
        is_rewrite_variant = sound_mode == "用角色预装干声说新台词"
        rewritable_prop_slots = [
            sl_id for sl_id, lv in comp_layers_bp.items() if lv.get("kind") == "rewritable_prop"
        ]
        prop_text_from_slots = next(
            (slot_text_overrides[sl_id] for sl_id in rewritable_prop_slots if slot_text_overrides.get(sl_id)),
            "",
        )
        prop_default_from_slots = next(
            (
                str(slot_meta_map.get(sl_id, {}).get("default_original_prop_name") or "").strip()
                for sl_id in rewritable_prop_slots
                if str(slot_meta_map.get(sl_id, {}).get("default_original_prop_name") or "").strip()
            ),
            "",
        )
        orig_prop_name = prop_text_from_slots or prop_default_from_slots or "原片核心道具"
        effective_topic = (topic or prop_text_from_slots or variant.get("default_original_prop_name") or orig_prop_name) if is_rewrite_variant else orig_prop_name
        kit = bp["reference_assets"].get("scene_and_prop_kit", [])
        kit_by_code = {x["asset_code"]: x for x in kit}
        scene_codes = variant.get("scene_kit_refs")
        scene_items = [x for x in kit if x["asset_type"] == "场景空镜底图"
                       and (scene_codes is None or x["asset_code"] in scene_codes)]
        # If user explicitly supplied a custom Slot_Scene description, don't force mismatched demo scene refs
        concrete_scenes = [] if initial_scene_override_desc else [x for x in scene_items if _is_concrete_ref(x)]
        if not concrete_scenes and scene_items and not initial_scene_override_desc:
            for sc in scene_items:
                _record_missing(
                    {
                        "asset_code": sc.get("asset_code"),
                        "asset_type": sc.get("asset_type", "场景空镜底图"),
                        "name": sc.get("name", sc.get("asset_code")),
                        "reason": "模板未附带本地场景底图；可按需使用 extract_style_frame 从主世界观原片抽帧并 add_ref_image 生成同画风场景图，或直接全能参考",
                    }
                )

        shots_map = {s["shot_id"]: s for s in bp["shots"]}
        shot_ids = list(variant["shot_ids"])
        if max_shots and max_shots > 0:
            shot_ids = shot_ids[:max_shots]

        cast_roster_lines = [
            f"- {sl} = {'与'.join(c['canonical_name'] for c in clist)}"
            for sl, clist in slot_chars.items()
        ]
        cast_roster_header = (
            f"本次 cast_mode={cast_mode}；已绑定角色名册："
            + ("；".join(cast_roster_lines) if cast_roster_lines else "默认主角")
            + (f"；场景设定：{initial_scene_override_desc}" if initial_scene_override_desc else "")
        )

        if "script_rewrite" in prompts_cfg and is_rewrite_variant:
            shots_brief_2b = "\n".join(
                f"{sid}（{shots_map[sid]['duration_sec']}秒）"
                + _substitute_slot_tokens(
                    shots_map[sid]["rewrite_beat_goal"],
                    slot_chars,
                    slot_meta_map,
                    slot_text_overrides,
                    effective_topic,
                    cast_mode=cast_mode,
                )
                for sid in shot_ids
            )
            script_stage = {
                "stage": "script_rewrite",
                "topic": effective_topic,
                "cast_mode": cast_mode,
                "status": "pending",
                "prompt": _render_template_strict(
                    prompts_cfg["script_rewrite"]["template"],
                    {
                        "新道具或主题": effective_topic,
                        "目标台词或剧情": topic or effective_topic,
                        "替换角色名与外貌特征": all_char_desc,
                        "角色人设卡": f"{cast_roster_header}\n{all_persona}",
                        "本镜动作与连续性要求": shots_brief_2b,
                        "镜头序号": "1",
                        "镜头总数": str(len(shot_ids)),
                        "场景空镜底图": initial_scene_override_desc or "遵循用户世界观场景",
                    },
                )
                + "\n\n【配音与对白说明】\n"
                + "- 有预装干声的角色可按本镜实际绑定的参考音频锁音色；没有预装干声的角色同样可以按剧情正常分配对白与 speakers，由视频模型按人设情绪原生自然配音开口，无需先走外部 TTS。\n"
                + "- 剧本确定后直接提交 `script`（含 `new_dialogue` / `dialogue_lines` / `speakers`），系统会自动计算语速时长建议（`dialogue_timing`）。",
            }
            # NOTE: No hardcoded forced design_core_prop! Default to direct omni-reference ref2v;
            # Agent may call add_ref_image on demand if a specific new prop/scene reference image is genuinely needed.

        for shot_pos, sid in enumerate(shot_ids, start=1):
            shot = shots_map[sid]
            tl_item = tl_seq_map.get(sid, {})
            trim_in = tl_item.get("source_trim_start_ms")
            trim_out = tl_item.get("source_trim_end_ms")
            shot_dur_ms = float(shot.get("duration_ms") or (float(shot.get("duration_sec") or 5.0) * 1000.0))
            rel_trim = _clip_relative_trim_ms(trim_in, trim_out, shot_dur_ms)
            eff_dur = (
                (float(trim_out) - float(trim_in)) / 1000.0
                if (trim_in is not None and trim_out is not None and float(trim_out) > float(trim_in))
                else float(dur_overrides.get(sid, tl_dur_by_shot.get(sid, shot["duration_sec"])))
            )
            target_dur = round(eff_dur, 3)
            mode = shot.get("generation_mode_by_variant", {}).get(variant_id, shot["generation_mode"])
            if sound_mode == "纯音乐后期贴回" and mode == "多图配干声重拍":
                mode = "定妆图生视频"
            has_local_clip = bool(shot.get("clean_clip_local") and Path(str(shot["clean_clip_local"])).exists())
            if mode == "原片视觉换角" and not has_local_clip:
                _record_missing(
                    {
                        "shot_id": sid,
                        "asset_type": "原片切片",
                        "name": f"{bp['title']}·{sid}",
                        "reason": "本地缺少该原片切片；若为借用骨架模式将自动转为全能参考 ref2v",
                    }
                )
                if _borrow_structure_only:
                    mode = "多图配干声重拍" if sound_mode == "用角色预装干声说新台词" else "定妆图生视频"

            present = list(shot["present_slots"])
            active_slots = [(sl, slot_chars[sl]) for sl in present if sl in slot_chars]
            # Only in explicit single-cast adaptation mode (e.g. cast_mode="single"), shots whose
            # counterpart/supporting cast slots were nulled out fall back to the solo primary lead;
            # pure scenery/prop shots and multi-cast plans NEVER force-inject protagonist #1.
            if (
                not active_slots
                and cast_mode == "single"
                and core_cast_slots
                and any(
                    (sl in nullable_in_single_slots)
                    or (slot_meta_map.get(sl, {}).get("layer_kind") in ("primary_cast", "supporting_cast"))
                    for sl in present
                )
            ):
                p0 = core_cast_slots[0]
                active_slots = [(p0, slot_chars[p0])]

            if mode == "直接复用原片（0 成本）" and not any(sl in explicit_slots for sl in present) and (has_local_clip or not _borrow_structure_only):
                video_shots.append(
                    {
                        "shot_id": sid,
                        "index": shot["index"],
                        "title": shot["title"],
                        "duration_sec": target_dur,
                        "source_trim_start_ms": trim_in,
                        "source_trim_end_ms": trim_out,
                        "importance": shot["importance"],
                        "generation_mode": "直接复用原片（0 成本）",
                        "shot_state": "reuse_clean",
                        "status": "reused",
                        "is_hero_smoke_shot": False,
                        "source_clip_asset_id": shot.get("clean_clip_cloud_asset_id"),
                        "source_clip_local": shot.get("clean_clip_local"),
                        "ref_images": [],
                        "ref_audios": [],
                        "prompt": "",
                        "attempts": [],
                    }
                )
                continue

            if mode == "直接复用原片（0 成本）":
                mode = "原片视觉换角"
            img_refs: list[dict[str, Any]] = []
            aud_refs: list[dict[str, Any]] = []
            shot_char_feats: list[str] = []
            shot_char_props: list[str] = []
            for sl, clist in active_slots:
                for c in clist:
                    for v in _pick_views(c, shot.get("recommended_char_views", ["三视图", "正面"])):
                        if _is_concrete_ref(v):
                            img_refs.append({"pack_id": c["pack_id"], "owner_name": c["canonical_name"], **v})
                    if mode == "多图配干声重拍" and c.get("preloaded_audio"):
                        local_auds = [a for a in c["preloaded_audio"] if _is_concrete_ref(a)]
                        if local_auds:
                            aud_refs.append({"pack_id": c["pack_id"], "canonical_name": c["canonical_name"], **local_auds[0]})
                    shot_char_feats.append(f"{c['canonical_name']}（{c['appearance_features']}）")
                    shot_char_props.append(f"{c['canonical_name']}：{c['absolute_proportions']}")

            # Bind concrete local NPC kit & fixed PROP kit images/audio for unreplaced slots
            if mode in ("多图配干声重拍", "定妆图生视频"):
                seen_kit_codes: set[str] = set()
                for sl in present:
                    if sl in slot_chars:
                        continue
                    smeta = slot_meta_map.get(sl, {})
                    npc_codes = list(shot.get("default_kit_refs_by_slot", {}).get(sl, smeta.get("default_npc_kit_refs", [])))
                    prop_codes = list(smeta.get("default_prop_kit_refs", []))
                    for code in [*npc_codes, *prop_codes]:
                        if code in seen_kit_codes:
                            continue
                        kitem = kit_by_code.get(code)
                        if kitem:
                            if _is_concrete_ref(kitem):
                                role_layer = "prop" if code.startswith("PR_") else ("scene" if code.startswith("SC_") else "other")
                                img_refs.append({"role_tag": kitem["asset_code"], "owner_name": kitem["name"], "layer_role": role_layer, **kitem})
                                seen_kit_codes.add(code)
                            else:
                                _record_missing(
                                    {
                                        "shot_id": sid,
                                        "asset_code": code,
                                        "asset_type": kitem.get("asset_type", "固定配角或道具参考图"),
                                        "name": kitem.get("name", code),
                                        "reason": "模板未附带本地配角/道具图；可按需用 add_ref_image 补充或直接由画面文字描述演绎",
                                    }
                                )
                    if npc_codes:
                        shot_char_feats.append(f"{smeta.get('role_name', '固定配角')}（{smeta.get('original_anchor', '')}）")
                        shot_char_props.append(f"{smeta.get('role_name', '固定配角')}：保持自然身形比例")
                    if sound_mode == "纯音乐后期贴回":
                        continue
                    for code in smeta.get("default_npc_audio_refs", []):
                        kitem = kit_by_code.get(code)
                        if kitem:
                            if _is_concrete_ref(kitem):
                                aud_refs.append({"canonical_name": smeta.get("role_name", "固定配角"), "asset_code": code, **kitem})
                            else:
                                _record_missing(
                                    {
                                        "shot_id": sid,
                                        "asset_code": code,
                                        "asset_type": "配角干声",
                                        "name": kitem.get("name", code),
                                        "reason": "模板未附带本地配角干声；将由模型按角色口吻自然配音",
                                    }
                                )

                for sc in concrete_scenes[:1]:
                    img_refs.append({"role_tag": sc["asset_code"], "owner_name": sc["name"], **sc})

            raw_action_text = (
                shot["rewrite_beat_goal"] if is_rewrite_variant and mode == "多图配干声重拍"
                else shot["action_and_continuity"]
            )
            action_text = _substitute_slot_tokens(
                raw_action_text,
                slot_chars,
                slot_meta_map,
                slot_text_overrides,
                effective_topic,
                cast_mode=cast_mode,
            )

            active_set = {s for s, _ in active_slots}
            rewritable_set = set(shot.get("rewritable_slots", [])) if is_rewrite_variant else set()
            kept_slots_2b = [
                sl
                for sl in present
                if sl not in active_set
                and sl not in rewritable_set
                and not (cast_mode == "single" and sl in nullable_in_single_slots)
                and (comp_layers_bp.get(sl) or {}).get("kind") != "environment"
                and not (
                    (comp_layers_bp.get(sl) or {}).get("kind") == "supporting_cast"
                    and not (slot_meta_map.get(sl) or {}).get("default_npc_kit_refs")
                    and not (shot.get("default_kit_refs_by_slot") or {}).get(sl)
                )
            ]
            kept_descs = [shot["slot_anchors"].get(sl, sl) for sl in kept_slots_2b]
            forbidden_str = "；".join(kept_descs) or "其他未指定替换的背景与路人"

            ref_img_str = _format_ref_image_binding(img_refs) or "暂无已绑定图片（可在 PLAN 阶段用 add_ref_image / shot_refs 补充场景或角色参考图）"
            ref_aud_str = _format_ref_audio_binding(aud_refs) or "AI 按角色声线自然配音"
            scene_binding_desc = (
                initial_scene_override_desc
                if initial_scene_override_desc
                else (
                    "、".join(f"{x['asset_code']}:{x['name']}" for x in concrete_scenes[:1]) + "（已绑定至参考图列表）"
                    if concrete_scenes
                    else "遵循主世界观统一画风与本镜场景描述（可按需挂载同画风场景参考图）"
                )
            )
            beat_goal_2b = _substitute_slot_tokens(
                shot.get("rewrite_beat_goal", "").replace("{{新道具或主题}}", effective_topic),
                slot_chars,
                slot_meta_map,
                slot_text_overrides,
                effective_topic,
                cast_mode=cast_mode,
            )
            routes = _resolve_video_routes(policy, mode, effective_risk, target_dur, resolution, aspect_ratio, sound_mode, low_credit=low_credit)
            shot_spec_2b = _build_shot_spec_for_template(
                bp,
                shot,
                active_slots,
                kept_slots_2b,
                mode=mode,
                sound_mode=sound_mode,
                style_bridge_desc=style_bridge_desc,
                slot_meta_map=slot_meta_map,
                core_prop_name=effective_topic,
                is_rewrite_prop=is_rewrite_variant,
                dialogue_goal=beat_goal_2b if mode == "多图配干声重拍" else "",
                world_style_override=_world_style_override,
                cast_mode=cast_mode,
                slot_text_overrides=slot_text_overrides,
                scene_override_desc=initial_scene_override_desc,
            )
            shot_entry_2b = {
                "shot_id": sid,
                "index": shot["index"],
                "title": shot["title"],
                "duration_sec": target_dur,
                "timeline_start_ms": shot.get("start_ms"),
                "timeline_end_ms": shot.get("end_ms"),
                "beat_offsets_ms": list(shot.get("beat_offsets_ms") or []),
                "source_trim_start_ms": trim_in,
                "source_trim_end_ms": trim_out,
                "importance": shot["importance"],
                "generation_mode": mode,
                "shot_state": "generate",
                "status": "pending",
                "is_hero_smoke_shot": sid == variant.get("hero_smoke_shot_id"),
                "depends_on_design_id": None,
                "depends_on_design_ids": [],
                "preprocess_actions": {
                    "strip_source_audio": need_strip_audio if mode == "原片视觉换角" else False,
                    "trim_source_ms": rel_trim if mode == "原片视觉换角" else None,
                    "min_ref_image_side_px": policy["preprocess_rules"]["min_ref_image_side_px"],
                },
                "source_clip_asset_id": shot.get("clean_clip_cloud_asset_id") if mode == "原片视觉换角" else None,
                "source_clip_local": shot.get("clean_clip_local") if mode == "原片视觉换角" else None,
                "ref_images": img_refs,
                "ref_audios": aud_refs if (mode == "多图配干声重拍" or sound_mode == "用角色预装干声说新台词") else [],
                "shot_spec": shot_spec_2b,
                "prompt": "",
                "prompt_needs_script_fill": mode in ("多图配干声重拍", "定妆图生视频"),
                "adapter_routes": routes,
                "attempts": [],
            }
            recompile_shot(shot_entry_2b)
            video_shots.append(shot_entry_2b)

    # ----------------- CLASS 2C: 0 原片借曲反差改写 -----------------
    elif cat == "借壳改写" and bp["source_video_mode"] == "无原片仅借歌曲节拍":
        effective_topic = topic or bp.get("title") or "借曲创意改编"
        scene_refs = bp["reference_assets"].get("style_and_scene_refs", [])
        concrete_scene_refs = [x for x in scene_refs if _is_concrete_ref(x)]
        if not concrete_scene_refs and scene_refs:
            for x in scene_refs:
                _record_missing(
                    {
                        "asset_type": x.get("asset_type", "场景风格参考"),
                        "name": x.get("name", "场景参考图"),
                        "reason": "模板未附带本地场景参考图；可直接全能参考，或按需用 add_ref_image 补充",
                    }
                )
        scene_ref_str = "；".join(x["name"] for x in concrete_scene_refs) or "遵循整体画风与分镜场景描述"
        beats_map = {b["shot_id"]: b for b in bp["beats"]}
        beat_ids = list(variant["beat_ids"])
        if max_shots and max_shots > 0:
            beat_ids = beat_ids[:max_shots]

        script_stage = {
            "stage": "script_rewrite",
            "topic": effective_topic,
            "status": "pending",
            "prompt": (
                _render_template_strict(
                    prompts_cfg["script_rewrite"]["template"],
                    {
                        "新道具或主题": effective_topic,
                        "替换角色名与外貌特征": all_char_desc,
                        "角色人设卡": all_persona,
                        "本镜动作与连续性要求": "\n".join(f"{sid}（{beats_map[sid]['duration_sec']}秒）{beats_map[sid]['original_trope']} → {beats_map[sid]['subversion_formula']}" for sid in beat_ids),
                    },
                )
                + "\n【全能参考优先】默认采用全能参考（ref2v）直接结合锁定角色参考图与分镜动作描述出片，无需为每拍预画首帧定妆图；直接将起幅构图与镜内动作写进 motion_prompt 即可。仅当确需某张共享场景/道具参考图时，另调 add_ref_image 按需补图。"
            ),
        }
        for bid_key in beat_ids:
            beat = beats_map[bid_key]
            target_dur = float(dur_overrides.get(bid_key, tl_dur_by_shot.get(bid_key, beat["duration_sec"])))
            pat_text = beat["parody_beat_pattern"]
            for sl, clist in slot_chars.items():
                pat_text = pat_text.replace("{{" + sl + "}}", "与".join(c["canonical_name"] for c in clist))
            pat_text = re.sub(r"\{\{Slot_[^}]+\}\}", "客串路人", pat_text)

            char_refs: list[dict[str, Any]] = []
            char_auds: list[dict[str, Any]] = []
            shot_feats: list[str] = []
            shot_props: list[str] = []
            for sl in beat["present_slots"]:
                for c in slot_chars.get(sl, []):
                    for v in _pick_views(c, beat.get("recommended_char_views", ["三视图", "正面"])):
                        if _is_concrete_ref(v):
                            char_refs.append({"pack_id": c["pack_id"], "owner_name": c["canonical_name"], **v})
                    if sound_mode == "用角色预装干声说新台词":
                        local_auds = [a for a in (c.get("preloaded_audio") or []) if _is_concrete_ref(a)]
                        if local_auds:
                            char_auds.append({"pack_id": c["pack_id"], "canonical_name": c["canonical_name"], **local_auds[0]})
                    shot_feats.append(f"{c['canonical_name']}（{c['appearance_features']}）")
                    shot_props.append(f"{c['canonical_name']}：{c['absolute_proportions']}")

            concrete_scene_entries = [
                {
                    "kind": "scene_or_style_ref",
                    "role_tag": "场景风格参考",
                    "owner_name": x["name"],
                    "desc": x["name"],
                    "cloud_asset_id": x.get("cloud_asset_id", ""),
                    "local_path": x.get("local_path"),
                }
                for x in concrete_scene_refs
            ]
            vid_refs: list[dict[str, Any]] = [*char_refs, *concrete_scene_entries]
            vid_ref_str = _format_ref_image_binding(vid_refs) or "遵循角色与场景描述"
            vid_prompt = _render_template_strict(
                prompts_cfg["shot_video"]["template"],
                {
                    "镜头序号": str(beat["index"]),
                    "角色参考图": vid_ref_str,
                    "替换角色名与外貌特征": "；".join(shot_feats) or "按本镜出场描述",
                    "角色身形比例": "；".join(shot_props) or "保持本镜人物比例",
                    "目标台词或剧情": f"音乐节拍点「{beat['music_cue']}」：{pat_text}",
                    "跨画风融合要求": style_bridge_desc,
                },
            )
            if sound_mode == "用角色预装干声说新台词":
                vid_prompt = re.sub(r"[，,；;。]?\s*无需生成背景音乐与对白[。.]?", "", vid_prompt).strip()
                if char_auds:
                    vid_prompt += f"\n【角色原生配音绑定】\n角色说话音色严格对齐 {_format_ref_audio_binding(char_auds)}。"
            gen_mode_2c = "多图配干声重拍" if sound_mode == "用角色预装干声说新台词" else "定妆图生视频"
            routes = _resolve_video_routes(policy, gen_mode_2c, effective_risk, target_dur, resolution, aspect_ratio, sound_mode, low_credit=low_credit)
            video_shots.append(
                {
                    "shot_id": bid_key,
                    "index": beat["index"],
                    "title": beat["title"],
                    "duration_sec": target_dur,
                    "importance": beat["importance"],
                    "generation_mode": gen_mode_2c,
                    "shot_state": "generate",
                    "status": "pending",
                    "is_hero_smoke_shot": bid_key == variant.get("hero_smoke_shot_id"),
                    "depends_on_design_id": None,
                    "depends_on_design_ids": [],
                    "ref_images": vid_refs,
                    "ref_audios": char_auds if sound_mode == "用角色预装干声说新台词" else [],
                    "prompt": vid_prompt,
                    "adapter_routes": routes,
                    "attempts": [],
                }
            )
            # NOTE: No hardcoded forced per-beat keyframe design images! Default to direct omni-reference ref2v;
            # Agent may call extract_style_frame + add_ref_image on demand for shared scene/prop reference images.

    # ----------------- CLASS 3: 角色/角色团自由演绎 -----------------
    elif cat == "角色自由演绎":
        world = bp["world_assets"]
        preset = world["story_presets"][0]
        effective_topic = topic or f"{preset['title']}：{preset['premise']}"
        scene_group = next(
            (sg for sg in world["permanent_scenes"] if sg["scene_group_id"] == preset["scene_group_id"]),
            world["permanent_scenes"][0],
        )
        scene_views = scene_group["views"]
        scene_summary = "；".join(f"{v['direction']}：{v['desc']}" for v in scene_views)
        scene_count = min(int(variant["default_scene_count"]), max_shots) if max_shots else int(variant["default_scene_count"])
        shot_dur = float(variant["default_shot_duration_sec"])

        script_stage = {
            "stage": "script_writer",
            "topic": effective_topic,
            "scene_group": scene_group["name"],
            "scene_group_id": scene_group["scene_group_id"],
            "status": "pending",
            "prompt": _render_template_strict(
                prompts_cfg["script_writer"]["template"],
                {
                    "新道具或主题": effective_topic,
                    "替换角色名与外貌特征": all_char_desc,
                    "场景空镜底图": scene_summary,
                    "镜头总数": str(scene_count),
                    "角色人设卡": all_persona,
                },
            ),
        }

        squad_imgs: list[dict[str, Any]] = []
        squad_auds: list[dict[str, Any]] = []
        for c in bound_chars:
            for v in _pick_views(c, ["三视图", "正面"], max_views=1):
                if _is_concrete_ref(v):
                    squad_imgs.append({"pack_id": c["pack_id"], "owner_name": c["canonical_name"], **v})
            if c.get("preloaded_audio"):
                local_auds = [a for a in c["preloaded_audio"] if _is_concrete_ref(a)]
                if local_auds:
                    squad_auds.append({"pack_id": c["pack_id"], "canonical_name": c["canonical_name"], **local_auds[0]})

        # NOTE: No hardcoded forced design_episode_key_visual or placeholder per-scene keyframes!
        # Agent may call add_ref_image anytime if specific scene/prop/character reference images are desired.
        for i in range(1, scene_count + 1):
            sid = f"scene_{i:02d}"
            sv = scene_views[(i - 1) % len(scene_views)]
            shot_refs: list[dict[str, Any]] = [dict(r) for r in squad_imgs]
            sv_entry = {
                "kind": "scene_direction_view",
                "scene_group_id": scene_group["scene_group_id"],
                "direction": sv["direction"],
                "role_tag": f"场景·{sv['direction']}",
                "owner_name": scene_group["name"],
                "cloud_asset_id": sv.get("cloud_asset_id", ""),
                "local_path": sv.get("local_path"),
                "desc": sv["desc"],
            }
            shot_refs.append(sv_entry)
            if _is_concrete_ref(sv_entry):
                scene_ref_str = f"{scene_group['name']}·{sv['direction']}（对应 [参考图{len(shot_refs)}]：{sv['desc']}）"
            else:
                _record_missing(
                    {
                        "shot_id": sid,
                        "asset_type": "常驻场景空镜底图",
                        "name": f"{scene_group['name']}·{sv['direction']}",
                        "reason": "模板未附带本地场景图；可按需用 add_ref_image 补充或直接由全能参考按场景描述生成",
                    }
                )
                scene_ref_str = f"{scene_group['name']}·{sv['direction']}（{sv['desc']}）"

            aud_ref_str = _format_ref_audio_binding(squad_auds)
            vid_prompt = _render_template_strict(
                prompts_cfg["shot_video"]["template"],
                {
                    "角色参考图": _format_ref_image_binding(shot_refs) or "遵循角色设定描述",
                    "替换角色名与外貌特征": all_char_desc,
                    "角色身形比例": all_char_props,
                    "场景空镜底图": scene_ref_str,
                    "角色预装干声": aud_ref_str or "AI 自动匹配角色自然对白声线",
                    "目标台词或剧情": f"[待 script_writer 回填第 {i} 幕（{shot_dur:g}s）分镜动作与台词剧本，主题：{effective_topic}]",
                    "跨画风融合要求": style_bridge_desc,
                },
            )
            gen_mode_3 = "多图配干声重拍" if sound_mode == "用角色预装干声说新台词" else "定妆图生视频"
            routes = _resolve_video_routes(policy, gen_mode_3, effective_risk, shot_dur, resolution, aspect_ratio, sound_mode, low_credit=low_credit)
            video_shots.append(
                {
                    "shot_id": sid,
                    "index": i,
                    "title": f"第 {i} 幕镜头（{sv['direction']}视角）",
                    "duration_sec": shot_dur,
                    "importance": "核心高光" if sid == variant.get("hero_smoke_shot_id") else "常规动作",
                    "generation_mode": gen_mode_3,
                    "shot_state": "generate",
                    "status": "pending",
                    "is_hero_smoke_shot": sid == variant.get("hero_smoke_shot_id"),
                    "depends_on_design_id": None,
                    "depends_on_design_ids": [],
                    "scene_group_id": scene_group["scene_group_id"],
                    "scene_direction": sv["direction"],
                    "scene_direction_view": sv,
                    "ref_images": shot_refs,
                    "ref_audios": [dict(a) for a in squad_auds] if sound_mode == "用角色预装干声说新台词" else [],
                    "prompt": vid_prompt,
                    "prompt_needs_script_fill": True,
                    "adapter_routes": routes,
                    "attempts": [],
                }
            )

    # Honor explicit hero_smoke_shot override if provided; otherwise ensure at least one active generate shot is marked
    if hero_smoke_shot and video_shots:
        valid_hs = [s["shot_id"] for s in video_shots]
        if hero_smoke_shot not in valid_hs:
            raise ValueError(f"未知 hero_smoke_shot='{hero_smoke_shot}'，合法镜头 ID 为: {valid_hs}")
        for sh in video_shots:
            sh["is_hero_smoke_shot"] = sh["shot_id"] == hero_smoke_shot
    elif video_shots and not any(s.get("is_hero_smoke_shot") and s.get("shot_state") == "generate" for s in video_shots):
        for sh in video_shots:
            if sh.get("shot_state") == "generate":
                sh["is_hero_smoke_shot"] = True
                break

    # Bind extra user-uploaded custom_refs (images / videos / BGM audio) and pre-plan scratch style frames / research images cleanly
    if resolved_custom_uploads:
        _attach_custom_uploads_to_shots(video_shots, design_image_stage, resolved_custom_uploads)
    if resolved_custom_frames:
        # Migrate pre-plan scratch style frames / research images into this run's style_frames/ and attach to generate shots
        run_sf_dir = run_dir_of(rid) / "style_frames"
        run_sf_dir.mkdir(parents=True, exist_ok=True)
        temp_state_snap = {"design_image_stage": design_image_stage}
        for cf in resolved_custom_frames:
            fid_cf = str(cf.get("frame_id") or f"rimg_{cf.get('research_image_id') or uuid.uuid4().hex[:8]}")
            cf["frame_id"] = fid_cf
            src_fp = Path(cf["local_path"])
            ext_cf = src_fp.suffix.lower() if src_fp.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp") else ".png"
            dst_fp = run_sf_dir / f"{fid_cf}{ext_cf}"
            if src_fp.exists() and src_fp.resolve() != dst_fp.resolve():
                shutil.copy2(src_fp, dst_fp)
                cf["local_path"] = str(dst_fp.resolve())
            for sh in video_shots:
                if sh.get("shot_state") == "generate":
                    if not any(
                        (r.get("frame_id") and r.get("frame_id") == fid_cf)
                        or (cf.get("research_image_id") and r.get("research_image_id") == cf.get("research_image_id"))
                        for r in sh.get("ref_images", [])
                    ):
                        sh.setdefault("ref_images", []).append(dict(cf))
                        _sync_shot_ref_index_block(sh, temp_state_snap)

    # Advise when dialogue sound mode is active but a bound primary character has no preloaded audio
    if sound_mode == "用角色预装干声说新台词":
        for c in bound_chars:
            has_aud = any(_is_concrete_ref(a) for a in (c.get("preloaded_audio") or []))
            if not has_aud:
                missing_assets.append(
                    {
                        "type": "missing_character_audio",
                        "pack_id": c["pack_id"],
                        "canonical_name": c["canonical_name"],
                        "message": f"角色「{c['canonical_name']}」目前为纯视觉设定（无预置干声），有声对白将由视频模型按角色设定与情绪原生自然配音开口（音色不固定）；如需固定专属音色，可上传参考干声或改选带预装干声角色。",
                    }
                )

    # Build post_assembly spec (combining timeline + editing preset)
    aligned_audio = None
    if variant.get("aligned_audio_track_id"):
        track = bp["reference_assets"].get("aligned_audio_tracks", {}).get(variant["aligned_audio_track_id"])
        if track and not track.get("reference_only"):
            aligned_audio = track
    custom_audio = next(
        (u for u in resolved_custom_uploads if u["kind"] == "audio" and _classify_upload_audio_role(u) == "bgm"),
        None,
    )
    if custom_audio and (not aligned_audio or not aligned_audio.get("local_path")):
        aligned_audio = {
            "asset_type": "用户上传音轨",
            "title": custom_audio["filename"],
            "duration_ms": int(round(float(custom_audio.get("duration_sec") or 0) * 1000)),
            "local_path": custom_audio["local_path"],
            "upload_id": custom_audio["upload_id"],
        }

    # Collect sfx_cues from either timeline.sfx_cues or tl_variant.audio_mix.tracks[*].sfx_cues
    sfx_cues = list(timeline.get("sfx_cues", []))
    for tr in tl_variant["audio_mix"].get("tracks", []):
        if tr.get("sfx_cues"):
            sfx_cues.extend(tr["sfx_cues"])

    has_any_source_clip = any(bool(s.get("source_clip_local") and Path(str(s["source_clip_local"])).exists()) for s in video_shots)
    state: dict[str, Any] = {
        "schema_version": RUN_STATE_SCHEMA,
        "shooting_ruleset": SHOOTING_RULESET,
        "plan_version": 1,
        "billing_scope_version": 1,
        "image_scope_version": 1,
        "video_scope_version": 1,
        "run_id": rid,
        "generation_settings": deepcopy(generation_settings),
        "conversation_id": eff_conv_id or None,
        "updream_project_id": eff_project_id or None,
        "updream_project_url": eff_project_url or None,
        "updream_project_name": eff_project_name or None,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "phase": "PLAN",
        "blueprint_id": bp["blueprint_id"],
        "blueprint_title": bp["title"],
        "template_category": cat,
        "source_video_mode": bp["source_video_mode"],
        "sound_mode": sound_mode,
        "variant_id": variant_id,
        "variant_title": variant["title"],
        "cast_mode": cast_mode,
        "blueprint_layers": comp_layers_bp,
        "cast_policy": cast_policy_bp,
        "slot_text_overrides": slot_text_overrides,
        "topic": topic,
        "resolution": resolution,
        "aspect_ratio": aspect_ratio,
        "effective_safety_risk_tier": effective_risk,
        "cross_domain_style_bridge": cross_domain,
        "style_bridge_desc": style_bridge_desc,
        "world_anchor": {
            "blueprint_id": bp["blueprint_id"],
            "title": bp["title"],
            "base_visual_style": (_world_style_override or {}).get("visual_domain") or bp.get("base_visual_style"),
            "base_visual_style_desc": (_world_style_override or {}).get("desc") or bp.get("base_visual_style_desc"),
            "asset_readiness": bp.get("asset_readiness", "placeholder"),
            "has_source_clips": has_any_source_clip,
        },
        "editing_preset_id": chosen_preset_id,
        "recommended_editing_presets": timeline.get("recommended_editing_presets", [chosen_preset_id]),
        "hook_title": hook_title or _clean_public_title(bp["title"]),
        "budget_cap": int(budget_cap),
        "credits_spent": 0,
        "missing_gaps": missing_gaps,
        "missing_assets": missing_assets,
        "style_frames": list(resolved_custom_frames),
        "bound_characters": [
            {
                **_bound_char_summary(c),
                "slot_id": next((sl for sl, cl in slot_chars.items() if any(x["pack_id"] == c["pack_id"] for x in cl)), None),
            }
            for c in bound_chars
        ],
        "script_stage": script_stage,
        "script_output": None,
        "design_image_stage": design_image_stage,
        "video_shots": video_shots,
        "subtitles": [],
        "post_assembly": {
            "duration_align_mode": timeline.get("duration_align_mode", "微变速卡点对齐"),
            "speed_bounds": timeline.get("speed_bounds", {"min_speed_factor": 0.75, "max_speed_factor": 1.35}),
            "video_sequence": tl_variant["video_sequence"],
            "audio_mix_rule": tl_variant["audio_mix"]["mix_rule"],
            "ducking_db": tl_variant["audio_mix"].get("ducking_db", -12.0),
            "audio_tracks": tl_variant["audio_mix"]["tracks"],
            "aligned_audio_track": aligned_audio,
            "sfx_cues": sfx_cues,
            "skip_shot_audio_policy": timeline.get("skip_shot_audio_policy", "trim_bgm_segment"),
            "subtitle_style_ref": timeline.get("subtitle_style_ref"),
        },
        "uploaded_assets": {},
        "custom_refs": resolved_custom_uploads,
        "qc_sheets": [],
        "post_outputs": [],
    }
    _sync_script(state, script_doc or {})
    if script_shots is not None:
        from .plan_storyboards import template
        template(state,script_shots,staging_bible,shared)
    from .design_settings import normalize_pending
    normalize_pending(state)
    _recompute_summary(state)
    if _persist:
        save_run_state(state)
    return state


def _namespace_segment_items(
    seg_state: dict[str, Any],
    seg_idx: int,
    seg_label: str,
    start_shot_index: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Namespace shot_ids & design_ids of a compiled segment so multiple blueprints merge collision-free."""
    prefix = f"seg{seg_idx}_"
    design_id_map: dict[str, str] = {}
    shot_id_map: dict[str, str] = {}

    for d in seg_state.get("design_image_stage", []):
        old_did = d["design_id"]
        design_id_map[old_did] = f"{prefix}{old_did}"
    for sh in seg_state.get("video_shots", []):
        old_sid = sh["shot_id"]
        shot_id_map[old_sid] = f"{prefix}{old_sid}"

    def remap_design_inputs(item):
        # Match shared.generation_scope.dependencies, including nested reference tokens.
        def remap(part):
            if isinstance(part, dict):
                return {key:remap(val) for key,val in part.items()}
            if isinstance(part, list):
                return [remap(val) for val in part]
            if isinstance(part, str) and part.startswith("design:"):
                original = part.removeprefix("design:")
                if original in design_id_map:
                    return "design:" + design_id_map[original]
            return part
        item.update(remap(item))
        if item.get("depends_on_design_id") in design_id_map:
            item["depends_on_design_id"] = design_id_map[item["depends_on_design_id"]]
        if "depends_on_design_ids" in item:
            item["depends_on_design_ids"] = [design_id_map.get(did,did) for did in item["depends_on_design_ids"] or []]

    designs_out: list[dict[str, Any]] = []
    for d in seg_state.get("design_image_stage", []):
        nd = json.loads(json.dumps(d))
        remap_design_inputs(nd)
        nd["design_id"] = design_id_map[d["design_id"]]
        if nd.get("shot_id") in shot_id_map:
            nd["shot_id"] = shot_id_map[nd["shot_id"]]
        nd["title"] = f"[{seg_label}] {nd.get('title', nd['design_id'])}"
        nd["bind_to_shots"] = [shot_id_map.get(sid, sid) for sid in nd.get("bind_to_shots", [])]
        nd["segment_index"] = seg_idx
        nd["segment_label"] = seg_label
        designs_out.append(nd)

    shots_out: list[dict[str, Any]] = []
    for offset, sh in enumerate(seg_state.get("video_shots", [])):
        nsh = json.loads(json.dumps(sh))
        nsh["shot_id"] = shot_id_map[sh["shot_id"]]
        if nsh.get("continue_from_shot"):
            nsh["continue_from_shot"] = shot_id_map[nsh["continue_from_shot"]]
        nsh["index"] = start_shot_index + offset
        nsh["segment_index"] = seg_idx
        nsh["segment_label"] = seg_label
        nsh["source_blueprint_id"] = seg_state.get("blueprint_id")
        nsh["source_blueprint_title"] = seg_state.get("blueprint_title")
        remap_design_inputs(nsh)
        shots_out.append(nsh)

    seq_out: list[dict[str, Any]] = []
    for item in seg_state.get("post_assembly", {}).get("video_sequence", []):
        if item["shot_id"] in shot_id_map:
            nitem = dict(item)
            nitem["shot_id"] = shot_id_map[item["shot_id"]]
            seq_out.append(nitem)
    if not seq_out:
        for nsh in shots_out:
            seq_out.append(
                {
                    "shot_id": nsh["shot_id"],
                    "target_duration_ms": int(round(float(nsh["duration_sec"]) * 1000)),
                    "transition_in": "硬切",
                    "transition_out": "硬切",
                }
            )

    sfx_out: list[dict[str, Any]] = []
    for cue in seg_state.get("post_assembly", {}).get("sfx_cues", []):
        if cue.get("at_shot_id") in shot_id_map:
            nc = dict(cue)
            nc["at_shot_id"] = shot_id_map[cue["at_shot_id"]]
            sfx_out.append(nc)

    return designs_out, shots_out, seq_out, sfx_out


def _init_blended_plan(
    run_id: str,
    segments: list[dict[str, Any]],
    default_slot_args: dict[str, Any],
    default_topic: str,
    resolution: str,
    style_id: str,
    editing_preset_id: str,
    budget_cap: int,
    low_credit: bool,
    hook_title: str,
    custom_refs: list[str],
    aspect_ratio: str,
    enable_audio: bool | None,
    world_anchor_segment: int | None,
    policy: dict[str, Any],
    shared: dict[str, Any],
    hero_smoke_shot: str = "",
    _persist: bool = True,
) -> dict[str, Any]:
    """Compose 2+ heterogeneous blueprints with unified primary world-style & single-variant character locking."""
    from .plan_storyboards import segment_script
    from shared.runtime_config import value as configured
    limit = configured('GENERATION_SCOPE_TARGET_LIMIT')
    if len(segments) > limit:
        raise ValueError('分段数量超过计划镜头上限')
    merged_rows, merged_cues = [], []
    elapsed_ms = 0
    remaining_bytes = configured('STORYBOARD_REVISION_STATE_BYTES')
    # 1. Pre-resolve blueprints to identify the primary world anchor (prefer explicit or first ready blueprint)
    seg_bps: list[dict[str, Any] | None] = [
        _resolve_blueprint_flexible(str(seg.get("blueprint_id") or "free_create")) for seg in segments
    ]
    anchor_idx = 1
    if world_anchor_segment is not None and 1 <= int(world_anchor_segment) <= len(segments):
        anchor_idx = int(world_anchor_segment)
    else:
        for i_bp, sbp in enumerate(seg_bps, start=1):
            if sbp and sbp.get("asset_readiness") == "ready":
                anchor_idx = i_bp
                break

    anchor_bp = seg_bps[anchor_idx - 1]
    anchor_world_style: dict[str, Any] | None = None
    if anchor_bp:
        anchor_world_style = {
            "visual_domain": anchor_bp.get("base_visual_style"),
            "desc": anchor_bp.get("base_visual_style_desc"),
            "bridge_mode": anchor_bp.get("default_cross_style_bridge"),
        }

    # 2. Pre-compute default run-wide character variant pins for segments WITHOUT explicit `#variant` pins
    # (segments that explicitly specify `#variant` / `@view` / dict variant keep their own variant for costume/form changes!)
    unified_char_pins: dict[str, str] = {}
    anchor_vdom = (anchor_world_style or {}).get("visual_domain")
    anchor_bridge = (anchor_world_style or {}).get("bridge_mode")
    def _is_non_char_slot(seg_bp_obj: dict[str, Any] | None, slot_key: str) -> bool:
        if not seg_bp_obj:
            return False
        layers = (seg_bp_obj.get("adaptability") or {}).get("composable_layers") or {}
        lk = str((layers.get(slot_key) or {}).get("kind") or "")
        if lk in ("rewritable_prop", "fixed_prop", "environment"):
            return True
        for sl_meta in seg_bp_obj.get("slots") or []:
            if sl_meta.get("slot_id") == slot_key:
                if sl_meta.get("slot_type") in ("核心道具", "场景") or sl_meta.get("layer_kind") in ("rewritable_prop", "fixed_prop", "environment"):
                    return True
        return False

    # Pass A: seed default pin from explicit default_slot_args or first segment's explicit pin (used ONLY by unpinned segments)
    for seg_i, seg in enumerate(segments):
        seg_bp_i = seg_bps[seg_i]
        seg_slots = {**default_slot_args, **(seg.get("slots") or {})}
        for slot_k, spec in seg_slots.items():
            if _is_non_char_slot(seg_bp_i, slot_k):
                continue
            explicit_pin = None
            raw_spec = ""
            if isinstance(spec, dict):
                raw_spec = str(spec.get("pack_id") or spec.get("id") or spec.get("character") or spec.get("name") or "").strip()
                explicit_pin = str(spec.get("variant") or spec.get("variant_id") or spec.get("view") or spec.get("view_id") or "").strip() or None
            else:
                raw_spec = str(spec or "").strip()
                for sep in ("#", "@"):
                    if sep in raw_spec:
                        left, right = raw_spec.split(sep, 1)
                        if left.strip() and right.strip():
                            raw_spec = left.strip()
                            explicit_pin = right.strip()
                            break
            if explicit_pin and raw_spec:
                resolved = _resolve_slot_character_flexible(spec, target_visual_domain=anchor_vdom, bridge_mode=anchor_bridge, has_style_override=bool(style_id))
                for c in resolved:
                    pid = c.get("pack_id")
                    if pid and not pid.startswith("adhoc_") and not pid.startswith("user_") and pid not in unified_char_pins:
                        lv = _ensure_locked_view(c)
                        unified_char_pins[pid] = (lv.get("variant_id") if lv else None) or explicit_pin
    # Pass B: lock remaining unpinned characters once against the primary world anchor visual domain
    for seg_i, seg in enumerate(segments):
        seg_bp_i = seg_bps[seg_i]
        seg_slots = {**default_slot_args, **(seg.get("slots") or {})}
        for slot_k, spec in seg_slots.items():
            if _is_non_char_slot(seg_bp_i, slot_k):
                continue
            resolved = _resolve_slot_character_flexible(
                spec,
                target_visual_domain=anchor_vdom,
                bridge_mode=anchor_bridge,
                has_style_override=bool(style_id),
            )
            for c in resolved:
                pid = c.get("pack_id")
                if pid and not pid.startswith("adhoc_") and not pid.startswith("user_") and pid not in unified_char_pins:
                    lv = _ensure_locked_view(c)
                    unified_char_pins[pid] = (lv.get("variant_id") if lv else None) or (lv.get("view_id") if lv else None) or "default"

    all_designs: list[dict[str, Any]] = []
    all_shots: list[dict[str, Any]] = []
    all_seq: list[dict[str, Any]] = []
    all_sfx: list[dict[str, Any]] = []
    all_chars: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    seg_meta: list[dict[str, Any]] = []
    script_prompts: list[str] = []
    seg_titles: list[str] = []
    all_missing_gaps: list[str] = []
    all_missing_assets: list[dict[str, Any]] = []
    aligned_audio = None
    first_ar = aspect_ratio
    explicit_preset = editing_preset_id
    segment_presets = []
    all_uploads: list[dict[str, Any]] = []
    seen_uids: set[str] = set()

    for idx, seg in enumerate(segments, start=1):
        seg_bp_id = str(seg.get("blueprint_id") or "free_create")
        seg_bp = seg_bps[idx - 1]
        seg_slots = {**default_slot_args, **(seg.get("slots") or {})}
        seg_refs = list(dict.fromkeys([*custom_refs, *(seg.get("custom_refs") or [])]))
        seg_ar = str(seg.get("aspect_ratio") or first_ar or "")
        seg_style_id = str(seg.get("style_id") or style_id)
        inherit_world = bool(seg.get("inherit_world_style", True))
        use_world_override = anchor_world_style if (inherit_world and not seg_style_id and anchor_world_style) else None
        is_borrow = bool(seg.get("borrow_structure_only")) or (
            idx != anchor_idx and seg_bp is not None and seg_bp.get("asset_readiness") == "placeholder"
        )
        seg_max_shots = int(seg["max_shots"]) if seg.get("max_shots") else None

        board = seg.get('_storyboard')
        if seg.get('storyboard_task_id') and not board:
            raise ValueError('分段分镜尚未经过原任务校验')
        artifact = board['artifact'] if board else {}
        seg_state = init_run_plan(
            script_shots=artifact.get('script_shots'),
            script_doc=artifact.get('script_doc'),
            staging_bible=artifact.get('staging_bible'),
            blueprint_id=seg_bp_id,
            variant_id=str(seg.get("variant_id") or ""),
            slot_args=seg_slots,
            topic=str(seg.get("topic") or default_topic),
            resolution=resolution,
            style_id=seg_style_id,
            editing_preset_id=str(seg.get("editing_preset_id") or editing_preset_id),
            budget_cap=budget_cap,
            low_credit=low_credit,
            max_shots=seg_max_shots,
            run_id=f"_seg_{idx}_{run_id}",
            hook_title=hook_title,
            custom_refs=seg_refs,
            aspect_ratio=seg_ar,
            enable_audio=seg.get("enable_audio") if seg.get("enable_audio") is not None else enable_audio,
            _world_style_override=use_world_override,
            _borrow_structure_only=is_borrow,
            _locked_views_override=unified_char_pins,
            generation_settings=policy.get('generation_settings'),
            _persist=False,
        )
        if not first_ar:
            first_ar = seg_state.get("aspect_ratio", "16:9")
        if seg_state.get("aspect_ratio") != first_ar:
            raise ValueError('每段画幅必须与合片画幅一致，请先确认统一画幅')
        if len(all_shots) + len(seg_state['video_shots']) > limit or len(all_designs) + len(seg_state['design_image_stage']) > limit:
            raise ValueError('混编方案的视频或定妆图数量超出计划上限')
        segment_presets.append(seg_state["editing_preset_id"])
        if seg.get("editing_preset_id") and not explicit_preset:
            explicit_preset = seg_state["editing_preset_id"]
        seg_label = str(seg.get("label") or f"第{idx}段·{seg_state['blueprint_title'][:14]}")
        seg_titles.append(seg_state["blueprint_title"])

        prefix = f"seg{idx}_"
        rows,cues,info = segment_script(seg,seg_state,prefix,elapsed_ms)
        elapsed_ms += sum(end-start for start,end in _shot_windows(seg_state).values())
        used,_ = state_io.measure([rows,cues,info,seg_state['video_shots'],seg_state['design_image_stage']],
                                  remaining_bytes)
        remaining_bytes -= used
        merged_rows.extend(rows)
        merged_cues.extend(cues)
        ds, shs, seqs, sfxs = _namespace_segment_items(seg_state, idx, seg_label, start_shot_index=len(all_shots) + 1)
        all_designs.extend(ds)
        all_shots.extend(shs)
        all_seq.extend(seqs)
        all_sfx.extend(sfxs)

        for mg in seg_state.get("missing_gaps", []):
            all_missing_gaps.append(f"[{seg_label}] {mg}")
        for ma in seg_state.get("missing_assets", []):
            nma = dict(ma)
            if nma.get("shot_id"):
                nma["shot_id"] = f"{prefix}{nma['shot_id']}"
            nma["segment_index"] = idx
            nma["segment_label"] = seg_label
            all_missing_assets.append(nma)

        for c in seg_state.get("bound_characters", []):
            if c["pack_id"] not in seen_cids:
                all_chars.append(c)
                seen_cids.add(c["pack_id"])
        for u in seg_state.get("custom_refs", []):
            if isinstance(u, dict) and u.get("upload_id") and u["upload_id"] not in seen_uids:
                all_uploads.append(u)
                seen_uids.add(u["upload_id"])
        if aligned_audio is None:
            cand_aud = seg_state.get("post_assembly", {}).get("aligned_audio_track")
            if cand_aud and cand_aud.get("local_path"):
                aligned_audio = cand_aud
        if not board and seg_state.get("script_stage") and seg_state["script_stage"].get("prompt"):
            script_prompts.append(f"【{seg_label}】\n{seg_state['script_stage']['prompt']}")
        seg_meta.append(
            {
                **info,
                "segment_index": idx,
                "label": seg_label,
                "blueprint_id": seg_state["blueprint_id"],
                "blueprint_title": seg_state["blueprint_title"],
                "safety_risk_tier": seg_state.get("effective_safety_risk_tier", "standard"),
                "asset_readiness": (seg_bp or {}).get("asset_readiness", "free_create"),
                "is_world_anchor": idx == anchor_idx,
                "borrow_structure_only": is_borrow,
                "shot_ids": [s["shot_id"] for s in shs],
            }
        )

    # Ensure exactly one hero smoke shot across the unified plan (honoring explicit hero_smoke_shot when set)
    if hero_smoke_shot and all_shots:
        valid_b_sids = [s["shot_id"] for s in all_shots]
        if hero_smoke_shot not in valid_b_sids:
            raise ValueError(f"未知 hero_smoke_shot='{hero_smoke_shot}'，合法镜头 ID 为: {valid_b_sids}")
        for sh in all_shots:
            sh["is_hero_smoke_shot"] = sh["shot_id"] == hero_smoke_shot
    else:
        hero_picked = False
        for sh in all_shots:
            if sh["shot_state"] == "generate" and sh.get("is_hero_smoke_shot") and not hero_picked:
                hero_picked = True
            else:
                sh["is_hero_smoke_shot"] = False
        if not hero_picked:
            for sh in all_shots:
                if sh["shot_state"] == "generate":
                    sh["is_hero_smoke_shot"] = True
                    break

    blended_title = " × ".join(dict.fromkeys(seg_titles))[:64] or (default_topic or "多段融合创作方案")
    has_dialogue = any(
        s.get("generation_mode") == "多图配干声重拍"
        or bool((s.get("adapter_routes") or {}).get("primary", {}).get("params", {}).get("sound"))
        for s in all_shots
    )
    # The blended timeline below ducks background music when dialogue is present.
    keep_audio = {"人声压低背景音", "等音量叠加", "inherit_template"}
    chosen_preset = explicit_preset or next(
        (key for key in segment_presets
         if not has_dialogue or shared["editing_presets"][key]["audio_mix"]["mix_rule"] in keep_audio),
        "edit_comic_drama_landscape",
    )
    has_any_source_clip = any(bool(s.get("source_clip_local") and Path(str(s["source_clip_local"])).exists()) for s in all_shots)
    resolved_style_desc = (
        shared["styles"][style_id]["prompt_desc"]
        if style_id in shared["styles"]
        else (
            f"全片以主世界观「{anchor_bp['title']}」（{anchor_bp['base_visual_style']}：{anchor_bp['base_visual_style_desc']}）统一画风"
            if anchor_bp
            else "全片保持统一画风与光影质感"
        )
    )

    risk_order = {"low": 0, "standard": 1, "medium_live_action": 2, "high_tactical_ip": 3, "high_copyright_ip": 3}
    blended_risk = "standard"
    for sm in seg_meta:
        sr = str(sm.get("safety_risk_tier") or "standard")
        if risk_order.get(sr, 0) > risk_order.get(blended_risk, 0):
            blended_risk = sr
    for bc in all_chars:
        cr = str(bc.get("safety_risk_tier") or "low")
        if risk_order.get(cr, 0) > risk_order.get(blended_risk, 0):
            blended_risk = cr

    state: dict[str, Any] = {
        "schema_version": RUN_STATE_SCHEMA,
        "shooting_ruleset": SHOOTING_RULESET,
        "generation_settings": deepcopy(policy.get('generation_settings')),
        "plan_version": 1,
        "billing_scope_version": 1,
        "image_scope_version": 1,
        "video_scope_version": 1,
        "run_id": run_id,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "phase": "PLAN",
        "blueprint_id": "blended_plan",
        "blueprint_title": blended_title,
        "template_category": "多段融合方案",
        "source_video_mode": "多段混合编排",
        "sound_mode": "用角色预装干声说新台词" if has_dialogue else "纯音乐后期贴回",
        "variant_id": f"blend_{len(segments)}seg_{len(all_shots)}shot",
        "variant_title": f"{len(segments)} 段融合方案（共 {len(all_shots)} 镜）",
        "topic": default_topic or blended_title,
        "resolution": resolution,
        "aspect_ratio": first_ar or "16:9",
        "effective_safety_risk_tier": blended_risk,
        "cross_domain_style_bridge": bool(style_id or anchor_bp),
        "style_bridge_desc": resolved_style_desc,
        "world_anchor": (
            {
                "segment_index": anchor_idx,
                "blueprint_id": anchor_bp["blueprint_id"],
                "title": anchor_bp["title"],
                "base_visual_style": anchor_bp.get("base_visual_style"),
                "base_visual_style_desc": anchor_bp.get("base_visual_style_desc"),
                "asset_readiness": anchor_bp.get("asset_readiness", "placeholder"),
                "has_source_clips": has_any_source_clip,
            }
            if anchor_bp
            else None
        ),
        "editing_preset_id": chosen_preset,
        "recommended_editing_presets": list(shared["editing_presets"].keys()),
        "hook_title": hook_title or blended_title,
        "budget_cap": int(budget_cap),
        "credits_spent": 0,
        "missing_gaps": all_missing_gaps,
        "missing_assets": all_missing_assets,
        "style_frames": [],
        "segments": seg_meta,
        "bound_characters": all_chars,
        "script_stage": (
            {
                "stage": "blended_script",
                "topic": default_topic or blended_title,
                "status": "pending" if script_prompts else "completed",
                "prompt": "\n\n".join(script_prompts),
            }
            if script_prompts or merged_rows
            else None
        ),
        "script_output": merged_rows or None,
        "design_image_stage": all_designs,
        "video_shots": all_shots,
        "subtitles": merged_cues,
        "post_assembly": {
            "duration_align_mode": "保留生成原时长",
            "speed_bounds": {"min_speed_factor": 0.85, "max_speed_factor": 1.2},
            "video_sequence": all_seq,
            "audio_mix_rule": "人声压低背景音" if has_dialogue else "静音原视频声音",
            "ducking_db": -14.0,
            "audio_tracks": [],
            "aligned_audio_track": aligned_audio,
            "sfx_cues": all_sfx,
            "skip_shot_audio_policy": "keep_dialogue_flow",
            "subtitle_style_ref": "sub_comic_dialogue",
        },
        "uploaded_assets": {},
        "custom_refs": all_uploads,
        "qc_sheets": [],
        "post_outputs": [],
    }
    from .design_settings import normalize_pending
    normalize_pending(state)
    _recompute_summary(state)
    if _persist:
        save_run_state(state)
    return state


def _attach_custom_uploads_to_shots(
    video_shots: list[dict[str, Any]],
    design_image_stage: list[dict[str, Any]],
    custom_uploads: list[dict[str, Any]],
) -> None:
    """Attach extra user-uploaded reference images/videos/audios into shots & design tasks cleanly."""
    img_uploads = [u for u in custom_uploads if u["kind"] == "image"]
    vid_uploads = [u for u in custom_uploads if u["kind"] == "video"]
    aud_uploads = [u for u in custom_uploads if u["kind"] == "audio"]

    for d in design_image_stage:
        existing_ids = {r.get("upload_id") for r in d.get("ref_images", []) if r.get("upload_id")}
        for u in img_uploads:
            if u["upload_id"] not in existing_ids:
                d.setdefault("ref_images", []).append(
                    {
                        "kind": "user_upload_image",
                        "upload_id": u["upload_id"],
                        "role_tag": u.get("role_tag", "参考图"),
                        "owner_name": u["filename"],
                        "local_path": u["local_path"],
                        "cloud_asset_id": f"upload://{u['upload_id']}",
                        "desc": u.get("note") or f"用户上传参考图({u['filename']})",
                    }
                )

    for idx, sh in enumerate(video_shots):
        if sh.get("shot_state") != "generate":
            continue
        existing_ids = {r.get("upload_id") for r in sh.get("ref_images", []) if r.get("upload_id")}
        added_refs = []
        for u in img_uploads:
            if u["upload_id"] not in existing_ids:
                rtag = str(u.get("role_tag") or "参考图").strip()
                # Strictly respect explicit layer_role / role_tag (NEVER guess scene role from filename!)
                explicit_layer = str(u.get("layer_role") or "").strip().lower()
                is_scene = explicit_layer == "scene" or rtag in ("场景", "场景参考图", "场景空镜", "背景空镜", "scene")
                entry = {
                    "kind": "user_upload_image",
                    "upload_id": u["upload_id"],
                    "role_tag": rtag,
                    "layer_role": "scene" if is_scene else (explicit_layer or None),
                    "owner_name": Path(u["filename"]).stem or u["filename"],
                    "local_path": u["local_path"],
                    "cloud_asset_id": f"upload://{u['upload_id']}",
                    "desc": u.get("note") or f"用户上传参考图({u['filename']})",
                    "from_custom_ref": True,
                }
                sh.setdefault("ref_images", []).append(entry)
                added_refs.append((len(sh["ref_images"]), entry))
        if added_refs:
            if isinstance(sh.get("shot_spec"), dict) and not sh.get("custom_prompt_override"):
                # Recompile via shot_compiler so custom/scene uploads are rendered natively inside 【主体与场景绑定】
                # and survive executor._submission_prompt() recompilation!
                recompile_shot(sh)
            else:
                _sync_shot_ref_index_block(sh)

        # Bind uploaded video clip strictly 1-to-1 (or single clip when only 1 target shot); NEVER modulo-cycle multiple videos!
        if vid_uploads and not sh.get("source_clip_local"):
            if idx < len(vid_uploads):
                v = vid_uploads[idx]
                sh["source_clip_local"] = v["local_path"]
                sh["source_clip_asset_id"] = f"upload://{v['upload_id']}"

        # Bind uploaded voice audio ONLY when explicitly voice-tagged (never attach BGM tracks as character ref_audios!)
        if aud_uploads and sh.get("generation_mode") == "多图配干声重拍":
            existing_a = {a.get("upload_id") for a in sh.get("ref_audios", []) if a.get("upload_id")}
            for a in aud_uploads:
                if _classify_upload_audio_role(a) == "bgm":
                    continue
                if a["upload_id"] not in existing_a:
                    sh.setdefault("ref_audios", []).append(
                        {
                            "kind": "user_upload_audio",
                            "upload_id": a["upload_id"],
                            "canonical_name": a.get("note") or Path(a["filename"]).stem,
                            "local_path": a["local_path"],
                            "cloud_asset_id": f"upload://{a['upload_id']}",
                            "duration_sec": a.get("duration_sec", 0.0),
                            "desc": a.get("note") or f"用户上传参考干声({a['filename']})",
                        }
                    )


def _slice_uploaded_clip_for_shot(src_path: str, dst_path: Path, start_sec: float, end_sec: float) -> bool:
    """Physically slice a segment [start_sec, end_sec] from a user-uploaded video so each shot gets its own clip."""
    import subprocess

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-ss", f"{max(0.0, start_sec):.3f}",
            "-to", f"{max(start_sec + 0.5, end_sec):.3f}",
            "-i", str(src_path),
            "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-movflags", "+faststart",
            str(dst_path),
        ],
        capture_output=True,
        timeout=45,
    )
    return r.returncode == 0 and dst_path.exists() and dst_path.stat().st_size > 1024


def _resolve_chain_root(shots: list[dict[str, Any]], start_shot: dict[str, Any]) -> dict[str, Any]:
    """Walk continue_from_shot back to the earliest uncompleted shot in the relay chain."""
    by_id = {str(s.get("shot_id") or ""): s for s in shots if s.get("shot_id")}
    cur = start_shot
    seen: set[str] = {str(cur.get("shot_id") or "")}
    while True:
        prev_id = str(cur.get("continue_from_shot") or "").strip()
        if not prev_id or prev_id in seen:
            break
        prev_sh = by_id.get(prev_id)
        if not prev_sh or prev_sh.get("status") == "completed":
            break
        seen.add(prev_id)
        cur = prev_sh
    return cur


def _select_free_create_hero_shot(shots: list[dict[str, Any]], hero_smoke_shot: str) -> None:
    """Pick hero_smoke_shot cleanly: explicit param -> explicit flag (chain-safe) -> first independent speaking shot -> shot 1."""
    if hero_smoke_shot:
        valid_sids = [s["shot_id"] for s in shots]
        if hero_smoke_shot not in valid_sids:
            raise ValueError(f"未知 hero_smoke_shot='{hero_smoke_shot}'，合法镜头 ID 为: {valid_sids}")
        for s in shots:
            s["is_hero_smoke_shot"] = s["shot_id"] == hero_smoke_shot
    elif shots:
        explicit = next((s for s in shots if s.get("is_hero_smoke_shot")), None)
        if explicit is not None:
            chosen_hero = _resolve_chain_root(shots, explicit)
            for s in shots:
                s["is_hero_smoke_shot"] = s["shot_id"] == chosen_hero["shot_id"]
        else:
            independent = [s for s in shots if not str(s.get("continue_from_shot") or "").strip()]
            pool = independent or shots
            chosen_hero = next(
                (s for s in pool if s.get("dialogue_text") or s.get("speakers") or s.get("ref_audios")),
                pool[0],
            )
            chosen_hero["is_hero_smoke_shot"] = True
            chosen_hero["importance"] = "核心高光"


def _init_free_create_plan(
    run_id: str,
    topic: str,
    resolution: str,
    style_id: str,
    editing_preset_id: str,
    budget_cap: int,
    max_shots: int,
    hook_title: str,
    policy: dict[str, Any],
    shared: dict[str, Any],
    custom_uploads: list[dict[str, Any]] | None = None,
    custom_frames: list[dict[str, Any]] | None = None,
    slot_args: dict[str, Any] | None = None,
    aspect_ratio: str = "",
    enable_audio: bool | None = None,
    world_style_override: dict[str, Any] | None = None,
    research_ref_id: str = "",
    script_shots: list[dict[str, Any]] | None = None,
    hero_smoke_shot: str = "",
    _persist: bool = True,
    script_doc: dict[str, Any] | None = None,
    staging_bible: dict[str, Any] | str | None = None,
) -> dict[str, Any]:
    research_analysis: dict[str, Any] | None = None
    if str(research_ref_id or "").strip():
        from .web_research import load_research_analysis

        research_analysis = load_research_analysis(str(research_ref_id).strip())

    # Validate explicit style_id and editing_preset_id strictly (never silently fall back on typos!)
    if style_id and style_id not in shared["styles"]:
        raise ValueError(f"未知 style_id='{style_id}'，合法候选项为: {sorted(shared['styles'].keys())}")
    if editing_preset_id and editing_preset_id not in shared["editing_presets"]:
        raise ValueError(
            f"未知 editing_preset_id='{editing_preset_id}'，合法候选项为: {sorted(shared['editing_presets'].keys())}"
        )

    custom_uploads = list(custom_uploads or [])
    custom_frames = list(custom_frames or [])
    if research_analysis and research_analysis.get("media_ownership") == "user_uploaded":
        ref_uid = str(research_analysis.get("user_upload_id") or "").strip()
        if ref_uid and not any(u.get("upload_id") == ref_uid for u in custom_uploads):
            try:
                custom_uploads.append(get_upload(ref_uid))
            except FileNotFoundError:
                pass

    img_uploads = [u for u in custom_uploads if u["kind"] == "image"]
    vid_uploads = [u for u in custom_uploads if u["kind"] == "video"]
    aud_uploads = [u for u in custom_uploads if u["kind"] == "audio"]

    # Fill smart defaults from Stage-2 research analysis when caller did not override explicitly
    if research_analysis:
        if staging_bible is None and research_analysis.get("staging_layout"):
            staging_bible = {
                "setting": str(research_analysis.get("scene_env") or ""),
                "layout_axes": str(research_analysis.get("staging_layout") or ""),
            }
        if not topic:
            topic = str(research_analysis.get("title") or "参考视频二创短片")
        if not editing_preset_id:
            rec_ep = str(research_analysis.get("recommended_editing_preset_id") or "")
            editing_preset_id = rec_ep if rec_ep in shared["editing_presets"] else "edit_comic_drama_landscape"
        if not aspect_ratio:
            aspect_ratio = str(research_analysis.get("aspect_ratio") or "16:9")
    topic = topic or "原创脑洞短片"
    if not editing_preset_id:
        editing_preset_id = "edit_comic_drama_landscape"
    aspect_ratio = aspect_ratio or "16:9"

    # Resolve any optional character slots passed into free_create
    bound_chars: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    styles = shared["styles"]
    staging = staging_bible if isinstance(staging_bible, dict) else {}
    style_hints = (staging.get("target_style"), ((script_doc or {}).get("video_specs") or {}).get("style_name"),
                   staging.get("lighting_and_style"), staging.get("lighting_key"))
    has_explicit_style_hint = any(str(h or "").strip() for h in style_hints)
    if not style_id and world_style_override is None:
        style_id = _match_style_id(styles, *style_hints)
    style = styles.get(style_id, {})
    target_vdom = str((world_style_override or {}).get("visual_domain") or style.get("visual_domain") or "").strip() or None
    slot_packs: dict[str, set[str]] = {}
    for slot, spec in (slot_args or {}).items():
        slot_packs[slot] = set()
        for c in _resolve_slot_character_flexible(spec, target_visual_domain=target_vdom):
            slot_packs[slot].add(c["pack_id"])
            if c["pack_id"] not in seen_cids:
                bound_chars.append(c)
                seen_cids.add(c["pack_id"])

    norm_script_shots = [dict(s) for s in (script_shots or []) if isinstance(s, dict)]
    if not style_id and world_style_override is None:
        domains = {str(c.get("visual_domain") or "").strip() for c in bound_chars} - {"", "混合风格"}
        cast_domain = next(iter(domains)) if len(domains) == 1 else ""
        has_storyboard = (
            bool(staging.get("storyboard_attached"))
            or bool(staging.get("lighting_and_style"))
            or any(s.get("raw_prompt") for s in norm_script_shots)
        )
        recommended = (research_analysis or {}).get("recommended_style_id")
        if not has_storyboard and not has_explicit_style_hint and recommended in styles:
            source_domain = styles[recommended].get("visual_domain")
            if not domains or domains == {source_domain}:
                style_id = recommended
        if not style_id and cast_domain and not has_explicit_style_hint:
            style_id = _match_style_id(styles, cast_domain)
        style = styles.get(style_id, {})
        target_vdom = style.get("visual_domain") or None

    if world_style_override and world_style_override.get("desc"):
        style_desc = str(world_style_override["desc"])
    elif style:
        style_desc = str(style.get("prompt_desc") or "")
    else:
        style_desc = ""

    # Compute true safety risk tier from bound characters (NEVER downgrade high-risk IPs to "low"!)
    risk_order = {"low": 0, "standard": 1, "medium_live_action": 2, "high_tactical_ip": 3, "high_copyright_ip": 3}
    free_effective_risk = "low"
    for c in bound_chars:
        cr = str(c.get("safety_risk_tier") or "low")
        if risk_order.get(cr, 0) > risk_order.get(free_effective_risk, 0):
            free_effective_risk = cr

    research_shots = list((research_analysis or {}).get("shots") or (research_analysis or {}).get("draft_shot_specs") or [])

    if enable_audio is None:
        if norm_script_shots and any(
            str(s.get("dialogue") or s.get("new_dialogue") or "").strip()
            or bool(s.get("dialogue_lines"))
            or bool(s.get("native_bgm") is True or s.get("voice_direction") or s.get("audio_prompt"))
            or bool(s.get("speakers"))
            or bool(s.get("speaker"))
            for s in norm_script_shots
        ):
            enable_audio = True
        elif research_analysis:
            ap = str(research_analysis.get("audio_profile") or "")
            has_dlg = any(str(rs.get("dialogue_suggestion") or "").strip() for rs in research_shots)
            enable_audio = bool(has_dlg and (not ap or ap in ("dialogue_driven", "mixed")))

    char_img_refs: list[dict[str, Any]] = []
    char_aud_refs: list[dict[str, Any]] = []
    bound_upload_ids: set[str] = set()
    for c in bound_chars:
        for v in _pick_views(c, ["三视图", "正面"], max_views=1):
            if _is_concrete_ref(v):
                char_img_refs.append({"pack_id": c["pack_id"], "owner_name": c["canonical_name"], **v})
                if v.get("upload_id"):
                    bound_upload_ids.add(str(v["upload_id"]))
        if enable_audio and c.get("preloaded_audio"):
            local_auds = [a for a in c["preloaded_audio"] if _is_concrete_ref(a)]
            if local_auds:
                char_aud_refs.append({"pack_id": c["pack_id"], "canonical_name": c["canonical_name"], **local_auds[0]})
    sound_mode = "用角色预装干声说新台词" if enable_audio else "纯音乐后期贴回"

    shots = []
    seq = []
    init_subtitles: list[dict[str, Any]] = []
    cursor_ms = 0
    design_stage: list[dict[str, Any]] = []

    if norm_script_shots:
        effective_max_shots = min(len(norm_script_shots), max_shots) if (max_shots and max_shots > 0) else len(norm_script_shots)
        norm_script_shots = norm_script_shots[:effective_max_shots]
    elif research_shots:
        effective_max_shots = min(len(research_shots), max_shots) if (max_shots and max_shots > 0) else len(research_shots)
        research_shots = research_shots[:effective_max_shots]
    else:
        effective_max_shots = max_shots if (max_shots and max_shots > 0) else 3

    # Build deterministic slot_bindings for shot_compiler, preserving explicit caller slot keys so
    # present_slots and downstream replace_slot(slot_id=...) match the exact keys passed to plan_init.
    detected_slots = list((research_analysis or {}).get("detected_cast_slots") or [])
    detected_by_id = {
        str(ds.get("slot_id") or "").strip(): ds
        for ds in detected_slots
        if isinstance(ds, dict) and str(ds.get("slot_id") or "").strip()
    }
    char_by_pid = {c["pack_id"]: c for c in bound_chars}
    slot_bindings_template: dict[str, list[dict[str, Any]]] = {}
    if slot_packs:
        for idx_s, (sl_key, pids) in enumerate(slot_packs.items()):
            sl_id = str(sl_key).strip() or f"Slot_Lead_{chr(65 + idx_s)}"
            sl_meta = detected_by_id.get(sl_id) or (detected_slots[idx_s] if idx_s < len(detected_slots) else {})
            for pid in pids:
                c = char_by_pid.get(pid)
                if not c:
                    continue
                slot_bindings_template.setdefault(sl_id, []).append(
                    {
                        "pack_id": c["pack_id"],
                        "name": c["canonical_name"],
                        "anchor": str(sl_meta.get("original_anchor") or ""),
                        "features": c.get("appearance_features") or "",
                        "proportions": c.get("absolute_proportions") or "",
                    }
                )
    else:
        for idx_c, c in enumerate(bound_chars):
            sl_meta = detected_slots[idx_c] if idx_c < len(detected_slots) else {}
            sl_id = str(sl_meta.get("slot_id") or f"Slot_Lead_{chr(65 + idx_c)}")
            slot_bindings_template.setdefault(sl_id, []).append(
                {
                    "pack_id": c["pack_id"],
                    "name": c["canonical_name"],
                    "anchor": str(sl_meta.get("original_anchor") or ""),
                    "features": c.get("appearance_features") or "",
                    "proportions": c.get("absolute_proportions") or "",
                }
            )

    norm_script_shots = design_bindings.resolve_slots(norm_script_shots, slot_bindings_template)
    voice_upload_auds = [
        {
            "kind": "user_upload_audio",
            "upload_id": a["upload_id"],
            "audio_id": a["upload_id"],
            "canonical_name": a.get("note") or Path(a["filename"]).stem,
            "local_path": a["local_path"],
            "cloud_asset_id": f"upload://{a['upload_id']}",
            "duration_sec": a.get("duration_sec", 0.0),
            "desc": a.get("note") or f"用户上传参考干声({a['filename']})",
        }
        for a in aud_uploads
        if _classify_upload_audio_role(a) != "bgm"
    ]

    for i in range(1, effective_max_shots + 1):
        sid = str((norm_script_shots[i - 1].get("shot_id") if i - 1 < len(norm_script_shots) else None) or f"shot_{i:02d}")
        sc_shot = norm_script_shots[i - 1] if i - 1 < len(norm_script_shots) else None
        if sc_shot is not None:
            sc_shot["shot_id"] = sid
        r_shot = research_shots[i - 1] if (not sc_shot and i - 1 < len(research_shots)) else None
        use_vid = vid_uploads[i - 1] if i - 1 < len(vid_uploads) else (vid_uploads[0] if ((r_shot or sc_shot) and len(vid_uploads) == 1) else None)
        if sc_shot and float(sc_shot.get("duration_sec") or 0) > 0:
            dur = round(float(sc_shot["duration_sec"]), 2)
        elif r_shot and float(r_shot.get("duration_sec") or 0) > 0:
            dur = round(float(r_shot["duration_sec"]), 2)
        elif use_vid and use_vid.get("duration_sec", 0) > 1.0:
            dur = round(float(use_vid["duration_sec"]), 2)
        else:
            dur = 5.0

        # Visible cast is independent of speakers (including off-screen dialogue).
        present = (sc_shot or {}).get("present_slots")
        visible = seen_cids
        if present is not None:
            if not isinstance(present, list) or any(not isinstance(sl, str) for sl in present):
                raise ValueError(f"{sid} 的 present_slots 须为 slots 中的槽位名列表，可用槽位 {list(slot_packs)}")
            if slot_packs:
                if any(sl not in slot_packs for sl in present):
                    raise ValueError(f"{sid} 的 present_slots 须为 slots 中的槽位名列表，可用槽位 {list(slot_packs)}")
                visible = {pid for sl in present for pid in slot_packs[sl]}
            else:
                visible = set()
        user_img_refs = [dict(r) for r in char_img_refs if r["pack_id"] in visible]
        seen_upl_in_shot = set(bound_upload_ids)
        for u in img_uploads:
            if u["upload_id"] in seen_upl_in_shot:
                continue
            seen_upl_in_shot.add(u["upload_id"])
            rtag = str(u.get("role_tag") or "参考图").strip()
            explicit_layer = str(u.get("layer_role") or "").strip().lower()
            is_scene = explicit_layer == "scene" or rtag in ("场景", "场景参考图", "场景空镜", "背景空镜", "scene")
            user_img_refs.append(
                {
                    "kind": "user_upload_image",
                    "upload_id": u["upload_id"],
                    "role_tag": rtag,
                    "layer_role": "scene" if is_scene else (explicit_layer or None),
                    "owner_name": Path(u["filename"]).stem or u["filename"],
                    "local_path": u["local_path"],
                    "cloud_asset_id": f"upload://{u['upload_id']}",
                    "desc": u.get("note") or f"用户上传参考图({u['filename']})",
                    "from_custom_ref": True,
                }
            )
        for cf in custom_frames:
            user_img_refs.append(dict(cf))

        # Extract per-shot speakers, dialogue_lines, dialogue_mode & audio_id selections
        raw_speakers: list[Any] = []
        dl_lines: list[str] = []
        shot_speaker_audio_map: dict[str, str] = {}
        shot_dialogue_mode = "spoken"
        if sc_shot:
            if sc_shot.get("dialogue_mode") is not None:
                shot_dialogue_mode = _validate_dialogue_mode(sc_shot.get("dialogue_mode"))
            if isinstance(sc_shot.get("speaker_audios"), dict):
                shot_speaker_audio_map.update({str(k): str(v) for k, v in sc_shot["speaker_audios"].items()})
            if isinstance(sc_shot.get("speakers"), list):
                raw_speakers.extend(sc_shot["speakers"])
            if sc_shot.get("speaker"):
                if sc_shot.get("audio_id"):
                    raw_speakers.append({"speaker": sc_shot["speaker"], "audio_id": sc_shot["audio_id"]})
                else:
                    raw_speakers.append(sc_shot["speaker"])
            if isinstance(sc_shot.get("dialogue_lines"), list):
                for dl_item in sc_shot["dialogue_lines"]:
                    if isinstance(dl_item, dict):
                        sp_d = str(dl_item.get("speaker") or "").strip()
                        txt_d = str(dl_item.get("text") or "").strip()
                        aid_d = str(dl_item.get("audio_id") or dl_item.get("voice_id") or "").strip()
                        if sp_d:
                            raw_speakers.append({"speaker": sp_d, "audio_id": aid_d} if aid_d else sp_d)
                        if txt_d:
                            dl_lines.append(f"{sp_d}：{txt_d}" if sp_d else txt_d)
                    elif str(dl_item).strip():
                        dl_lines.append(str(dl_item).strip())

        dlg_text_sc = str((sc_shot or {}).get("dialogue") or (sc_shot or {}).get("new_dialogue") or "").strip()
        if not dlg_text_sc and dl_lines:
            dlg_text_sc = "\n".join(dl_lines)

        explicit_sc_ref_audios = sc_shot.get("ref_audios") if (sc_shot and "ref_audios" in sc_shot) else None
        shot_has_dlg = bool(
            dlg_text_sc
            or (sc_shot or {}).get("native_bgm") is True
            or (sc_shot or {}).get("voice_direction")
            or (sc_shot or {}).get("audio_prompt")
            or raw_speakers
            or (isinstance(explicit_sc_ref_audios, list) and len(explicit_sc_ref_audios) > 0)
            or (r_shot and enable_audio and str(r_shot.get("dialogue_suggestion") or "").strip())
        )
        if sc_shot and sc_shot.get("enable_audio") is not None:
            shot_audio_on = bool(sc_shot["enable_audio"])
        elif sc_shot:
            shot_audio_on = bool(shot_has_dlg)
        else:
            shot_audio_on = bool(enable_audio or shot_has_dlg)

        norm_speakers: list[str] = []
        explicit_ref_aud_flag = False
        if shot_audio_on:
            if explicit_sc_ref_audios is not None:
                # LLM explicitly specified exact voice refs (or [] for model-native voice)
                temp_st_init = {
                    "blueprint_id": "free_create",
                    "bound_characters": [_bound_char_summary(c) for c in bound_chars],
                    "video_shots": [{"ref_audios": voice_upload_auds}],
                    "custom_refs": list(custom_uploads),
                }
                shot_auds = _resolve_audio_ref_specs(temp_st_init, list(explicit_sc_ref_audios))
                explicit_ref_aud_flag = True
                if raw_speakers:
                    norm_speakers, _ = _build_speaker_audios_for_shot(
                        raw_speakers, bound_chars, existing_auds=voice_upload_auds, speaker_audio_map=shot_speaker_audio_map
                    )
            elif raw_speakers:
                norm_speakers, shot_auds = _build_speaker_audios_for_shot(
                    raw_speakers,
                    bound_chars,
                    existing_auds=voice_upload_auds,
                    speaker_audio_map=shot_speaker_audio_map,
                )
            else:
                inferred_sc_sps = _extract_dialogue_speaker_prefixes(dlg_text_sc) if dlg_text_sc else []
                if inferred_sc_sps:
                    _, shot_auds = _build_speaker_audios_for_shot(
                        inferred_sc_sps,
                        bound_chars,
                        existing_auds=voice_upload_auds,
                        speaker_audio_map=shot_speaker_audio_map,
                    )
                elif shot_dialogue_mode == "none" or ((sc_shot or {}).get("native_bgm") is True and not dlg_text_sc and not (r_shot and str(r_shot.get("dialogue_suggestion") or "").strip())):
                    shot_auds = []
                else:
                    # No explicit speakers given: only bind audios when no per-shot speaker restriction exists
                    shot_auds = [dict(a) for a in char_aud_refs if a["pack_id"] in visible] + [dict(a) for a in voice_upload_auds]
        else:
            shot_auds = []

        gen_mode = "原片视觉换角" if use_vid else ("多图配干声重拍" if shot_audio_on else ("定妆图生视频" if user_img_refs else "文生视频"))

        shot_clip_local = use_vid["local_path"] if use_vid else None
        shot_clip_asset_id = f"upload://{use_vid['upload_id']}" if use_vid else None
        shot_segment_sec: list[float] | None = None
        if use_vid and r_shot and len(vid_uploads) == 1 and effective_max_shots > 1:
            total_v_dur = float(use_vid.get("duration_sec") or 0.0)
            has_explicit_ts = (
                r_shot.get("start_sec") is not None
                and r_shot.get("end_sec") is not None
                and float(r_shot["end_sec"]) > float(r_shot["start_sec"]) + 0.4
            )
            if has_explicit_ts:
                seg_start = max(0.0, float(r_shot["start_sec"]))
                seg_end = float(r_shot["end_sec"])
                if total_v_dur > 1.0:
                    seg_end = min(total_v_dur, max(seg_start + 0.8, seg_end))
                if seg_start < (total_v_dur - 0.4 if total_v_dur > 1.0 else seg_end):
                    sliced_dst = run_dir_of(run_id) / "source_clips" / f"{sid}.mp4"
                    if _slice_uploaded_clip_for_shot(use_vid["local_path"], sliced_dst, seg_start, seg_end):
                        shot_clip_local = str(sliced_dst.resolve())
                        shot_clip_asset_id = f"slice://{use_vid['upload_id']}/{sid}"
                        dur = round(max(1.0, seg_end - seg_start), 2)
                        shot_segment_sec = [round(seg_start, 2), round(seg_end, 2)]

        shot_snd_mode = "用角色预装干声说新台词" if shot_audio_on else "纯音乐后期贴回"
        routes = _resolve_video_routes(policy, gen_mode, free_effective_risk, dur, resolution, aspect_ratio, shot_snd_mode)

        shot_title = (
            str(sc_shot.get("title") or f"第 {i} 幕")
            if sc_shot
            else (str(r_shot.get("title") or f"第 {i} 幕") if r_shot else f"第 {i} 幕")
        )
        shot_entry: dict[str, Any] = {
            "shot_id": sid,
            "index": i,
            "title": shot_title,
            "duration_sec": dur,
            "importance": "核心高光" if i == 1 else "常规动作",
            "generation_mode": gen_mode,
            "shot_state": "generate",
            "status": "pending",
            "is_hero_smoke_shot": bool((sc_shot or {}).get("is_hero_smoke_shot")),
            "depends_on_design_id": None,
            "depends_on_design_ids": [],
            "preprocess_actions": {
                "strip_source_audio": bool(use_vid),
                "min_ref_image_side_px": policy["preprocess_rules"]["min_ref_image_side_px"],
            },
            "source_clip_local": shot_clip_local,
            "source_clip_asset_id": shot_clip_asset_id,
            **({"source_segment_sec": shot_segment_sec} if shot_segment_sec else {}),
            "ref_images": user_img_refs,
            "ref_audios": shot_auds,
            **({"present_slots": list(present), "present_pack_ids": sorted(visible)} if present is not None else {}),
            **({"explicit_ref_audios": True} if explicit_ref_aud_flag else {}),
            "speakers": norm_speakers,
            "dialogue_mode": shot_dialogue_mode,
            **({"voice_direction": str(sc_shot.get("voice_direction") or sc_shot.get("audio_prompt")).strip()} if (sc_shot and (sc_shot.get("voice_direction") or sc_shot.get("audio_prompt"))) else {}),
            "prompt": "",
            "adapter_routes": routes,
            "attempts": [],
        }

        if sc_shot:
            _set_shot_options(shot_entry, sc_shot)
            _set_shot_directing_fields(shot_entry, sc_shot)
            shot_entry["duration_explicit"] = float(sc_shot.get("duration_sec") or 0) > 0
            explicit_full_prompt = str(sc_shot.get("prompt") or "").strip()
            vis_act = str(sc_shot.get("visual_action") or sc_shot.get("motion_prompt") or explicit_full_prompt or shot_title).strip()
            spk_single = norm_speakers[0] if len(norm_speakers) == 1 else str(sc_shot.get("speaker") or "").strip()
            if dlg_text_sc:
                shot_entry["dialogue_text"] = (
                    f"{spk_single}：{dlg_text_sc}"
                    if (spk_single and "\n" not in dlg_text_sc and not dlg_text_sc.startswith(f"{spk_single}："))
                    else dlg_text_sc
                )
                dur_ms = int(round(dur * 1000))
                _extend_subtitles(init_subtitles, _build_shot_subtitle_entries(
                    sid, dlg_text_sc, cursor_ms + 250, cursor_ms + dur_ms - 250, sc_shot.get('beats')))
            shot_entry["visual_summary"] = vis_act
            sc_slot_bindings = {
                slot: entries for slot, cast in slot_bindings_template.items()
                if (present is None or slot in present)
                and (entries := [dict(x) for x in cast if x["pack_id"] in visible])
            }
            shot_entry["shot_spec"] = {
                "mode": gen_mode,
                "scene_mode": "keep_original" if use_vid else "replace_scene",
                "style_mode": "style_transfer" if (style_id or style_desc) else "original_preserve",
                "target_style_name": style.get("name") or style_id,
                "target_style_desc": style_desc,
                "scene_override_desc": str(sc_shot.get("scene") or sc_shot.get("scene_desc") or ""),
                "motion_and_camera": vis_act,
                "base_must_keep": list(sc_shot.get("qc_must_keep") or []),
                "present_slots": list(sc_slot_bindings.keys()),
                "slot_bindings": sc_slot_bindings,
                "audio_enabled": shot_audio_on,
                "dialogue_mode": shot_dialogue_mode,
                "dialogue_goal": dlg_text_sc,
                "style_bridge_desc": style_desc,
                **({"blocking": shot_entry["blocking"]} if shot_entry.get("blocking") else {}),
                **({"beats": shot_entry["beats"]} if shot_entry.get("beats") else {}),
            }
            if sc_shot.get('raw_prompt'):
                shot_entry['raw_prompt'] = sc_shot['raw_prompt']
                shot_entry['shot_spec']['raw_prompt'] = sc_shot['raw_prompt']
            if explicit_full_prompt:
                # Preserve LLM's explicit shot prompt verbatim (only sync binding header & validate ref tags!)
                shot_entry["prompt"] = explicit_full_prompt
                shot_entry["custom_prompt_override"] = True
        elif r_shot:
            dlg_text = str(r_shot.get("dialogue_suggestion") or "").strip()
            if enable_audio and dlg_text:
                shot_entry["dialogue_text"] = dlg_text
            r_must_keep = list(r_shot.get("qc_must_keep") or [])
            shot_entry["shot_spec"] = {
                "mode": gen_mode,
                "scene_mode": "keep_original" if use_vid else "replace_scene",
                "style_mode": "original_preserve" if (use_vid or not (style_id or style_desc)) else "style_transfer",
                "target_style_name": style.get("name") or style_id,
                "target_style_desc": style_desc,
                "scene_override_desc": str(r_shot.get("default_scene_detail") or (research_analysis or {}).get("scene_env") or ""),
                "default_scene_detail": str(r_shot.get("default_scene_detail") or ""),
                "default_scene_env": str((research_analysis or {}).get("scene_env") or ""),
                "motion_and_camera": str(r_shot.get("motion_primitive") or ""),
                "scene_leak_guards": list(r_shot.get("scene_leak_guards") or (research_analysis or {}).get("scene_leak_guards") or []),
                "base_must_keep": r_must_keep,
                "qc_must_keep": r_must_keep,
                "present_slots": list(slot_bindings_template.keys()),
                "slot_bindings": {k: [dict(x) for x in v] for k, v in slot_bindings_template.items()},
                "audio_enabled": bool(enable_audio),
                "dialogue_mode": shot_dialogue_mode,
                "dialogue_goal": dlg_text,
                "style_bridge_desc": style_desc,
            }
        else:
            default_motion = (
                f"围绕主题「{topic}」第 {i} 幕进行自然视觉演绎"
                if use_vid
                else f"围绕主题「{topic}」第 {i} 幕生成 {aspect_ratio} 流畅视频画面，动作连贯自然"
            )
            shot_entry["shot_spec"] = {
                "mode": gen_mode,
                "scene_mode": "keep_original" if use_vid else "replace_scene",
                "style_mode": "style_transfer" if (style_id or style_desc) else "original_preserve",
                "target_style_name": style.get("name") or style_id,
                "target_style_desc": style_desc,
                "scene_override_desc": "",
                "motion_and_camera": default_motion,
                "base_must_keep": [],
                "present_slots": list(slot_bindings_template.keys()),
                "slot_bindings": {k: [dict(x) for x in v] for k, v in slot_bindings_template.items()},
                "audio_enabled": shot_audio_on,
                "dialogue_mode": shot_dialogue_mode,
                "dialogue_goal": "",
                "style_bridge_desc": style_desc,
            }

        shots.append(shot_entry)
        dur_ms_cur = int(round(dur * 1000))
        seq.append({"shot_id": sid, "target_duration_ms": dur_ms_cur, "transition_in": "硬切", "transition_out": "硬切"})
        cursor_ms += dur_ms_cur

    _select_free_create_hero_shot(shots, hero_smoke_shot)

    aligned_aud = None
    bgm_upload = next((a for a in aud_uploads if _classify_upload_audio_role(a) == "bgm"), None)
    if bgm_upload:
        aligned_aud = {
            "asset_type": "用户上传音轨",
            "title": bgm_upload["filename"],
            "duration_ms": int(round(float(bgm_upload.get("duration_sec") or 0) * 1000)),
            "local_path": bgm_upload["local_path"],
            "upload_id": bgm_upload["upload_id"],
        }

    init_style_frames: list[dict[str, Any]] = list(custom_frames)
    if research_analysis and isinstance(research_analysis.get("style_frame"), dict):
        sf = dict(research_analysis["style_frame"])
        if sf.get("local_path") and Path(str(sf["local_path"])).exists():
            sf_fid = str(sf.get("frame_id") or f"ref_{research_analysis['research_ref_id']}")
            init_style_frames.append(
                {
                    **sf,
                    "frame_id": sf_fid,
                    "ref_token": f"frame:{sf_fid}",
                    "scratch": False,
                }
            )

    missing_assets_init = list((research_analysis or {}).get("missing_hard_assets") or [])
    if research_analysis and not bound_chars and not img_uploads:
        missing_assets_init.append("尚未绑定出场角色参考图（建议选用库内角色包或上传角色设定图，或用 add_ref_image 补定妆图）。")

    state: dict[str, Any] = {
        "schema_version": RUN_STATE_SCHEMA,
        "shooting_ruleset": SHOOTING_RULESET,
        "generation_settings": deepcopy(policy.get('generation_settings')),
        "plan_version": 1,
        "billing_scope_version": 1,
        "image_scope_version": 1,
        "video_scope_version": 1,
        "run_id": run_id,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "phase": "PLAN",
        "blueprint_id": "free_create",
        "blueprint_title": f"{topic}",
        "template_category": "自由创作",
        "source_video_mode": "用户参考视频驱动" if vid_uploads else ("外部参考结构化重拍" if research_analysis else ("结构化剧本直出" if norm_script_shots else "无原片（自由脑洞）")),
        "sound_mode": sound_mode,
        "variant_id": f"free_{effective_max_shots}shot",
        "variant_title": f"{effective_max_shots} 镜创作方案",
        "topic": topic,
        "resolution": resolution,
        "aspect_ratio": aspect_ratio,
        "effective_safety_risk_tier": free_effective_risk,
        "cross_domain_style_bridge": bool(
            target_vdom
            and target_vdom != "混合风格"
            and any(
                c.get("has_ready_media") and str(c.get("visual_domain") or "").strip() not in ("", "混合风格", target_vdom)
                for c in bound_chars
            )
        ),
        "style_bridge_desc": style_desc,
        "world_anchor": {
            "blueprint_id": "free_create",
            "title": topic,
            "base_visual_style": (world_style_override or {}).get("visual_domain") or style.get("name"),
            "target_visual_domain": target_vdom,
            "base_visual_style_desc": style_desc,
            "asset_readiness": "ready" if vid_uploads else "free_create",
            "has_source_clips": bool(vid_uploads),
        },
        "editing_preset_id": editing_preset_id,
        "recommended_editing_presets": list(shared["editing_presets"].keys()),
        "hook_title": hook_title or topic,
        "budget_cap": int(budget_cap),
        "credits_spent": 0,
        "missing_gaps": [],
        "missing_assets": missing_assets_init,
        "style_frames": init_style_frames,
        "bound_characters": [dict(_bound_char_summary(c),
                                  slot_ids=[key for key,pids in slot_packs.items() if c["pack_id"] in pids])
                             for c in bound_chars],
        "storyboard_slot_order": list(slot_bindings_template),
        "script_stage": {
            "stage": "free_script",
            "topic": topic,
            "status": "completed" if (research_shots or norm_script_shots) else "pending",
            "prompt": f"围绕「{topic}」输出 {effective_max_shots} 镜 JSON 分镜剧本（可含 title/duration_sec/motion_prompt/speaker/new_dialogue/subtitle_hook；按需可另调 add_ref_image 补充参考图）。",
        },
        "script_output": norm_script_shots or None,
        **({"staging_bible": staging_bible} if staging_bible else {}),
        "design_image_stage": design_stage,
        "video_shots": shots,
        "subtitles": init_subtitles,
        "post_assembly": {
            "duration_align_mode": "保留生成原时长",
            "speed_bounds": {"min_speed_factor": 0.85, "max_speed_factor": 1.2},
            "video_sequence": seq,
            "audio_mix_rule": "人声压低背景音",
            "ducking_db": -14.0,
            "audio_tracks": [],
            "aligned_audio_track": aligned_aud,
            "sfx_cues": [],
            "skip_shot_audio_policy": "keep_dialogue_flow",
            "subtitle_style_ref": "sub_comic_dialogue",
        },
        "uploaded_assets": {},
        "custom_refs": custom_uploads,
        "qc_sheets": [],
        "post_outputs": [],
    }
    if research_analysis:
        state["research_reference"] = {
            "research_ref_id": research_analysis["research_ref_id"],
            "title": research_analysis.get("title"),
            "source_url": research_analysis.get("source_url"),
            "platform": research_analysis.get("platform"),
            "media_ownership": research_analysis.get("media_ownership"),
            "motion_dependency": research_analysis.get("motion_dependency"),
            "recommended_scene_design_prompt": research_analysis.get("recommended_scene_design_prompt"),
        }
    _refresh_shot_timing(state)
    for sh in state["video_shots"]:
        _sync_shot_ref_index_block(sh, state)
    from .design_settings import normalize_pending
    normalize_pending(state)
    _recompute_summary(state)
    if _persist:
        save_run_state(state)
    return state


def _resolve_source_ref_specs(state: dict[str, Any], specs: list[Any]) -> list[dict[str, Any]]:
    """Resolve composable ref specs ('research_img:<id>', 'https://...', 'frame:<id>', 'char:<pack_id>[#var]', 'upload:<id>', 'design:<id>', or path/dict)."""
    resolved: list[dict[str, Any]] = []
    frames_by_id = {f["frame_id"]: f for f in state.get("style_frames", []) if isinstance(f, dict) and f.get("frame_id")}
    designs_by_id = {d["design_id"]: d for d in state.get("design_image_stage", []) if isinstance(d, dict) and d.get("design_id")}
    bound_by_pid = {bc["pack_id"]: bc for bc in state.get("bound_characters", []) if isinstance(bc, dict) and bc.get("pack_id")}
    all_chars_map = load_all_characters()

    for raw in specs or []:
        raw_title = ""
        if isinstance(raw, dict):
            if _is_concrete_ref(raw):
                lp_raw = str(raw.get("local_path") or "").strip()
                if lp_raw and not _is_allowed_local_ref_path(Path(lp_raw)):
                    raise ValueError(f"Blocked local_path outside allowed media directories: {lp_raw}")
                resolved.append(dict(raw))
                continue
            raw_title = str(raw.get("title") or raw.get("owner_name") or raw.get("label") or "").strip()
            raw_str = str(
                raw.get("ref_token")
                or raw.get("research_img")
                or raw.get("ref")
                or raw.get("id")
                or raw.get("url")
                or raw.get("image_url")
                or raw.get("local_path")
                or ""
            ).strip()
            if not raw_str:
                raise ValueError(f"source_ref 字典缺少有效引用字段 (ref_token/url/local_path/id): {raw}")
        else:
            raw_str = str(raw or "").strip()
        if not raw_str:
            continue

        if raw_str.startswith("research_img:"):
            from .web_research import resolve_research_image

            rec = resolve_research_image(raw_str)
            if rec is None:
                raise ValueError(f"未找到联网检索参考图: {raw_str}（请使用 reference_discover 返回的 research_img:<id>）")
            resolved.append(
                {
                    "kind": "research_image",
                    "source_kind": rec.get("source_kind"),
                    **{key: rec[key] for key in ("task_type","style_hint","visual_domain","width","height") if key in rec},
                    "research_image_id": rec["image_id"],
                    "ref_token": rec["ref_token"],
                    "role_tag": "外部角色参考图",
                    "owner_name": raw_title or rec.get("character_name") or "外部参考图",
                    "label": raw_title or rec.get("character_name"),
                    "local_path": rec["local_path"],
                    "desc": raw_title or rec.get("title") or f"外部参考图({rec['image_id']})",
                }
            )
            continue

        if raw_str.startswith(("https://", "http://")):
            from .web_research import download_public_reference_image

            rec = download_public_reference_image(raw_str, title=raw_title or "外部参考图")
            resolved.append(
                {
                    "kind": "research_image",
                    "source_kind": rec.get("source_kind"),
                    **{key: rec[key] for key in ("task_type","style_hint","visual_domain","width","height") if key in rec},
                    "research_image_id": rec["image_id"],
                    "ref_token": rec["ref_token"],
                    "role_tag": "外部参考图",
                    "owner_name": raw_title or rec.get("character_name") or "外部参考图",
                    "label": raw_title or rec.get("character_name"),
                    "local_path": rec["local_path"],
                    "desc": raw_title or rec.get("title") or f"外部参考图({rec['image_id']})",
                }
            )
            continue

        if raw_str.startswith("scratch_frame:"):
            fid = raw_str.removeprefix("scratch_frame:").strip()
            fp = run_dir_of("_scratch") / "style_frames" / f"{fid}.png"
            if not fp.exists():
                raise ValueError(f"Scratch style frame not found on disk: {fid}")
            resolved.append(
                {
                    "kind": "style_frame",
                    "frame_id": fid,
                    "role_tag": "原片风格参考帧",
                    "owner_name": f"抽帧({fid})",
                    "local_path": str(fp.resolve()),
                    "desc": f"预抽画风参考帧({fid})",
                }
            )
            continue

        if raw_str.startswith("frame:"):
            fid = raw_str.removeprefix("frame:").strip()
            fr = frames_by_id.get(fid)
            if not fr or not fr.get("local_path") or not Path(str(fr["local_path"])).exists():
                # Gracefully fall back to _scratch style frame if caller passed frame:<id> before migration
                fp_sc = run_dir_of("_scratch") / "style_frames" / f"{fid}.png"
                if fp_sc.exists():
                    resolved.append(
                        {
                            "kind": "style_frame",
                            "frame_id": fid,
                            "role_tag": "原片风格参考帧",
                            "owner_name": f"抽帧({fid})",
                            "local_path": str(fp_sc.resolve()),
                            "desc": f"预抽画风参考帧({fid})",
                        }
                    )
                    continue
                raise ValueError(f"Style frame not found or missing on disk: {fid}")
            resolved.append(
                {
                    "kind": "style_frame",
                    "frame_id": fid,
                    "role_tag": "视频参考帧",
                    "owner_name": fr.get("label") or fid,
                    "local_path": fr["local_path"],
                    "desc": fr.get("label") or f"视频抽帧({fid})",
                }
            )
            continue

        if raw_str.startswith("upload:"):
            uid = raw_str.removeprefix("upload:").strip()
            u = get_upload(uid)
            resolved.append(
                {
                    "kind": "user_upload_image",
                    "upload_id": u["upload_id"],
                    "role_tag": u.get("role_tag", "用户上传参考图"),
                    "owner_name": u["filename"],
                    "local_path": u["local_path"],
                    "cloud_asset_id": f"upload://{u['upload_id']}",
                    "desc": u.get("note") or f"用户上传参考图({u['filename']})",
                }
            )
            continue

        if raw_str.startswith(("design:", "ref:")):
            did = raw_str.split(":", 1)[1].strip()
            d = designs_by_id.get(did)
            if not d:
                raise ValueError(f"Reference image task not found: {did}")
            entry: dict[str, Any] = {
                "stage_ref": f"design:{did}",
                "role_tag": d.get("role_tag") or "参考图",
                "owner_name": d.get("title") or did,
                "desc": d.get("title") or did,
            }
            if d.get("replaces_pack_id"):
                entry["replaces_pack_id"] = d["replaces_pack_id"]
            if d.get("replaces_pack_ids"):
                entry["replaces_pack_ids"] = list(d["replaces_pack_ids"])
            if d.get("layer_role"):
                entry["layer_role"] = d["layer_role"]
            if d.get("local_path") and Path(str(d["local_path"])).exists():
                entry["local_path"] = d["local_path"]
            if d.get("result_url"):
                entry["uploaded_url"] = d["result_url"]
            resolved.append(entry)
            continue

        if raw_str.startswith("char:") or raw_str in bound_by_pid or raw_str in all_chars_map:
            cspec = raw_str.removeprefix("char:").strip()
            # Support uploaded user characters (pack_id = "user_upl_xxxx") directly!
            if cspec.startswith("user_upl_"):
                uid_from_pack = cspec.removeprefix("user_")
                try:
                    u_c = get_upload(uid_from_pack)
                    bc_u = bound_by_pid.get(cspec) or {}
                    resolved.append(
                        {
                            "pack_id": cspec,
                            "upload_id": u_c["upload_id"],
                            "owner_name": bc_u.get("canonical_name") or Path(u_c["filename"]).stem or cspec,
                            "role_tag": u_c.get("role_tag") or "角色参考图",
                            "local_path": u_c["local_path"],
                            "cloud_asset_id": f"upload://{u_c['upload_id']}",
                            "desc": f"{bc_u.get('canonical_name') or Path(u_c['filename']).stem}参考图",
                        }
                    )
                    continue
                except FileNotFoundError:
                    pass
            # Prefer run-locked view when caller didn't pass explicit #variant/@view
            has_explicit_pin = ("#" in cspec) or ("@" in cspec)
            if not has_explicit_pin and cspec in bound_by_pid:
                bc = bound_by_pid[cspec]
                cpack = all_chars_map.get(cspec)
                lv = _bound_locked_view(cpack, bc)
                if lv and _is_concrete_ref(lv):
                    from .catalog_adoptions import record
                    record(cpack, lv)
                    resolved.append({"pack_id": cspec, "owner_name": bc.get("canonical_name", cspec), **lv})
                    continue
                if bc.get("selected_view_local") and Path(str(bc["selected_view_local"])).exists():
                    resolved.append(
                        {
                            "pack_id": cspec,
                            "owner_name": bc.get("canonical_name", cspec),
                            "view_id": bc.get("selected_view_id") or "locked",
                            "role_tag": bc.get("selected_view_role_tag") or "三视图",
                            "path": bc.get("selected_view_path") or "",
                            "local_path": bc["selected_view_local"],
                            "desc": bc.get("selected_view_desc") or "",
                            "is_primary": True,
                        }
                    )
                    continue
                if bc.get("selected_view_url"):
                    resolved.append(
                        {
                            "pack_id": cspec,
                            "owner_name": bc.get("canonical_name", cspec),
                            "view_id": bc.get("selected_view_id") or "locked",
                            "role_tag": bc.get("selected_view_role_tag") or "三视图",
                            "path": bc.get("selected_view_path") or "",
                            "local_path": None,
                            "cloud_asset_id": bc["selected_view_url"],
                            "uploaded_url": bc["selected_view_url"],
                            "desc": bc.get("selected_view_desc") or "",
                            "is_primary": True,
                        }
                    )
                    continue
            target_vdom = (state.get("world_anchor") or {}).get("base_visual_style")
            chars_found = _resolve_slot_character_flexible(cspec, target_visual_domain=target_vdom)
            added_any = False
            for c in chars_found:
                for v in _pick_views(c, max_views=1):
                    if _is_concrete_ref(v):
                        resolved.append({"pack_id": c["pack_id"], "owner_name": c["canonical_name"], **v})
                        added_any = True
            if not added_any:
                raise ValueError(f"Character reference has no concrete local image: {raw_str}")
            continue

        # Resolve built-in blueprint kit refs (e.g. "kit:CH_NPC_01" or "CH_NPC_01") from shots' refs / blueprint kits
        kit_code_cand = raw_str.removeprefix("kit:").strip() if raw_str.startswith("kit:") else raw_str
        if kit_code_cand and (
            raw_str.startswith("kit:")
            or kit_code_cand.startswith(("CH_NPC_", "PR_", "SC_"))
        ):
            kit_match: dict[str, Any] | None = None
            for sh_k in state.get("video_shots", []):
                for r_k in [*(sh_k.get("ref_images") or []), *(sh_k.get("superseded_ref_images") or [])]:
                    if str(r_k.get("asset_code") or "").strip() == kit_code_cand and _is_concrete_ref(r_k):
                        kit_match = dict(r_k)
                        break
                if kit_match is not None:
                    break
            if kit_match is None:
                for bp_id_k in _all_run_blueprint_ids(state):
                    try:
                        bp_k = load_blueprint(bp_id_k)
                        for ki in (bp_k.get("reference_assets") or {}).get("scene_and_prop_kit") or []:
                            if isinstance(ki, dict) and str(ki.get("asset_code") or "").strip() == kit_code_cand and _is_concrete_ref(ki):
                                kit_match = {
                                    "role_tag": ki["asset_code"],
                                    "owner_name": ki.get("name") or kit_code_cand,
                                    **ki,
                                }
                                break
                        if kit_match is not None:
                            break
                    except Exception:
                        pass
            if kit_match is not None:
                resolved.append(kit_match)
                continue

        # Fallback: direct existing frame_id, design_id, or local file path
        if raw_str in frames_by_id:
            fr = frames_by_id[raw_str]
            resolved.append(
                {
                    "kind": "style_frame",
                    "frame_id": raw_str,
                    "role_tag": "视频参考帧",
                    "owner_name": fr.get("label") or raw_str,
                    "local_path": fr["local_path"],
                    "desc": fr.get("label") or f"视频抽帧({raw_str})",
                }
            )
            continue
        if raw_str in designs_by_id:
            d = designs_by_id[raw_str]
            entry = {
                "stage_ref": f"design:{raw_str}",
                "role_tag": d.get("role_tag") or "参考图",
                "owner_name": d.get("title") or raw_str,
                "desc": d.get("title") or raw_str,
            }
            if d.get("local_path") and Path(str(d["local_path"])).exists():
                entry["local_path"] = d["local_path"]
            if d.get("result_url"):
                entry["uploaded_url"] = d["result_url"]
            resolved.append(entry)
            continue
        p_cand = Path(raw_str)
        if p_cand.exists() and p_cand.is_file():
            if not _is_allowed_local_ref_path(p_cand):
                raise ValueError(f"Blocked local file path outside allowed media directories: {raw_str}")
            resolved.append(
                {
                    "kind": "local_image",
                    "role_tag": "参考图",
                    "owner_name": p_cand.name,
                    "local_path": str(p_cand.resolve()),
                    "desc": p_cand.name,
                }
            )
            continue
        raise ValueError(f"Unrecognized or missing source_ref: {raw_str}")
    return resolved


def _set_design_edit_refs(state, design, specs):
    """Compile an explicit self edit as an immutable input, never as a DAG edge."""
    specs = [raw if isinstance(raw, dict) else str(raw) for raw in specs if isinstance(raw, dict) or str(raw or '').strip()]
    asset = direct_design.attachment(specs)
    refs = [{'asset_id':asset}] if asset else _resolve_source_ref_specs(state, specs)
    did = design['design_id']
    for index, ref in enumerate(refs):
        if ref.get('stage_ref') != 'design:' + did:
            continue
        takes = design.get('takes') or []
        selected = design.get('active_take_index')
        if (len(refs) != len(specs) or design.get('status') != 'completed'
                or type(selected) is not int or not 0 <= selected < len(takes)):
            raise ValueError('请先选定已完成的参考图原版本再进行返修')
        take = takes[selected]
        identity = {key:take.get(key) for key in ('take_id','version','task_id','media_job_id')}
        path = take.get('local_path')
        url = take.get('result_url')
        if (type(identity['version']) is not int or identity['version'] < 1
                or any(not isinstance(identity[k], str) or not identity[k] for k in ('take_id','task_id','media_job_id'))
                or not path or path != design.get('local_path') or Path(path).resolve().parent !=
                (run_dir_of(state['run_id'])/'generated').resolve()
                or not isinstance(url, str) or not url.startswith('https://') or url != design.get('result_url')):
            raise ValueError('参考图原版本的任务、文件或生成结果不一致，请先核对原版本')
        specs[index] = {'source_take':identity}
        refs[index] = {'source_take':identity, 'local_path':path, 'cloud_asset_id':url, 'uploaded_url':url,
                       'owner_name':design.get('title') or did, 'role_tag':design.get('role_tag') or '参考图'}
    design['ref_images'] = refs
    design['source_ref_specs'] = specs


def _design_reference(design):
    did = design['design_id']
    stage_key = f'design:{did}'
    entry: dict[str, Any] = {
        "stage_ref": stage_key,
        "role_tag": design.get("role_tag") or "参考图",
        "owner_name": design.get("title") or did,
        "desc": design.get("title") or did,
    }
    if design.get("replaces_pack_id"):
        entry["replaces_pack_id"] = design["replaces_pack_id"]
    if design.get("replaces_pack_ids"):
        entry["replaces_pack_ids"] = list(design["replaces_pack_ids"])
    if design.get("layer_role"):
        entry["layer_role"] = design["layer_role"]
    if design.get("result_url"):
        entry["uploaded_url"] = design["result_url"]
    if design.get("local_path"):
        entry["local_path"] = design["local_path"]
    return entry


def _locked_character_reference(character, pack=None):
    pid = character['pack_id']
    owner = character.get('canonical_name') or pid
    locked = _bound_locked_view(pack, character) if pack else None
    if locked and _is_concrete_ref(locked):
        return {'pack_id':pid, 'owner_name':owner, **locked}
    local = character.get('selected_view_local')
    url = character.get('selected_view_url')
    if not local or not Path(local).is_file():
        local = None
        if not url:
            return None
    return {'pack_id':pid, 'owner_name':owner, 'view_id':character.get('selected_view_id') or 'locked',
            'role_tag':character.get('selected_view_role_tag') or '三视图',
            'path':character.get('selected_view_path') or '', 'local_path':local,
            'desc':character.get('selected_view_desc') or '', 'is_primary':True,
            **({'cloud_asset_id':url,'uploaded_url':url} if not local else {})}


def _pinned_character_refs(state):
    from shared import db
    refs = {}
    def remember(ref):
        if ref.get('pack_id') and not ref.get('stage_ref'):
            refs.setdefault(db.fingerprint(ref), ref)
            if len(refs) > MAX_INPUT_FILES:
                raise ValueError('原方案角色参考图数量超过上限')
    for ref in state.get('storyboard_reference_bindings') or []:
        remember(ref)
    for shot in state['video_shots']:
        for field in ('ref_images', 'superseded_ref_images'):
            for ref in shot.get(field) or []:
                remember(ref)
    known = {ref['pack_id'] for ref in refs.values()}
    for character in state.get('bound_characters', []):
        if character.get('pack_id') and character['pack_id'] not in known:
            locked = _locked_character_reference(character)
            if locked:
                remember(locked)
    return deepcopy(list(refs.values()))


def _restore_character_refs(refs, pinned, visible):
    attached = {r.get('pack_id') for r in refs}
    for ref in refs:
        attached.update(design_bindings.packs(ref))
    for pid in sorted(set(visible) - attached):
        candidates = [ref for ref in pinned if ref.get('pack_id') == pid]
        if len(candidates) > 1:
            raise ValueError('新增镜头的角色参考不唯一，原计划已保留：' + pid)
        if candidates:
            refs.append(deepcopy(candidates[0]))


def _apply_script_cast(state, shot, slots, bindings, pinned):
    selected, visible = design_bindings.select(bindings, slots)
    shot.update(present_slots=list(slots), present_pack_ids=visible)
    spec = shot.setdefault('shot_spec', {'mode':shot['generation_mode'], 'scene_mode':'replace_scene',
        'motion_and_camera':shot.get('visual_summary',''), 'style_bridge_desc':state.get('style_bridge_desc',''),
        'dialogue_mode':shot.get('dialogue_mode','spoken')})
    spec.update(slot_bindings=selected, present_slots=list(selected))
    hidden = {c['pack_id'] for entries in bindings.values() for c in entries} - set(visible)
    for field in ('ref_images', 'superseded_ref_images'):
        if field in shot:
            shot[field] = [r for r in shot[field] if r.get('pack_id') not in hidden]
    sid = shot['shot_id']
    dependencies = _collect_shot_design_deps(shot)
    removed = set()
    for design in state.get('design_image_stage', []):
        if not design_bindings.visible(design, visible) and design_bindings.packs(design) & hidden:
            if sid in (design.get('bind_to_shots') or []):
                design_bindings.track(design, sid, False)
            removed.add(design['design_id'])
    refs = [r for r in shot.get('ref_images', []) if str(r.get('stage_ref') or '').removeprefix('design:') not in removed]
    _inherit_designs(state, sid, refs, visible)
    _restore_character_refs(refs, pinned, visible)
    shot['ref_images'] = refs
    _set_shot_design_deps(shot, [key for key in dependencies if key not in removed])
    _set_shot_design_deps(shot, _collect_shot_design_deps(shot))
    _sync_shot_ref_index_block(shot, state)


def _inherit_designs(state, sid, refs, present):
    attached = {ref.get('stage_ref') for ref in refs}
    for design in design_bindings.inherit(state, present):
        design_bindings.track(design, sid, True)
        if 'design:' + design['design_id'] not in attached:
            refs.append(_design_reference(design))


def _bind_design_to_shot(shot: dict[str, Any], design: dict[str, Any], state: dict[str, Any] | None = None) -> None:
    did = design["design_id"]
    stage_key = f"design:{did}"
    existing = next((r for r in shot.get("ref_images", []) if r.get("stage_ref") == stage_key), None)
    if existing is None:
        entry = _design_reference(design)
        shot.setdefault("ref_images", []).append(entry)
    else:
        existing["role_tag"] = design.get("role_tag") or existing.get("role_tag") or "参考图"
        existing["owner_name"] = design.get("title") or existing.get("owner_name") or did
        existing["desc"] = design.get("title") or existing.get("desc") or did
        if design.get("replaces_pack_id"):
            existing["replaces_pack_id"] = design["replaces_pack_id"]
        else:
            existing.pop("replaces_pack_id", None)
        if design.get("replaces_pack_ids"):
            existing["replaces_pack_ids"] = list(design["replaces_pack_ids"])
        else:
            existing.pop("replaces_pack_ids", None)
        if design.get("layer_role"):
            existing["layer_role"] = design["layer_role"]
        if design.get("status") == "completed":
            if design.get("result_url"):
                existing["uploaded_url"] = design["result_url"]
            if design.get("local_path"):
                existing["local_path"] = design["local_path"]
        else:
            existing.pop("uploaded_url", None)
            existing.pop("local_path", None)
    deps = _collect_shot_design_deps(shot)
    if did not in deps:
        deps.append(did)
    _set_shot_design_deps(shot, deps)
    _sync_shot_ref_index_block(shot, state)


def _unbind_design_from_shot(shot: dict[str, Any], did: str, state: dict[str, Any] | None = None) -> None:
    stage_key = f"design:{did}"
    old_refs = shot.get("ref_images", [])
    new_refs = [r for r in old_refs if r.get("stage_ref") != stage_key]
    if len(new_refs) != len(old_refs):
        shot["ref_images"] = new_refs
    deps = [x for x in _collect_shot_design_deps(shot) if x != did]
    _set_shot_design_deps(shot, deps)
    _sync_shot_ref_index_block(shot, state)


def patch_run_stage(run_id: str, stage: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Patch run_state dynamically (process- & thread-safe under exclusive file lock)."""
    with _run_state_lock(run_id):
        return _patch_run_stage_unlocked(run_id, stage, payload)


def _patch_existing_storyboard(state: dict[str, Any], artifact: dict[str, Any]) -> dict[str, Any]:
    """Revise exact existing shots without guessing template/segment/source bindings."""
    from shared import video_continuation
    from shared.business import checked_id
    from shared.runtime_config import value
    from shared.script_contract import validate_edits
    if not isinstance(artifact, dict) or set(artifact) != {'script_shots', 'staging_bible', 'script_doc'}:
        raise ValueError('分镜修订必须包含镜头、布局和创作概要')
    rows = artifact['script_shots']
    if (not isinstance(rows, list) or not 1 <= len(rows) <= value('GENERATION_SCOPE_TARGET_LIMIT')
            or any(not isinstance(row, dict) for row in rows)):
        raise ValueError('分镜修订数量超出计划上限')
    if not isinstance(artifact['staging_bible'], dict) or not artifact['staging_bible']:
        raise ValueError('分镜修订缺少 staging_bible')
    edits = validate_edits(artifact['script_doc'])
    result = deepcopy(state)
    shots = {shot['shot_id']: shot for shot in result['video_shots']}
    identities = [checked_id(row.get('shot_id')) for row in rows]
    if len(set(identities)) != len(identities):
        raise ValueError('分镜修订镜头 ID 重复')
    if set(identities) - set(shots):
        raise ValueError('模板/融合修订仅支持准确既有镜头；允许 shot_id：' + ','.join(shots))
    from .plan_storyboards import STORYBOARD_FIELDS as allowed
    policy = load_adapter_policy(state.get('generation_settings'))
    rows = [design_bindings.resolve_slots([row],
            (shots[row['shot_id']].get('shot_spec') or {}).get('slot_bindings',{}),
            state.get('storyboard_slot_order', []))[0] for row in rows]
    for row in rows:
        sid = row['shot_id']
        shot = shots[sid]
        if set(row) - allowed:
            raise ValueError('分镜修订包含未授权字段：' + sid)
        duration = row.get('duration_sec')
        if type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 60:
            raise ValueError('分镜时长必须为不超过 60 秒的正数，并符合所选模型：' + sid)
        if not isinstance(row.get('visual_action'), str) or not row['visual_action'].strip():
            raise ValueError('分镜缺少明确动作：' + sid)
        for key in (*_SHOT_OPTIONS, 'enable_audio', 'is_hero_smoke_shot'):
            if key in row and type(row[key]) is not bool:
                raise ValueError('分镜布尔字段无效：' + key)
        spec = shot.get('shot_spec')
        if not isinstance(spec, dict):
            raise ValueError('既有镜头缺少可安全修订的结构化规格：' + sid)
        slots = row.get('present_slots', shot.get('present_slots') or [])
        if (not isinstance(slots, list) or len(slots) > 24 or any(not isinstance(slot, str) for slot in slots)
                or slots != (shot.get('present_slots') or [])):
            raise ValueError('模板/融合修订须保留原镜头精确槽位；角色改绑请单独操作：' + sid)
        has_source = bool(shot.get('source_clip_local') or shot.get('source_clip_asset_id') or shot.get('uploaded_clip_url'))
        if 'requires_source_video' in row and row['requires_source_video'] != has_source:
            raise ValueError('模板/融合修订不能创建或移除原片映射，原引用已保留：' + sid)
        lines = row.get('dialogue_lines', [])
        if not isinstance(lines, list) or any(not isinstance(line, dict) or not isinstance(line.get('text'), str) for line in lines):
            raise ValueError('分镜对白必须为明确的结构化台词：' + sid)
        dialogue = '\n'.join((str(line.get('speaker') or '') + '：' if line.get('speaker') else '') + line['text'] for line in lines)
        audio = row.get('enable_audio', bool(spec.get('audio_enabled')))
        mode = shot.get('generation_mode') or spec.get('mode')
        if audio and not has_source:
            mode = '多图配干声重拍'
        spec.update(motion_and_camera=row['visual_action'], scene_override_desc=str(row.get('scene') or ''),
                    base_must_keep=deepcopy(row.get('qc_must_keep') or []), audio_enabled=audio,
                    dialogue_mode=row.get('dialogue_mode') or ('spoken' if dialogue else 'none'),
                    dialogue_goal=dialogue, mode=mode, staging_bible=deepcopy(artifact['staging_bible']))
        shot.update(title=row.get('title') or sid, duration_sec=duration, duration_explicit=True,
                    visual_summary=row['visual_action'], dialogue_text=dialogue, dialogue_mode=spec['dialogue_mode'],
                    speakers=deepcopy(row.get('speakers') or []), voice_direction=row.get('voice_direction') or '',
                    generation_mode=mode, status='pending', shot_state='generate', takes=[],
                    active_take_index=None, attempts=[])
        shot.pop('custom_prompt_override', None)
        for key in ('task_id','active_task_id','result_url','generated_local_path','local_path',
                    'model_used','route_used','duration_actual_sec','continuation_binding',
                    'l0_tech_audit','tech_ok','tech_blockers','tech_warnings'):
            shot.pop(key, None)
        shot['needs_regen'] = True
        shot['stale_reason'] = '分镜已修订；原 Take 已归档，须重新确认后拍摄'
        if 'is_hero_smoke_shot' in row:
            shot['is_hero_smoke_shot'] = row['is_hero_smoke_shot']
        _set_shot_options(shot, row)
        from .confirmed_dialogue import clear_confirmed_shot
        clear_confirmed_shot(shot)
        _set_shot_directing_fields(shot, {'raw_prompt':None, 'beats':None, **row})
        shot['adapter_routes'] = _resolve_video_routes(policy, mode,
            state.get('effective_safety_risk_tier','standard'), duration,
            state.get('resolution',DEFAULT_VIDEO_RESOLUTION), state.get('aspect_ratio','16:9'),
            '用角色预装干声说新台词' if audio else '纯音乐后期贴回')
        recompile_shot(shot, result)
    video_continuation.graph(result['video_shots'])
    # Validate only touched timing; never refresh an untouched template/catalog.
    timing = {**result, 'blueprint_id':'free_create', 'video_shots':[shots[sid] for sid in identities]}
    _refresh_shot_timing(timing)
    warnings = [row for row in state.get('dialogue_timing_warnings', []) if row.get('shot_id') not in identities]
    result['dialogue_timing_warnings'] = warnings + timing.get('dialogue_timing_warnings', [])
    for item in result.get('post_assembly', {}).get('video_sequence', []):
        if item.get('shot_id') in identities:
            item['target_duration_ms'] = round(shots[item['shot_id']]['duration_sec'] * 1000)
    _sync_shot_subtitles(result, {sid: shots[sid].get('dialogue_text') or '' for sid in identities},
                         previous_windows=_shot_windows(state))
    result['script_doc'] = build_default_script_doc(result, {**state.get('script_doc', {}), **edits})
    result['script_output'] = deepcopy(rows)
    result['script_stage'] = {**state.get('script_stage', {}), 'status':'completed'}
    result['post_outputs'] = []
    result['phase'] = 'PLAN'
    return result


def _compile_storyboard_revision(state: dict[str, Any], artifact: dict[str, Any]) -> dict[str, Any]:
    """Compile a complete free-create revision using only this run's pinned bindings."""
    from shared import db, video_continuation
    from shared.business import checked_id
    from shared.runtime_config import value
    from shared.script_contract import validate_edits
    if state.get("blueprint_id") != "free_create":
        raise ValueError("模板或融合方案缺少完整新旧镜头映射，不能整批替换；请创建明确的新方案")
    if not isinstance(artifact, dict) or set(artifact) != {"script_shots", "staging_bible", "script_doc"}:
        raise ValueError("分镜修订必须包含完整的镜头、布局和创作概要")
    rows = artifact['script_shots']
    if (not isinstance(rows, list) or not 1 <= len(rows) <= value('GENERATION_SCOPE_TARGET_LIMIT')
            or any(not isinstance(row, dict) for row in rows)):
        raise ValueError('分镜修订数量超出计划上限')
    video_continuation.graph(rows)
    edits = validate_edits(artifact['script_doc'])
    if not isinstance(artifact['staging_bible'], dict) or not artifact['staging_bible']:
        raise ValueError('完整分镜修订缺少 staging_bible')
    result = deepcopy(state)
    old_shots = {shot['shot_id']: shot for shot in state['video_shots']}
    bindings = design_bindings.cast_bindings(state)
    rows = design_bindings.resolve_slots(rows,bindings,state.get('storyboard_slot_order', []))
    result['storyboard_slot_bindings'] = deepcopy(bindings)
    # Shot-specific generated references describe the old creative input. They
    # remain in the full historical state, not as outputs of the new revision.
    result['design_image_stage'] = [deepcopy(item) for item in state.get('design_image_stage', [])
                                    if not item.get('shot_id') or design_bindings.shared_design(item)]
    designs = {item['design_id']: item for item in result['design_image_stage']}
    for item in designs.values():
        item['bind_to_shots'] = []
        item['shot_id'] = None
    pinned_refs = _pinned_character_refs(state)
    result['storyboard_reference_bindings'] = deepcopy(pinned_refs)
    from .plan_storyboards import STORYBOARD_FIELDS as allowed
    policy = load_adapter_policy(state.get('generation_settings'))
    result['video_shots'] = []
    result['subtitles'] = []
    result['staging_bible'] = deepcopy(artifact['staging_bible'])
    sequence = []
    cursor = 0
    for index, row in enumerate(rows, 1):
        if not isinstance(row, dict) or set(row) - allowed:
            raise ValueError('分镜修订包含未授权的镜头字段')
        sid = checked_id(row.get('shot_id'))
        duration = row.get('duration_sec')
        if type(duration) not in (int, float) or not math.isfinite(duration) or not 0 < duration <= 60:
            raise ValueError('分镜时长必须为不超过 60 秒的正数，并符合所选模型')
        if not isinstance(row.get('visual_action'), str) or not row['visual_action'].strip():
            raise ValueError('分镜缺少明确动作：' + sid)
        for key in (*_SHOT_OPTIONS, 'enable_audio', 'is_hero_smoke_shot'):
            if key in row and type(row[key]) is not bool:
                raise ValueError('分镜布尔字段无效：' + key)
        if row.get('requires_source_video'):
            raise ValueError('整批修订尚不支持原片映射，原计划已保留')
        slots = row.get('present_slots', list(bindings))
        if not isinstance(slots, list) or len(slots) > 24 or any(not isinstance(slot, str) for slot in slots):
            raise ValueError('分镜角色槽位须为最多 24 个槽位名的列表：' + sid)
        # Free creation can describe abstract cast before material binding, just
        # as plan_init does. Once actual bindings exist, only their exact keys
        # may select pinned character references; never invent a pack binding.
        if bindings and any(slot not in bindings for slot in slots):
            raise ValueError('分镜引用未绑定的角色槽位：' + sid)
        selected_bindings = {slot: deepcopy(bindings[slot]) for slot in slots if slot in bindings}
        pack_ids = {entry['pack_id'] for entries in selected_bindings.values() for entry in entries}
        old = old_shots.get(sid, {})
        refs = []
        for ref in old.get('ref_images', []):
            key = str(ref.get('stage_ref') or '')
            if key.startswith('design:'):
                design = designs.get(key[7:])
                if not design or not design.get('enabled', True) or not design_bindings.visible(design, pack_ids):
                    continue
            elif ref.get('pack_id') and ref['pack_id'] not in pack_ids:
                continue
            refs.append(deepcopy(ref))
        _inherit_designs(result, sid, refs, pack_ids)
        _restore_character_refs(refs, pinned_refs, pack_ids)
        lines = row.get('dialogue_lines', [])
        if not isinstance(lines, list) or any(not isinstance(line, dict) or not isinstance(line.get('text'), str) for line in lines):
            raise ValueError('分镜对白必须为明确的结构化台词')
        dialogue = '\n'.join((str(line.get('speaker') or '') + '：' if line.get('speaker') else '') + line['text'] for line in lines)
        audio = row.get('enable_audio', bool(dialogue or row.get('voice_direction') or row.get('native_bgm')))
        mode = '多图配干声重拍' if audio else ('定妆图生视频' if refs else '文生视频')
        spec = {'mode':mode, 'scene_mode':'replace_scene', 'style_mode':'original_preserve',
                'target_style_name':(state.get('world_anchor') or {}).get('base_visual_style') or '',
                'target_style_desc':state.get('style_bridge_desc') or '',
                'style_bridge_desc':state.get('style_bridge_desc') or '',
                'scene_override_desc':str(row.get('scene') or ''), 'motion_and_camera':row['visual_action'],
                'base_must_keep':deepcopy(row.get('qc_must_keep') or []), 'present_slots':list(selected_bindings),
                'slot_bindings':selected_bindings, 'audio_enabled':audio,
                'dialogue_mode':row.get('dialogue_mode') or ('spoken' if dialogue else 'none'), 'dialogue_goal':dialogue}
        shot = {'shot_id':sid, 'index':index, 'title':row.get('title') or sid,
                'duration_sec':duration, 'duration_explicit':True, 'shot_state':'generate', 'status':'pending',
                'generation_mode':mode, 'is_hero_smoke_shot':row.get('is_hero_smoke_shot', index == 1),
                'shot_spec':spec, 'visual_summary':row['visual_action'], 'dialogue_text':dialogue,
                'dialogue_mode':spec['dialogue_mode'], 'speakers':deepcopy(row.get('speakers') or []),
                'present_slots':deepcopy(slots), 'present_pack_ids':sorted(pack_ids),
                'voice_direction':row.get('voice_direction') or '', 'ref_images':refs,
                'ref_audios':deepcopy(old.get('ref_audios') or []) if audio else [],
                'takes':[], 'active_take_index':None, 'attempts':[],
                'adapter_routes':_resolve_video_routes(policy, mode, state.get('effective_safety_risk_tier','standard'),
                    duration, state.get('resolution',DEFAULT_VIDEO_RESOLUTION), state.get('aspect_ratio','16:9'),
                    '用角色预装干声说新台词' if audio else '纯音乐后期贴回')}
        _set_shot_options(shot, row)
        _set_shot_directing_fields(shot, row)
        deps = _collect_shot_design_deps(shot)
        _set_shot_design_deps(shot, deps)
        for did in deps:
            design_bindings.track(designs[did], sid, True)
        result['video_shots'].append(shot)
        sequence.append({'shot_id':sid,'target_duration_ms':round(duration*1000),
                         'transition_in':'硬切','transition_out':'硬切'})
        if dialogue:
            _extend_subtitles(result['subtitles'], _build_shot_subtitle_entries(
                sid, dialogue, cursor + 250, cursor + round(duration * 1000) - 250, shot.get('beats')))
        cursor += round(duration*1000)
    result['post_assembly']['video_sequence'] = sequence
    result['post_assembly']['sfx_cues'] = []
    result['post_outputs'] = []
    result['qc_sheets'] = []
    result['qc_reports'] = []
    result['script_output'] = deepcopy(rows)
    result['script_stage'] = {**(state.get('script_stage') or {}), 'status':'completed'}
    result['phase'] = 'PLAN'
    result['script_doc'] = build_default_script_doc(result, edits)
    for shot in result['video_shots']:
        recompile_shot(shot, result)
    _refresh_shot_timing(result)
    return result


def replace_storyboard_revision(run_id: str, envelope: dict[str, Any]) -> dict[str, Any]:
    """Private host-only entry; DSH verifies completed task/revision and SQL fence.

    This is deliberately not a plan_patch stage or a model-controlled flag.
    Objects are prepared locally before the host publishes its workspace CAS.
    """
    from shared import db
    from shared.business import checked_id
    from shared.runtime_config import value
    if not isinstance(envelope, dict) or set(envelope) != {
            'task_id','revision','expected_plan_version','expected_state_hash','artifact'}:
        raise ValueError('完整分镜修订缺少宿主身份与原计划校验')
    task_id = checked_id(envelope['task_id'])
    if type(envelope['revision']) is not int or envelope['revision'] < 1:
        raise ValueError('分镜修订版本无效')
    maximum = value('STORYBOARD_REVISION_STATE_BYTES')
    if len(db.encode(envelope).encode()) > maximum:
        raise ValueError('分镜修订超过字节上限')
    with _run_state_lock(run_id):
        path = run_dir_of(run_id) / 'run_state.json'
        with path.open('rb') as stream:
            original = stream.read(maximum + 1)
        if len(original) > maximum:
            raise ValueError('原计划超过历史归档字节上限')
        state = state_io.decode(original)
        from shared.generation_scope import require_run_protocol
        require_run_protocol(state)
        if state.get('run_id') != run_id:
            raise ValueError('原计划身份与工作区路径不一致')
        target_limit = value('GENERATION_SCOPE_TARGET_LIMIT')
        if any(len(state.get(key) or []) > target_limit for key in ('video_shots','design_image_stage')):
            raise ValueError('原计划生成对象数量超过上限')
        identity = {key:envelope[key] for key in ('task_id','revision','expected_plan_version','expected_state_hash')}
        identity['artifact_hash'] = db.fingerprint(envelope['artifact'])
        if state.get('storyboard_revision') == identity:
            return state
        if (type(envelope['expected_plan_version']) is not int
                or state.get('plan_version') != envelope['expected_plan_version']
                or db.fingerprint(state) != envelope['expected_state_hash']):
            raise ValueError('原计划已更新，分镜修订尚未发布')
        previous = state.get('storyboard_history') or {}
        count = int(previous.get('count') or 0) + 1
        total = int(previous.get('bytes') or 0) + len(original)
        if count > value('STORYBOARD_REVISION_HISTORY_LIMIT') or total > value('STORYBOARD_REVISION_HISTORY_BYTES'):
            raise ValueError('分镜历史数量或字节达到上限，原计划已保留')
        floors = deepcopy(state.get('take_version_floors') or {})
        if not isinstance(floors, dict) or any(type(version) is not int or not 0 <= version < 2**31
                                             for version in floors.values()):
            raise ValueError('历史 Take 版本下界无效')
        for shot in state.get('video_shots', []):
            sid = checked_id(shot['shot_id'])
            versions = [take.get('version') for take in shot.get('takes', [])]
            if any(type(version) is not int or not 1 <= version < 2**31 for version in versions):
                raise ValueError('历史 Take 版本缺失，不能安全归档并复用镜头编号')
            if type(shot.get('take_version_floor',0)) is not int or not 0 <= shot.get('take_version_floor',0) < 2**31:
                raise ValueError('历史 Take 版本下界无效')
            floors[sid] = max([floors.get(sid,0),shot.get('take_version_floor',0),*versions])
        if len(floors) > value('GENERATION_SCOPE_TARGET_LIMIT') * value('STORYBOARD_REVISION_HISTORY_LIMIT'):
            raise ValueError('历史镜头身份数量达到上限')
        replace_all = state.get('blueprint_id') == 'free_create'
        result = (_compile_storyboard_revision if replace_all else _patch_existing_storyboard)(state, envelope['artifact'])
        touched = [row['shot_id'] for row in envelope['artifact']['script_shots']]
        result['storyboard_revision_scope'] = {'semantics':'replace_all' if replace_all else 'patch_existing',
                                               'shot_ids':touched}
        result['take_version_floors'] = floors
        for shot in result['video_shots']:
            if replace_all or shot['shot_id'] in touched:
                shot['take_version_floor'] = floors.get(shot['shot_id'], 0)
        result['plan_version'] = state['plan_version'] + 1
        result['storyboard_revision'] = identity
        digest = hashlib.sha256(original).hexdigest()
        # Read-only raw JSON: .snapshot deliberately bypasses portable_json's
        # path rewriting so archive SHA and original metadata stay immutable.
        relative = f'history/storyboard/{state["plan_version"]}-{digest}.snapshot'
        result['storyboard_history'] = {'count':count,'bytes':total,'latest':{
            'format':'video_agent.run_state.snapshot/v1','schema_version':state['schema_version'],
            'path':f'runs/{run_id}/{relative}','sha256':digest,'size':len(original),
            'plan_version':state['plan_version'],
            'removed_shot_ids':sorted(set(shot['shot_id'] for shot in state['video_shots'])-
                                      set(shot['shot_id'] for shot in result['video_shots']))}}
        _invalidate_generation_auth_domains(result, True, True, 'storyboard_revision')
        auth = result.get('generation_auth')
        if isinstance(auth, dict):
            auth['stale'] = True
            for scope in (auth.get('scopes') or {}).values():
                if isinstance(scope, dict):scope['stale'] = True
        result['updated_at'] = _now_iso()
        _recompute_summary(result)
        try:
            state_io.measure(result, maximum)
        except state_io.OperationError as error:
            raise ValueError('新计划超过安全处理上限，原计划已保留') from error
        archive = path.parent / relative
        archive.parent.mkdir(parents=True,exist_ok=True)
        temporary = archive.with_name('.' + archive.name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            with temporary.open('xb') as stream:
                stream.write(original)
                stream.flush()
                os.fsync(stream.fileno())
            try:
                os.link(temporary, archive)
            except FileExistsError:
                if archive.stat().st_size != len(original) or archive.read_bytes() != original:
                    raise ValueError('分镜历史文件冲突，原计划已保留')
        finally:
            temporary.unlink(missing_ok=True)
        save_run_state(result)
        return result


# Pure lifecycle/metadata stages that do NOT alter the creative plan or invalidate generation_auth
_META_NON_VERSIONED_STAGES = {
    "phase",
    "updream_project",
    "design_outputs",
}

# Stages that change paid image generation scope/cost
_IMAGE_SCOPE_MUTATING_STAGES = {
    "generation_models",
    "image_settings",
    "add_ref_image",
    "add_design_image",
    "world_adapt",
    "style_transfer",
    "append_segment",
}

# Stages that change paid video generation scope/cost
_VIDEO_SCOPE_MUTATING_STAGES = {
    "generation_models",
    "budget",
    "add_shots",
    "shot_states",
    "world_adapt",
    "style_transfer",
    "replace_slot",
    "shot_refs",
    "character_view",
    "append_segment",
}

def _video_durations(state: dict[str, Any]) -> dict[str, float]:
    return {
        sh["shot_id"]: float(sh["duration_sec"])
        for sh in state["video_shots"] if sh["shot_state"] == "generate"
    }


def get_domain_generation_auth(state: dict[str, Any], domain: str) -> dict[str, Any] | None:
    """Return the persisted authorization entry for 'image' (design) or 'video' (smoke/batch)."""
    auth = state.get("generation_auth")
    if not isinstance(auth, dict) or not auth:
        return None
    norm = "image" if str(domain or "").strip().lower() in ("image", "design") else "video"
    scopes = auth.get("scopes")
    if isinstance(scopes, dict):
        entry = scopes.get(norm)
        return entry if isinstance(entry, dict) and entry else None
    top_sc = str(auth.get("scope") or "").strip().lower()
    if norm == "image":
        return auth if top_sc == "design" else None
    return auth if top_sc in ("smoke", "batch", "repair") else None


def is_generation_auth_valid(state: dict[str, Any], domain: str | None = None) -> bool:
    """Check whether run_state's generation_auth is valid overall or for a specific media domain.

    domain:
      - None: check active top-level authorization (backward compatible)
      - 'image' / 'design': check decoupled image generation authorization
      - 'video' / 'smoke': check decoupled video generation authorization ('smoke' or 'batch')
      - 'batch': check decoupled video generation authorization with scope == 'batch'
    """
    auth = state.get("generation_auth")
    if not isinstance(auth, dict) or not auth:
        return False
    run_id = str(state.get("run_id") or "")
    if not run_id or auth.get("approved_run_id") != run_id:
        return False

    def _entry_valid(entry: dict[str, Any] | None, scope_ver_key: str) -> bool:
        if not isinstance(entry, dict) or not entry:
            return False
        if entry.get("stale"):
            return False
        if "approved_domain_scope_version" in entry and entry.get("approved_domain_scope_version") is not None:
            cur_dom_ver = int(state.get(scope_ver_key) or state.get("billing_scope_version") or 1)
            return int(entry.get("approved_domain_scope_version") or -1) == cur_dom_ver
        if "approved_scope_version" in entry and entry.get("approved_scope_version") is not None:
            cur_scope_ver = int(state.get("billing_scope_version") or 1)
            return int(entry.get("approved_scope_version") or -1) == cur_scope_ver
        cur_ver = int(state.get("plan_version") or 1)
        return int(entry.get("approved_plan_version") or -1) == cur_ver

    if domain is None:
        if auth.get("stale"):
            return False
        if isinstance(auth.get("scopes"), dict):
            top_sc = str(auth.get("scope") or "").strip().lower()
            if top_sc == "design":
                return _entry_valid(auth["scopes"].get("image"), "image_scope_version")
            if top_sc in ("smoke", "batch", "repair"):
                return _entry_valid(auth["scopes"].get("video"), "video_scope_version")
            return (
                _entry_valid(auth["scopes"].get("video"), "video_scope_version")
                or _entry_valid(auth["scopes"].get("image"), "image_scope_version")
            )
        return _entry_valid(auth, "billing_scope_version")

    dlow = str(domain).strip().lower()
    if dlow in ("image", "design"):
        entry = get_domain_generation_auth(state, "image")
        return bool(entry and entry.get("scope") == "design" and entry.get("approved_design_ids")
                    and _entry_valid(entry, "image_scope_version"))
    if dlow in ("video", "smoke", "batch"):
        entry = get_domain_generation_auth(state, "video")
        if not entry or not entry.get("approved_shot_ids") or not _entry_valid(entry, "video_scope_version"):
            return False
        allowed = {"video": ("smoke", "batch", "repair"), "smoke": ("smoke", "batch"), "batch": ("batch",)}
        return entry.get("scope") in allowed[dlow]
    return False


def authorize_run_generation(
    run_id: str,
    scope: str = "smoke",
    shot_ids: list[str] | None = None,
    plan_version: int | None = None,
) -> dict[str, Any]:
    """Host-agnostic decoupled generation authorization bound to run_id + per-media scope version."""
    valid_scopes = ("smoke", "batch", "design", "repair")
    sc = str(scope or "smoke").strip().lower()
    if sc not in valid_scopes:
        raise ValueError(f"Invalid authorization scope '{sc}', expected one of {valid_scopes}")
    with _run_state_lock(run_id):
        state = load_run_state(run_id)
        cur_ver = int(state.get("plan_version") or 1)
        cur_scope_ver = int(state.get("billing_scope_version") or 1)
        cur_img_scope_ver = int(state.get("image_scope_version") or cur_scope_ver)
        cur_vid_scope_ver = int(state.get("video_scope_version") or cur_scope_ver)
        if plan_version is not None and int(plan_version) != cur_ver:
            raise ValueError(
                f"PLAN_VERSION_STALE: 确认期间方案已从 v{plan_version} 更新到 v{cur_ver}，本次未授权，请按最新方案重新发起确认。"
            )

        is_image = sc == "design"
        domain = "image" if is_image else "video"
        id_key = "design_id" if is_image else "shot_id"
        candidates = (state.get("design_image_stage") or []) if is_image else [
            sh for sh in state["video_shots"] if sh["shot_state"] == "generate"
        ]
        if shot_ids is not None:
            ids = list(dict.fromkeys(str(x).strip() for x in shot_ids))
        elif sc == "smoke":
            hero = state["summary"].get("hero_smoke_shot_id")
            ids = [hero] if hero else []
        elif sc == "repair":
            ids = [sh[id_key] for sh in candidates if sh.get("status") == "pending_repair"]
        else:
            ids = [
                item[id_key] for item in candidates if item.get("status") != "completed"
                and (not is_image or not item.get("optional") or item.get("enabled", True))
            ]
        if not ids or not all(ids) or not set(ids).issubset({item[id_key] for item in candidates}):
            raise ValueError(f"INVALID_GENERATION_TARGETS: 请确认当前方案中的有效生成对象（{sc}）。")
        if sc == "smoke" and len(ids) != 1:
            raise ValueError("VIDEO_SCOPE_EXCEEDED: 首镜试拍一次只能确认一个镜头。")

        # Keep the other domain's original version and scope, including stale entries.
        other = "video" if is_image else "image"
        scopes = {}
        if (state.get("generation_auth") or {}).get("approved_run_id") == run_id:
            previous = get_domain_generation_auth(state, other)
            if previous:
                scopes[other] = previous

        state["billing_scope_version"] = cur_scope_ver
        state["image_scope_version"] = cur_img_scope_ver
        state["video_scope_version"] = cur_vid_scope_ver
        entry = {
            "scope": sc,
            "approved_design_ids" if is_image else "approved_shot_ids": ids,
            "approved_plan_version": cur_ver,
            "approved_scope_version": cur_scope_ver,
            "approved_domain_scope_version": cur_img_scope_ver if is_image else cur_vid_scope_ver,
            "approved_at": _now_iso(),
            "stale": False,
            "stale_reason": None,
        }
        scopes[domain] = entry
        state["generation_auth"] = {
            **entry,
            "approved_run_id": run_id,
            "approved_shot_ids": scopes.get("video", {}).get("approved_shot_ids", []),
            "approved_design_ids": scopes.get("image", {}).get("approved_design_ids", []),
            "scopes": scopes,
        }
        if sc in ("smoke", "batch"):
            state["phase"] = sc.upper()
        save_run_state(state)
        return state["generation_auth"]


def build_working_memory(run_id_or_state: str | dict[str, Any]) -> dict[str, Any]:
    """Build a compact host-agnostic structured working memory block (Slot 3 of Context Assembly)."""
    state = load_run_state(run_id_or_state) if isinstance(run_id_or_state, str) else run_id_or_state
    cur_ver = int(state.get("plan_version") or 1)
    auth = state.get("generation_auth") or {}
    auth_valid = is_generation_auth_valid(state)
    steps: list[dict[str, Any]] = []
    for d in state.get("design_image_stage") or []:
        steps.append(
            {
                "kind": "design_image",
                "id": d.get("design_id"),
                "title": d.get("title"),
                "status": d.get("status"),
                "bind_to_shots": d.get("bind_to_shots") or [],
            }
        )
    for sh in state.get("video_shots") or []:
        qc = sh.get("latest_qc_report") or {}
        steps.append(
            {
                "kind": "video_shot",
                "id": sh.get("shot_id"),
                "title": sh.get("title"),
                "shot_state": sh.get("shot_state"),
                "status": sh.get("status"),
                "needs_regen": bool(sh.get("needs_regen")),
                "duration_sec": sh.get("duration_sec"),
                "qc_verdict": qc.get("verdict"),
            }
        )
    img_auth = get_domain_generation_auth(state, "image") or {}
    vid_auth = get_domain_generation_auth(state, "video") or {}
    img_auth_valid = is_generation_auth_valid(state, "image")
    vid_auth_valid = is_generation_auth_valid(state, "video")
    return {
        "run_id": state.get("run_id"),
        "plan_version": cur_ver,
        "phase": state.get("phase"),
        "blueprint_id": state.get("blueprint_id"),
        "blueprint_title": state.get("blueprint_title"),
        "resolution": state.get("resolution"),
        "aspect_ratio": state.get("aspect_ratio"),
        "sound_mode": state.get("sound_mode"),
        "post_audio_expectation": (state.get("post_assembly") or {}).get("expect_audio"),
        "effective_safety_risk_tier": state.get("effective_safety_risk_tier"),
        "authorization": {
            "valid": auth_valid,
            "scope": auth.get("scope") if auth_valid else None,
            "approved_plan_version": auth.get("approved_plan_version"),
            "approved_shot_ids": auth.get("approved_shot_ids") or [],
            "approved_design_ids": auth.get("approved_design_ids") or [],
            "image": {
                "valid": img_auth_valid,
                "approved_design_ids": img_auth.get("approved_design_ids") or [] if img_auth_valid else [],
                "stale": bool(img_auth.get("stale")),
            },
            "video": {
                "valid": vid_auth_valid,
                "scope": vid_auth.get("scope") if vid_auth_valid else None,
                "approved_shot_ids": vid_auth.get("approved_shot_ids") or [] if vid_auth_valid else [],
                "stale": bool(vid_auth.get("stale")),
            },
        },
        "bound_characters": [
            {
                "pack_id": bc.get("pack_id"),
                "name": bc.get("canonical_name"),
                "variant": bc.get("selected_variant_id"),
                "has_audio": bool(bc.get("has_audio") or bc.get("preloaded_audio_count")),
            }
            for bc in (state.get("bound_characters") or [])
        ],
        "available_voices": [
            {"ref": v["ref"], "owner": v["owner"], "duration_sec": v.get("duration_sec")}
            for v in collect_available_voices(state)
        ],
        "world_adaptation": state.get("world_adaptation"),
        "steps": steps,
        "missing_gaps": list(state.get("missing_gaps") or []),
        "missing_assets": list(state.get("missing_assets") or [])[:5],
    }


def _invalidate_generation_auth_domains(
    state: dict[str, Any],
    mut_img: bool,
    mut_vid: bool,
    reason_str: str,
) -> None:
    if mut_img:
        state["image_scope_version"] = int(state.get("image_scope_version") or state.get("billing_scope_version") or 1) + 1
    if mut_vid:
        state["video_scope_version"] = int(state.get("video_scope_version") or state.get("billing_scope_version") or 1) + 1
    if mut_img or mut_vid:
        state["billing_scope_version"] = int(state.get("billing_scope_version") or 1) + 1
    auth = state.get("generation_auth")
    if not isinstance(auth, dict) or not (mut_img or mut_vid):
        return
    scopes = auth.get("scopes") if isinstance(auth.get("scopes"), dict) else None
    top_sc = str(auth.get("scope") or "").strip().lower()
    if scopes is not None:
        if mut_img and isinstance(scopes.get("image"), dict):
            scopes["image"]["stale"] = True
            scopes["image"]["stale_reason"] = reason_str
        if mut_vid and isinstance(scopes.get("video"), dict):
            scopes["video"]["stale"] = True
            scopes["video"]["stale_reason"] = reason_str
        if (top_sc == "design" and mut_img) or (top_sc != "design" and mut_vid):
            auth["stale"] = True
            auth["stale_reason"] = reason_str
    else:
        if (top_sc == "design" and mut_img) or (top_sc != "design" and mut_vid) or not top_sc:
            auth["stale"] = True
            auth["stale_reason"] = reason_str


def _patch_run_stage_unlocked(run_id: str, stage: str, payload: dict[str, Any]) -> dict[str, Any]:
    state = load_run_state(run_id)
    from .confirmed_dialogue import authored_identity, clear_confirmed_shot
    confirmed_before = {shot['shot_id']:authored_identity(shot) for shot in state.get('video_shots', [])
                        if 'confirmed_dialogue' in shot}
    shared = load_shared_assets()
    ops = [{"stage": stage, "payload": payload}]
    if stage == "batch":
        ops = payload.get("operations") or payload.get("ops") or []
        if not isinstance(ops, list) or not ops:
            raise ValueError("batch stage requires non-empty 'operations' list")
        # A split can reference the new shot IDs before they exist, or remove the only
        # shot used as the insertion anchor. Materialize new shots first in such batches.
        kinds = {str(op.get("stage")) for op in ops if isinstance(op, dict)}
        if ({"add_shots", "remove_shots"} <= kinds
                and kinds <= {"add_shots", "remove_shots", "shot_refs", "update_ref_image", "update_design_image", "image_settings"}
                and all(isinstance(op, dict) for op in ops)):
            existing_ids = {s["shot_id"] for s in state["video_shots"]}
            # Preserve remove-then-recreate semantics when a caller reuses an existing ID.
            new_ids = set()
            for op in ops:
                if op.get("stage") == "add_shots":
                    data = op.get("payload") or {}
                    rows = data.get("shots") or data.get("items") or []
                    for row in ([rows] if isinstance(rows, dict) else rows):
                        new_ids.add(row.get("shot_id"))
            if new_ids.isdisjoint(existing_ids):
                ops = sorted(ops, key=lambda op: op.get("stage") != "add_shots")

    # Compare the effective plan once, including script and qc_repair changes inside a batch.
    before_refs = {shot['shot_id']:bool(shot.get('ref_images')) for shot in state.get('video_shots', [])}
    before_durations = _video_durations(state)
    before_designs = {d["design_id"] for d in state.get("design_image_stage", [])}
    before_ratio = state.get("aspect_ratio")
    stages = []
    for idx, op in enumerate(ops):
        if not isinstance(op, dict) or not op.get("stage"):
            raise ValueError(f"batch operation #{idx} must have 'stage' and 'payload'")
        sub_stage = str(op["stage"])
        if sub_stage == "batch":
            raise ValueError("Nested batch operations are not supported")
        stages.append(sub_stage)
        _apply_patch_stage_in_memory(state, shared, sub_stage, dict(op.get("payload") or {}))

    binding_policy = None
    for shot in state.get('video_shots', []):
        sid = shot['shot_id']
        has_refs = bool(shot.get('ref_images'))
        if (state.get('blueprint_id') == 'free_create' and sid in before_refs and before_refs[sid] != has_refs
                and shot.get('shot_state') == 'generate' and shot.get('generation_mode') in {'文生视频','定妆图生视频'}):
            mode = '定妆图生视频' if has_refs else '文生视频'
            if mode != shot['generation_mode']:
                shot['generation_mode'] = mode
                if isinstance(shot.get('shot_spec'), dict):
                    shot['shot_spec']['mode'] = mode
                if binding_policy is None:
                    binding_policy = load_adapter_policy(state.get('generation_settings'))
                shot['adapter_routes'] = _resolve_video_routes(
                    binding_policy, mode,
                    state.get('effective_safety_risk_tier','standard'), float(shot.get('duration_sec') or 5),
                    state.get('resolution',DEFAULT_VIDEO_RESOLUTION), state.get('aspect_ratio','16:9'),
                    '纯音乐后期贴回')
                _sync_shot_ref_index_block(shot, state)
    normalized_images = False
    if any(name not in _META_NON_VERSIONED_STAGES for name in stages):
        from .design_settings import normalize_pending
        normalized_images = normalize_pending(state)
        state["plan_version"] = int(state.get("plan_version") or 1) + 1
    mut_img = (
        normalized_images or not _IMAGE_SCOPE_MUTATING_STAGES.isdisjoint(stages)
        or before_ratio != state.get("aspect_ratio")
        or before_designs != {d["design_id"] for d in state.get("design_image_stage", [])}
    )
    mut_vid = not _VIDEO_SCOPE_MUTATING_STAGES.isdisjoint(stages) or before_durations != _video_durations(state)
    if mut_img or mut_vid:
        reason = f"batch:{','.join(stages)}" if stage == "batch" else f"stage:{stage}"
        _invalidate_generation_auth_domains(state, mut_img, mut_vid, reason)
    for shot in state.get('video_shots', []):
        if shot.get('shot_id') in confirmed_before and authored_identity(shot) != confirmed_before[shot['shot_id']]:
            clear_confirmed_shot(shot)
    _recompute_summary(state)
    save_run_state(state)
    return state


def _ensure_shot_routes_for_generate(shot: dict[str, Any], state: dict[str, Any], policy: dict[str, Any]) -> None:
    """Ensure a shot promoted from reuse_clean/skip to generate has complete adapter_routes & preprocess_actions."""
    if (shot.get("adapter_routes") or {}).get("primary"):
        return
    has_clip = bool(shot.get("source_clip_local") or shot.get("source_clip_asset_id"))
    cur_mode = shot.get("generation_mode") or ""
    if not cur_mode or cur_mode == "直接复用原片（0 成本）":
        shot["generation_mode"] = "原片视觉换角" if has_clip else "定妆图生视频"
    snd_mode = state.get("sound_mode", "纯音乐后期贴回")
    shot["adapter_routes"] = _resolve_video_routes(
        policy,
        shot["generation_mode"],
        state.get("effective_safety_risk_tier", "standard"),
        float(shot.get("duration_sec") or 5.0),
        state.get("resolution", DEFAULT_VIDEO_RESOLUTION),
        state.get("aspect_ratio", "16:9"),
        snd_mode,
    )
    if not shot.get("preprocess_actions"):
        strip_modes = set(policy.get("preprocess_rules", {}).get("auto_strip_audio_for_sound_modes", []))
        shot["preprocess_actions"] = {
            "strip_source_audio": bool(has_clip and snd_mode in strip_modes),
            "trim_source_ms": (
                [shot["source_trim_start_ms"], shot["source_trim_end_ms"]]
                if shot.get("source_trim_start_ms") is not None and shot.get("source_trim_end_ms") is not None
                else None
            ),
            "min_ref_image_side_px": int(policy.get("preprocess_rules", {}).get("min_ref_image_side_px", 320)),
        }


def _apply_patch_stage_in_memory(
    state: dict[str, Any],
    shared: dict[str, Any],
    stage: str,
    payload: dict[str, Any],
) -> None:
    run_id = str(state.get("run_id") or "")

    timeline_edit = stage in {"reorder_shots", "add_shots", "remove_shots", "shot_states", "append_segment"}
    initial_windows = _shot_windows(state) if timeline_edit else {}
    retime = stage in ("shot_refs", "qc_repair", "script")
    if retime:
        previous_windows = _shot_windows(state)
        previous_subs = list(state.get("subtitles") or [])

    if stage == 'generation_models':
        from .generation_models import bind
        bind(state, payload)

    elif stage == "phase":
        new_phase = payload.get("phase")
        if new_phase not in VALID_PHASES:
            raise ValueError(f"Invalid phase: {new_phase}")
        state["phase"] = new_phase

    elif stage == "updream_project":
        if payload.get("updream_project_id") is not None:
            state["updream_project_id"] = str(payload["updream_project_id"]).strip() or None
        if payload.get("updream_project_url") is not None:
            state["updream_project_url"] = str(payload["updream_project_url"]).strip() or None
        if payload.get("updream_project_name") is not None:
            state["updream_project_name"] = str(payload["updream_project_name"]).strip() or None
        if payload.get("conversation_id") is not None:
            state["conversation_id"] = str(payload["conversation_id"]).strip() or None

    elif stage == "budget":
        policy = load_adapter_policy(state.get('generation_settings'))
        if payload.get("budget_cap") is not None:
            new_cap = int(payload["budget_cap"])
            if new_cap <= 0:
                raise ValueError("budget_cap must be positive")
            state["budget_cap"] = new_cap
        recompute_routes = False
        if payload.get("resolution") is not None:
            res_req = str(payload["resolution"]).strip().lower()
            if res_req not in ("480p", "720p", "1080p"):
                raise ValueError(f"Invalid resolution '{payload['resolution']}', expected one of ('480p', '720p', '1080p')")
            state["resolution"] = res_req
            recompute_routes = True
        if payload.get("aspect_ratio"):
            ar_raw = str(payload["aspect_ratio"]).strip()
            state["aspect_ratio"] = ASPECT_RATIO_MAP.get(ar_raw, ar_raw)
            for design in state.get('design_image_stage') or []:
                if (design.get('uses_default_aspect_ratio') and design.get('status') != 'completed'
                        and design.get('layer_role') not in ('lead', 'supporting')):
                    design['aspect_ratio'] = state['aspect_ratio']
            recompute_routes = True
        if recompute_routes:
            # Re-resolve routes cleanly per model adapter spec so sed2-5 gets lowercase "1080p",
            # kling-v3-omni gets mode="pro" without a bogus resolution field, and aspect ratios stay valid!
            risk_tier = state.get("effective_safety_risk_tier", "standard")
            snd_mode = state.get("sound_mode", "纯音乐后期贴回")
            for sh in state.get("video_shots", []):
                if sh.get("shot_state") != "generate" and not sh.get("adapter_routes"):
                    continue
                sh_mode = str(sh.get("generation_mode") or "定妆图生视频")
                sh_snd = shot_sound_mode(sh, snd_mode)
                sh["adapter_routes"] = _resolve_video_routes(
                    policy,
                    sh_mode,
                    risk_tier,
                    float(sh.get("duration_sec") or 5.0),
                    state["resolution"],
                    state["aspect_ratio"],
                    sh_snd,
                )

    elif stage == "shot_states":
        # payload: {"updates": {"shot_02": "skip", ...}} OR {"shot_states": {...}} OR direct {"shot_02": "skip"}
        updates = payload.get("updates") or payload.get("shot_states") or payload
        shot_map = {s["shot_id"]: s for s in state["video_shots"]}
        policy_lazy: dict[str, Any] | None = None
        for sid, new_st in updates.items():
            if sid not in shot_map:
                raise KeyError(f"Unknown shot_id: {sid}")
            if new_st not in VALID_SHOT_STATES:
                raise ValueError(f"Invalid shot_state '{new_st}', expected one of {VALID_SHOT_STATES}")
            shot = shot_map[sid]
            if new_st == "reuse_clean" and not (shot.get("source_clip_local") or shot.get("source_clip_asset_id")):
                raise ValueError(f"Shot {sid} has no source clip to reuse_clean")
            shot["shot_state"] = new_st
            if new_st == "skip":
                shot["status"] = "skipped"
            elif new_st == "reuse_clean":
                shot["status"] = "reused"
            else:
                if shot.get("status") in ("skipped", "reused"):
                    shot["status"] = "pending"
                # Shots initialized as zero-cost reuse_clean lack adapter_routes & preprocess_actions;
                # populate them automatically when toggled to generate so execution never fails with 0 attempts.
                if not shot.get("adapter_routes"):
                    if policy_lazy is None:
                        policy_lazy = load_adapter_policy(state.get('generation_settings'))
                    has_clip = bool(shot.get("source_clip_local") or shot.get("source_clip_asset_id"))
                    cur_mode = shot.get("generation_mode") or ""
                    if not cur_mode or cur_mode == "直接复用原片（0 成本）":
                        shot["generation_mode"] = "原片视觉换角" if has_clip else "定妆图生视频"
                    snd_mode = state.get("sound_mode", "纯音乐后期贴回")
                    shot["adapter_routes"] = _resolve_video_routes(
                        policy_lazy,
                        shot["generation_mode"],
                        state.get("effective_safety_risk_tier", "standard"),
                        float(shot.get("duration_sec") or 5.0),
                        state.get("resolution", DEFAULT_VIDEO_RESOLUTION),
                        state.get("aspect_ratio", "16:9"),
                        snd_mode,
                    )
                    if not shot.get("preprocess_actions"):
                        strip_modes = set(policy_lazy.get("preprocess_rules", {}).get("auto_strip_audio_for_sound_modes", []))
                        shot["preprocess_actions"] = {
                            "strip_source_audio": bool(has_clip and snd_mode in strip_modes),
                            "trim_source_ms": (
                                [shot["source_trim_start_ms"], shot["source_trim_end_ms"]]
                                if shot.get("source_trim_start_ms") is not None and shot.get("source_trim_end_ms") is not None
                                else None
                            ),
                            "min_ref_image_side_px": int(policy_lazy.get("preprocess_rules", {}).get("min_ref_image_side_px", 320)),
                        }
                    _sync_shot_ref_index_block(shot)

    elif stage == 'image_settings':
        from .design_settings import patch as patch_image_settings
        patch_image_settings(state, payload)

    elif stage in ("add_ref_image", "add_design_image"):
        if "shot_ids" in payload or "shot_id" in payload:
            raise ValueError("新增定妆图请用 bind_to_shots 传镜头编号列表，不能使用 shot_ids 或 shot_id。")
        policy = load_adapter_policy(state.get('generation_settings'))
        existing_dids = {d["design_id"] for d in state.get("design_image_stage", [])}
        raw_did = str(payload.get("ref_id") or payload.get("design_id") or "").strip()
        if not raw_did:
            idx_n = len(existing_dids) + 1
            raw_did = f"ref_img_{idx_n:02d}"
            while raw_did in existing_dids:
                idx_n += 1
                raw_did = f"ref_img_{idx_n:02d}"
        elif raw_did in existing_dids:
            raise ValueError(f"Reference image ID already exists: {raw_did} (use stage='update_ref_image' to modify)")

        prompt_txt = str(payload.get("prompt") or "").strip()
        if not prompt_txt:
            raise ValueError("add_ref_image requires non-empty 'prompt'")
        title = str(payload.get("title") or raw_did)[:80]
        role_tag = str(payload.get("role_tag") or "参考图")[:32]
        src_specs = list(payload.get("source_refs") or payload.get("ref_images") or [])
        asset = direct_design.attachment(src_specs)
        resolved_refs = [{'asset_id':asset}] if asset else _resolve_source_ref_specs(state, src_specs)
        require_refs = bool(payload.get("require_source_refs", bool(src_specs)))

        # Preserve LLM's explicit prompt verbatim; only validate [参考图N] tags and attach neutral index header
        prompt_txt = _sync_design_prompt_refs(prompt_txt, resolved_refs)

        route_key = str(payload.get("route_preset") or "default_design")
        img_routes = policy.get("image_routes", {})
        chosen_routes = img_routes.get(route_key) or img_routes.get("default_design")

        bind_raw = payload.get("bind_to_shots")
        if bind_raw == "all":
            bind_sids = [s["shot_id"] for s in state.get("video_shots", []) if s.get("shot_state") == "generate"]
        elif isinstance(bind_raw, str) and bind_raw.strip():
            bind_sids = [bind_raw.strip()]
        else:
            bind_sids = [str(x).strip() for x in (bind_raw or []) if str(x).strip()]

        layer_role_val = str(payload.get("layer_role") or "").strip() or None
        replaces_pid_val = str(payload.get("replaces_pack_id") or "").strip() or None
        replaces_pids_val = [str(x).strip() for x in (payload.get("replaces_pack_ids") or []) if str(x).strip()]
        # Auto-infer replaces_pack_id for single-character redraws so raw character refs are safely superseded without touching ref_audios
        if (
            "replaces_pack_id" not in payload
            and "replaces_pack_ids" not in payload
            and not replaces_pid_val
            and not replaces_pids_val
        ):
            non_char_role_cues = ("场景", "空镜", "道具", "首帧", "关键帧", "群像", "伴舞", "合图", "合影", "背景", "双人", "多人")
            role_and_title = f"{role_tag} {title}"
            is_non_char_ref = (
                (layer_role_val is not None and layer_role_val not in ("lead", "supporting"))
                or any(k in role_and_title for k in non_char_role_cues)
            )
            if not is_non_char_ref:
                # Resolve by identity, never by display title. A style source can be
                # shared by many characters, so ambiguous bindings stay explicit.
                source_ids = {r["research_image_id"] for r in resolved_refs if r.get("research_image_id")}
                char_targets = {
                    r["pack_id"] for sh in state["video_shots"] if sh["shot_id"] in bind_sids
                    for r in sh.get("ref_images", [])
                    if r.get("pack_id") and r.get("research_image_id") in source_ids
                }
                for ref in resolved_refs:
                    asset = str(ref.get("asset_code") or "")
                    if ref.get("pack_id"):
                        char_targets.add(ref["pack_id"])
                    elif asset.startswith("CH_NPC_"):
                        char_targets.add(asset)
                if len(char_targets) == 1:
                    replaces_pid_val = char_targets.pop()
                    layer_role_val = layer_role_val or "lead"
                elif not char_targets and not resolved_refs:
                    # For text-only adhoc characters (which carry no ref_images on shots), exact role_tag match
                    # safely associates the character's design image so bind_to_shots='all' honors present_slots.
                    rtag_norm = role_tag.strip().lower()
                    adhoc_hits = [
                        str(bc.get("pack_id") or "")
                        for bc in state.get("bound_characters", [])
                        if str(bc.get("pack_id") or "").startswith("adhoc_")
                        and str(bc.get("canonical_name") or "").strip().lower() == rtag_norm
                    ]
                    if len(adhoc_hits) == 1:
                        replaces_pid_val = adhoc_hits[0]
                        layer_role_val = layer_role_val or "lead"

        if bind_raw == "all":
            bind_sids = design_bindings.matching_shots(state, {
                "replaces_pack_id": replaces_pid_val, "replaces_pack_ids": replaces_pids_val})

        design_entry: dict[str, Any] = {
            "design_id": raw_did,
            "shot_id": bind_sids[0] if len(bind_sids) == 1 else None,
            "title": title,
            "role_tag": role_tag,
            "layer_role": layer_role_val,
            "replaces_pack_id": replaces_pid_val,
            "replaces_pack_ids": replaces_pids_val,
            "optional": False,
            "enabled": True,
            "status": "pending",
            "require_source_refs": require_refs,
            "source_ref_specs": [str(x) if not isinstance(x, dict) else x for x in src_specs],
            "ref_images": resolved_refs,
            "prompt": prompt_txt,
            "bind_to_shots": bind_sids,
            "bind_to_shots_all": bind_raw == "all",
            "adapter_routes": chosen_routes,
        }
        from .design_settings import apply as apply_design_settings
        apply_design_settings(design_entry, payload, state)
        state.setdefault("design_image_stage", []).append(design_entry)

        shot_map = {s["shot_id"]: s for s in state.get("video_shots", [])}
        for sid in bind_sids:
            if sid not in shot_map:
                raise KeyError(f"Unknown shot_id in bind_to_shots: {sid}")
            _bind_design_to_shot(shot_map[sid], design_entry, state)

    elif stage in ("update_ref_image", "update_design_image"):
        did = str(payload.get("ref_id") or payload.get("design_id") or "").strip()
        design = next((d for d in state.get("design_image_stage", []) if d["design_id"] == did), None)
        if design is None:
            raise KeyError(f"Unknown ref_id / design_id: {did}")

        changed_gen = False
        changed_meta = False
        if payload.get("title"):
            design["title"] = str(payload["title"])[:80]
            changed_meta = True
        if payload.get("role_tag"):
            design["role_tag"] = str(payload["role_tag"])[:32]
            changed_meta = True
        if "replaces_pack_id" in payload:
            design["replaces_pack_id"] = str(payload.get("replaces_pack_id") or "").strip() or None
            changed_meta = True
        if "replaces_pack_ids" in payload:
            design["replaces_pack_ids"] = [str(x).strip() for x in (payload.get("replaces_pack_ids") or []) if str(x).strip()]
            changed_meta = True
        if "layer_role" in payload:
            design["layer_role"] = str(payload.get("layer_role") or "").strip() or None
            changed_meta = True
        if "source_refs" in payload or "ref_images" in payload:
            src_specs = list(payload.get("source_refs") if "source_refs" in payload else payload.get("ref_images") or [])
            _set_design_edit_refs(state, design, src_specs)
            design["require_source_refs"] = bool(payload.get("require_source_refs", bool(src_specs)))
            changed_gen = True
        if payload.get("prompt"):
            p_txt = str(payload["prompt"]).strip()
            design["prompt"] = _sync_design_prompt_refs(p_txt, design.get("ref_images") or [])
            changed_gen = True
        from .design_settings import apply as apply_design_settings
        changed_gen = apply_design_settings(design, payload, state, updating=True) or changed_gen
        if changed_gen:
            design["status"] = "pending"
            design.pop("result_url", None)
            design.pop("local_path", None)
            design.pop("repair_note", None)
            _invalidate_downstream_shots(state, did, f"上游参考图 {did} 已更新，下游成片需重拍对齐")

        shot_map = {s["shot_id"]: s for s in state.get("video_shots", [])}
        if "bind_to_shots" in payload or (changed_meta and design_bindings.shared_design(design)):
            bind_raw = payload.get("bind_to_shots", "all")
            design["bind_to_shots_all"] = bind_raw == "all"
            if bind_raw == "all":
                new_sids = design_bindings.matching_shots(state, design)
            elif isinstance(bind_raw, str) and bind_raw.strip():
                new_sids = [bind_raw.strip()]
            else:
                new_sids = [str(x).strip() for x in (bind_raw or []) if str(x).strip()]
            old_sids = set(design.get("bind_to_shots") or [])
            for sid in old_sids - set(new_sids):
                if sid in shot_map:
                    _unbind_design_from_shot(shot_map[sid], did, state)
            design["bind_to_shots"] = new_sids
            design["shot_id"] = new_sids[0] if len(new_sids) == 1 else None
            for sid in new_sids:
                if sid not in shot_map:
                    raise KeyError(f"Unknown shot_id in bind_to_shots: {sid}")
                _bind_design_to_shot(shot_map[sid], design, state)
        elif changed_gen or changed_meta:
            # Sync updated metadata (or clear stale uploaded_url until regenerated) on already-bound shots
            for sh in state.get("video_shots", []):
                if any(r.get("stage_ref") == f"design:{did}" for r in sh.get("ref_images", [])):
                    _bind_design_to_shot(sh, design, state)

    elif stage in ("remove_ref_image", "remove_design_image"):
        did = str(payload.get("ref_id") or payload.get("design_id") or "").strip()
        designs = state.get("design_image_stage", [])
        kept = [d for d in designs if d["design_id"] != did]
        if len(kept) == len(designs):
            raise KeyError(f"Unknown ref_id / design_id: {did}")
        state["design_image_stage"] = kept
        for sh in state.get("video_shots", []):
            _unbind_design_from_shot(sh, did, state)

    elif stage == "shot_refs":
        policy = load_adapter_policy(state.get('generation_settings'))
        raw_sids = payload.get("shot_ids") or ([payload["shot_id"]] if payload.get("shot_id") else [])
        if raw_sids == "all":
            target_sids = [s["shot_id"] for s in state.get("video_shots", []) if s.get("shot_state") == "generate"]
        else:
            target_sids = [str(x).strip() for x in (raw_sids if isinstance(raw_sids, list) else [raw_sids]) if str(x).strip()]
        if not target_sids:
            raise ValueError("shot_refs requires 'shot_id' or 'shot_ids'")

        shot_map = {s["shot_id"]: s for s in state.get("video_shots", [])}
        bound_by_pid = {bc["pack_id"]: bc for bc in state.get("bound_characters", []) if isinstance(bc, dict) and bc.get("pack_id")}
        all_chars_map = load_all_characters()
        target_vdom = (state.get("world_anchor") or {}).get("base_visual_style")

        add_chars_raw = list(payload.get("add_characters") or [])
        rem_chars_raw = {str(x).strip().lower() for x in (payload.get("remove_characters") or []) if str(x).strip()}
        add_refs_raw = list(payload.get("add_refs") or [])
        rem_refs_raw = {str(x).strip() for x in (payload.get("remove_refs") or []) if str(x).strip()}

        for sid in target_sids:
            if sid not in shot_map:
                raise KeyError(f"Unknown shot_id: {sid}")
            sh = shot_map[sid]

            if payload.get("title"):
                sh["title"] = str(payload["title"])[:60]
            if payload.get("duration_sec"):
                new_dur = round(float(payload["duration_sec"]), 2)
                sh["duration_explicit"] = True
                sh["duration_sec"] = new_dur
                sh_snd_cur = shot_sound_mode(sh, state.get("sound_mode", "纯音乐后期贴回"))
                sh["adapter_routes"] = _resolve_video_routes(
                    policy,
                    str(sh.get("generation_mode") or "定妆图生视频"),
                    state.get("effective_safety_risk_tier", "standard"),
                    new_dur,
                    state.get("resolution", "720p"),
                    state.get("aspect_ratio", "16:9"),
                    sh_snd_cur,
                )
                for qitem in (state.get("post_assembly") or {}).get("video_sequence") or []:
                    if qitem.get("shot_id") == sid:
                        qitem["target_duration_ms"] = int(round(new_dur * 1000))

            # Optional generation_mode, enable_audio, or explicit ref_audios toggle
            explicit_sr_ref_audios = payload.get("ref_audios") if "ref_audios" in payload else None
            auto_audio_from_refs = bool(
                "enable_audio" not in payload
                and (payload.get("native_bgm") is True or bool(explicit_sr_ref_audios))
            )
            if "enable_audio" in payload or payload.get("generation_mode") or auto_audio_from_refs:
                en_a = True if auto_audio_from_refs else payload.get("enable_audio")
                was_audio_on = bool(
                    sh.get("generation_mode") == "多图配干声重拍"
                    or (sh.get("shot_spec") or {}).get("audio_enabled")
                    or (sh.get("adapter_routes") or {}).get("primary", {}).get("params", {}).get("sound")
                    or sh.get("ref_audios")
                )
                new_mode = str(payload.get("generation_mode") or sh.get("generation_mode") or "多图配干声重拍")
                if new_mode == "video_edit":
                    new_mode = "原片视觉换角"
                elif new_mode == "ref2v":
                    new_mode = "多图配干声重拍" if (en_a is not False and (en_a is True or was_audio_on)) else "定妆图生视频"
                elif en_a is True and new_mode in ("定妆图生视频", "文生视频"):
                    new_mode = "多图配干声重拍"
                elif en_a is False and new_mode == "多图配干声重拍":
                    new_mode = "定妆图生视频"
                sh["generation_mode"] = new_mode
                snd_mode = "用角色预装干声说新台词" if (en_a is True or new_mode == "多图配干声重拍") else "纯音乐后期贴回"
                sh["adapter_routes"] = _resolve_video_routes(
                    policy,
                    new_mode,
                    state.get("effective_safety_risk_tier", "standard"),
                    float(sh["duration_sec"]),
                    state.get("resolution", DEFAULT_VIDEO_RESOLUTION),
                    state.get("aspect_ratio", "16:9"),
                    snd_mode,
                )
                if snd_mode == "用角色预装干声说新台词":
                    sh["prompt"] = re.sub(r"[，,；;。]?\s*无需生成背景音乐与对白[。.]?", "", sh.get("prompt", "")).strip()
                    # Backfill audio strictly for declared speakers (if any), else present characters (unless LLM explicitly passes ref_audios or only enables native_bgm without dialogue)
                    pure_bgm_enable = payload.get("native_bgm") is True and "enable_audio" not in payload and not sh.get("dialogue_text")
                    no_dialogue = (payload.get("dialogue_mode") or sh.get("dialogue_mode")) == "none"
                    if explicit_sr_ref_audios is None and not ("speakers" in payload or sh.get("speakers")) and not pure_bgm_enable and not no_dialogue:
                        _backfill_shot_audios_from_present_chars(sh, state, all_chars_map)
                elif en_a is False:
                    sh["ref_audios"] = []
                    sh.pop("explicit_ref_audios", None)

            # Remove characters (and track vacated slot_bindings so add_characters can fill them cleanly!)
            vacated_slots: list[tuple[str, str]] = []
            if rem_chars_raw:
                sh["ref_images"] = [
                    r
                    for r in sh.get("ref_images", [])
                    if str(r.get("pack_id", "")).lower() not in rem_chars_raw
                    and str(r.get("replaces_pack_id", "")).lower() not in rem_chars_raw
                    and str(r.get("owner_name", "")).lower() not in rem_chars_raw
                ]
                if sh.get("superseded_ref_images"):
                    sh["superseded_ref_images"] = [
                        r
                        for r in sh.get("superseded_ref_images", [])
                        if str(r.get("pack_id", "")).lower() not in rem_chars_raw
                        and str(r.get("owner_name", "")).lower() not in rem_chars_raw
                    ]
                sh["ref_audios"] = [
                    a
                    for a in sh.get("ref_audios", [])
                    if str(a.get("pack_id", "")).lower() not in rem_chars_raw
                    and str(a.get("canonical_name", "")).lower() not in rem_chars_raw
                ]
                _set_shot_design_deps(sh, _collect_shot_design_deps(sh, state))
                if isinstance(sh.get("shot_spec"), dict) and isinstance(sh["shot_spec"].get("slot_bindings"), dict):
                    sbind = sh["shot_spec"]["slot_bindings"]
                    for sl_k in list(sbind.keys()):
                        kept_entries = []
                        for ent in sbind[sl_k]:
                            if (
                                str(ent.get("pack_id", "")).lower() in rem_chars_raw
                                or str(ent.get("name", "")).lower() in rem_chars_raw
                            ):
                                vacated_slots.append((sl_k, str(ent.get("anchor") or "")))
                            else:
                                kept_entries.append(ent)
                        if kept_entries:
                            sbind[sl_k] = kept_entries
                        else:
                            del sbind[sl_k]

            # Add characters (strictly respecting the run's single locked view per pack_id & syncing shot_spec.slot_bindings!)
            shot_wants_audio = bool(
                payload.get("enable_audio") is True
                or sh.get("generation_mode") == "多图配干声重拍"
                or (sh.get("adapter_routes") or {}).get("primary", {}).get("params", {}).get("sound")
            )
            for cspec in add_chars_raw:
                c_list = _resolve_slot_character_flexible(cspec, target_visual_domain=target_vdom)
                for c in c_list:
                    pid = c["pack_id"]
                    if pid in bound_by_pid and "#" not in str(cspec) and "@" not in str(cspec):
                        bc = bound_by_pid[pid]
                        cpack = all_chars_map.get(pid)
                        lv = _bound_locked_view(cpack, bc)
                        if lv:
                            _apply_locked_variant_metadata(c, lv)
                    else:
                        _ensure_locked_view(c)
                    from .catalog_adoptions import record
                    record(c)
                    if pid not in bound_by_pid:
                        bc_sum = _bound_char_summary(c)
                        state.setdefault("bound_characters", []).append(bc_sum)
                        bound_by_pid[pid] = bc_sum

                    if not any(r.get("pack_id") == pid for r in sh.get("ref_images", [])):
                        for v in _pick_views(c, max_views=1):
                            if _is_concrete_ref(v):
                                sh.setdefault("ref_images", []).append({"pack_id": pid, "owner_name": c["canonical_name"], **v})
                    if shot_wants_audio and not any(a.get("pack_id") == pid for a in sh.get("ref_audios", [])):
                        local_auds = [a for a in (c.get("preloaded_audio") or []) if _is_concrete_ref(a)]
                        if local_auds:
                            sh.setdefault("ref_audios", []).append({"pack_id": pid, "canonical_name": c["canonical_name"], **local_auds[0]})
                    if isinstance(sh.get("shot_spec"), dict):
                        sbind = sh["shot_spec"].setdefault("slot_bindings", {})
                        already_in_sb = any(
                            ent.get("pack_id") == pid for ents in sbind.values() for ent in ents
                        )
                        if not already_in_sb:
                            if vacated_slots:
                                tgt_sl, tgt_anchor = vacated_slots.pop(0)
                            else:
                                tgt_sl = f"Slot_Guest_{pid}"
                                tgt_anchor = ""
                            sbind.setdefault(tgt_sl, []).append(
                                {
                                    "pack_id": pid,
                                    "name": c["canonical_name"],
                                    "anchor": tgt_anchor,
                                    "features": c.get("appearance_features") or "",
                                    "proportions": c.get("absolute_proportions") or "",
                                }
                            )

            # Remove explicit refs (image-only: by design_id / stage_ref / frame_id / upload_id / char:<pack_id> / kit:<asset_code>; preserves ref_audios!)
            if rem_refs_raw:
                kept_refs = []
                for r in sh.get("ref_images", []):
                    keys = {
                        str(r.get("stage_ref") or ""),
                        str(r.get("stage_ref") or "").removeprefix("design:"),
                        str(r.get("frame_id") or ""),
                        f"frame:{r.get('frame_id')}" if r.get("frame_id") else "",
                        f"scratch_frame:{r.get('frame_id')}" if r.get("frame_id") else "",
                        str(r.get("scratch_token") or ""),
                        str(r.get("ref_token") or ""),
                        str(r.get("upload_id") or ""),
                        f"upload:{r.get('upload_id')}" if r.get("upload_id") else "",
                        str(r.get("pack_id") or ""),
                        f"char:{r.get('pack_id')}" if r.get("pack_id") else "",
                        str(r.get("asset_code") or ""),
                        f"kit:{r.get('asset_code')}" if r.get("asset_code") else "",
                        str(r.get("research_image_id") or ""),
                        f"research_img:{r.get('research_image_id')}" if r.get("research_image_id") else "",
                    }
                    if keys & rem_refs_raw:
                        continue
                    kept_refs.append(r)
                sh["ref_images"] = kept_refs
                _set_shot_design_deps(sh, _collect_shot_design_deps(sh, state))

            # Add explicit refs (frames / designs / uploads / chars)
            if add_refs_raw:
                resolved_add = _resolve_source_ref_specs(state, add_refs_raw)
                for ref_e in resolved_add:
                    sr = ref_e.get("stage_ref")
                    fid = ref_e.get("frame_id")
                    uid = ref_e.get("upload_id")
                    pid = ref_e.get("pack_id")
                    dup = any(
                        (sr and r.get("stage_ref") == sr)
                        or (fid and r.get("frame_id") == fid)
                        or (uid and r.get("upload_id") == uid)
                        or (pid and r.get("pack_id") == pid)
                        for r in sh.get("ref_images", [])
                    )
                    if not dup:
                        sh.setdefault("ref_images", []).append(ref_e)
                _set_shot_design_deps(sh, _collect_shot_design_deps(sh, state))
                for ref in resolved_add:
                    stage_ref = str(ref.get("stage_ref") or "")
                    if not stage_ref.startswith("design:"):
                        continue
                    did = stage_ref.removeprefix("design:")
                    design = next((d for d in state.get("design_image_stage", []) if d["design_id"] == did), None)
                    if design is not None:
                        bound = list(design.get("bind_to_shots") or ([design["shot_id"]] if design.get("shot_id") else []))
                        if sid not in bound:
                            bound.append(sid)
                        design["bind_to_shots"] = bound
                        design["shot_id"] = bound[0] if len(bound) == 1 else None

            if "dialogue_mode" in payload and payload["dialogue_mode"] is not None:
                dm_val = _validate_dialogue_mode(payload["dialogue_mode"])
                sh["dialogue_mode"] = dm_val
                if isinstance(sh.get("shot_spec"), dict):
                    sh["shot_spec"]["dialogue_mode"] = dm_val
            _set_shot_options(sh, payload)
            _set_voice_direction(sh, payload)
            if explicit_sr_ref_audios is not None and payload.get("enable_audio") is not False:
                sh["ref_audios"] = _resolve_audio_ref_specs(state, list(explicit_sr_ref_audios or []), shot=sh, all_chars_map=all_chars_map)
                sh["explicit_ref_audios"] = True
            if "speakers" in payload or payload.get("speaker") or payload.get("speaker_audios"):
                sp_raw = payload.get("speakers")
                if sp_raw is None and payload.get("speaker"):
                    sp_raw = [payload["speaker"]]
                sp_list_in = list(sp_raw) if isinstance(sp_raw, list) else ([sp_raw] if sp_raw else list(sh.get("speakers") or []))
                cand_packs = _candidate_packs_for_shot(sh, state, all_chars_map)
                norm_sps, exact_auds = _build_speaker_audios_for_shot(
                    sp_list_in,
                    cand_packs,
                    existing_auds=sh.get("ref_audios", []),
                    speaker_audio_map=payload.get("speaker_audios") if isinstance(payload.get("speaker_audios"), dict) else None,
                )
                sh["speakers"] = norm_sps
                shot_audio_active = bool(
                    payload.get("enable_audio") is True
                    or auto_audio_from_refs
                    or (
                        payload.get("enable_audio") is not False
                        and (
                            sh.get("generation_mode") == "多图配干声重拍"
                            or (sh.get("shot_spec") or {}).get("audio_enabled")
                            or (sh.get("adapter_routes") or {}).get("primary", {}).get("params", {}).get("sound")
                        )
                    )
                )
                if shot_audio_active and explicit_sr_ref_audios is None:
                    sh["ref_audios"] = exact_auds
                    sh.pop("explicit_ref_audios", None)
            if isinstance(sh.get("shot_spec"), dict):
                if "enable_audio" in payload:
                    sh["shot_spec"]["audio_enabled"] = bool(payload["enable_audio"])
                elif auto_audio_from_refs:
                    sh["shot_spec"]["audio_enabled"] = True
                elif payload.get("generation_mode"):
                    sh["shot_spec"]["audio_enabled"] = sh.get("generation_mode") == "多图配干声重拍"
                if payload.get("generation_mode") or auto_audio_from_refs:
                    sh["shot_spec"]["mode"] = sh["generation_mode"]
            if payload.get("prompt"):
                sh["prompt"] = str(payload["prompt"]).strip()
                sh["custom_prompt_override"] = True
            _sync_shot_ref_index_block(sh, state)

    elif stage == "script_doc":
        from shared.script_contract import validate_edits
        edits = validate_edits(payload)
        _edit_script_dialogue(state, edits.get("shots_outline") or [])
        _sync_script(state, edits)

    elif stage == "script":
        # Backfill LLM-generated script lines/timecodes into video_shots, design_image_stage & subtitles
        if 'script_doc' in payload:
            from shared.script_contract import validate_edits
            _sync_script(state, validate_edits(payload['script_doc']))
        policy = load_adapter_policy(state.get('generation_settings'))
        items = payload.get("items") or payload.get("scenes") or payload.get("shots") or []
        if not isinstance(items,list) or not items:
            raise ValueError('剧本提交必须包含至少一个带 shot_id 的镜头明细，不能只修改阶段状态')
        if any(isinstance(item,dict) and 'present_slots' in item for item in items):
            if any(not isinstance(item,dict) for item in items):
                raise ValueError('剧本镜头明细必须是结构化对象')
            bindings = design_bindings.cast_bindings(state)
            items = design_bindings.resolve_slots(items,bindings,state.get('storyboard_slot_order', []))
        previous={str(item.get('shot_id') or item.get('beat_id') or item.get('scene_id')):item
                  for item in (state.get('script_output') or []) if isinstance(item,dict)}
        for item in items:
            if not isinstance(item,dict):raise ValueError('剧本镜头明细必须是结构化对象')
            key=str(item.get('shot_id') or item.get('beat_id') or item.get('scene_id') or '')
            if not key:raise ValueError('每个剧本镜头明细都必须包含 shot_id')
            previous[key]=item
        state["script_output"] = list(previous.values())

        shot_map = {s["shot_id"]: s for s in state["video_shots"]}
        design_map = {d.get("shot_id"): d for d in state.get("design_image_stage", []) if d.get("shot_id") and not design_bindings.shared_design(d)}
        # Load Class-3 4-direction views map if blueprint has world_assets
        dir_view_map: dict[str, dict[str, Any]] = {}
        if state.get("template_category") == "角色自由演绎" and state.get("blueprint_id") != "free_create":
            try:
                bp = load_blueprint(state["blueprint_id"])
                world = bp.get("world_assets") or {}
                sg_id = (state.get("script_stage") or {}).get("scene_group_id")
                sgs = world.get("permanent_scenes") or []
                sg = next((g for g in sgs if g["scene_group_id"] == sg_id), sgs[0] if sgs else None)
                if sg:
                    for v in sg.get("views", []):
                        dir_view_map[v["direction"]] = {"scene_group_name": sg["name"], **v}
            except Exception:
                pass
        # Preserve untouched shots' subtitles by merging per shot_id rather than wiping the whole film!
        sub_text_by_shot: dict[str, str | list[dict]] = {}
        vseq_by_shot: dict[str, dict[str, Any]] = {
            str(q["shot_id"]): q
            for q in ((state.get("post_assembly") or {}).get("video_sequence") or [])
            if isinstance(q, dict) and q.get("shot_id")
        }
        all_chars_script = load_all_characters()
        # Load blueprint kit map for explicit prop_refs / add_refs lookup.
        kit_map_sc: dict[str, dict[str, Any]] = {}
        try:
            if state.get("blueprint_id") and state.get("blueprint_id") != "free_create":
                bp_for_timing = load_blueprint(state["blueprint_id"])
                kit_map_sc = {
                    x["asset_code"]: x
                    for x in (bp_for_timing.get("reference_assets", {}).get("scene_and_prop_kit") or [])
                    if isinstance(x, dict) and x.get("asset_code")
                }
        except Exception:
            pass

        if "staging_bible" in payload:
            sb_val = payload.get("staging_bible")
            if sb_val:
                state["staging_bible"] = sb_val
            else:
                state.pop("staging_bible", None)
            for sh_sb in state.get("video_shots", []):
                if isinstance(sh_sb.get("shot_spec"), dict) and not sh_sb.get("custom_prompt_override"):
                    recompile_shot(sh_sb, state)

        if any("present_slots" in item for item in items):
            pinned = _pinned_character_refs(state)
            state.update(storyboard_slot_bindings=bindings, storyboard_reference_bindings=pinned)
        initial_state_sound_mode = state.get("sound_mode")
        for item in items:
            sid = item.get("shot_id") or item.get("beat_id") or item.get("scene_id")
            if sid and sid not in shot_map:
                raise KeyError(f"Unknown shot_id in script: {sid} (valid={list(shot_map.keys())})")
            if sid and sid in shot_map:
                shot = shot_map[sid]
                if item.get("title"):
                    shot["title"] = str(item["title"])[:60]

                if "present_slots" in item:
                    _apply_script_cast(state, shot, item['present_slots'], bindings, pinned)
                # Parse speakers & dialogue lines early so free_create spoken shots can auto-enable audio cleanly
                raw_speakers_item: list[Any] = []
                if isinstance(item.get("speakers"), list):
                    raw_speakers_item.extend(item["speakers"])
                if item.get("speaker"):
                    sp_single = str(item["speaker"]).strip()
                    if sp_single:
                        if item.get("audio_id"):
                            raw_speakers_item.append({"speaker": sp_single, "audio_id": item["audio_id"]})
                        else:
                            raw_speakers_item.append(sp_single)
                dl_synthesized_lines: list[str] = []
                if isinstance(item.get("dialogue_lines"), list):
                    for dl_item in item["dialogue_lines"]:
                        if isinstance(dl_item, dict):
                            sp_d = str(dl_item.get("speaker") or "").strip()
                            txt_d = str(dl_item.get("text") or "").strip()
                            aid_d = str(dl_item.get("audio_id") or dl_item.get("voice_id") or "").strip()
                            if sp_d:
                                raw_speakers_item.append({"speaker": sp_d, "audio_id": aid_d} if aid_d else sp_d)
                            if txt_d:
                                dl_synthesized_lines.append(f"{sp_d}：{txt_d}" if sp_d else txt_d)
                        elif str(dl_item).strip():
                            dl_synthesized_lines.append(str(dl_item).strip())
                new_dlg = str(item.get("new_dialogue") or item.get("dialogue") or "").strip()
                if not new_dlg and dl_synthesized_lines:
                    new_dlg = "\n".join(dl_synthesized_lines)

                # Explicit audio enable toggle (NEVER silently mutate pure-music MV / template silent shots into dubbing!)
                # On free_create (including blended_plan free_create segments) with no source clip, spoken dialogue/speakers/ref_audios auto-enable audio.
                explicit_enable_audio = item.get("enable_audio", True if item.get("native_bgm") is True else None)
                explicit_item_ref_audios = item.get("ref_audios") if "ref_audios" in item else None
                shot_bp_id = _shot_blueprint_id(state, sid)
                auto_enable_free_audio = bool(
                    explicit_enable_audio is None
                    and shot_bp_id == "free_create"
                    and not (shot.get("source_clip_local") or shot.get("source_clip_asset_id"))
                    and str(item.get("dialogue_mode") or "").strip().lower() != "none"
                    and (
                        new_dlg
                        or item.get("voice_direction") or item.get("audio_prompt")
                        or dl_synthesized_lines
                        or raw_speakers_item
                        or (isinstance(explicit_item_ref_audios, list) and len(explicit_item_ref_audios) > 0)
                    )
                )
                auto_enable_from_explicit_aud = bool(
                    explicit_enable_audio is None
                    and isinstance(explicit_item_ref_audios, list)
                    and len(explicit_item_ref_audios) > 0
                )
                shot_audio_on = bool(
                    explicit_enable_audio is True
                    or auto_enable_free_audio
                    or auto_enable_from_explicit_aud
                    or (
                        explicit_enable_audio is not False
                        and (
                            (shot.get("shot_spec") or {}).get("audio_enabled")
                            or shot.get("generation_mode") == "多图配干声重拍"
                            or initial_state_sound_mode in ("用角色预装干声说新台词", "原生配音")
                        )
                    )
                )

                if item.get("duration_sec") is not None:
                    try:
                        raw_dur = float(item["duration_sec"])
                    except (TypeError, ValueError) as exc:
                        raise ValueError(f"Invalid duration_sec for shot '{sid}': {item['duration_sec']!r}") from exc
                    if raw_dur != -1 and raw_dur <= 0:
                        raise ValueError(f"duration_sec for shot '{sid}' must be positive (or -1 for auto), got {raw_dur}")
                    new_dur = round(raw_dur, 2) if raw_dur > 0 else float(shot.get("duration_sec") or 5.0)
                    shot["duration_explicit"] = raw_dur > 0
                    shot["duration_sec"] = new_dur
                    # Re-resolve routes cleanly instead of clobbering auto_minus_one (-1) or short-clip routing!
                    sh_snd_for_route = "用角色预装干声说新台词" if shot_audio_on else "纯音乐后期贴回"
                    shot["adapter_routes"] = _resolve_video_routes(
                        policy,
                        str(shot.get("generation_mode") or "定妆图生视频"),
                        state.get("effective_safety_risk_tier", "standard"),
                        new_dur,
                        state.get("resolution", DEFAULT_VIDEO_RESOLUTION),
                        state.get("aspect_ratio", "16:9"),
                        sh_snd_for_route,
                    )
                    if sid in vseq_by_shot:
                        vseq_by_shot[sid]["target_duration_ms"] = int(round(shot["duration_sec"] * 1000))

                before_dialogue = {key:shot.get(key) for key in ('speakers','dialogue_mode')}
                if item.get("dialogue_mode") is not None:
                    dm_val = _validate_dialogue_mode(item.get("dialogue_mode"))
                    shot["dialogue_mode"] = dm_val
                    if isinstance(shot.get("shot_spec"), dict):
                        shot["shot_spec"]["dialogue_mode"] = dm_val
                _set_shot_options(shot, item)
                directing = dict(item)
                if 'beats' not in item and any(key in item for key in (
                        'prompt', 'raw_prompt', 'visual_action', 'motion_prompt', 'dialogue', 'new_dialogue', 'dialogue_lines')):
                    directing['beats'] = None
                if 'raw_prompt' not in item and any(key in item for key in (
                        'beats', 'motion_prompt', 'timeline_script', 'visual_prompt',
                        'visual_action', 'visual_action_note', 'blocking', 'scene')):
                    directing['raw_prompt'] = None
                if item.get('raw_prompt') and not item.get('prompt'):
                    shot['custom_prompt_override'] = False
                dir_fields_changed = _set_shot_directing_fields(shot, directing)
                _set_voice_direction(shot, item)

                # Optional explicit prop_refs / add_refs binding (replaces template-specific filter_visible hack)
                for pcode in list(item.get("prop_refs") or []):
                    ki = kit_map_sc.get(str(pcode).strip())
                    if ki and _is_concrete_ref(ki):
                        if not any(r.get("asset_code") == ki["asset_code"] for r in shot.get("ref_images", [])):
                            shot.setdefault("ref_images", []).append(
                                {"role_tag": ki["asset_code"], "owner_name": ki["name"], "layer_role": "prop", **ki}
                            )
                if item.get("add_refs"):
                    for ref_e in _resolve_source_ref_specs(state, list(item["add_refs"])):
                        shot.setdefault("ref_images", []).append(ref_e)

                # Record speakers & rebuild ref_audios:
                # Priority 1: LLM explicitly specified `ref_audios` (token list or [] for native voice) -> respect verbatim!
                # Priority 2: LLM declared `speakers` -> bind exact speaking characters' dry audios.
                # Priority 3: `new_dialogue` has explicit '角色名：台词' prefixes -> scope dry audios to those speakers (no bystander leak!).
                inferred_dlg_sps_sc: list[str] = []
                if explicit_item_ref_audios is not None:
                    if shot_audio_on:
                        shot["ref_audios"] = _resolve_audio_ref_specs(
                            state, list(explicit_item_ref_audios or []), shot=shot, all_chars_map=all_chars_script
                        )
                        shot["explicit_ref_audios"] = True
                    if raw_speakers_item:
                        cand_packs_sc = _candidate_packs_for_shot(shot, state, all_chars_script)
                        norm_sps_sc, _ = _build_speaker_audios_for_shot(
                            raw_speakers_item,
                            cand_packs_sc,
                            existing_auds=shot.get("ref_audios", []),
                            speaker_audio_map=item.get("speaker_audios") if isinstance(item.get("speaker_audios"), dict) else None,
                        )
                        shot["speakers"] = norm_sps_sc
                elif raw_speakers_item:
                    cand_packs_sc = _candidate_packs_for_shot(shot, state, all_chars_script)
                    norm_sps_sc, exact_auds_sc = _build_speaker_audios_for_shot(
                        raw_speakers_item,
                        cand_packs_sc,
                        existing_auds=shot.get("ref_audios", []),
                        speaker_audio_map=item.get("speaker_audios") if isinstance(item.get("speaker_audios"), dict) else None,
                    )
                    shot["speakers"] = norm_sps_sc
                    if shot_audio_on:
                        shot["ref_audios"] = exact_auds_sc
                        shot.pop("explicit_ref_audios", None)
                elif new_dlg and shot_audio_on and not shot.get("explicit_ref_audios"):
                    inferred_dlg_sps_sc = _extract_dialogue_speaker_prefixes(new_dlg)
                    if inferred_dlg_sps_sc:
                        cand_packs_sc = _candidate_packs_for_shot(shot, state, all_chars_script)
                        _, exact_auds_inf = _build_speaker_audios_for_shot(
                            inferred_dlg_sps_sc,
                            cand_packs_sc,
                            existing_auds=shot.get("ref_audios", []),
                            speaker_audio_map=item.get("speaker_audios") if isinstance(item.get("speaker_audios"), dict) else None,
                        )
                        shot["ref_audios"] = exact_auds_inf

                # Explicit full prompt preservation vs structured visual_action/motion_prompt merge
                explicit_prompt_item = str(item.get("prompt") or "").strip()
                primary_script = (
                    item.get("timeline_script")
                    or item.get("motion_prompt")
                    or item.get("visual_prompt")
                    or ""
                )
                if isinstance(primary_script, list):
                    primary_script = "\n".join(str(x) for x in primary_script)
                primary_script = str(primary_script).strip()
                vis_note = str(item.get("visual_action_note") or item.get("visual_action") or "").strip()
                # NEVER let a short visual_action_note swallow a detailed motion_prompt/timeline_script!
                if primary_script and vis_note and vis_note not in primary_script:
                    combined_visual = f"{primary_script}；{vis_note}"
                else:
                    combined_visual = primary_script or vis_note

                spk_name = str(item.get("speaker") or (shot["speakers"][0] if len(shot.get("speakers") or []) == 1 else "")).strip()
                parts_txt: list[str] = []
                if combined_visual:
                    parts_txt.append(combined_visual)
                if new_dlg and new_dlg not in combined_visual:
                    dlg_line = f'{spk_name}说：“{new_dlg}”' if (spk_name and "\n" not in new_dlg and "：" not in new_dlg[:10]) else f'台词：“{new_dlg}”'
                    parts_txt.append(dlg_line)
                script_text = "；".join(p for p in parts_txt if p)

                want_activate_audio = (explicit_enable_audio is True or auto_enable_free_audio or auto_enable_from_explicit_aud) and (
                    not (shot.get("shot_spec") or {}).get("audio_enabled")
                    or shot.get("generation_mode") != "多图配干声重拍"
                    or not (shot.get("adapter_routes") or {}).get("primary", {}).get("params", {}).get("sound")
                    or (explicit_item_ref_audios is None and not shot.get("speakers") and not inferred_dlg_sps_sc and not shot.get("ref_audios"))
                )
                if want_activate_audio:
                    if not (shot.get("source_clip_local") or shot.get("source_clip_asset_id")):
                        shot["generation_mode"] = "多图配干声重拍"
                    shot["adapter_routes"] = _resolve_video_routes(
                        policy,
                        str(shot.get("generation_mode") or "多图配干声重拍"),
                        state.get("effective_safety_risk_tier", "standard"),
                        float(shot.get("duration_sec") or 5.0),
                        state.get("resolution", DEFAULT_VIDEO_RESOLUTION),
                        state.get("aspect_ratio", "16:9"),
                        "用角色预装干声说新台词",
                    )
                    if isinstance(shot.get("shot_spec"), dict):
                        shot["shot_spec"]["audio_enabled"] = True
                        shot["shot_spec"]["mode"] = shot["generation_mode"]
                    if auto_enable_free_audio and state.get("sound_mode") == "纯音乐后期贴回":
                        state["sound_mode"] = "用角色预装干声说新台词"
                    if explicit_item_ref_audios is None and not shot.get("speakers") and not inferred_dlg_sps_sc and not shot.get("ref_audios"):
                        _backfill_shot_audios_from_present_chars(shot, state, all_chars_script)
                elif explicit_enable_audio is False:
                    shot["ref_audios"] = []
                    shot.pop("explicit_ref_audios", None)
                    if isinstance(shot.get("shot_spec"), dict):
                        shot["shot_spec"]["audio_enabled"] = False
                    if shot.get("generation_mode") == "多图配干声重拍":
                        shot["generation_mode"] = "原片视觉换角" if (shot.get("source_clip_local") or shot.get("source_clip_asset_id")) else "定妆图生视频"
                    shot["adapter_routes"] = _resolve_video_routes(
                        policy,
                        str(shot.get("generation_mode") or "定妆图生视频"),
                        state.get("effective_safety_risk_tier", "standard"),
                        float(shot.get("duration_sec") or 5.0),
                        state.get("resolution", DEFAULT_VIDEO_RESOLUTION),
                        state.get("aspect_ratio", "16:9"),
                        "纯音乐后期贴回",
                    )

                writer = writer_shot(state, sid)
                dialogue_changed = any(k in item for k in ("dialogue", "new_dialogue", "dialogue_lines"))
                if writer and 'dialogue_mode' in item and not dialogue_changed:
                    _set_shot_dialogue(shot, shot.get('dialogue_text') or '', writer=True, before=before_dialogue)
                if new_dlg or dialogue_changed:
                    labeled_dialogue = (
                        f"{spk_name}：{new_dlg}"
                        if spk_name and new_dlg and "\n" not in new_dlg and not new_dlg.startswith((f"{spk_name}：", f"{spk_name}:"))
                        else new_dlg
                    )
                    if writer and item.get('raw_prompt'):
                        shot['dialogue_text'] = labeled_dialogue
                        if isinstance(shot.get('shot_spec'), dict):
                            shot['shot_spec']['dialogue_goal'] = labeled_dialogue
                    else:
                        _set_shot_dialogue(shot, labeled_dialogue, writer=writer, before=before_dialogue)
                    if writer:
                        lines = writer_lines(shot, labeled_dialogue)
                        shot['dialogue_lines'] = lines
                        if isinstance(shot.get('shot_spec'), dict):
                            shot['shot_spec']['dialogue_lines'] = lines
                        if not lines and not raw_speakers_item:
                            shot['speakers'] = []
                            if explicit_item_ref_audios is None and not shot.get('explicit_ref_audios'):
                                shot['ref_audios'] = []
                if writer and not (explicit_prompt_item or item.get('raw_prompt')) and combined_visual:
                    _set_writer_action(shot, combined_visual)
                if explicit_prompt_item:
                    shot["backfilled_script"] = script_text or explicit_prompt_item
                    shot["visual_summary"] = combined_visual or explicit_prompt_item
                    shot["prompt"] = explicit_prompt_item
                    shot["custom_prompt_override"] = True
                    _sync_shot_ref_index_block(shot, state)
                    shot["prompt_needs_script_fill"] = False
                elif writer and (script_text or dir_fields_changed or 'dialogue_mode' in item):
                    _sync_shot_ref_index_block(shot, state)
                    shot['prompt_needs_script_fill'] = False
                elif script_text:
                    shot["backfilled_script"] = script_text
                    if combined_visual:
                        shot["visual_summary"] = combined_visual
                    if isinstance(shot.get("shot_spec"), dict) and not shot.get("custom_prompt_override"):
                        if combined_visual:
                            shot["shot_spec"]["visual_action_override"] = combined_visual
                        recompile_shot(shot, state)
                    else:
                        p = shot["prompt"]
                        p = re.sub(r"\[待 [^\]]+\][^\n]*", script_text, p)
                        if script_text not in p:
                            p = re.sub(r"\n?【动态回填剧本与台词】[\s\S]*?(?=\n【|$)", "", p).strip()
                            p = p + f"\n【动态回填剧本与台词】\n{script_text}"
                        shot["prompt"] = p
                        _sync_shot_ref_index_block(shot, state)
                    shot["prompt_needs_script_fill"] = False
                elif dir_fields_changed or any(k in item for k in ("dialogue", "new_dialogue", "dialogue_lines", "voice_direction", "audio_prompt")) or want_activate_audio or explicit_enable_audio is False or raw_speakers_item or explicit_item_ref_audios is not None:
                    if dir_fields_changed and isinstance(shot.get("shot_spec"), dict) and not shot.get("custom_prompt_override"):
                        recompile_shot(shot, state)
                    else:
                        _sync_shot_ref_index_block(shot, state)

                if item.get("scene_direction") and item["scene_direction"] in dir_view_map:
                    new_dir = item["scene_direction"]
                    dv = dir_view_map[new_dir]
                    old_dir = shot.get("scene_direction", "")
                    sg_name = str(dv.get("scene_group_name") or "")
                    shot["scene_direction"] = new_dir
                    shot["scene_direction_view"] = dv
                    if old_dir and old_dir != new_dir and shot.get("title"):
                        shot["title"] = shot["title"].replace(f"（{old_dir}视角）", f"（{new_dir}视角）")
                    for ref in shot.get("ref_images", []):
                        if ref.get("kind") == "scene_direction_view" or str(ref.get("role_tag", "")).startswith("场景·"):
                            old_desc = ref.get("desc", "")
                            ref["direction"] = new_dir
                            ref["role_tag"] = f"场景·{new_dir}"
                            ref["desc"] = dv["desc"]
                            ref["cloud_asset_id"] = dv.get("cloud_asset_id", "")
                            # Update ONLY structured scene tokens — NEVER bare .replace(old_dir, new_dir) over character names/dialogue!
                            if not (isinstance(shot.get("shot_spec"), dict) and not shot.get("custom_prompt_override")):
                                if old_dir and old_dir != new_dir:
                                    shot["prompt"] = shot["prompt"].replace(f"场景·{old_dir}", f"场景·{new_dir}")
                                    if sg_name:
                                        shot["prompt"] = shot["prompt"].replace(f"{sg_name}·{old_dir}", f"{sg_name}·{new_dir}")
                                if old_desc and old_desc != dv["desc"]:
                                    shot["prompt"] = shot["prompt"].replace(old_desc, dv["desc"])
                    _sync_shot_ref_index_block(shot, state)

                kf_scene_desc = str(item.get("keyframe_scene_desc") or "").strip()
                kf_explicit = str(item.get("keyframe_prompt") or "").strip()
                if kf_scene_desc:
                    if sid in design_map:
                        design_map[sid]["prompt"] = (
                            design_map[sid]["prompt"] + f"\n【编剧细化首帧画面】\n{kf_scene_desc}"
                        )
                    elif not kf_explicit:
                        # Store on shot_spec so recompile_shot preserves 【起幅构图参考】 across all future syncs!
                        if isinstance(shot.get("shot_spec"), dict) and not shot.get("custom_prompt_override"):
                            shot["shot_spec"]["opening_frame_composition"] = kf_scene_desc
                            recompile_shot(shot, state)
                        else:
                            p = shot["prompt"]
                            if kf_scene_desc not in p:
                                p = re.sub(r"\n?【起幅构图参考】[\s\S]*?(?=\n【|$)", "", p).strip()
                                shot["prompt"] = p + f"\n【起幅构图参考】\n{kf_scene_desc}"
                if kf_explicit:
                    if sid in design_map:
                        design_map[sid]["prompt"] = (
                            design_map[sid]["prompt"] + f"\n【编剧细化首帧画面】\n{kf_explicit}"
                        )
                    else:
                        # On-demand creation ONLY when caller explicitly passes keyframe_prompt in script
                        did = f"keyframe_{sid}"
                        d_refs = [dict(r) for r in shot.get("ref_images", []) if _is_concrete_ref(r) and not r.get("stage_ref")]
                        d_entry = {
                            "design_id": did,
                            "shot_id": sid,
                            "title": f"{shot.get('title', sid)} 参考图",
                            "role_tag": "首帧参考图",
                            "optional": False,
                            "enabled": True,
                            "status": "pending",
                            "require_source_refs": False,
                            "ref_images": d_refs,
                            "prompt": _sync_design_prompt_refs(kf_explicit, d_refs),
                            "bind_to_shots": [sid],
                            "adapter_routes": policy["image_routes"]["default_design"],
                        }
                        state.setdefault("design_image_stage", []).append(d_entry)
                        design_map[sid] = d_entry
                        _bind_design_to_shot(shot, d_entry, state)

                sub_text = item.get("subtitle_hook") or item.get("new_dialogue") or item.get("dialogue")
                if not sub_text and item.get("dialogue_lines"):
                    dl = item["dialogue_lines"]
                    if isinstance(dl, list):
                        parts = []
                        for x in dl:
                            if isinstance(x, dict):
                                spk = f"{x['speaker']}：" if x.get("speaker") else ""
                                parts.append(f"{spk}{x.get('text', '')}")
                            else:
                                parts.append(str(x))
                        sub_text = "\n".join(parts)
                    else:
                        sub_text = str(dl)
                if sub_text or any(key in item for key in ('dialogue_lines','dialogue','new_dialogue','subtitle_hook')):
                    sub_text_by_shot[sid] = (writer_lines(shot, shot.get('dialogue_text') or '')
                        if writer and 'subtitle_hook' not in item else str(sub_text or ''))
        if sub_text_by_shot:
            _sync_shot_subtitles(state, sub_text_by_shot)
        if state.get("script_stage"):
            required=[shot for shot in state.get('video_shots',[]) if shot.get('shot_state')=='generate']
            state["script_stage"]["status"] = "completed" if all(_shot_has_compiled_script(shot) for shot in required) else "in_progress"

    elif stage == "design_outputs":
        # Bind generated design/ref image URLs/local_paths into video_shots[].ref_images matching stage_ref
        outputs = payload.get("outputs") or payload
        design_map = {d["design_id"]: d for d in state.get("design_image_stage", [])}
        touched_shots: set[str] = set()
        for did, info in outputs.items():
            if did in design_map:
                design_map[did]["status"] = "completed"
                design_map[did]["result_url"] = info.get("result_url")
                design_map[did]["local_path"] = info.get("local_path")
                design_map[did].pop("repair_note", None)
            stage_key = f"design:{did}"
            for shot in state["video_shots"]:
                for ref in shot.get("ref_images", []):
                    if ref.get("stage_ref") == stage_key:
                        if info.get("result_url"):
                            ref["uploaded_url"] = info["result_url"]
                        if info.get("local_path"):
                            ref["local_path"] = info["local_path"]
                        touched_shots.add(shot["shot_id"])
            # Also propagate chained stage_ref inside other design_image_stage items
            for d_other in state.get("design_image_stage", []):
                for ref in d_other.get("ref_images", []):
                    if ref.get("stage_ref") == stage_key:
                        if info.get("result_url"):
                            ref["uploaded_url"] = info["result_url"]
                        if info.get("local_path"):
                            ref["local_path"] = info["local_path"]
        for shot in state["video_shots"]:
            if shot["shot_id"] in touched_shots:
                _sync_shot_ref_index_block(shot, state)

    elif stage == "post_audio":
        if set(payload) != {"expect_audio"} or type(payload["expect_audio"]) is not bool:
            raise ValueError("post_audio 仅接受布尔值 expect_audio，表示成片是否必须有声音")
        state.setdefault("post_assembly", {})["expect_audio"] = payload["expect_audio"]

    elif stage == "editing_preset":
        pid = payload.get("editing_preset_id") or payload.get("preset_id")
        if pid not in shared["editing_presets"]:
            raise ValueError(f"Unknown editing_preset_id: {pid}")
        state["editing_preset_id"] = pid
        if payload.get("hook_title"):
            state["hook_title"] = str(payload["hook_title"])

    elif stage == "subtitles":
        entries = payload.get("subtitles", [])
        _check_subtitle_entries(entries)
        state["subtitles"] = list(entries)
        if payload.get("hook_title"):
            state["hook_title"] = str(payload["hook_title"])

    elif stage == "qc_repair":
        target_id = str(payload.get("design_id") or payload.get("ref_id") or payload.get("shot_id") or "").strip()
        raw_issue = payload.get("issue") or payload.get("repair_notes") or ""
        if not raw_issue and isinstance(payload.get("issues"), list):
            raw_issue = "；".join(str(x) for x in payload["issues"] if str(x).strip())
        issue = str(raw_issue).strip()
        if not target_id or not issue:
            raise ValueError("qc_repair requires 'shot_id' (or 'design_id'/'ref_id') and 'issue'")

        # 1) Check if target_id matches a reference/design image task FIRST!
        design = next((d for d in state.get("design_image_stage", []) if d["design_id"] == target_id), None)
        if design is not None:
            has_prompt = bool(str(payload.get("prompt") or "").strip())
            has_structural = any(k in payload for k in ("source_refs", "ref_images", "prefer_route"))
            if not has_prompt and not has_structural:
                raise ValueError(
                    "qc_repair 不再自动往旧参考图提示词末尾拼接负面缺陷描述；请审片归因后显式传入重写后的干净正向 'prompt'，"
                    "或修改 'source_refs' / 'prefer_route'。"
                )
            if "source_refs" in payload or "ref_images" in payload:
                src_specs = list(payload.get("source_refs") if "source_refs" in payload else payload.get("ref_images") or [])
                _set_design_edit_refs(state, design, src_specs)
                design["require_source_refs"] = bool(payload.get("require_source_refs", bool(src_specs)))
            design["status"] = "pending_repair"
            design["repair_note"] = issue
            if has_prompt:
                design["prompt"] = _sync_design_prompt_refs(str(payload["prompt"]).strip(), design.get("ref_images") or [])
            else:
                design["prompt"] = _sync_design_prompt_refs(design.get("prompt", ""), design.get("ref_images") or [])
            if payload.get("prefer_route"):
                design["prefer_route"] = str(payload["prefer_route"]).strip()
            # Clear stale cached URL on bound shots & invalidate downstream completed shots
            _invalidate_downstream_shots(state, target_id, f"上游参考图 {target_id} 正在返修：{issue[:60]}")
            for sh in state.get("video_shots", []):
                if any(r.get("stage_ref") == f"design:{target_id}" for r in sh.get("ref_images", [])):
                    _bind_design_to_shot(sh, design, state)
        else:
            # 2) Video shot repair — LLM owns rewritten positive prompt or explicit structural parameter changes!
            shot = next((s for s in state["video_shots"] if s["shot_id"] == target_id), None)
            if shot is None:
                raise KeyError(f"Unknown shot_id or design_id: {target_id}")
            has_prompt = bool(str(payload.get("prompt") or "").strip())
            has_structural = any(
                k in payload
                for k in (
                    *_SHOT_OPTIONS,
                    "visual_action", "motion_prompt", "raw_prompt", "beats", "blocking",
                    "source_refs",
                    "ref_images",
                    "add_refs",
                    "remove_refs",
                    "ref_audios",
                    "speakers",
                    "speaker",
                    "dialogue",
                    "new_dialogue",
                    "dialogue_text",
                    "dialogue_lines",
                    "voice_direction",
                    "audio_prompt",
                    "dialogue_mode",
                    "duration_sec",
                    "prefer_route",
                    "enable_audio",
                )
            )
            if not has_prompt and not has_structural:
                raise ValueError(
                    "qc_repair 不再自动往旧提示词末尾拼接负面缺陷原话，也不会吞掉 issue 重复编译原提示词；"
                    "请审片归因后显式传入消除原冲突语句的干净正向 'prompt'，或修改 'source_refs' / 'duration_sec' / 'speakers' / 'prefer_route'"
                    "（片头片尾轻微穿帮可把裁切目标与验收标准交给 run_sandbox_task，由沙箱 Agent 自行处理）。"
                )
            policy = load_adapter_policy(state.get('generation_settings'))
            shot["shot_state"] = "generate"
            shot["status"] = "pending_repair"
            shot["repair_note"] = issue
            _ensure_shot_routes_for_generate(shot, state, policy)

            if payload.get("duration_sec") is not None:
                try:
                    raw_rep_dur = float(payload["duration_sec"])
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"Invalid duration_sec in qc_repair: {payload['duration_sec']!r}") from exc
                if raw_rep_dur <= 0:
                    raise ValueError(f"duration_sec in qc_repair must be positive, got {raw_rep_dur}")
                new_dur = round(raw_rep_dur, 2)
                shot["duration_explicit"] = True
                shot["duration_sec"] = new_dur
                sh_snd = "用角色预装干声说新台词" if (shot.get("shot_spec") or {}).get("audio_enabled") else state.get("sound_mode", "纯音乐后期贴回")
                shot["adapter_routes"] = _resolve_video_routes(
                    policy,
                    str(shot.get("generation_mode") or "定妆图生视频"),
                    state.get("effective_safety_risk_tier", "standard"),
                    new_dur,
                    state.get("resolution", DEFAULT_VIDEO_RESOLUTION),
                    state.get("aspect_ratio", "16:9"),
                    sh_snd,
                )
                for qitem in (state.get("post_assembly") or {}).get("video_sequence") or []:
                    if qitem.get("shot_id") == target_id:
                        qitem["target_duration_ms"] = int(round(new_dur * 1000))
            if "source_refs" in payload or "ref_images" in payload:
                src_specs = list(payload.get("source_refs") if "source_refs" in payload else payload.get("ref_images") or [])
                shot["ref_images"] = _resolve_source_ref_specs(state, src_specs)
                shot["depends_on_design_id"] = None
                shot["depends_on_design_ids"] = []
                _set_shot_design_deps(shot, _collect_shot_design_deps(shot, state))
            if payload.get("remove_refs"):
                raw_rem = payload["remove_refs"]
                rem_list = list(raw_rem) if isinstance(raw_rem, list) else [raw_rem]
                cur_refs = list(shot.get("ref_images") or [])
                drop_indices: set[int] = set()
                drop_tokens: set[str] = set()
                for rv in rem_list:
                    if isinstance(rv, int) or (isinstance(rv, str) and rv.strip().isdigit()):
                        idx_1 = int(str(rv).strip())
                        if not (1 <= idx_1 <= len(cur_refs)):
                            raise ValueError(f"remove_refs 序号 {idx_1} 越界（当前仅有 {len(cur_refs)} 张参考图）")
                        drop_indices.add(idx_1 - 1)
                    elif str(rv).strip():
                        drop_tokens.add(str(rv).strip())
                new_refs_after: list[dict[str, Any]] = []
                removed_design_ids: set[str] = set()
                for idx_c, r_obj in enumerate(cur_refs):
                    sr_str = str(r_obj.get("stage_ref") or "")
                    bare_design_id = sr_str.removeprefix("design:") if sr_str.startswith("design:") else ""
                    toks = {
                        sr_str,
                        bare_design_id,
                        str(r_obj.get("design_id") or ""),
                        str(r_obj.get("upload_id") or ""),
                        f"upload:{r_obj.get('upload_id')}" if r_obj.get("upload_id") else "",
                        str(r_obj.get("frame_id") or ""),
                        f"frame:{r_obj.get('frame_id')}" if r_obj.get("frame_id") else "",
                        str(r_obj.get("research_image_id") or ""),
                        f"research_img:{r_obj.get('research_image_id')}" if r_obj.get("research_image_id") else "",
                        str(r_obj.get("ref_token") or ""),
                        str(r_obj.get("pack_id") or ""),
                        f"char:{r_obj.get('pack_id')}" if r_obj.get("pack_id") else "",
                        str(r_obj.get("asset_code") or ""),
                        f"kit:{r_obj.get('asset_code')}" if r_obj.get("asset_code") else "",
                    }
                    toks.discard("")
                    if idx_c in drop_indices or (toks & drop_tokens):
                        if bare_design_id:
                            removed_design_ids.add(bare_design_id)
                        continue
                    new_refs_after.append(r_obj)
                shot["ref_images"] = new_refs_after
                shot["depends_on_design_id"] = None
                shot["depends_on_design_ids"] = []
                _set_shot_design_deps(shot, _collect_shot_design_deps(shot, state))
                if removed_design_ids:
                    for d_st in state.get("design_image_stage") or []:
                        if d_st.get("design_id") in removed_design_ids and isinstance(d_st.get("bind_to_shots"), list):
                            d_st["bind_to_shots"] = [sid_b for sid_b in d_st["bind_to_shots"] if sid_b != target_id]
            if payload.get("add_refs"):
                for ref_e in _resolve_source_ref_specs(state, list(payload["add_refs"])):
                    shot.setdefault("ref_images", []).append(ref_e)
                _set_shot_design_deps(shot, _collect_shot_design_deps(shot, state))
            before_dialogue = {key:shot.get(key) for key in ('speakers','dialogue_mode')}
            if payload.get("dialogue_mode") is not None:
                dm_val = _validate_dialogue_mode(payload["dialogue_mode"])
                shot["dialogue_mode"] = dm_val
                if isinstance(shot.get("shot_spec"), dict):
                    shot["shot_spec"]["dialogue_mode"] = dm_val
            _set_shot_options(shot, payload)
            _set_voice_direction(shot, payload)
            explicit_rep_audio = payload.get("enable_audio", True if payload.get("native_bgm") is True else None)
            has_explicit_rep_ref_audios = "ref_audios" in payload
            raw_rep_auds_in = list(payload.get("ref_audios") or []) if has_explicit_rep_ref_audios else None
            rep_speakers_in: list[Any] = []
            if "speakers" in payload:
                sp_raw = payload["speakers"]
                rep_speakers_in.extend(list(sp_raw) if isinstance(sp_raw, list) else ([sp_raw] if sp_raw else []))
            if payload.get("speaker"):
                sp_one = str(payload["speaker"]).strip()
                if sp_one:
                    rep_speakers_in.append(sp_one)
            rep_dlg_lines: list[str] = []
            if isinstance(payload.get("dialogue_lines"), list):
                for dl_item in payload["dialogue_lines"]:
                    if isinstance(dl_item, dict):
                        sp_d = str(dl_item.get("speaker") or "").strip()
                        txt_d = str(dl_item.get("text") or "").strip()
                        aid_d = str(dl_item.get("audio_id") or dl_item.get("voice_id") or "").strip()
                        if sp_d:
                            rep_speakers_in.append({"speaker": sp_d, "audio_id": aid_d} if aid_d else sp_d)
                        if txt_d:
                            rep_dlg_lines.append(f"{sp_d}：{txt_d}" if sp_d else txt_d)
                    elif str(dl_item).strip():
                        rep_dlg_lines.append(str(dl_item).strip())
            rep_dlg_raw = payload.get("dialogue_text") if "dialogue_text" in payload else (
                payload.get("new_dialogue") if "new_dialogue" in payload else payload.get("dialogue")
            )
            rep_dlg = str(rep_dlg_raw or "").strip() if rep_dlg_raw is not None else ""
            if not rep_dlg and rep_dlg_lines:
                rep_dlg = "\n".join(rep_dlg_lines)

            rep_auto_enable_audio = bool(
                explicit_rep_audio is None
                and (
                    (has_explicit_rep_ref_audios and bool(raw_rep_auds_in))
                    or (
                        _shot_blueprint_id(state, target_id) == "free_create"
                        and not (shot.get("source_clip_local") or shot.get("source_clip_asset_id"))
                        and str(payload.get("dialogue_mode") or shot.get("dialogue_mode") or "").strip().lower() != "none"
                        and bool(rep_dlg or payload.get("voice_direction") or payload.get("audio_prompt"))
                    )
                )
            )
            effective_rep_enable: bool | None = True if rep_auto_enable_audio else explicit_rep_audio
            rep_audio_active = bool(
                effective_rep_enable is True
                or (
                    effective_rep_enable is not False
                    and (
                        (shot.get("shot_spec") or {}).get("audio_enabled")
                        or shot.get("generation_mode") == "多图配干声重拍"
                        or (shot.get("adapter_routes") or {}).get("primary", {}).get("params", {}).get("sound")
                    )
                )
            )
            if "speakers" in payload or payload.get("speaker") or rep_speakers_in:
                all_c = load_all_characters()
                cpacks = _candidate_packs_for_shot(shot, state, all_c)
                norm_sps, exact_auds = _build_speaker_audios_for_shot(rep_speakers_in, cpacks, existing_auds=shot.get("ref_audios", []))
                shot["speakers"] = norm_sps
                if rep_audio_active and not has_explicit_rep_ref_audios:
                    shot["ref_audios"] = exact_auds
                    shot.pop("explicit_ref_audios", None)
            writer = writer_shot(state, target_id)
            visual = str(payload.get('visual_action') or payload.get('motion_prompt') or '').strip()
            if visual:
                shot['visual_summary'] = visual
                if isinstance(shot.get('shot_spec'), dict):
                    shot['shot_spec']['visual_action_override'] = visual
                    shot['custom_prompt_override'] = False
                elif not has_prompt:
                    shot['prompt'] = visual
            directing = dict(payload)
            if not has_prompt and payload.get('raw_prompt'):
                shot['custom_prompt_override'] = False
            elif visual and not writer:
                directing.setdefault('raw_prompt', None)
            _set_shot_directing_fields(shot, directing)
            dialogue_changed = rep_dlg_raw is not None or 'dialogue_lines' in payload
            _repair_beats(shot, payload, visual, rep_dlg if dialogue_changed else None)
            if writer and 'dialogue_mode' in payload and not dialogue_changed:
                _set_shot_dialogue(shot, shot.get('dialogue_text') or '', writer=True, before=before_dialogue)
            if dialogue_changed:
                _set_shot_dialogue(shot, rep_dlg, writer=writer, before=before_dialogue)
                shot["prompt_needs_script_fill"] = False
                if writer or not rep_dlg:
                    lines = writer_lines(shot, rep_dlg)
                    shot['dialogue_lines'] = lines
                    if isinstance(shot.get('shot_spec'), dict):
                        shot['shot_spec']['dialogue_lines'] = lines
                if not rep_dlg and 'speakers' not in payload and not payload.get('speaker'):
                    shot['speakers'] = []
                    if not has_explicit_rep_ref_audios and not shot.get('explicit_ref_audios'):
                        shot['ref_audios'] = []
                _sync_shot_subtitles(state, {target_id: lines if writer else rep_dlg})
            if has_explicit_rep_ref_audios and effective_rep_enable is not False:
                shot["ref_audios"] = _resolve_audio_ref_specs(state, list(raw_rep_auds_in or []), shot=shot)
                shot["explicit_ref_audios"] = True
            if effective_rep_enable is not None:
                en_a = bool(effective_rep_enable)
                if isinstance(shot.get("shot_spec"), dict):
                    shot["shot_spec"]["audio_enabled"] = en_a
                if not en_a:
                    shot["ref_audios"] = []
                    shot.pop("explicit_ref_audios", None)
                    if shot.get("generation_mode") == "多图配干声重拍":
                        shot["generation_mode"] = "原片视觉换角" if (shot.get("source_clip_local") or shot.get("source_clip_asset_id")) else "定妆图生视频"
                else:
                    if not (shot.get("source_clip_local") or shot.get("source_clip_asset_id")):
                        shot["generation_mode"] = "多图配干声重拍"
                    if isinstance(shot.get("shot_spec"), dict):
                        shot["shot_spec"]["mode"] = shot["generation_mode"]
                    if not shot.get("speakers") and not shot.get("ref_audios") and not has_explicit_rep_ref_audios:
                        _backfill_shot_audios_from_present_chars(shot, state)
                shot["adapter_routes"] = _resolve_video_routes(
                    policy,
                    str(shot.get("generation_mode") or "定妆图生视频"),
                    state.get("effective_safety_risk_tier", "standard"),
                    float(shot.get("duration_sec") or 5.0),
                    state.get("resolution", DEFAULT_VIDEO_RESOLUTION),
                    state.get("aspect_ratio", "16:9"),
                    "用角色预装干声说新台词" if en_a else "纯音乐后期贴回",
                )
            if has_prompt:
                shot["prompt"] = str(payload["prompt"]).strip()
                shot["custom_prompt_override"] = True
            elif visual and not payload.get('raw_prompt') and writer:
                _set_writer_action(shot, visual)
            _sync_shot_ref_index_block(shot, state)

            if payload.get("prefer_route"):
                pr = str(payload["prefer_route"]).strip()
                routes_map = shot.get("adapter_routes", {})
                shot["prefer_route"] = _resolve_prefer_route(pr, routes_map)

    elif stage == "bind_uploads":
        # Bind user-uploaded assets to an existing run (images / videos / audio with explicit role: 'bgm' vs 'voice')
        upload_ids = [str(x) for x in (payload.get("upload_ids") or []) if str(x).strip()]
        if payload.get("upload_id"):
            upload_ids.append(str(payload["upload_id"]))
        if not upload_ids:
            raise ValueError("bind_uploads 需要提供至少一个有效的 upload_id 或 upload_ids")
        uploads = [get_upload(uid) for uid in upload_ids]
        explicit_audio_role = str(payload.get("audio_role") or payload.get("role_tag") or "").strip()
        target_shot_ids = set(payload.get("shot_ids") or [])
        if target_shot_ids:
            valid_sids = {s["shot_id"] for s in state.get("video_shots", [])}
            unknown_sids = sorted(target_shot_ids - valid_sids)
            if unknown_sids:
                raise ValueError(f"bind_uploads 包含未知 shot_ids={unknown_sids}，合法镜头 ID 为: {sorted(valid_sids)}")
        target_shots = [s for s in state["video_shots"] if not target_shot_ids or s["shot_id"] in target_shot_ids]
        non_audio_uploads = [u for u in uploads if u["kind"] != "audio"]
        audio_uploads = [u for u in uploads if u["kind"] == "audio"]
        if non_audio_uploads:
            _attach_custom_uploads_to_shots(target_shots, state.get("design_image_stage", []), non_audio_uploads)
        for u in audio_uploads:
            arole = _classify_upload_audio_role(u, explicit_role=explicit_audio_role)
            if arole == "bgm":
                state["post_assembly"]["aligned_audio_track"] = {
                    "asset_type": "用户上传音轨",
                    "title": u["filename"],
                    "duration_ms": int(round(float(u.get("duration_sec") or 0) * 1000)),
                    "local_path": u["local_path"],
                    "upload_id": u["upload_id"],
                }
            elif arole == "voice":
                for sh in target_shots:
                    if sh.get("shot_state") != "generate":
                        continue
                    existing_a = {a.get("upload_id") for a in sh.get("ref_audios", []) if a.get("upload_id")}
                    if u["upload_id"] not in existing_a:
                        sh.setdefault("ref_audios", []).append(
                            {
                                "kind": "user_upload_audio",
                                "upload_id": u["upload_id"],
                                "audio_id": u["upload_id"],
                                "canonical_name": str(payload.get("speaker") or u.get("note") or Path(u["filename"]).stem),
                                "local_path": u["local_path"],
                                "cloud_asset_id": f"upload://{u['upload_id']}",
                                "duration_sec": u.get("duration_sec", 0.0),
                                "desc": u.get("note") or f"用户上传角色干声({u['filename']})",
                            }
                        )
                        _sync_shot_ref_index_block(sh, state)
            else:
                raise ValueError(
                    f"音频素材 '{u['upload_id']}'（{u['filename']}）未明确用途（role_tag='{u.get('role_tag')}'），"
                    "禁止静默覆盖全片背景音乐。请显式传 audio_role='bgm'（背景音乐）或 audio_role='voice'（角色干声）。"
                )
        existing_c = {c["upload_id"] for c in state.get("custom_refs", []) if isinstance(c, dict) and c.get("upload_id")}
        for u in uploads:
            if u["upload_id"] not in existing_c:
                state.setdefault("custom_refs", []).append(u)

    elif stage == "character_view":
        # Switch one bound character's locked variant/reference image atomically across ALL shots & design images
        pid = str(payload.get("pack_id") or payload.get("character_id") or "").strip()
        view_sel = str(
            payload.get("variant_id") or payload.get("variant") or payload.get("view") or payload.get("view_id") or payload.get("view_path") or payload.get("role_tag") or ""
        ).strip()
        if not pid or not view_sel:
            raise ValueError("character_view requires 'pack_id' and 'variant_id'/'view' (variant_id / view_id / path / role_tag / keyword)")
        base_pack = expand_character_pack(pid)[0]
        cpack = dict(base_pack)
        new_view = _match_explicit_view_selector(cpack, view_sel)
        if not new_view:
            avail_vars = ["default", *[sv["variant_id"] for sv in cpack.get("style_variants", [])]]
            avail_vids = [v.get("view_id") for v in (cpack.get("all_views") or cpack.get("views") or []) if v.get("view_id")]
            raise ValueError(
                f"View/variant '{view_sel}' not found in character pack '{pid}' "
                f"(variants={avail_vars}, views={avail_vids})"
            )

        # Capture previous active appearance/proportions so prompt anchors stay synchronized with the switched variant
        prev_bc = next((bc for bc in state.get("bound_characters", []) if bc.get("pack_id") == cpack["pack_id"]), None)
        old_feat = (prev_bc or {}).get("appearance_features") or ""
        old_prop = (prev_bc or {}).get("absolute_proportions") or ""
        if not old_feat or not old_prop:
            prev_vid = (prev_bc or {}).get("selected_variant_id") or "default"
            prev_sv = next((sv for sv in cpack.get("style_variants", []) if sv.get("variant_id") == prev_vid), None)
            old_feat = old_feat or (prev_sv or {}).get("appearance_features") or base_pack.get("appearance_features", "")
            old_prop = old_prop or (prev_sv or {}).get("absolute_proportions") or base_pack.get("absolute_proportions", "")

        _apply_locked_variant_metadata(cpack, new_view)
        from .catalog_adoptions import record
        record(cpack, new_view)
        if prev_bc and str(prev_bc.get("canonical_name") or "").strip():
            cpack["canonical_name"] = str(prev_bc["canonical_name"]).strip()
        new_feat = cpack.get("appearance_features", "")
        new_prop = cpack.get("absolute_proportions", "")

        def _sync_prompt_variant_text(txt: str) -> str:
            if not txt:
                return txt
            if old_feat and new_feat and old_feat != new_feat:
                txt = txt.replace(old_feat, new_feat)
            if old_prop and new_prop and old_prop != new_prop:
                txt = txt.replace(old_prop, new_prop)
            return txt

        def _replace_char_refs(ref_list: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            out_refs: list[dict[str, Any]] = []
            replaced_old: list[dict[str, Any]] = []
            inserted = False
            for r in ref_list:
                if r.get("pack_id") == cpack["pack_id"]:
                    replaced_old.append(r)
                    if not inserted:
                        out_refs.append({"pack_id": cpack["pack_id"], "owner_name": cpack["canonical_name"], **new_view})
                        inserted = True
                else:
                    out_refs.append(r)
            return out_refs, replaced_old

        # Support optional shot_ids for per-shot/per-segment costume/form switching (default: all shots)
        raw_cv_sids = payload.get("shot_ids") or ([payload["shot_id"]] if payload.get("shot_id") else None)
        cv_target_sids: set[str] | None = None
        if raw_cv_sids is not None:
            cv_target_sids = {str(x).strip() for x in (raw_cv_sids if isinstance(raw_cv_sids, list) else [raw_cv_sids]) if str(x).strip()}
            valid_cv_sids = {s["shot_id"] for s in state.get("video_shots", [])}
            bad_cv_sids = sorted(cv_target_sids - valid_cv_sids)
            if bad_cv_sids:
                raise ValueError(f"character_view 包含未知 shot_ids={bad_cv_sids}，合法镜头 ID 为: {sorted(valid_cv_sids)}")

        for d in state.get("design_image_stage", []):
            if cv_target_sids is not None:
                d_sids = set(d.get("bind_to_shots") or ([d["shot_id"]] if d.get("shot_id") else []))
                if d_sids and not (d_sids & cv_target_sids):
                    continue
            new_refs, olds = _replace_char_refs(d.get("ref_images", []))
            if olds:
                d["ref_images"] = new_refs
                for old_r in olds:
                    if old_r.get("desc") and new_view.get("desc"):
                        d["prompt"] = d["prompt"].replace(old_r["desc"], new_view["desc"])
                d["prompt"] = _sync_prompt_variant_text(d.get("prompt", ""))
                if d.get("status") == "completed":
                    d["status"] = "pending_repair"
                    d["needs_regen"] = True
                    _invalidate_downstream_shots(state, d["design_id"], f"角色 {cpack['canonical_name']} 造型已切换，关联设计图需重画")

        for sh in state.get("video_shots", []):
            if cv_target_sids is not None and sh.get("shot_id") not in cv_target_sids:
                continue
            if sh.get("superseded_ref_images"):
                sup_new, _sup_olds = _replace_char_refs(sh.get("superseded_ref_images", []))
                sh["superseded_ref_images"] = sup_new
            new_refs, olds = _replace_char_refs(sh.get("ref_images", []))
            if olds:
                sh["ref_images"] = new_refs
                if sh.get("status") == "completed":
                    sh["status"] = "pending_repair"
                    sh["needs_regen"] = True
                    sh["stale_reason"] = f"角色 {cpack['canonical_name']} 造型已切换为 {new_view.get('variant_id') or view_sel}"
                if isinstance(sh.get("shot_spec"), dict):
                    for entries in (sh["shot_spec"].get("slot_bindings") or {}).values():
                        for e in entries:
                            if e.get("pack_id") == cpack["pack_id"]:
                                e["features"] = new_feat
                                e["proportions"] = new_prop
                for old_r in olds:
                    old_desc = old_r.get("desc") or ""
                    new_desc = new_view.get("desc") or ""
                    if old_desc and new_desc:
                        sh["prompt"] = sh["prompt"].replace(old_desc, new_desc)
                    old_tag = f"{cpack['canonical_name']}·{old_r.get('role_tag', '')}"
                    new_tag = f"{cpack['canonical_name']}·{new_view.get('role_tag', '')}"
                    if old_tag != new_tag:
                        sh["prompt"] = sh["prompt"].replace(old_tag, new_tag)
                sh["prompt"] = _sync_prompt_variant_text(sh.get("prompt", ""))
                _sync_shot_ref_index_block(sh, state)

        if cv_target_sids is None:
            cpack["_locked_view"] = new_view
            updated_bc = _bound_char_summary(cpack)
            if prev_bc and str(prev_bc.get("canonical_name") or "").strip():
                updated_bc["canonical_name"] = str(prev_bc["canonical_name"]).strip()
            found_bc = False
            for i, bc in enumerate(state.get("bound_characters", [])):
                if bc.get("pack_id") == cpack["pack_id"]:
                    state["bound_characters"][i] = updated_bc
                    found_bc = True
                    break
            if not found_bc:
                state.setdefault("bound_characters", []).append(updated_bc)

    elif stage == "append_segment":
        # Dynamically append another blueprint's shots onto an existing Plan (inheriting world_anchor & char locks by default)
        seg_idx = len(state.get("segments") or []) + (2 if not state.get("segments") else 1)
        bp_id = str(payload.get("blueprint_id") or "free_create")
        seg_bp = _resolve_blueprint_flexible(bp_id)
        wa = state.get("world_anchor") or {}
        inherit_world = bool(payload.get("inherit_world_style", True))
        world_override = (
            {"visual_domain": wa.get("base_visual_style"), "desc": wa.get("base_visual_style_desc")}
            if (inherit_world and not payload.get("style_id") and wa.get("base_visual_style"))
            else None
        )
        run_char_pins = {
            bc["pack_id"]: bc.get("selected_variant_id") or bc.get("selected_view_id") or "default"
            for bc in state.get("bound_characters", [])
            if bc.get("pack_id")
        }
        is_borrow = bool(payload.get("borrow_structure_only")) or (seg_bp is not None and seg_bp.get("asset_readiness") == "placeholder")
        seg_max_shots = int(payload["max_shots"]) if payload.get("max_shots") else None

        seg_state = init_run_plan(
            blueprint_id=bp_id,
            variant_id=str(payload.get("variant_id") or ""),
            slot_args=dict(payload.get("slots") or {}),
            topic=str(payload.get("topic") or state.get("topic") or ""),
            resolution=str(state.get("resolution") or DEFAULT_VIDEO_RESOLUTION),
            style_id=str(payload.get("style_id") or ""),
            editing_preset_id=str(state.get("editing_preset_id") or ""),
            budget_cap=int(state.get("budget_cap", 5000)),
            max_shots=seg_max_shots,
            run_id=f"_append_{seg_idx}_{run_id}",
            aspect_ratio=str(state.get("aspect_ratio") or "16:9"),
            enable_audio=payload.get("enable_audio"),
            custom_refs=list(payload.get("custom_refs") or []),
            _world_style_override=world_override,
            _borrow_structure_only=is_borrow,
            _locked_views_override=run_char_pins or None,
            generation_settings=state.get('generation_settings'),
            _persist=False,
        )
        seg_label = str(payload.get("label") or f"追加段·{seg_state['blueprint_title'][:14]}")
        ds, shs, seqs, sfxs = _namespace_segment_items(
            seg_state,
            seg_idx=seg_idx,
            seg_label=seg_label,
            start_shot_index=len(state.get("video_shots", [])) + 1,
        )
        for sh in shs:
            sh["is_hero_smoke_shot"] = False
        state.setdefault("design_image_stage", []).extend(ds)
        state.setdefault("video_shots", []).extend(shs)
        state["post_assembly"].setdefault("video_sequence", []).extend(seqs)
        state["post_assembly"].setdefault("sfx_cues", []).extend(sfxs)
        state.setdefault("segments", []).append(
            {
                "segment_index": seg_idx,
                "label": seg_label,
                "blueprint_id": seg_state["blueprint_id"],
                "blueprint_title": seg_state["blueprint_title"],
                "borrow_structure_only": is_borrow,
                "shot_ids": [s["shot_id"] for s in shs],
            }
        )
        seen_cids = {c["pack_id"] for c in state.get("bound_characters", [])}
        for c in seg_state.get("bound_characters", []):
            if c["pack_id"] not in seen_cids:
                state.setdefault("bound_characters", []).append(c)
                seen_cids.add(c["pack_id"])

    elif stage == "add_shots":
        # Dynamically add/insert custom shots with omni-reference (ref2v) first, automatically inheriting
        # the run's locked character reference views & preloaded audios to preserve strict character consistency.
        policy = load_adapter_policy(state.get('generation_settings'))
        raw_shots = payload.get("shots") or payload.get("items") or []
        if isinstance(raw_shots, dict):
            raw_shots = [raw_shots]
        if not raw_shots:
            raise ValueError("add_shots requires a non-empty 'shots' list")

        existing_ids = {s["shot_id"] for s in state.get("video_shots", [])}
        ar = state.get("aspect_ratio", "16:9")
        res = state.get("resolution", DEFAULT_VIDEO_RESOLUTION)
        seg_label = str(payload.get("label") or "自定义增补")
        replace_sid = str(payload.get("replace_shot_id") or "").strip()
        insert_after_sid = str(payload.get("insert_after") or "").strip()

        # Reconstruct 1 locked view (preferring active stylized design if world_adapt stylized this character) + primary preloaded audio
        active_style_design_by_pid: dict[str, dict[str, Any]] = {}
        for d_ex in state.get("design_image_stage") or []:
            if not isinstance(d_ex, dict) or not d_ex.get("enabled", True):
                continue
            rp_ex = str(d_ex.get("replaces_pack_id") or "").strip()
            if rp_ex and d_ex.get("design_id") and design_bindings.shared_design(d_ex):
                active_style_design_by_pid[rp_ex] = d_ex

        bound_char_refs: list[dict[str, Any]] = []
        overridden_views = {}
        bound_char_audios: list[dict[str, Any]] = []
        bound_char_feats: list[str] = []
        bound_char_props: list[str] = []
        all_chars_map = load_all_characters()
        for bc in state.get("bound_characters", []):
            pid = bc.get("pack_id")
            if not pid:
                continue
            cpack = all_chars_map.get(pid)
            locked_ref = _locked_character_reference(bc, cpack)
            stylized_d = active_style_design_by_pid.get(pid)
            if stylized_d is not None:
                ref = _design_reference(stylized_d)
                ref['owner_name'] = bc.get('canonical_name') or ref['owner_name']
                bound_char_refs.append(ref)
                if locked_ref:
                    overridden_views[pid] = locked_ref
            elif locked_ref:
                bound_char_refs.append(locked_ref)
            if cpack and cpack.get("preloaded_audio"):
                local_auds = [a for a in cpack["preloaded_audio"] if _is_concrete_ref(a)]
                if local_auds:
                    bound_char_audios.append(
                        {"pack_id": pid, "canonical_name": bc.get("canonical_name", pid), **local_auds[0]}
                    )
            if bc.get("appearance_features"):
                bound_char_feats.append(f"{bc.get('canonical_name', pid)}（{bc['appearance_features']}）")
            if bc.get("absolute_proportions"):
                bound_char_props.append(f"{bc.get('canonical_name', pid)}：{bc['absolute_proportions']}")

        style_desc = str(state.get("style_bridge_desc") or "").strip()
        new_shots: list[dict[str, Any]] = []
        new_seq_items: list[dict[str, Any]] = []
        next_idx = len(state.get("video_shots", [])) + 1

        for item in raw_shots:
            sid = str(item.get("shot_id") or f"custom_{next_idx:02d}")
            while sid in existing_ids:
                sid = f"{sid}_{uuid.uuid4().hex[:3]}"
            existing_ids.add(sid)
            dur = round(float(item.get("duration_sec") or 5.0), 2)
            title = str(item.get("title") or f"新增分镜 {next_idx}")[:60]
            base_prompt = str(item.get("prompt") or item.get("motion_prompt") or item.get("visual_action") or title).strip()
            kf_prompt = str(item.get("keyframe_prompt") or "").strip()
            item_dialogue_mode = _validate_dialogue_mode(item.get("dialogue_mode")) if item.get("dialogue_mode") is not None else "spoken"
            item_dlg_txt = str(item.get("dialogue") or item.get("new_dialogue") or "").strip()
            item_speakers_raw: list[Any] = []
            if isinstance(item.get("speakers"), list):
                item_speakers_raw.extend(item["speakers"])
            elif item.get("speaker"):
                item_speakers_raw.append(
                    {"speaker": item["speaker"], "audio_id": item["audio_id"]} if item.get("audio_id") else item["speaker"]
                )
            has_explicit_add_ref_audios = "ref_audios" in item
            explicit_add_ref_audios = list(item.get("ref_audios") or []) if has_explicit_add_ref_audios else None
            if "enable_audio" in item and item.get("enable_audio") is not None:
                want_audio = bool(item["enable_audio"])
            elif item.get("native_bgm") is True or (has_explicit_add_ref_audios and bool(explicit_add_ref_audios)):
                want_audio = True
            elif (
                state.get("sound_mode") in ("用角色预装干声说新台词", "原生配音")
                and item_dialogue_mode != "none"
                and (bool(item_speakers_raw) or bool(item_dlg_txt))
            ):
                want_audio = True
            else:
                want_audio = False
            extra_ref_specs = list(item.get("extra_refs") or item.get("scene_refs") or item.get("ref_ids") or [])

            # Optional per-shot character filter:
            # Explicit empty list `characters=[]` means ZERO characters (pure empty scenic shot)!
            # Non-empty list MUST strictly match bound characters (NEVER silently fall back to all bound characters!)
            has_explicit_chars = ("character_ids" in item) or ("characters" in item)
            req_cids = item["character_ids"] if "character_ids" in item else item.get("characters")
            if has_explicit_chars and isinstance(req_cids, list):
                if len(req_cids) == 0:
                    shot_char_refs = []
                    shot_char_auds = []
                else:
                    shot_char_refs = []
                    shot_char_auds = []
                    seen_r_pids: set[str] = set()
                    unmatched_cids: list[str] = []
                    for req_c in req_cids:
                        rc_clean = str(req_c or "").strip()
                        if not rc_clean:
                            continue
                        rc_low = rc_clean.lower()
                        matched_refs = [
                            r
                            for r in bound_char_refs
                            if str(r.get("pack_id") or r.get("replaces_pack_id") or "").lower() == rc_low
                            or str(r.get("owner_name", "")).lower() == rc_low
                        ]
                        if not matched_refs:
                            unmatched_cids.append(rc_clean)
                            continue
                        for mr in matched_refs:
                            mpid = str(mr.get("pack_id") or mr.get("replaces_pack_id") or "")
                            if mpid not in seen_r_pids:
                                shot_char_refs.append(dict(mr))
                                seen_r_pids.add(mpid)
                        for ma in bound_char_audios:
                            if str(ma.get("pack_id", "")).lower() == rc_low or str(ma.get("canonical_name", "")).lower() == rc_low:
                                if not any(x.get("pack_id") == ma.get("pack_id") for x in shot_char_auds):
                                    shot_char_auds.append(dict(ma))
                    if unmatched_cids:
                        avail_bound = [
                            f"{bc.get('pack_id')}({bc.get('canonical_name')})"
                            for bc in state.get("bound_characters", [])
                        ]
                        raise ValueError(
                            f"add_shots 中的 characters={unmatched_cids} 未命中本方案已绑定角色；"
                            f"已绑定角色列表={avail_bound}（如需新增库内角色请先在 shot_refs 中 add_characters）"
                        )
            else:
                shot_char_refs = [dict(r) for r in bound_char_refs]
                shot_char_auds = [dict(a) for a in bound_char_audios]

            present_ids = design_bindings.present_packs(state, item, has_explicit_chars, shot_char_refs)
            if present_ids is not None:
                shot_char_refs = [r for r in shot_char_refs
                                  if (r.get("pack_id") or r.get("replaces_pack_id")) in present_ids]
            dep_ids: list[str] = []
            vid_refs: list[dict[str, Any]] = []
            for scr in shot_char_refs:
                sr_sc = str(scr.get("stage_ref") or "")
                if sr_sc.startswith("design:"):
                    did_sc = sr_sc.removeprefix("design:")
                    if did_sc not in dep_ids:
                        dep_ids.append(did_sc)
            if kf_prompt:
                dep_id = f"keyframe_{sid}"
                dep_ids.append(dep_id)
                design_refs = [dict(r) for r in shot_char_refs]
                if extra_ref_specs:
                    design_refs.extend(_resolve_source_ref_specs(state, extra_ref_specs))
                state.setdefault("design_image_stage", []).append(
                    {
                        "design_id": dep_id,
                        "shot_id": sid,
                        "title": f"[{seg_label}] {title} 参考图",
                        "role_tag": "参考图",
                        "optional": False,
                        "enabled": True,
                        "status": "pending",
                        "require_source_refs": bool(design_refs),
                        "ref_images": design_refs,
                        "prompt": _sync_design_prompt_refs(kf_prompt, design_refs),
                        "bind_to_shots": [sid],
                        "adapter_routes": policy["image_routes"]["default_design"],
                    }
                )
                vid_refs.append({"stage_ref": f"design:{dep_id}", "role_tag": "参考图", "owner_name": title, "desc": title})
                vid_refs.extend(dict(r) for r in shot_char_refs)
            else:
                # Default omni-reference (ref2v): directly anchor video on locked character refs + optional extra_refs
                vid_refs.extend(dict(r) for r in shot_char_refs)

            if extra_ref_specs:
                for er in _resolve_source_ref_specs(state, extra_ref_specs):
                    sr = er.get("stage_ref")
                    if sr and sr.startswith("design:"):
                        edid = sr.removeprefix("design:")
                        if edid not in dep_ids:
                            dep_ids.append(edid)
                    if not any(
                        (sr and r.get("stage_ref") == sr)
                        or (er.get("frame_id") and r.get("frame_id") == er.get("frame_id"))
                        for r in vid_refs
                    ):
                        vid_refs.append(er)

            item_speakers: list[str] = []
            explicit_add_aud_flag = False
            if want_audio:
                if has_explicit_add_ref_audios:
                    vid_auds = _resolve_audio_ref_specs(state, list(explicit_add_ref_audios or []), all_chars_map=all_chars_map)
                    explicit_add_aud_flag = True
                    if item_speakers_raw:
                        cand_packs_add = _candidate_packs_for_shot({"ref_images": vid_refs}, state, all_chars_map)
                        item_speakers, _ = _build_speaker_audios_for_shot(
                            item_speakers_raw,
                            cand_packs_add,
                            existing_auds=shot_char_auds,
                            speaker_audio_map=item.get("speaker_audios") if isinstance(item.get("speaker_audios"), dict) else None,
                        )
                elif item_speakers_raw:
                    cand_packs_add = _candidate_packs_for_shot({"ref_images": vid_refs}, state, all_chars_map)
                    item_speakers, vid_auds = _build_speaker_audios_for_shot(
                        item_speakers_raw,
                        cand_packs_add,
                        existing_auds=shot_char_auds,
                        speaker_audio_map=item.get("speaker_audios") if isinstance(item.get("speaker_audios"), dict) else None,
                    )
                elif item_dialogue_mode == "none" or (item.get("native_bgm") is True and not item_dlg_txt):
                    vid_auds = []
                else:
                    vid_auds = [dict(a) for a in shot_char_auds]
            else:
                vid_auds = []
                item_speakers = [str(x.get("speaker") if isinstance(x, dict) else x).strip() for x in item_speakers_raw if str(x).strip()]

            # Preserve LLM's explicit prompt verbatim; only sync neutral 【当前实绑参考索引】 header & validate tags!
            # Retain the original locked view in the existing superseded reference
            # list. Deduplication removes it from the actual model inputs.
            vid_refs.extend(dict(overridden_views[r['replaces_pack_id']]) for r in shot_char_refs
                            if r.get('replaces_pack_id') in overridden_views)
            _inherit_designs(state, sid, vid_refs, present_ids)
            gen_mode = "多图配干声重拍" if want_audio else ("定妆图生视频" if vid_refs else "文生视频")
            routes = _resolve_video_routes(
                policy,
                gen_mode,
                state.get("effective_safety_risk_tier", "standard"),
                dur,
                res,
                ar,
                "用角色预装干声说新台词" if want_audio else "纯音乐后期贴回",
            )
            new_shot_obj: dict[str, Any] = {
                "shot_id": sid,
                "index": next_idx,
                "title": title,
                "segment_label": seg_label,
                "duration_sec": dur,
                "duration_explicit": item.get("duration_sec") is not None,
                "importance": "常规动作",
                "generation_mode": gen_mode,
                "shot_state": "generate",
                "status": "pending",
                "is_hero_smoke_shot": False,
                "depends_on_design_id": dep_ids[0] if dep_ids else None,
                "depends_on_design_ids": dep_ids,
                "ref_images": vid_refs,
                "ref_audios": vid_auds,
                **({"explicit_ref_audios": True} if explicit_add_aud_flag else {}),
                "dialogue_mode": item_dialogue_mode,
                **({"voice_direction": str(item.get("voice_direction") or item.get("audio_prompt")).strip()} if (item.get("voice_direction") or item.get("audio_prompt")) else {}),
                "prompt": base_prompt,
                "custom_prompt_override": True,
                "visual_summary": base_prompt,
                "dialogue_text": item_dlg_txt,
                "adapter_routes": routes,
                "attempts": [],
            }
            if item_speakers:
                new_shot_obj["speakers"] = item_speakers
            if present_ids is not None:
                new_shot_obj['present_pack_ids'] = present_ids
            if 'present_slots' in item:
                new_shot_obj['present_slots'] = list(item['present_slots'])
            _set_shot_design_deps(new_shot_obj, _collect_shot_design_deps(new_shot_obj))
            _set_shot_options(new_shot_obj, item)
            _sync_shot_ref_index_block(new_shot_obj, state)
            new_shots.append(new_shot_obj)
            new_seq_items.append(
                {
                    "shot_id": sid,
                    "target_duration_ms": int(round(dur * 1000)),
                    "transition_in": "硬切",
                    "transition_out": "硬切",
                }
            )
            next_idx += 1

        # Insert cleanly at insert_before / replace_shot_id / insert_after position (or append by default)
        shots_list = state.setdefault("video_shots", [])
        seq_list = state["post_assembly"].setdefault("video_sequence", [])
        valid_existing_sids = {s.get("shot_id") for s in shots_list}
        insert_before_sid = str(payload.get("insert_before") or "").strip()
        if replace_sid and replace_sid not in valid_existing_sids:
            raise ValueError(f"Unknown replace_shot_id: {replace_sid} (valid shot_ids: {sorted(x for x in valid_existing_sids if x)})")
        if insert_before_sid and insert_before_sid not in valid_existing_sids:
            raise ValueError(f"Unknown insert_before shot_id: {insert_before_sid}")
        if insert_after_sid and insert_after_sid not in valid_existing_sids:
            raise ValueError(f"Unknown insert_after shot_id: {insert_after_sid}")
        anchor_sid = replace_sid or insert_after_sid
        if replace_sid:
            for existing_sh in shots_list:
                if existing_sh["shot_id"] == replace_sid:
                    existing_sh["shot_state"] = "skip"
                    existing_sh["status"] = "skipped"
                    break

        inserted_pos = None
        if insert_before_sid:
            for i_s, existing_sh in enumerate(shots_list):
                if existing_sh["shot_id"] == insert_before_sid:
                    inserted_pos = i_s
                    break
        elif anchor_sid:
            for i_s, existing_sh in enumerate(shots_list):
                if existing_sh["shot_id"] == anchor_sid:
                    inserted_pos = i_s + 1
                    break
        if inserted_pos is not None:
            shots_list[inserted_pos:inserted_pos] = new_shots
        else:
            shots_list.extend(new_shots)

        seq_pos = None
        if insert_before_sid:
            for i_q, qitem in enumerate(seq_list):
                if qitem.get("shot_id") == insert_before_sid:
                    seq_pos = i_q
                    break
        elif anchor_sid:
            for i_q, qitem in enumerate(seq_list):
                if qitem.get("shot_id") == anchor_sid:
                    seq_pos = i_q + 1
                    break
        if seq_pos is not None:
            seq_list[seq_pos:seq_pos] = new_seq_items
        else:
            seq_list.extend(new_seq_items)

        for idx_renum, sh_item in enumerate(shots_list, start=1):
            sh_item["index"] = idx_renum

    elif stage == "remove_shots":
        raw_ids = payload.get("shot_ids") or []
        if isinstance(raw_ids, str):
            raw_ids = [raw_ids]
        if payload.get("shot_id"):
            raw_ids = [*raw_ids, payload["shot_id"]]
        rm_set = {str(x).strip() for x in raw_ids if str(x).strip()}
        if not rm_set:
            raise ValueError("remove_shots requires 'shot_ids' or 'shot_id'")
        valid_rm_sids = {s.get("shot_id") for s in state.get("video_shots", [])}
        unknown_rm = sorted(rm_set - valid_rm_sids)
        if unknown_rm:
            raise ValueError(f"remove_shots 包含未知 shot_id={unknown_rm}，合法镜头 ID 为: {sorted(valid_rm_sids)}")
        shots_list = [s for s in state.get("video_shots", []) if s.get("shot_id") not in rm_set]
        if not shots_list:
            raise ValueError("Cannot remove all shots from a run")
        for idx_renum, sh_item in enumerate(shots_list, start=1):
            sh_item["index"] = idx_renum
        state["video_shots"] = shots_list
        seq_list = state.get("post_assembly", {}).get("video_sequence")
        if isinstance(seq_list, list):
            state["post_assembly"]["video_sequence"] = [q for q in seq_list if q.get("shot_id") not in rm_set]
        if isinstance(state.get("subtitles"), list):
            state["subtitles"] = [sub for sub in state["subtitles"] if sub.get("shot_id") not in rm_set]
        # Detach generated designs so a later patch can reuse them without paying again.
        kept_designs: list[dict[str, Any]] = []
        for d in state.get("design_image_stage", []):
            was_bound_to_removed = (d.get("shot_id") in rm_set) or any(
                sid in rm_set for sid in (d.get("bind_to_shots") or [])
            )
            if isinstance(d.get("bind_to_shots"), list):
                d["bind_to_shots"] = [sid for sid in d["bind_to_shots"] if sid not in rm_set]
            if was_bound_to_removed and (d.get("shot_id") in rm_set or not d.get("shot_id")):
                d["shot_id"] = d["bind_to_shots"][0] if (d.get("bind_to_shots") and len(d["bind_to_shots"]) == 1) else None
            if was_bound_to_removed and not d.get("bind_to_shots") and not d.get("shot_id"):
                if not (design_bindings.shared_design(d) or d.get("status") == "completed" or d.get("local_path") or d.get("result_url")
                        or d.get("takes") or d.get("active_task_id") or d.get("active_idempotency_key")):
                    continue
                d["bind_to_shots"] = []
                d["shot_id"] = None
            kept_designs.append(d)
        state["design_image_stage"] = kept_designs

    elif stage == "reorder_shots":
        raw_order = payload.get("shot_ids") or payload.get("order") or []
        if not isinstance(raw_order, list) or not raw_order:
            raise ValueError("reorder_shots requires a non-empty 'shot_ids' list")
        order_ids = [str(x).strip() for x in raw_order if str(x).strip()]
        shots_by_id = {s["shot_id"]: s for s in state.get("video_shots", [])}
        unknown_order = [sid for sid in order_ids if sid not in shots_by_id]
        if unknown_order:
            raise ValueError(
                f"reorder_shots 包含未知 shot_id={unknown_order}，合法镜头 ID 为: {list(shots_by_id.keys())}"
            )
        ordered_shots: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for sid in order_ids:
            if sid in shots_by_id and sid not in seen_ids:
                ordered_shots.append(shots_by_id[sid])
                seen_ids.add(sid)
        for s in state.get("video_shots", []):
            if s["shot_id"] not in seen_ids:
                ordered_shots.append(s)
                seen_ids.add(s["shot_id"])
        for idx_renum, sh_item in enumerate(ordered_shots, start=1):
            sh_item["index"] = idx_renum
        state["video_shots"] = ordered_shots
        seq_list = state.get("post_assembly", {}).get("video_sequence")
        if isinstance(seq_list, list):
            seq_by_id = {q.get("shot_id"): q for q in seq_list if q.get("shot_id")}
            new_seq = [seq_by_id[s["shot_id"]] for s in ordered_shots if s["shot_id"] in seq_by_id]
            for q in seq_list:
                if q.get("shot_id") not in {x.get("shot_id") for x in new_seq}:
                    new_seq.append(q)
            state["post_assembly"]["video_sequence"] = new_seq

    elif stage == "select_take":
        target_id = str(payload.get("shot_id") or payload.get("design_id") or payload.get("target_id") or "").strip()
        take_id = str(payload.get("take_id") or "").strip()
        take_index = payload.get("take_index")
        version = payload.get("version")
        if not target_id:
            raise ValueError("select_take requires 'shot_id' or 'design_id'")

        def _pick_take(takes: list[dict[str, Any]]) -> tuple[int, dict[str, Any]]:
            if not takes:
                raise ValueError(f"No historical takes available for {target_id}")
            if take_id:
                for idx_t, tk in enumerate(takes):
                    if str(tk.get("take_id") or "") == take_id:
                        return idx_t, tk
                raise ValueError(f"take_id '{take_id}' not found on {target_id}")
            if version is not None:
                v_num = int(version)
                for idx_t, tk in enumerate(takes):
                    if int(tk.get("version") or (idx_t + 1)) == v_num:
                        return idx_t, tk
                raise ValueError(f"version {v_num} not found on {target_id}")
            if take_index is not None:
                idx_t = int(take_index)
                if 0 <= idx_t < len(takes):
                    return idx_t, takes[idx_t]
                raise ValueError(f"take_index {idx_t} out of range (0..{len(takes) - 1})")
            return len(takes) - 1, takes[-1]

        design = next((d for d in state.get("design_image_stage", []) if d["design_id"] == target_id), None)
        if design is not None:
            idx_t, tk = _pick_take(list(design.get("takes") or []))
            design["active_take_index"] = idx_t
            design["status"] = "completed"
            design["local_path"] = tk.get("local_path")
            design["result_url"] = tk.get("result_url")
            design["model_used"] = tk.get("model")
            design.pop("repair_note", None)
            design.pop("needs_regen", None)
            stage_key = f"design:{target_id}"
            for sh in state.get("video_shots", []):
                for ref in sh.get("ref_images", []):
                    if ref.get("stage_ref") == stage_key:
                        if tk.get("result_url"):
                            ref["uploaded_url"] = tk["result_url"]
                        if tk.get("local_path"):
                            ref["local_path"] = tk["local_path"]
            for d_other in state.get("design_image_stage", []):
                for ref in d_other.get("ref_images", []):
                    if ref.get("stage_ref") == stage_key:
                        if tk.get("result_url"):
                            ref["uploaded_url"] = tk["result_url"]
                        if tk.get("local_path"):
                            ref["local_path"] = tk["local_path"]
            # Invalidate downstream completed video shots that were generated from a different design take!
            _invalidate_downstream_shots(state, target_id, f"上游参考图 {target_id} 已切换至历史版本 v{tk.get('version') or (idx_t + 1)}")
        else:
            shot = next((s for s in state.get("video_shots", []) if s["shot_id"] == target_id), None)
            if shot is None:
                raise KeyError(f"Unknown shot_id or design_id: {target_id}")
            idx_t, tk = _pick_take(list(shot.get("takes") or []))
            shot["active_take_index"] = idx_t
            shot["status"] = "completed"
            shot["shot_state"] = "reuse_clean" if tk.get("is_original_source") else "generate"
            shot["generated_local_path"] = tk.get("local_path")
            shot["result_url"] = tk.get("result_url")
            shot["model_used"] = tk.get("model")
            shot["route_used"] = tk.get("route_used")
            shot["task_id"] = tk.get("task_id")
            if tk.get("duration_actual_sec") is not None:
                shot["duration_actual_sec"] = tk["duration_actual_sec"]
            shot.pop("repair_note", None)
            shot.pop("needs_regen", None)
            shot.pop("stale_reason", None)
            shot["latest_qc_report"] = _active_shot_qc(shot, state)
            for field in ('l0_tech_audit', 'tech_ok', 'tech_blockers', 'tech_warnings'):
                shot.pop(field, None)
                if field in tk:
                    shot[field] = tk[field]

    elif stage in ("world_adapt", "style_transfer"):
        # High-level declarative cross-style / world / stage / backup-dancer / crowd adaptation in ONE atomic call!
        policy = load_adapter_policy(state.get('generation_settings'))
        prev_wad = state.get("world_adaptation") if isinstance(state.get("world_adaptation"), dict) else {}
        has_explicit_style_refs = any(k in payload for k in ("style_frame_refs", "style_refs", "source_refs"))
        style_frame_refs = (
            [str(x).strip() for x in (payload.get("style_frame_refs") or payload.get("style_refs") or []) if str(x).strip()]
            if has_explicit_style_refs
            else list(prev_wad.get("style_frame_refs") or [])
        )
        wa_base = state.get("world_anchor") or {}
        explicit_target_style_name = str(payload.get("target_style_name") or payload.get("style_name") or "").strip()
        has_explicit_stylize_flag = "stylize_characters" in payload
        stylize_chars = (
            _parse_strict_bool(payload.get("stylize_characters"), "stylize_characters", False)
            if has_explicit_stylize_flag
            else bool(prev_wad.get("stylize_characters", False))
        )
        target_style_name = (
            explicit_target_style_name
            or str(prev_wad.get("target_style_name") or "").strip()
            or (str(wa_base.get("base_visual_style") or "").strip() if stylize_chars else "")
        )
        target_style_desc = str(
            payload.get("target_style_desc")
            or payload.get("style_desc")
            or (
                prev_wad.get("target_style_desc")
                if not explicit_target_style_name and prev_wad.get("target_style_desc")
                else ""
            )
            or (
                wa_base.get("base_visual_style_desc")
                if target_style_name and target_style_name == str(wa_base.get("base_visual_style") or "").strip()
                else ""
            )
            or target_style_name
        ).strip()
        has_explicit_scene_desc_or_keep = any(
            k in payload for k in ("keep_original_scene", "scene_override_desc", "scene_desc", "scene_prompt")
        )
        has_explicit_scene_bind = "scene_bind_to_shots" in payload
        keep_orig_scene = _parse_strict_bool(payload.get("keep_original_scene"), "keep_original_scene", False)
        allow_raw_research_flag = (
            _parse_strict_bool(payload.get("allow_raw_research_characters"), "allow_raw_research_characters", False)
            if "allow_raw_research_characters" in payload
            else bool(prev_wad.get("allow_raw_research_characters", False))
        )
        keep_orig_char_style = (
            _parse_strict_bool(payload.get("keep_original_character_style"), "keep_original_character_style", False)
            if "keep_original_character_style" in payload
            else bool(prev_wad.get("keep_original_character_style", False))
        )
        scene_override_desc = str(payload.get("scene_override_desc") or payload.get("scene_desc") or "").strip()
        if not has_explicit_scene_desc_or_keep and prev_wad.get("scene_override_desc"):
            scene_override_desc = str(prev_wad.get("scene_override_desc") or "").strip()
        if keep_orig_scene:
            scene_override_desc = ""
        has_explicit_bd_fields = any(
            k in payload for k in ("backup_dancers_mode", "backup_dancers_characters", "dancer_prompt")
        )
        bd_mode = str(payload.get("backup_dancers_mode") or ("" if has_explicit_bd_fields else prev_wad.get("backup_dancers_mode") or "")).strip()
        bd_chars_raw = list(payload.get("backup_dancers_characters") or [])
        crowd_mode = str(payload.get("crowd_mode") or ("" if "crowd_mode" in payload else prev_wad.get("crowd_mode") or "")).strip()
        crowd_chars_raw = list(payload.get("crowd_characters") or [])

        explicit_style_mode = str(payload.get("style_mode") or "").strip()
        style_mode = (
            explicit_style_mode
            if explicit_style_mode
            else (
                "cross_style_full"
                if (explicit_target_style_name or (has_explicit_style_refs and style_frame_refs))
                else str(prev_wad.get("style_mode") or "original_preserve")
            )
        )
        scene_prompt_override = str(payload.get("scene_prompt") or "").strip()
        character_prompts_override = payload.get("character_prompts") if isinstance(payload.get("character_prompts"), dict) else {}
        character_source_refs_override = payload.get("character_source_refs") if isinstance(payload.get("character_source_refs"), dict) else {}
        character_names_override = payload.get("character_names") if isinstance(payload.get("character_names"), dict) else {}
        new_world_topic = str(payload.get("topic") or "").strip()
        if new_world_topic:
            state["topic"] = new_world_topic
            if isinstance(state.get("script_stage"), dict):
                state["script_stage"]["topic"] = new_world_topic
            for sh_t in state.get("video_shots", []):
                sp_t = sh_t.get("shot_spec")
                if isinstance(sp_t, dict) and sp_t.get("is_rewrite_prop"):
                    sp_t["core_prop_name"] = new_world_topic
        extra_world_source_refs = list(payload.get("source_refs") or [])
        if extra_world_source_refs:
            style_frame_refs = list(dict.fromkeys([*style_frame_refs, *[x for x in extra_world_source_refs if isinstance(x, str)]]))
        dancer_prompt_override = str(payload.get("dancer_prompt") or "").strip()
        scene_bind_raw = payload.get("scene_bind_to_shots")
        existing_scene_design = next(
            (d for d in (state.get("design_image_stage") or []) if d.get("design_id") == "design_scene_world"),
            None,
        )
        if not has_explicit_scene_desc_or_keep and existing_scene_design is not None:
            scene_mode = str(prev_wad.get("scene_mode") or "replace_scene")
            if scene_mode == "keep_original":
                scene_mode = "replace_scene"
        else:
            scene_mode = "keep_original" if (keep_orig_scene or not (scene_override_desc or scene_prompt_override)) else (
                "style_transfer_scene" if style_frame_refs else "replace_scene"
            )
        bp_layers_state = state.get("blueprint_layers") or {}
        if not bd_mode and style_mode != "original_preserve":
            bg_def = next(
                (lv.get("cross_style_default_mode") for lv in bp_layers_state.values() if lv.get("kind") == "background_cast" and lv.get("cross_style_default_mode")),
                None,
            )
            bd_mode = str(bg_def or "remove_clean")
        if not crowd_mode and style_mode != "original_preserve":
            cr_def = next(
                (lv.get("cross_style_default_mode") for lv in bp_layers_state.values() if lv.get("kind") == "reaction_cutaway" and lv.get("cross_style_default_mode")),
                None,
            )
            crowd_mode = str(cr_def or "stylize_match")

        state["world_adaptation"] = {
            "style_mode": style_mode,
            "target_style_name": target_style_name,
            "target_style_desc": target_style_desc,
            "scene_mode": scene_mode,
            "scene_override_desc": scene_override_desc,
            "style_frame_refs": style_frame_refs,
            "stylize_characters": stylize_chars,
            "keep_original_character_style": keep_orig_char_style,
            "allow_raw_research_characters": allow_raw_research_flag,
            "backup_dancers_mode": bd_mode or "keep_original",
            "crowd_mode": crowd_mode or "keep_original",
        }
        if target_style_desc:
            state["world_anchor"] = {**wa_base, "base_visual_style_desc": target_style_desc}
            if target_style_name:
                anchor = state["world_anchor"]
                anchor["base_visual_style"] = target_style_name
                if target_style_name != wa_base.get("base_visual_style"):
                    anchor.pop("target_visual_domain", None)
                    anchor["target_visual_domain"] = _resolve_run_target_visual_domain(state)[0] or None
            state["style_bridge_desc"] = f"全片统一迁移至「{target_style_name or '目标画风'}」：{target_style_desc}"

        img_routes = policy.get("image_routes", {})
        scene_route = img_routes.get("high_detail_scene_or_style_bridge") or img_routes.get("default_design")
        char_route = img_routes.get("default_design")

        def _upsert_world_design(did: str, entry: dict[str, Any]) -> dict[str, Any]:
            designs = state.setdefault("design_image_stage", [])
            for idx_d, ex in enumerate(designs):
                if ex.get("design_id") == did:
                    # Preserve archived takes history when updating an existing world design!
                    if ex.get("takes") and not entry.get("takes"):
                        entry["takes"] = list(ex["takes"])
                    designs[idx_d] = entry
                    return entry
            designs.append(entry)
            return entry

        def _remove_world_design(did: str) -> None:
            designs = state.get("design_image_stage") or []
            kept_d = [d for d in designs if d.get("design_id") != did]
            if len(kept_d) != len(designs):
                state["design_image_stage"] = kept_d
                for sh_rm in state.get("video_shots", []):
                    _unbind_design_from_shot(sh_rm, did, state)

        # Clean up obsolete world designs ONLY when explicitly reverted by the caller!
        if keep_orig_scene or (has_explicit_scene_desc_or_keep and scene_mode == "keep_original"):
            _remove_world_design("design_scene_world")
        if has_explicit_stylize_flag and not stylize_chars:
            for old_did in [d["design_id"] for d in list(state.get("design_image_stage") or []) if str(d.get("design_id") or "").startswith("design_style_")]:
                _remove_world_design(old_did)
        if has_explicit_bd_fields and (bd_mode in ("remove_clean", "keep_original") or not bd_chars_raw):
            if not (bd_mode in ("replace_group_sheet", "replace_cast") and bd_chars_raw):
                _remove_world_design("design_backup_dancers")

        # 1) Crowd shots handling (e.g. shot_04 / shot_07): never leave live-action reuse_clean in cross-style world,
        #    AND allow cleanly reverting back to 0-credit reuse_clean when crowd_mode == "keep_original"!
        crowd_resolved_chars: list[dict[str, Any]] = []
        if crowd_mode == "replace_cast" and crowd_chars_raw:
            for cspec in crowd_chars_raw:
                for c in _resolve_slot_character_flexible(cspec):
                    _ensure_locked_view(c)
                    crowd_resolved_chars.append(c)
        crowd_label = "与".join(c["canonical_name"] for c in crowd_resolved_chars) if crowd_resolved_chars else ""

        for sh in state.get("video_shots", []):
            spec = sh.get("shot_spec")
            is_crowd = bool((spec or {}).get("is_crowd_shot"))
            if is_crowd and crowd_mode:
                if crowd_mode == "skip":
                    sh["shot_state"] = "skip"
                    sh["status"] = "skipped"
                elif crowd_mode == "keep_original" and (sh.get("source_clip_local") or sh.get("source_clip_asset_id")):
                    sh["shot_state"] = "reuse_clean"
                    sh["status"] = "reused"
                elif crowd_mode in ("stylize_match", "replace_cast"):
                    sh["shot_state"] = "generate"
                    if sh.get("status") in ("reused", "skipped"):
                        sh["status"] = "pending"
                    _ensure_shot_routes_for_generate(sh, state, policy)
                    if crowd_mode == "replace_cast":
                        sh["ref_images"] = [r for r in sh.get("ref_images", []) if r.get("layer_role") != "crowd"]
                        for c in crowd_resolved_chars:
                            if not any(r.get("pack_id") == c["pack_id"] for r in sh.get("ref_images", [])):
                                for v in _pick_views(c, max_views=1):
                                    if _is_concrete_ref(v):
                                        sh.setdefault("ref_images", []).append({"pack_id": c["pack_id"], "owner_name": c["canonical_name"], "layer_role": "crowd", **v})

        active_gen_shots = [s for s in state.get("video_shots", []) if s.get("shot_state") == "generate"]

        # 2) Optional shared scene/stage empty-shot design image (supports explicit scene_prompt & incremental scene_bind_to_shots!)
        scene_design: dict[str, Any] | None = None
        if has_explicit_scene_desc_or_keep and scene_mode != "keep_original" and (scene_override_desc or scene_prompt_override):
            scene_did = "design_scene_world"
            s_refs = _resolve_source_ref_specs(state, style_frame_refs) if style_frame_refs else []
            if scene_prompt_override:
                s_prompt = _sync_design_prompt_refs(scene_prompt_override, s_refs)
            else:
                s_prompt = (
                    (f"参考 {_format_ref_image_binding(s_refs)} 的画风简化程度、线条与色块质感。\n" if s_refs else "")
                    + f"生成一张干净的纯空镜场景底图：{scene_override_desc}。"
                    + (f"画风严格统一为「{target_style_name}」：{target_style_desc}。" if target_style_desc else "")
                    + "画面中严禁出现人物、文字、招牌乱码或水印，用于后续视频镜头统一替换场景背景。"
                )
            if scene_bind_raw is None or scene_bind_raw == "all":
                scene_bind_sids = [s["shot_id"] for s in active_gen_shots]
            else:
                valid_all_sids = {s["shot_id"] for s in state.get("video_shots", [])}
                req_sb = [str(x).strip() for x in (scene_bind_raw if isinstance(scene_bind_raw, list) else [scene_bind_raw]) if str(x).strip()]
                bad_sb = [sid for sid in req_sb if sid not in valid_all_sids]
                if bad_sb:
                    raise ValueError(f"scene_bind_to_shots 包含未知 shot_id={bad_sb}，合法镜头 ID 为: {sorted(valid_all_sids)}")
                scene_bind_sids = req_sb
            scene_design = _upsert_world_design(
                scene_did,
                {
                    "design_id": scene_did,
                    "shot_id": scene_bind_sids[0] if len(scene_bind_sids) == 1 else None,
                    "title": f"{target_style_name or '目标画风'}场景空镜",
                    "role_tag": "场景空镜",
                    "layer_role": "scene",
                    "optional": False,
                    "enabled": True,
                    "status": "pending",
                    "require_source_refs": bool(s_refs),
                    "source_ref_specs": list(style_frame_refs),
                    "ref_images": s_refs,
                    "prompt": s_prompt,
                    "bind_to_shots": scene_bind_sids,
                    "adapter_routes": scene_route,
                },
            )
        elif has_explicit_scene_bind and existing_scene_design is not None and not keep_orig_scene:
            if scene_bind_raw is None or scene_bind_raw == "all":
                scene_bind_sids = [s["shot_id"] for s in active_gen_shots]
            else:
                valid_all_sids = {s["shot_id"] for s in state.get("video_shots", [])}
                req_sb = [str(x).strip() for x in (scene_bind_raw if isinstance(scene_bind_raw, list) else [scene_bind_raw]) if str(x).strip()]
                bad_sb = [sid for sid in req_sb if sid not in valid_all_sids]
                if bad_sb:
                    raise ValueError(f"scene_bind_to_shots 包含未知 shot_id={bad_sb}，合法镜头 ID 为: {sorted(valid_all_sids)}")
                scene_bind_sids = req_sb
            existing_scene_design["bind_to_shots"] = scene_bind_sids
            existing_scene_design["shot_id"] = scene_bind_sids[0] if len(scene_bind_sids) == 1 else None
            scene_design = existing_scene_design

        # 2b) Apply explicit character_names overrides across bound characters & built-in NPCs even when stylize_characters=False!
        npc_slot_meta_by_code_all: dict[str, dict[str, Any]] = {}
        for bp_id_n in _all_run_blueprint_ids(state):
            try:
                bp_npc_n = load_blueprint(bp_id_n)
                for sm_n in bp_npc_n.get("slots") or []:
                    for kcode_n in sm_n.get("default_npc_kit_refs") or []:
                        npc_slot_meta_by_code_all[str(kcode_n).strip()] = sm_n
            except Exception:
                pass

        if character_names_override:
            for bc_rn in state.get("bound_characters", []):
                pid_rn = str(bc_rn.get("pack_id") or "").strip()
                cname_rn = str(bc_rn.get("canonical_name") or pid_rn)
                if not pid_rn:
                    continue
                new_nm_rn = str(character_names_override.get(pid_rn) or character_names_override.get(cname_rn) or "").strip()
                if new_nm_rn and new_nm_rn != cname_rn:
                    _rename_bound_character_in_state(state, bc_rn, cname_rn, new_nm_rn)
            for ac_k, sm_k in npc_slot_meta_by_code_all.items():
                role_k = str(sm_k.get("role_name") or "").strip()
                aud_codes_k = {str(x).strip() for x in (sm_k.get("default_npc_audio_refs") or []) if str(x).strip()}
                new_npc_nm_k = str(character_names_override.get(ac_k) or character_names_override.get(role_k) or "").strip()
                if new_npc_nm_k and new_npc_nm_k != role_k:
                    for sh_nm in state.get("video_shots", []):
                        old_aud_names_k = {role_k, ac_k}
                        for aud_nm in sh_nm.get("ref_audios", []):
                            if (
                                (aud_codes_k and str(aud_nm.get("asset_code") or "").strip() in aud_codes_k)
                                or (not aud_nm.get("pack_id") and aud_nm.get("canonical_name") == role_k)
                            ):
                                if aud_nm.get("canonical_name"):
                                    old_aud_names_k.add(str(aud_nm["canonical_name"]).strip())
                                aud_nm["canonical_name"] = new_npc_nm_k
                        if sh_nm.get("speakers"):
                            sh_nm["speakers"] = [
                                new_npc_nm_k if str(sp_x).strip() in old_aud_names_k else sp_x
                                for sp_x in sh_nm["speakers"]
                            ]

        # 3) Per-character stylization design tasks (automatically supersedes raw char:<pack_id>!)
        char_designs: dict[str, dict[str, Any]] = {}
        rebuild_char_designs = stylize_chars and (
            has_explicit_stylize_flag
            or bool(explicit_target_style_name)
            or has_explicit_style_refs
            or bool(character_prompts_override)
            or bool(character_source_refs_override)
            or bool(character_names_override)
        )
        if rebuild_char_designs:
            for bc in state.get("bound_characters", []):
                pid = str(bc.get("pack_id") or "").strip()
                cname = str(bc.get("canonical_name") or pid)
                if not pid:
                    continue
                target_sids = [
                    s["shot_id"]
                    for s in active_gen_shots
                    if any(r.get("pack_id") == pid for r in [*(s.get("ref_images") or []), *(s.get("superseded_ref_images") or [])])
                    or any(
                        e.get("pack_id") == pid
                        for entries in ((s.get("shot_spec") or {}).get("slot_bindings") or {}).values()
                        for e in entries
                    )
                ]
                if not target_sids:
                    continue
                cdid = f"design_style_{pid}"
                extra_char_refs = list(
                    character_source_refs_override.get(pid)
                    or character_source_refs_override.get(cname)
                    or []
                )
                c_specs = [*style_frame_refs, *extra_char_refs]
                if not extra_char_refs:
                    c_specs.append(f"char:{pid}")
                try:
                    c_refs = _resolve_source_ref_specs(state, c_specs)
                except ValueError:
                    # Character pack lacks local image: require explicit img2img source ref (research_img/upload) or explicit prompt
                    if not (character_prompts_override.get(pid) or character_prompts_override.get(cname)):
                        raise ValueError(
                            f"角色 '{pid}'（{cname}）缺少本地参考图，无法直接图生图转绘；"
                            "请通过 character_source_refs 传入 'research_img:<id>' 或 'upload:<id>' 走图生图定妆，"
                            "或显式提供 character_prompts。"
                        )
                    c_specs = [*style_frame_refs]
                    c_refs = _resolve_source_ref_specs(state, c_specs) if c_specs else []
                # Keep bound_characters synced whenever character_source_refs or character_names updates a character
                explicit_new_name = str(character_names_override.get(pid) or character_names_override.get(cname) or "").strip()
                if extra_char_refs:
                    try:
                        extra_resolved = _resolve_source_ref_specs(state, extra_char_refs)
                    except ValueError:
                        extra_resolved = []
                    if extra_resolved:
                        r0 = extra_resolved[0]
                        if r0.get("local_path"):
                            bc["selected_view_local"] = r0["local_path"]
                        if r0.get("uploaded_url") or r0.get("preview_url"):
                            bc["selected_view_url"] = r0.get("uploaded_url") or r0.get("preview_url")
                        if r0.get("desc") and r0.get("desc") not in _GENERIC_RESEARCH_IMAGE_TITLES:
                            bc["selected_view_desc"] = r0["desc"]
                        if not explicit_new_name and cname in _GENERIC_RESEARCH_IMAGE_TITLES:
                            cand_nm = str(r0.get("character_name") or r0.get("owner_name") or "").strip()
                            if cand_nm and cand_nm not in _GENERIC_RESEARCH_IMAGE_TITLES:
                                explicit_new_name = cand_nm
                if explicit_new_name and explicit_new_name != cname:
                    old_cname = cname
                    cname = explicit_new_name
                    _rename_bound_character_in_state(state, bc, old_cname, cname)
                custom_cp = str(character_prompts_override.get(pid) or character_prompts_override.get(cname) or "").strip()
                anti_leak_guard = (
                    "仅参考画风帧的光影色调与写实/画风质感，严禁复制原图人物构图、背景杂人、水印、台标与字幕；输出干净单人定妆照，零图面文字标签、无水印。"
                    if style_frame_refs
                    else "输出干净单人定妆照，零图面文字标签、无水印。"
                )
                if custom_cp:
                    guarded_cp = custom_cp
                    if not all(k in custom_cp for k in ("水印", "字幕")):
                        sep = "" if custom_cp.endswith(("。", "！", "!", ".", "；", ";")) else "。"
                        guarded_cp = f"{custom_cp}{sep}{anti_leak_guard}"
                    c_prompt = _sync_design_prompt_refs(guarded_cp, c_refs)
                else:
                    c_prompt = (
                        (f"参考 {_format_ref_image_binding(c_refs)}。\n" if c_refs else "")
                        + f"将角色「{cname}」完整转绘为「{target_style_name or '目标画风'}」标准角色定妆图（完整全身立绘或标准三视图，正常头身比，避免仅裁切半身特写）："
                        + f"严格保留角色原设定的发型、发色、瞳色、服饰标志元素与辨识度，画风、线条与光影质感严格对齐"
                        + ("画风参考帧与" if style_frame_refs else "")
                        + f"「{target_style_desc}」；纯净浅色背景，{anti_leak_guard}"
                    )
                char_designs[pid] = _upsert_world_design(
                    cdid,
                    {
                        "design_id": cdid,
                        "shot_id": None,
                        "title": f"{target_style_name or '转绘'}{cname}定妆图",
                        "role_tag": "角色转绘",
                        "layer_role": "lead",
                        "replaces_pack_id": pid,
                        "optional": False,
                        "enabled": True,
                        "status": "pending",
                        "require_source_refs": bool(c_refs),
                        "source_ref_specs": c_specs,
                        "ref_images": c_refs,
                        "prompt": c_prompt,
                        "bind_to_shots": target_sids,
                        "adapter_routes": char_route,
                    },
                )

            # 3b) Also stylize unreplaced built-in blueprint NPC kit characters (e.g. CH_NPC_01) while keeping their dry audio intact!
            npc_shots_by_code: dict[str, list[str]] = {}
            npc_ref_by_code: dict[str, dict[str, Any]] = {}
            for s_npc in active_gen_shots:
                for r_npc in [*(s_npc.get("ref_images") or []), *(s_npc.get("superseded_ref_images") or [])]:
                    if r_npc.get("pack_id") or r_npc.get("stage_ref"):
                        continue
                    ac_npc = str(r_npc.get("asset_code") or "").strip()
                    if ac_npc.startswith("CH_NPC_") and _is_concrete_ref(r_npc):
                        npc_shots_by_code.setdefault(ac_npc, [])
                        if s_npc["shot_id"] not in npc_shots_by_code[ac_npc]:
                            npc_shots_by_code[ac_npc].append(s_npc["shot_id"])
                        npc_ref_by_code.setdefault(ac_npc, r_npc)

            npc_slot_meta_by_code: dict[str, dict[str, Any]] = dict(npc_slot_meta_by_code_all)

            for ac_npc, target_npc_sids in npc_shots_by_code.items():
                sm_n = npc_slot_meta_by_code.get(ac_npc) or {}
                raw_npc_owner = str(npc_ref_by_code[ac_npc].get("owner_name") or "").split("（", 1)[0].strip()
                clean_npc_owner = re.sub(r"(?:固定)?参考图$", "", raw_npc_owner).strip()
                npc_name = str(sm_n.get("role_name") or clean_npc_owner or ac_npc).strip()
                npc_aud_codes_set = {str(x).strip() for x in (sm_n.get("default_npc_audio_refs") or []) if str(x).strip()}
                explicit_npc_name = str(
                    character_names_override.get(ac_npc)
                    or character_names_override.get(npc_name)
                    or character_names_override.get(raw_npc_owner)
                    or ""
                ).strip()
                extra_npc_refs = list(
                    character_source_refs_override.get(ac_npc)
                    or character_source_refs_override.get(npc_name)
                    or []
                )
                npc_specs: list[Any] = [*style_frame_refs, *extra_npc_refs]
                if not extra_npc_refs:
                    npc_specs.append(f"kit:{ac_npc}")
                npc_refs = _resolve_source_ref_specs(state, npc_specs)
                if explicit_npc_name and explicit_npc_name != npc_name:
                    old_npc_name = npc_name
                    npc_name = explicit_npc_name
                    for sh_nm in state.get("video_shots", []):
                        for aud_nm in sh_nm.get("ref_audios", []):
                            if (
                                (npc_aud_codes_set and str(aud_nm.get("asset_code") or "").strip() in npc_aud_codes_set)
                                or (not aud_nm.get("pack_id") and aud_nm.get("canonical_name") == old_npc_name)
                            ):
                                aud_nm["canonical_name"] = npc_name
                        if sh_nm.get("speakers"):
                            sh_nm["speakers"] = [
                                npc_name if str(sp_x).strip() in (old_npc_name, ac_npc) else sp_x
                                for sp_x in sh_nm["speakers"]
                            ]
                custom_npc_p = str(
                    character_prompts_override.get(ac_npc)
                    or character_prompts_override.get(npc_name)
                    or ""
                ).strip()
                if custom_npc_p:
                    npc_prompt = _sync_design_prompt_refs(custom_npc_p, npc_refs)
                else:
                    npc_prompt = (
                        (f"参考 {_format_ref_image_binding(npc_refs)}。\n" if npc_refs else "")
                        + f"将固定配角「{npc_name}」完整转绘为「{target_style_name or '目标画风'}」标准角色定妆图（完整全身立绘或标准三视图，正常头身比，避免仅裁切半身特写）："
                        + f"严格保留角色原设定的发型、面容神态与服饰辨识度，画风、线条与光影质感严格对齐"
                        + ("画风参考帧与" if style_frame_refs else "")
                        + f"「{target_style_desc}」；纯净浅色背景，零图面文字标签、无水印。"
                    )
                npc_did = f"design_style_{ac_npc}"
                char_designs[ac_npc] = _upsert_world_design(
                    npc_did,
                    {
                        "design_id": npc_did,
                        "shot_id": None,
                        "title": f"{target_style_name or '转绘'}{npc_name}定妆图",
                        "role_tag": "角色转绘",
                        "layer_role": "lead",
                        "replaces_pack_id": ac_npc,
                        "optional": False,
                        "enabled": True,
                        "status": "pending",
                        "require_source_refs": bool(npc_refs),
                        "source_ref_specs": npc_specs,
                        "ref_images": npc_refs,
                        "prompt": npc_prompt,
                        "bind_to_shots": target_npc_sids,
                        "adapter_routes": char_route,
                    },
                )

        # 4) Backup dancers group sheet (1 single ref image -> keeps total refs <= 4 even on dancer shots!)
        dancer_design: dict[str, Any] | None = None
        bd_label = ""
        dancer_shots = [s for s in active_gen_shots if (s.get("shot_spec") or {}).get("has_dancers")]
        if bd_mode in ("replace_group_sheet", "replace_cast") and bd_chars_raw and dancer_shots:
            bd_resolved: list[dict[str, Any]] = []
            for cspec in bd_chars_raw:
                for c in _resolve_slot_character_flexible(cspec):
                    _ensure_locked_view(c)
                    bd_resolved.append(c)
            bd_label = "、".join(c["canonical_name"] for c in bd_resolved)
            bd_specs: list[Any] = [*style_frame_refs]
            for c in bd_resolved[:4]:
                for v in _pick_views(c, max_views=1):
                    if _is_concrete_ref(v):
                        if v.get("upload_id"):
                            bd_specs.append(f"upload:{v['upload_id']}")
                        elif v.get("research_image_id") or str(c.get("pack_id") or "").startswith("research_"):
                            r_id = v.get("research_image_id") or str(c["pack_id"]).removeprefix("research_")
                            bd_specs.append(f"research_img:{r_id}")
                        else:
                            bd_specs.append(f"char:{c['pack_id']}")
            bd_refs = _resolve_source_ref_specs(state, bd_specs) if bd_specs else []
            bd_did = "design_backup_dancers"
            if dancer_prompt_override:
                bd_prompt = _sync_design_prompt_refs(dancer_prompt_override, bd_refs)
            else:
                bd_prompt = (
                    (f"参考 {_format_ref_image_binding(bd_refs)}。\n" if bd_refs else "")
                    + f"生成一张「{bd_label}」并排站立的伴舞团群像定妆合图（每位角色严格仅出现 1 次，左右清晰区分不重样），"
                    + f"整体画风严格统一为「{target_style_name or '目标画风'}」：{target_style_desc}；"
                    + "构图干净居中，纯净浅色背景，无文字标签无水印。"
                )
            dancer_design = _upsert_world_design(
                bd_did,
                {
                    "design_id": bd_did,
                    "shot_id": None,
                    "title": f"{target_style_name or ''}伴舞团定妆合图（{bd_label}）",
                    "role_tag": "伴舞群像",
                    "layer_role": "dancer_sheet",
                    "replaces_pack_ids": [c["pack_id"] for c in bd_resolved],
                    "optional": False,
                    "enabled": True,
                    "status": "pending",
                    "require_source_refs": bool(bd_refs),
                    "source_ref_specs": bd_specs,
                    "ref_images": bd_refs,
                    "prompt": bd_prompt,
                    "bind_to_shots": [s["shot_id"] for s in dancer_shots],
                    "adapter_routes": char_route,
                },
            )

        # 5) Update shot_spec across all shots, bind new world designs, and deterministically recompile!
        for sh in state.get("video_shots", []):
            spec = sh.get("shot_spec")
            if isinstance(spec, dict):
                spec["style_mode"] = style_mode
                spec["target_style_name"] = target_style_name
                spec["target_style_desc"] = target_style_desc
                if target_style_desc:
                    spec["style_bridge_desc"] = state["style_bridge_desc"]
                spec["scene_mode"] = scene_mode
                spec["scene_override_desc"] = scene_override_desc
                if bd_mode:
                    spec["backup_dancers_mode"] = bd_mode
                    if bd_label:
                        spec["backup_dancers_label"] = bd_label
                if crowd_mode:
                    spec["crowd_mode"] = crowd_mode
                    if crowd_label:
                        spec["crowd_label"] = crowd_label
            if sh.get("shot_state") == "generate":
                if sh.get("status") == "completed":
                    sh["status"] = "pending_repair"
                    sh["needs_regen"] = True
                    sh["stale_reason"] = f"全片世界观/画风已切换为「{target_style_name or scene_mode}」"
                if scene_design is not None:
                    if sh["shot_id"] in (scene_design.get("bind_to_shots") or []):
                        _bind_design_to_shot(sh, scene_design, state)
                    elif any(r.get("stage_ref") == "design:design_scene_world" for r in sh.get("ref_images", [])):
                        _unbind_design_from_shot(sh, "design_scene_world", state)
                for pid, cd in char_designs.items():
                    if sh["shot_id"] in cd.get("bind_to_shots", []):
                        _bind_design_to_shot(sh, cd, state)
                if dancer_design is not None and sh["shot_id"] in dancer_design.get("bind_to_shots", []):
                    _bind_design_to_shot(sh, dancer_design, state)
                _sync_shot_ref_index_block(sh, state)

    elif stage == "replace_slot":
        # Declaratively replace/remove/stylize any template slot across ALL shots where it appears in ONE call!
        policy = load_adapter_policy(state.get('generation_settings'))
        slot_id = str(payload.get("slot_id") or "").strip()
        mode = str(payload.get("mode") or "replace_cast").strip()
        valid_slot_modes = {
            "replace_cast", "keep_original", "remove_clean", "replace_group_sheet",
            "stylize_match", "skip", "rewrite_prop", "replace_scene", "style_transfer_scene",
        }
        if mode not in valid_slot_modes:
            raise ValueError(f"Unsupported replace_slot mode: {mode!r} (expected one of {sorted(valid_slot_modes)})")
        chars_raw = list(payload.get("characters") or ([payload["character"]] if payload.get("character") else []))
        note = str(payload.get("note") or "").strip()
        scene_desc = str(payload.get("scene_desc") or note).strip()
        if not slot_id:
            raise ValueError("replace_slot requires 'slot_id'")

        target_shot_ids_opt = payload.get("shot_ids") or ([payload["shot_id"]] if payload.get("shot_id") else None)
        bp_layers_state = state.get("blueprint_layers") or {}
        bp_slot_meta: dict[str, Any] = {}
        for bp_id_sl in _all_run_blueprint_ids(state):
            try:
                bp_for_slot = load_blueprint(bp_id_sl)
                cand_sm = next(
                    (s for s in (bp_for_slot.get("slots") or []) if isinstance(s, dict) and s.get("slot_id") == slot_id),
                    None,
                )
                if cand_sm:
                    bp_slot_meta = cand_sm
                    break
            except Exception:
                pass
        npc_kit_codes = {str(x).strip() for x in (bp_slot_meta.get("default_npc_kit_refs") or []) if str(x).strip()}
        npc_aud_codes = {str(x).strip() for x in (bp_slot_meta.get("default_npc_audio_refs") or []) if str(x).strip()}
        old_slot_role_name = str(bp_slot_meta.get("role_name") or "").strip()
        explicit_preserve_slot_audio = payload.get("preserve_slot_audio")
        slot_kind = str((bp_layers_state.get(slot_id) or {}).get("kind") or "")
        if not slot_kind:
            for sh_probe in state.get("video_shots", []):
                lk_probe = ((sh_probe.get("shot_spec") or {}).get("layer_kinds") or {}).get(slot_id)
                if lk_probe:
                    slot_kind = str(lk_probe)
                    break
        allowed_non_character_modes = {
            "environment": {"keep_original", "replace_scene", "style_transfer_scene"},
            "rewritable_prop": {"keep_original", "rewrite_prop"},
            "fixed_prop": {"keep_original", "rewrite_prop"},
        }.get(slot_kind)
        if allowed_non_character_modes is not None and (chars_raw or mode not in allowed_non_character_modes):
            raise ValueError(
                "道具/场景槽不接受 characters 或人物替换模式；请用 scene_desc/note 描述，"
                f"mode 请选择 {', '.join(sorted(allowed_non_character_modes))}；拟人角色请使用人物槽"
            )
        resolved_chars: list[dict[str, Any]] = []
        for cspec in chars_raw:
            for c in _resolve_slot_character_flexible(cspec):
                _ensure_locked_view(c)
                resolved_chars.append(c)
                if not any(bc.get("pack_id") == c["pack_id"] for bc in state.get("bound_characters", [])):
                    state.setdefault("bound_characters", []).append(_bound_char_summary(c))

        label_names = "与".join(c["canonical_name"] for c in resolved_chars)
        is_env_slot = slot_kind == "environment"
        is_cutaway_slot = slot_kind == "reaction_cutaway"
        is_bg_cast_slot = slot_kind == "background_cast"
        touched = 0
        for sh in state.get("video_shots", []):
            spec = sh.get("shot_spec")
            present = list((spec or {}).get("present_slots") or [])
            sh_present = list(sh.get("present_slots") or [])
            slot_keys = set(((spec or {}).get("slot_bindings") or {}).keys())
            matches_slot = (
                (target_shot_ids_opt is not None and sh["shot_id"] in target_shot_ids_opt)
                or slot_id in present
                or slot_id in sh_present
                or slot_id in slot_keys
                or (is_cutaway_slot and bool((spec or {}).get("is_crowd_shot")))
                or (is_bg_cast_slot and bool((spec or {}).get("has_dancers")))
                or is_env_slot
            )
            if not matches_slot:
                continue
            touched += 1
            if is_cutaway_slot:
                if mode == "skip":
                    sh["shot_state"] = "skip"
                    sh["status"] = "skipped"
                elif mode == "keep_original":
                    sh["shot_state"] = "reuse_clean"
                    sh["status"] = "reused"
                else:
                    sh["shot_state"] = "generate"
                    if sh.get("status") in ("reused", "skipped"):
                        sh["status"] = "pending"
                    _ensure_shot_routes_for_generate(sh, state, policy)
                    if isinstance(spec, dict):
                        spec["crowd_mode"] = mode
                        if label_names:
                            spec["crowd_label"] = label_names
                        if note:
                            spec["custom_instructions"] = note
                    sh["ref_images"] = [r for r in sh.get("ref_images", []) if r.get("layer_role") != "crowd"]
                    for c in resolved_chars:
                        if not any(r.get("pack_id") == c["pack_id"] for r in sh.get("ref_images", [])):
                            for v in _pick_views(c, max_views=1):
                                if _is_concrete_ref(v):
                                    sh.setdefault("ref_images", []).append({"pack_id": c["pack_id"], "owner_name": c["canonical_name"], "layer_role": "crowd", **v})
            elif is_bg_cast_slot:
                if isinstance(spec, dict):
                    spec["backup_dancers_mode"] = mode
                    if label_names:
                        spec["backup_dancers_label"] = label_names
                # Always clear previous backup-dancer refs before replacing or removing so refs never pile past 4!
                sh["ref_images"] = [r for r in sh.get("ref_images", []) if r.get("layer_role") != "dancer_sheet"]
                if mode == "replace_cast":
                    for c in resolved_chars[:2]:
                        if not any(r.get("pack_id") == c["pack_id"] for r in sh.get("ref_images", [])):
                            for v in _pick_views(c, max_views=1):
                                if _is_concrete_ref(v):
                                    sh.setdefault("ref_images", []).append({"pack_id": c["pack_id"], "owner_name": c["canonical_name"], "layer_role": "dancer_sheet", **v})
            elif is_env_slot:
                if isinstance(spec, dict):
                    spec["scene_mode"] = "keep_original" if mode == "keep_original" else "replace_scene"
                    spec["scene_override_desc"] = "" if mode == "keep_original" else scene_desc
            elif slot_kind in ("rewritable_prop", "fixed_prop"):
                if isinstance(spec, dict):
                    spec["is_rewrite_prop"] = mode != "keep_original"
                    if scene_desc:
                        spec["core_prop_name"] = scene_desc
                        spec.setdefault("slot_text_overrides", {})[slot_id] = scene_desc
            elif slot_kind == "foreground_overlay" and mode == "remove_clean":
                if isinstance(spec, dict):
                    rem_fg = list(spec.get("removed_foreground_slots") or [])
                    if slot_id not in rem_fg:
                        rem_fg.append(slot_id)
                    spec["removed_foreground_slots"] = rem_fg
            else:
                # Primary / supporting / foreground_overlay replace / dynamic Slot_NPC_* character slot swap
                if isinstance(spec, dict) and resolved_chars:
                    if slot_id not in present:
                        spec.setdefault("present_slots", []).append(slot_id)
                    old_pids = {e.get("pack_id") for e in (spec.get("slot_bindings") or {}).get(slot_id, []) if e.get("pack_id")}
                    if old_pids:
                        sh["ref_images"] = [r for r in sh.get("ref_images", []) if r.get("pack_id") not in old_pids]
                        if sh.get("superseded_ref_images"):
                            sh["superseded_ref_images"] = [r for r in sh.get("superseded_ref_images", []) if r.get("pack_id") not in old_pids]
                        sh["ref_audios"] = [a for a in sh.get("ref_audios", []) if a.get("pack_id") not in old_pids]
                        # Clean stale stylization designs for replaced character packs
                        for old_pid in old_pids:
                            old_style_did = f"design_style_{old_pid}"
                            if any(r.get("stage_ref") == f"design:{old_style_did}" for r in sh.get("ref_images", [])):
                                _unbind_design_from_shot(sh, old_style_did, state)
                    if npc_kit_codes:
                        sh["ref_images"] = [
                            r for r in sh.get("ref_images", [])
                            if str(r.get("asset_code") or "").strip() not in npc_kit_codes
                            and str(r.get("replaces_pack_id") or "").strip() not in npc_kit_codes
                        ]
                        if sh.get("superseded_ref_images"):
                            sh["superseded_ref_images"] = [
                                r for r in sh.get("superseded_ref_images", [])
                                if str(r.get("asset_code") or "").strip() not in npc_kit_codes
                            ]
                        for npc_code in npc_kit_codes:
                            old_npc_did = f"design_style_{npc_code}"
                            if any(r.get("stage_ref") == f"design:{old_npc_did}" for r in sh.get("ref_images", [])):
                                _unbind_design_from_shot(sh, old_npc_did, state)
                    if npc_aud_codes:
                        # Recasting a slot replaces the character cleanly: NEVER secretly inherit an old built-in NPC's dry voice
                        # (e.g. male melon-seller voice) onto a new voiceless external character (e.g. GPT娘)!
                        # Only preserve the slot's built-in NPC dry audio when the LLM explicitly passes preserve_slot_audio=True.
                        keep_slot_npc_audio = bool(explicit_preserve_slot_audio) if explicit_preserve_slot_audio is not None else False
                        if keep_slot_npc_audio:
                            new_npc_cname = resolved_chars[0]["canonical_name"]
                            old_npc_names_set = {old_slot_role_name} - {""}
                            for aud_n in sh.get("ref_audios", []):
                                if str(aud_n.get("asset_code") or "").strip() in npc_aud_codes:
                                    prev_aud_nm = str(aud_n.get("canonical_name") or "").strip()
                                    if prev_aud_nm:
                                        old_npc_names_set.add(prev_aud_nm)
                                    aud_n["canonical_name"] = new_npc_cname
                            if sh.get("speakers") and old_npc_names_set:
                                sh["speakers"] = [
                                    new_npc_cname if str(sp_x).strip() in old_npc_names_set else sp_x
                                    for sp_x in sh["speakers"]
                                ]
                        else:
                            sh["ref_audios"] = [
                                a for a in sh.get("ref_audios", [])
                                if str(a.get("asset_code") or "").strip() not in npc_aud_codes
                            ]
                    spec.setdefault("slot_bindings", {})[slot_id] = [
                        {
                            "pack_id": c["pack_id"],
                            "name": c["canonical_name"],
                            "anchor": (spec.get("kept_slot_labels") or {}).get(slot_id) or (
                                next((fg.get("role_name") for fg in (spec.get("foreground_overlays") or []) if fg.get("slot_id") == slot_id), None)
                                or slot_id
                            ),
                            "features": c.get("appearance_features", ""),
                            "proportions": c.get("absolute_proportions", ""),
                        }
                        for c in resolved_chars
                    ]
                    if isinstance(sh.get("present_pack_ids"), list):
                        updated_pp = [p for p in sh["present_pack_ids"] if p not in old_pids]
                        for c in resolved_chars:
                            if c["pack_id"] not in updated_pp:
                                updated_pp.append(c["pack_id"])
                        sh["present_pack_ids"] = sorted(set(updated_pp))
                    shot_wants_aud = bool(
                        spec.get("audio_enabled")
                        or sh.get("generation_mode") == "多图配干声重拍"
                        or state.get("sound_mode") in ("用角色预装干声说新台词", "原生配音")
                    )
                    for c in resolved_chars:
                        if not any(r.get("pack_id") == c["pack_id"] for r in sh.get("ref_images", [])):
                            for v in _pick_views(c, max_views=1):
                                if _is_concrete_ref(v):
                                    sh.setdefault("ref_images", []).append({"pack_id": c["pack_id"], "owner_name": c["canonical_name"], **v})
                        if shot_wants_aud and not any(a.get("pack_id") == c["pack_id"] for a in sh.get("ref_audios", [])):
                            local_auds = [a for a in (c.get("preloaded_audio") or []) if _is_concrete_ref(a)]
                            if local_auds:
                                sh.setdefault("ref_audios", []).append(
                                    {"pack_id": c["pack_id"], "canonical_name": c["canonical_name"], **local_auds[0]}
                                )
            # Invalidate already-completed shots whose slot/cast/scene just changed!
            if sh.get("shot_state") == "generate":
                if sh.get("status") == "completed":
                    sh["status"] = "pending_repair"
                    sh["needs_regen"] = True
                    sh["stale_reason"] = f"槽位 {slot_id} 已更新（{mode}{('：' + label_names) if label_names else ''}），本镜需重拍对齐"
                _sync_shot_ref_index_block(sh, state)
        if touched == 0:
            raise ValueError(f"No shots matched slot_id: {slot_id}")

    else:
        raise ValueError(f"Unsupported patch stage: {stage}")

    if stage in {"script", "script_doc", "shot_refs", "qc_repair", "add_shots", "remove_shots", "shot_states", "append_segment"}:
        _refresh_shot_timing(state)

    if timeline_edit:
        _sync_shot_subtitles(state, {}, previous_windows=initial_windows)
    if retime:
        _sync_edited_durations(state, previous_windows, previous_subs)


# ---------------------------------------------------------------------------
# Host-Agnostic Structured ViewModel Builder (for Web GUI & future frontend-v1)
# ---------------------------------------------------------------------------

_SHOT_STATUS_LABELS = {
    "pending": "待拍摄",
    "running": "生成中",
    "completed": "已生成",
    "reused": "复用原片",
    "skipped": "已跳过",
    "pending_repair": "待返修",
    "failed": "生成失败",
    "halted": "已中止",
}

_GEN_MODE_LABELS = {
    "原片视觉换角": "原片换角",
    "多图配干声重拍": "角色配音重拍",
    "定妆图生视频": "参考图生片",
    "文生视频": "文本直出",
    "多图生视频": "参考图生片",
    "直接复用原片（0 成本）": "复用原片",
}


def _clean_short_title(title: str) -> str:
    s = re.sub(r"（[^）]*）", "", str(title or ""))
    s = re.sub(r"\([^)]*\)", "", s)
    s = re.sub(r"[（(].*$", "", s).strip()
    return s or str(title or "")


def _clean_human_sentence(raw: str) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    s = re.sub(r"\[参考视频\d+\]", "原片", s)
    s = re.sub(r"\[参考图\d+\]（[^）]*）", "", s)
    s = re.sub(r"\[参考图\d+\]", "", s)
    s = re.sub(r"\[参考音频\d+\]（[^）]*）", "", s)
    s = re.sub(r"\[参考音频\d+\]", "", s)
    s = re.sub(r"\[待[^\]]+\][^\n]*", "", s)
    s = re.sub(r"严禁生成[^。\n]*。?", "", s)
    s = re.sub(r"保持无字幕[^。\n]*。?", "", s)
    s = re.sub(r"无字幕无水印。?", "", s)
    s = re.sub(r"画风锁定：[^。\n]*。?", "", s)
    s = re.sub(r"（规避三模态画面冲突）", "", s)
    s = re.sub(r"^[，。；：、\s]+|[，。；：、\s]+$", "", s)
    return re.sub(r"\n{2,}", "\n", s).strip()


def _parse_prompt_sections(prompt: str) -> tuple[str, dict[str, str]]:
    text = str(prompt or "").strip()
    if not text:
        return "", {}
    parts = re.split(r"\n?【([^】]+)】\n?", text)
    intro = (parts[0] or "").strip()
    sections: dict[str, str] = {}
    for i in range(1, len(parts) - 1, 2):
        k = parts[i].strip()
        v = (parts[i + 1] or "").strip()
        if k and v:
            sections[k] = v
    return intro, sections


def _active_take(shot: dict[str, Any]) -> dict[str, Any]:
    takes = shot.get("takes") or []
    index = shot.get("active_take_index", len(takes) - 1)
    return takes[index] if isinstance(index, int) and 0 <= index < len(takes) else {}


def _l0_tech_summary(shot: dict[str, Any]) -> dict[str, Any] | None:
    """Expose only bounded technical observations from the selected Take."""
    take = _active_take(shot)
    raw = take.get("l0_tech_audit") if isinstance(take, dict) else None
    if not isinstance(raw, dict):
        return None
    ok = raw.get("tech_ok")
    fields_valid = all(isinstance(raw.get(key), list)
                       and all(isinstance(value, str) for value in raw[key][:16])
                       for key in ("tech_blockers", "tech_warnings"))
    if not fields_valid or (ok is True and raw.get("tech_blockers")):
        ok = None
    def messages(key: str) -> list[str]:
        values = raw.get(key)
        return [v[:280] for v in values[:16] if isinstance(v, str)] if isinstance(values, list) else []
    return {"tech_ok": ok if type(ok) is bool else None,
            "semantic_reviewed": False,
            "tech_blockers": messages("tech_blockers"),
            "tech_warnings": messages("tech_warnings")}


def audit_ref_sources(shots: list[dict[str, Any]]) -> list[tuple[str, str]]:
    sources = {}
    for shot in shots:
        refs = _active_take(shot).get("ref_images", shot.get("ref_images") or [])
        for ref in refs:
            local = ref.get("local_path")
            remote = ref.get("uploaded_url") or ref.get("cloud_asset_id") or ""
            if local and Path(local).is_file():
                source = str(Path(local).resolve())
            elif remote.startswith("https://"):
                source = remote
            else:
                continue
            sources.setdefault(source, ref.get("owner_name") or ref.get("role_tag") or "参考图")
    return [(label, source) for source, label in sources.items()]


def _active_shot_qc(shot: dict[str, Any], state: dict[str, Any]) -> dict[str, Any] | None:
    saved = _active_take(shot).get("qc_report")
    if saved:
        return saved
    path = shot.get("generated_local_path") or shot.get("source_clip_local")
    if path:
        path = str(Path(path).resolve())
        for report in reversed(state.get("qc_reports") or []):
            if report.get("shot_id") == shot["shot_id"] and report.get("video_path") == path:
                return report
    # Old single-version runs may have only the compact shot-level summary.
    cached = shot.get("latest_qc_report")
    if cached and ((path and cached.get("video_path") == path) or (not cached.get("video_path") and not shot.get("takes"))):
        return cached
    return None


def _build_readable_shot(sh: dict[str, Any], state: dict[str, Any] | None = None, idx_1based: int = 1) -> dict[str, Any]:
    state = state or {}
    intro, sections = _parse_prompt_sections(sh.get("prompt") or "")
    visual = str(sh.get("visual_summary") or "").strip()
    inline_dialogue = ""

    if sh.get("shot_state") == "reuse_clean":
        visual = "保留原片本镜画面，不重新生成。"
    elif sh.get("shot_state") == "skip":
        visual = "已跳过本镜，不计入成片。"
    elif not visual:
        for k in (
            "动作与运镜",
            "本镜剧情与台词演绎",
            "本镜动作与连续性",
            "本幕分镜表演",
            "镜头运动与演绎",
            "反差剧情与动作演动",
            "视觉动作",
            "画面表演",
            "剧情推进",
        ):
            if k in sections:
                block = sections[k]
                dm = re.search(r"(?:^|\n)本镜台词与表演指令[：:]\s*([^\n]+)", block)
                if dm:
                    inline_dialogue = _clean_human_sentence(dm.group(1))
                    block = re.sub(r"(?:^|\n)本镜台词与表演指令[：:]\s*[^\n]+", "", block).strip()
                block = re.sub(r"（[^（）]{18,}）", "", block)
                visual = _clean_human_sentence(block)
                if visual:
                    break
        if not visual:
            cleaned_intro = re.sub(r"^对\[参考视频\d+\]进行人物视觉替换[：:]?", "", intro)
            cleaned_intro = re.sub(r"^基于多图与角色预装干声重拍[^。\n]*。?", "", cleaned_intro)
            cleaned_intro = re.sub(r"^严格参考[^。\n]*。", "", cleaned_intro)
            visual = _clean_human_sentence(cleaned_intro) or f"围绕「{sh.get('title') or f'第 {idx_1based} 镜'}」进行画面演绎。"

    dialogue = str(sh.get("dialogue_text") or "").strip()
    subtitle_text = "\n".join(str(x["text"]).strip() for x in (state.get("subtitles") or [])
                              if x.get("shot_id") == sh.get("shot_id") and x.get("text"))
    if not dialogue:
        if inline_dialogue:
            dialogue = inline_dialogue
        elif sections.get("动态回填剧本与台词"):
            dialogue = _clean_human_sentence(sections["动态回填剧本与台词"])
        elif subtitle_text:
            dialogue = subtitle_text
        elif sections.get("台词与情绪"):
            dialogue = _clean_human_sentence(sections["台词与情绪"])
        elif sections.get("台词"):
            dialogue = _clean_human_sentence(sections["台词"])

    def _is_actor(name: str) -> bool:
        s = str(name or "").strip()
        if not s or len(s) > 14:
            return False
        if re.match(r"^(第\d+幕|shot_)", s):
            return False
        if re.search(r"(底图|空镜|干净图|背景|场景|参考图|首帧|定妆图|干声)", s):
            return False
        return True

    actors: list[str] = []
    seen_a: set[str] = set()
    selected_refs = _active_take(sh).get("ref_images", sh.get("ref_images") or [])
    for ref in selected_refs:
        if ref.get("pack_id"):
            nm = _clean_short_title(ref.get("owner_name") or "").strip()
            if _is_actor(nm) and nm not in seen_a:
                actors.append(nm)
                seen_a.add(nm)
    if not actors and not selected_refs and "ref_images" not in _active_take(sh):
        spec = sh.get('shot_spec') or {}
        cast = ([char for group in spec['slot_bindings'].values() for char in group]
                if 'slot_bindings' in spec else state.get('bound_characters') or [])
        for bc in cast:
            nm = _clean_short_title(bc.get("canonical_name") or "").strip()
            if _is_actor(nm) and nm not in seen_a:
                actors.append(nm)
                seen_a.add(nm)

    takes = list(sh.get("takes") or [])
    if not takes and (sh.get("generated_local_path") or sh.get("result_url")):
        takes = [
            {
                "take_id": f"{sh['shot_id']}_v1",
                "version": 1,
                "local_path": sh.get("generated_local_path"),
                "result_url": sh.get("result_url"),
                "model": sh.get("model_used"),
                "route_used": sh.get("route_used"),
                "duration_actual_sec": sh.get("duration_actual_sec"),
                "created_at": state.get("updated_at"),
            }
        ]
    active_take_index = sh.get("active_take_index")
    if active_take_index is None and takes:
        active_take_index = len(takes) - 1

    qc_rep = _active_shot_qc(sh, state)
    return {
        "shot_id": sh["shot_id"],
        "index": idx_1based,
        "title": sh.get("title") or f"第 {idx_1based:02d} 镜",
        "segment_label": sh.get("segment_label") or "",
        "duration_sec": float(sh.get("duration_sec") or 0),
        "duration_actual_sec": sh.get("duration_actual_sec"),
        "l0_tech_audit": _l0_tech_summary(sh),
        "shot_state": sh.get("shot_state", "generate"),
        "status": sh.get("status", "pending"),
        "status_label": _SHOT_STATUS_LABELS.get(sh.get("status", "pending"), sh.get("status", "pending")),
        "generation_mode": sh.get("generation_mode") or "",
        "mode_label": _GEN_MODE_LABELS.get(sh.get("generation_mode") or "", sh.get("generation_mode") or "AI 生成"),
        "is_hero_smoke_shot": bool(sh.get("is_hero_smoke_shot")),
        "can_reuse": bool(sh.get("source_clip_local") or sh.get("source_clip_asset_id")),
        "visual": visual,
        "dialogue": dialogue,
        "speakers": list(sh.get("speakers") or []),
        "actors": actors[:4],
        "depends_on_design_ids": list(_collect_shot_design_deps(sh, state)),
        "ref_images_count": sum(1 for r in (sh.get("ref_images") or []) if r.get("local_path") or r.get("uploaded_url") or r.get("stage_ref")),
        "has_audio": bool((sh.get("adapter_routes") or {}).get("primary", {}).get("params", {}).get("sound")),
        "generated_local_path": sh.get("generated_local_path"),
        "result_url": sh.get("result_url"),
        "source_clip_local": sh.get("source_clip_local"),
        "model_used": sh.get("model_used"),
        "route_used": sh.get("route_used"),
        "active_task_id": sh.get("active_task_id"),
        "submission_pending": bool(sh.get("active_idempotency_key")),
        "repair_note": sh.get("repair_note") or "",
        "prompt": sh.get("prompt") or "",
        "takes": takes,
        "active_take_index": active_take_index,
        "latest_qc_report": {
            "report_id": qc_rep.get("report_id"),
            "verdict": qc_rep.get("verdict"),
            "summary": qc_rep.get("summary"),
            "engine": qc_rep.get("engine"),
            "issues": qc_rep.get("issues") or [],
            "audio_and_lipsync": qc_rep.get("audio_and_lipsync") or {},
            "repair_suggestion": qc_rep.get("repair_suggestion") or "",
            "tech_checks": qc_rep.get("tech_checks") or {},
        }
        if isinstance(qc_rep, dict)
        else None,
    }


def build_ui_view(state: dict[str, Any], available=None) -> dict[str, Any]:
    """Build host-agnostic structured ViewModel for Studio UI (and future frontend-v1 React integration)."""
    if available is None:available=lambda value:bool(value and Path(str(value)).is_file())
    shots = state.get("video_shots") or []
    readable_shots = [_build_readable_shot(sh, state, idx) for idx, sh in enumerate(shots, start=1)]
    active_dur = round(sum(s["duration_sec"] for s in readable_shots if s["shot_state"] != "skip"), 1)

    artifacts: list[dict[str, Any]] = []

    # 1. Locked character sheets (both local files and verified HTTPS official turnaround sheets)
    for bc in state.get("bound_characters") or []:
        lp = bc.get("selected_view_local")
        vurl = bc.get("selected_view_url")
        has_lp = available(lp)
        if has_lp or vurl:
            short_c = _clean_short_title(bc.get("canonical_name") or bc.get("pack_id") or "角色")
            artifacts.append(
                {
                    "id": f"char:{bc.get('pack_id')}",
                    "folder": "characters",
                    "folder_label": "角色设定",
                    "kind": "image",
                    "label": short_c,
                    "sub": bc.get("selected_view_style_hint") or bc.get("selected_view_role_tag") or "单图锁定",
                    "local_path": lp if has_lp else None,
                    "url": vurl,
                    "status": "locked",
                    "pack_id": bc.get("pack_id"),
                    "view_id": bc.get("selected_view_id"),
                    "available_views": bc.get("available_views") or [],
                }
            )

    # 2. Style frames extracted from source/reference clips
    for sf in state.get("style_frames") or []:
        lp = sf.get("local_path")
        if available(lp):
            sf_id = sf.get("frame_id") or sf.get("research_image_id") or Path(str(lp)).stem
            is_rimg = sf.get("kind") == "research_image"
            artifacts.append(
                {
                    "id": f"research_img:{sf.get('research_image_id')}" if is_rimg and sf.get("research_image_id") else f"frame:{sf_id}",
                    "folder": "refs",
                    "folder_label": "参考图与抽帧",
                    "kind": "image",
                    "label": sf.get("label") or sf.get("owner_name") or sf_id,
                    "sub": "外部参考图" if is_rimg else f"视频抽帧 · {sf.get('timestamp_sec', 0)}s",
                    "local_path": lp,
                    "url": None,
                    "status": "confirmed",
                    "ref_token": sf.get("ref_token") or f"frame:{sf_id}",
                }
            )

    # 3. Design / supplementary reference images (+ archived takes)
    for d in state.get("design_image_stage") or []:
        did = d.get("design_id")
        takes = list(d.get("takes") or [])
        active_idx = d.get("active_take_index")
        if active_idx is None and takes:
            active_idx = len(takes) - 1
        lp = d.get("local_path")
        url = d.get("result_url")
        # A failed or halted design may have no output yet, but still needs a retry gate.
        if did:
            src_refs: list[dict[str, Any]] = []
            for r in d.get("ref_images") or []:
                rlp = r.get("local_path") or r.get("preprocessed_local")
                rurl = r.get("uploaded_url") or r.get("preview_url") or (
                    r.get("cloud_asset_id") if str(r.get("cloud_asset_id") or "").startswith("https://") else None
                )
                has_rlp = bool(rlp and Path(str(rlp)).exists())
                if has_rlp or rurl:
                    src_refs.append(
                        {
                            "label": r.get("owner_name") or r.get("role_tag") or "参考图",
                            "role_tag": r.get("role_tag") or "",
                            "local_path": str(rlp) if has_rlp else None,
                            "url": rurl,
                        }
                    )
            artifacts.append(
                {
                    "id": f"design:{did}",
                    "target_id": did,
                    "folder": "refs",
                    "folder_label": "参考图与抽帧",
                    "kind": "image",
                    "label": d.get("title") or did,
                    "sub": d.get("role_tag") or "补充参考图",
                    "local_path": lp if available(lp) else None,
                    "url": url,
                    "status": d.get("status", "pending"),
                    "active_task_id": d.get("active_task_id"),
                    "optional": bool(d.get("optional")),
                    "enabled": bool(d.get("enabled", True)),
                    "prompt": d.get("prompt") or "",
                    "repair_note": d.get("repair_note") or "",
                    "bind_to_shots": d.get("bind_to_shots") or ([d["shot_id"]] if d.get("shot_id") else []),
                    "source_refs": src_refs,
                    "takes": takes,
                    "active_take_index": active_idx,
                }
            )
        for ti, tk in enumerate(takes):
            if active_idx is not None and ti == active_idx:
                continue
            artifacts.append(
                {
                    "id": f"take:{did}:{tk.get('take_id', ti)}",
                    "target_id": did,
                    "target_kind": "design",
                    "take_index": ti,
                    "folder": "archive",
                    "folder_label": "历史旧版",
                    "kind": "image",
                    "label": f"{d.get('title') or did} · v{tk.get('version', ti + 1)}",
                    "sub": f"历史版本 · {tk.get('model') or ''}".strip(" ·"),
                    "local_path": tk.get("local_path"),
                    "url": tk.get("result_url"),
                    "status": "archived",
                    "take_history": {key: tk[key] for key in ('model', 'prompt', 'submitted_prompt', 'input_history_status') if key in tk},
                }
            )

    # 4. Generated video shots (+ archived takes)
    for rs in readable_shots:
        if rs["generated_local_path"] or rs["result_url"]:
            artifacts.append(
                {
                    "id": f"shot:{rs['shot_id']}",
                    "target_id": rs["shot_id"],
                    "folder": "shots",
                    "folder_label": "分镜视频",
                    "kind": "video",
                    "label": f"第{rs['index']:02d}镜 · {rs['title']}",
                    "sub": f"{rs['duration_actual_sec'] or rs['duration_sec']}s"
                    + (f" · {rs['model_used']}" if rs.get("model_used") else ""),
                    "local_path": rs["generated_local_path"],
                    "url": rs["result_url"],
                    "status": rs["status"],
                    "prompt": _active_take(rs).get("prompt", rs["prompt"]),
                    "visual": rs["visual"],
                    "dialogue": rs["dialogue"],
                    "takes": rs["takes"],
                    "active_take_index": rs["active_take_index"],
                    "qc_verdict": (rs.get("latest_qc_report") or {}).get("verdict"),
                    "qc_report": rs.get("latest_qc_report"),
                    "l0_tech_audit": rs.get("l0_tech_audit"),
                }
            )
        for ti, tk in enumerate(rs["takes"]):
            if rs["active_take_index"] is not None and ti == rs["active_take_index"]:
                continue
            artifacts.append(
                {
                    "id": f"take:{rs['shot_id']}:{tk.get('take_id', ti)}",
                    "target_id": rs["shot_id"],
                    "target_kind": "shot",
                    "take_index": ti,
                    "folder": "archive",
                    "folder_label": "历史旧版",
                    "kind": "video",
                    "label": f"第{rs['index']:02d}镜 · v{tk.get('version', ti + 1)}",
                    "sub": f"历史版本 · {tk.get('model') or ''}".strip(" ·"),
                    "local_path": tk.get("local_path"),
                    "url": tk.get("result_url"),
                    "status": "archived",
                    "take_history": {key: tk[key] for key in ('model', 'prompt', 'submitted_prompt', 'input_history_status') if key in tk},
                }
            )

    # 5. QC sheets
    for qi, q in enumerate(state.get("qc_sheets") or [], start=1):
        sp = q.get("sheet_path")
        if available(sp):
            artifacts.append(
                {
                    "id": f"qc:{qi}",
                    "folder": "qc",
                    "folder_label": "验收记录",
                    "kind": "image",
                    "label": f"视觉对比图 #{qi}",
                    "sub": " / ".join((q.get("rows") or [])[:3]),
                    "local_path": sp,
                    "url": None,
                    "status": "confirmed",
                }
            )

    # 6. Post outputs
    for pi_idx, po in enumerate(state.get("post_outputs") or [], start=1):
        ov = po.get("output_video")
        if available(ov):
            artifacts.append(
                {
                    "id": f"post:{pi_idx}",
                    "folder": "outputs",
                    "folder_label": "成片交付",
                    "kind": "video",
                    "label": f"成片 v{pi_idx} · {po.get('preset_name') or po.get('preset_id') or ''}".strip(" ·"),
                    "sub": f"{po.get('width', '')}×{po.get('height', '')} · {po.get('duration_sec', '')}s",
                    "local_path": ov,
                    "url": None,
                    "status": "completed",
                    "contact_sheet": po.get("contact_sheet"),
                    "source_type": po.get("source_type", "preset"),
                    "script_path": po.get("script_path"),
                }
            )

    # 7. Custom edit script artifacts (audio/image/intermediate video)
    for ai_idx, ca in enumerate(state.get("custom_edit_artifacts") or [], start=1):
        lp = ca.get("local_path")
        if available(lp):
            kind = ca.get("kind") or "video"
            sub_parts = []
            if ca.get("width") and ca.get("height"):
                sub_parts.append(f"{ca['width']}×{ca['height']}")
            if ca.get("duration_sec"):
                sub_parts.append(f"{ca['duration_sec']}s")
            artifacts.append(
                {
                    "id": f"edit_art:{ca.get('artifact_id') or ai_idx}",
                    "folder": "outputs",
                    "folder_label": "成片交付",
                    "kind": kind,
                    "label": f"脚本产出 · {ca.get('title') or ai_idx}",
                    "sub": " · ".join(sub_parts) or "自定义脚本产出",
                    "local_path": lp,
                    "url": None,
                    "status": "completed",
                    "contact_sheet": ca.get("contact_sheet"),
                    "source_type": "custom_script",
                    "script_path": ca.get("script_path"),
                }
            )

    return {
        "run_id": state["run_id"],
        "script_doc": state.get("script_doc") or build_default_script_doc(state),
        "plan_version": int(state.get("plan_version") or 1),
        "conversation_id": state.get("conversation_id"),
        "updream_project_id": state.get("updream_project_id"),
        "updream_project_url": state.get("updream_project_url"),
        "updream_project_name": state.get("updream_project_name"),
        "phase": state.get("phase", "PLAN"),
        "overview": {
            "title": state.get("blueprint_title") or "视频创作方案",
            "topic": (state.get("topic") or "").strip(),
            "aspect_ratio": state.get("aspect_ratio", "16:9"),
            "resolution": state.get("resolution", DEFAULT_VIDEO_RESOLUTION),
            "sound_mode": state.get("sound_mode", ""),
            "world_anchor": state.get("world_anchor"),
            "segments": state.get("segments") or [],
            "total_shots": len(readable_shots),
            "active_duration_sec": active_dur,
            "summary": state.get("summary") or {},
            "editing_preset_id": state.get("editing_preset_id") or "edit_mv_beat_sync",
            "recommended_editing_presets": state.get("recommended_editing_presets") or [],
            "hook_title": state.get("hook_title") or "",
        },
        "bound_characters": [
            {
                "pack_id": bc.get("pack_id"),
                "canonical_name": _clean_short_title(bc.get("canonical_name") or bc.get("pack_id") or ""),
                "visual_domain": bc.get("visual_domain") or "",
                "selected_view_id": bc.get("selected_view_id"),
                "selected_view_local": bc.get("selected_view_local"),
                "selected_view_url": bc.get("selected_view_url"),
                "selected_view_style_hint": bc.get("selected_view_style_hint") or bc.get("selected_view_role_tag") or "主设定",
                "selected_view_desc": bc.get("selected_view_desc") or "",
                "available_views": bc.get("available_views") or [],
            }
            for bc in (state.get("bound_characters") or [])
        ],
        "readable_shots": readable_shots,
        "storyboard_history": deepcopy(state.get("storyboard_history")),
        "artifacts": artifacts,
        "budget": estimate_plan_credits(state),
        "generation_auth": state.get("generation_auth"),
        "qc_reports": (state.get("qc_reports") or [])[-20:],
        "post_outputs": state.get("post_outputs") or [],
        "updated_at": state.get("updated_at"),
    }

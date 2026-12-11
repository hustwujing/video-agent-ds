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
import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .loader import (
    ASPECT_RATIO_MAP,
    OWNER_ID,
    RUNS_ROOT,
    expand_character_pack,
    load_adapter_policy,
    load_all_blueprints,
    load_all_characters,
    load_blueprint,
    load_json,
    load_shared_assets,
)
from .uploads import get_upload, resolve_user_character_spec

DEFAULT_VIDEO_RESOLUTION = "720p"

VALID_PHASES = ("PLAN", "SMOKE", "BATCH", "POST")
VALID_SHOT_STATES = ("generate", "reuse_clean", "skip")


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _calc_duration(duration_sec: float, duration_mode: str, low_credit: bool = False) -> int:
    if duration_mode == "auto_minus_one":
        if low_credit:
            return max(4, min(30, int(round(duration_sec))))
        return -1
    if duration_mode == "round_clamp_2_30":
        return max(2, min(30, int(round(duration_sec))))
    if duration_mode == "round_clamp_3_10":
        return max(3, min(10, int(round(duration_sec))))
    if duration_mode == "round_clamp_4_15":
        return max(4, min(15, int(round(duration_sec))))
    if duration_mode == "round_clamp_4_30":
        return max(4, min(30, int(round(duration_sec))))
    if duration_mode == "round_clamp_5_15":
        return max(5, min(15, int(round(duration_sec))))
    if duration_mode == "round_clamp_4_10":
        return max(4, min(10, int(round(duration_sec))))
    return max(4, int(round(duration_sec)))


# Distinct alternate style / outfit / form triggers that ONLY activate when explicitly named in a slot spec
VARIANT_TRIGGER_KEYWORDS = (
    "二维",
    "绘本风",
    "2d",
    "扁平",
    "三维",
    "3d",
    "写实",
    "真人",
    "短裙",
    "高靴",
    "御姐",
    "q版",
    "q 版",
    "小肥鱼",
    "盲盒",
    "水手服",
)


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
            hit_kws = [kw for kw in VARIANT_TRIGGER_KEYWORDS if kw in spec_low]
            if hit_kws:
                prim_hay = " ".join(
                    [
                        str((primary or {}).get("view_id") or ""),
                        str((primary or {}).get("path") or ""),
                        str((primary or {}).get("style_hint") or ""),
                        str((primary or {}).get("desc") or ""),
                    ]
                ).lower()
                best_v: dict[str, Any] | None = None
                best_score = 0
                for v in all_views:
                    if primary and v.get("path") == primary.get("path"):
                        continue
                    v_hay = " ".join(
                        [
                            str(v.get("view_id") or ""),
                            str(v.get("path") or ""),
                            str(v.get("style_hint") or ""),
                            str(v.get("desc") or ""),
                        ]
                    ).lower()
                    score = sum(2 if kw not in prim_hay else 1 for kw in hit_kws if kw in v_hay)
                    if "style_2d" in str(v.get("path") or "").lower() and any(k in hit_kws for k in ("二维", "2d", "绘本风", "扁平")):
                        score += 3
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
    """Return reference view(s) for a character.

    Invariant: every library character pack strictly returns ONLY its 1 run-locked view across ALL shots
    so conflicting art styles/outfits/forms from the same pack are NEVER mixed into one generation call
    and NEVER drift between shots (e.g. shot_01 three_view vs shot_04 face_closeup).
    """
    _ = rec_tags  # Kept for signature compatibility; blueprint angle tags must NOT override character style lock
    views = char.get("views") or char.get("all_views") or []
    if not views:
        return []
    # Allow explicit multi-image user upload slots ONLY when the user themselves attached multiple images in one slot
    if char.get("schema_version") == "template.character/user-upload" and len(views) > 1 and max_views > 1:
        return list(views[:max_views])
    locked = _ensure_locked_view(char)
    return [locked] if locked else [views[0]]


def _bound_char_summary(c: dict[str, Any]) -> dict[str, Any]:
    locked = _ensure_locked_view(c)
    ready_auds = sum(1 for a in c.get("preloaded_audio", []) if a.get("local_path") or a.get("uploaded_url"))
    all_views = c.get("all_views") or c.get("views", [])
    return {
        "pack_id": c["pack_id"],
        "canonical_name": c["canonical_name"],
        "visual_domain": c["visual_domain"],
        "has_local_media": c.get("has_local_media", False),
        "has_cloud_media": c.get("has_cloud_media", False),
        "has_ready_media": c.get("has_ready_media", c.get("has_local_media", False)),
        "preloaded_audio_count": ready_auds,
        "selected_variant_id": c.get("active_variant_id") or (locked.get("variant_id") if locked else "default"),
        "selected_variant_label": c.get("active_variant_label") or (locked.get("variant_label") if locked else None),
        "selected_view_id": locked.get("view_id") if locked else None,
        "selected_view_role_tag": locked.get("role_tag") if locked else None,
        "selected_view_style_hint": locked.get("style_hint") if locked else None,
        "selected_view_path": locked.get("path") if locked else None,
        "selected_view_local": locked.get("local_path") if locked else None,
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
    swap_with_audio = gen_mode == "原片视觉换角" and sound_mode == "用角色预装干声说新台词"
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
        if swap_with_audio and rc["model"] == "wan-3.0":
            params["generate_type"] = "ref2v"
            params["sound"] = True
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
            f"仅让原场景光影与地面阴影自然映射在角色身上，制造高反差破次元喜剧感（底图基准：{base_desc}）"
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
        label = r.get("label") or f"{r.get('owner_name', r.get('pack_id', '素材'))}·{r.get('role_tag', '参考图')}"
        desc = r.get("desc", "")
        parts.append(f"[参考图{i}]（{label}{('：' + desc) if desc else ''}）")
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
_BINDING_HEADER = re.compile(
    r"(?m)^【当前实绑参考索引】(?:\n- 参考(?:视频|图|音频)（按提交顺序严格对应）：[^\n]*)*\n?"
)


def _align_named_image_tags(body: str, refs: list[dict[str, Any]]) -> str:
    """Resolve explicit owner annotations in director text against the actual image list."""
    names: dict[str, list[int]] = {}
    for index, ref in enumerate(refs, 1):
        for name in {ref.get("owner_name"), ref.get("label")} - {None, ""}:
            names.setdefault(name, []).append(index)

    mapping: dict[int, int] = {}
    for tag, name in re.findall(r"\[参考图(\d+)\]\s*[（(]([^，,·：:）)\n]+)", body):
        targets = names.get(name.strip(), [])
        if len(targets) == 1:
            old = int(tag)
            if old in mapping and mapping[old] != targets[0]:
                raise ValueError(f"[参考图{old}] 同时指向两个素材，请按本镜绑定修正提示词")
            mapping[old] = targets[0]
    if all(old == new for old, new in mapping.items()):
        return body

    # A complete cast list often leaves just the stage unnamed. Only infer that
    # last index when the remaining assignment is unique.
    mentioned = {int(tag) for tag in _IMAGE_TAG.findall(body)}
    remaining = mentioned - mapping.keys()
    available = set(range(1, len(refs) + 1)) - set(mapping.values())
    if len(mapping) == len(set(mapping.values())) and len(remaining) == len(available) == 1:
        mapping[remaining.pop()] = available.pop()
    elif remaining.intersection(mapping.values()):
        raise ValueError("提示词中未标明名称的参考图与已点名的素材编号冲突，请补充素材名称")
    return _IMAGE_TAG.sub(lambda m: f"[参考图{mapping.get(int(m[1]), int(m[1]))}]", body)


def _sync_shot_ref_index_block(shot: dict[str, Any]) -> None:
    """Keep a clean, exact 1-based [参考视频1] / [参考图1..N] / [参考音频1..N] binding header synced on shot['prompt']."""
    has_clip = bool(shot.get("source_clip_local") or shot.get("source_clip_asset_id") or shot.get("uploaded_clip_url"))
    refs = [r for r in shot.get("ref_images", []) if _is_concrete_ref(r)]
    auds = [a for a in shot.get("ref_audios", []) if _is_concrete_ref(a) and not a.get("inactive_for_shot")]
    p = shot.get("prompt") or ""
    p = _align_named_image_tags(_BINDING_HEADER.sub("", p).strip(), refs)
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


def _collect_shot_design_deps(shot: dict[str, Any]) -> list[str]:
    deps: list[str] = []
    seen: set[str] = set()
    for d in [shot.get("depends_on_design_id"), *(shot.get("depends_on_design_ids") or [])]:
        if isinstance(d, str) and d and d not in seen:
            deps.append(d)
            seen.add(d)
    for r in shot.get("ref_images", []):
        sr = r.get("stage_ref")
        if isinstance(sr, str) and sr.startswith("design:"):
            did = sr.removeprefix("design:")
            if did and did not in seen:
                deps.append(did)
                seen.add(did)
    return deps


def _set_shot_design_deps(shot: dict[str, Any], deps: list[str]) -> None:
    uniq = list(dict.fromkeys(d for d in deps if d))
    shot["depends_on_design_ids"] = uniq
    shot["depends_on_design_id"] = uniq[0] if uniq else None


def estimate_plan_credits(state: dict[str, Any], policy: dict[str, Any] | None = None) -> dict[str, Any]:
    policy = policy or load_adapter_policy()
    ce = policy.get("credit_estimates", {})
    img_cost = int(ce.get("image_per_task", 25))
    vid_per_sec = ce.get("video_per_sec_by_resolution", {"480p": 75, "720p": 140, "1080p": 240})
    rate = int(vid_per_sec.get(state.get("resolution", "480p"), 75))

    design_tasks = [d for d in state.get("design_image_stage", []) if not d.get("optional") or d.get("enabled", True)]
    design_pending = [d for d in design_tasks if d.get("status") != "completed"]
    design_est = len(design_pending) * img_cost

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
        "resolution": state.get("resolution", "480p"),
        "rate_per_video_sec": rate,
        "design_image_pending": len(design_pending),
        "design_image_credits": design_est,
        "smoke_shot_id": smoke_shot["shot_id"] if smoke_shot else None,
        "smoke_test_credits": smoke_est,
        "pending_generate_shots": len(pending_gen),
        "full_video_credits": full_video_est,
        "total_estimated_credits": total_est,
        "saved_zero_cost_credits": saved_by_zero_cost,
        "spent_credits": int(state.get("credits_spent", 0)),
        "spent_credits_basis": "local_estimate",
        "budget_cap": int(state.get("budget_cap", ce.get("default_experiment_budget_cap", 5000))),
        "exceeds_budget_cap": (int(state.get("credits_spent", 0)) + total_est) > int(
            state.get("budget_cap", ce.get("default_experiment_budget_cap", 5000))
        ),
    }


def _recompute_summary(state: dict[str, Any]) -> dict[str, Any]:
    shots = state.get("video_shots", [])
    gen_cnt = sum(1 for s in shots if s["shot_state"] == "generate")
    reuse_cnt = sum(1 for s in shots if s["shot_state"] == "reuse_clean")
    skip_cnt = sum(1 for s in shots if s["shot_state"] == "skip")
    done_cnt = sum(1 for s in shots if s["shot_state"] == "generate" and s.get("status") == "completed")
    smoke_id = next((s["shot_id"] for s in shots if s.get("is_hero_smoke_shot") and s["shot_state"] == "generate"), None)
    if smoke_id is None:
        smoke_id = next((s["shot_id"] for s in shots if s["shot_state"] == "generate"), None)
    active_ms = sum(int(round(float(s["duration_sec"]) * 1000)) for s in shots if s["shot_state"] != "skip")
    state["summary"] = {
        "total_shots": len(shots),
        "generate_shots": gen_cnt,
        "completed_generate_shots": done_cnt,
        "reuse_clean_shots": reuse_cnt,
        "skip_shots": skip_cnt,
        "design_image_tasks": len(state.get("design_image_stage", [])),
        "has_script_stage": state.get("script_stage") is not None,
        "script_filled": bool(state.get("script_output")),
        "hero_smoke_shot_id": smoke_id,
        "active_duration_ms": active_ms,
    }
    state["budget"] = estimate_plan_credits(state)
    state["updated_at"] = _now_iso()
    return state


def run_dir_of(run_id: str) -> Path:
    directory = RUNS_ROOT / run_id
    if OWNER_ID and (not re.fullmatch(r"run_[a-z0-9_]{1,72}", run_id)
                     or not directory.resolve().is_relative_to(RUNS_ROOT.resolve())):
        raise ValueError("Invalid workspace run")
    return directory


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
    tmp = rdir / f".run_state.{os.getpid()}.{threading.get_ident()}.tmp"
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, sp)
    return sp


def load_run_state(run_id: str) -> dict[str, Any]:
    sp = run_dir_of(run_id) / "run_state.json"
    if not sp.exists():
        raise FileNotFoundError(f"Run state not found: {run_id}")
    return load_json(sp)


def list_runs() -> list[dict[str, Any]]:
    if not RUNS_ROOT.exists():
        return []
    out: list[dict[str, Any]] = []
    for d in sorted(RUNS_ROOT.iterdir(), reverse=True):
        sp = d / "run_state.json"
        if sp.exists():
            try:
                st = load_json(sp)
                out.append(
                    {
                        "run_id": st["run_id"],
                        "blueprint_id": st["blueprint_id"],
                        "blueprint_title": st["blueprint_title"],
                        "template_category": st["template_category"],
                        "variant_id": st["variant_id"],
                        "phase": st.get("phase", "PLAN"),
                        "resolution": st.get("resolution", "480p"),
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
        out.append(cc)
    return out


def _resolve_slot_character_flexible(
    spec: Any,
    target_visual_domain: str | None = None,
    bridge_mode: str | None = None,
    has_style_override: bool = False,
) -> list[dict[str, Any]]:
    """Resolve user uploads, library pack_ids (with optional `#variant_id` / `#view_id` pin), Chinese aliases, or ad-hoc text characters."""
    user_char = resolve_user_character_spec(spec)
    if user_char is not None:
        return _attach_locked_views([user_char])

    explicit_view: str | None = None
    raw_text = ""
    if isinstance(spec, dict):
        raw_text = str(spec.get("pack_id") or spec.get("id") or spec.get("character") or spec.get("name") or "").strip()
        explicit_view = str(spec.get("variant") or spec.get("variant_id") or spec.get("view") or spec.get("view_id") or spec.get("view_path") or "").strip() or None
    else:
        raw_text = str(spec or "").strip()

    if not raw_text:
        return []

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

    # Try exact/substring alias match across all loaded characters
    s_low = lookup.lower()
    all_chars = load_all_characters()
    for cid, ch in all_chars.items():
        names = [cid, ch.get("canonical_name", ""), *ch.get("aliases", [])]
        if any(n and n.lower() == s_low for n in names):
            return _attach_locked_views(expand_character_pack(cid), **kw_args)

    # Prefer longest substring match (so "婚服东方淮竹" matches "东方淮竹" cleanly and pins wedding variant)
    best_cid: str | None = None
    best_len = 0
    for cid, ch in all_chars.items():
        names = [ch.get("canonical_name", ""), *ch.get("aliases", [])]
        for n in names:
            nl = n.lower().strip()
            if len(nl) >= 2 and (nl in s_low or s_low in nl):
                if len(nl) > best_len:
                    best_len = len(nl)
                    best_cid = cid
    if best_cid:
        return _attach_locked_views(expand_character_pack(best_cid), **kw_args)

    if lookup.startswith(("char_","squad_")):
        raise OperationError(Failure(
            "material_reference_unbound", "选中的角色素材没有绑定到当前任务", "material_access",
            "重新读取角色详情并核对精确素材版本",
        ))

    # Synthesize a clean ad-hoc text character pack so arbitrary user requests never crash!
    adhoc_id = f"adhoc_{uuid.uuid4().hex[:8]}"
    return [
        {
            "schema_version": "template.character/adhoc",
            "pack_id": adhoc_id,
            "entry_type": "单角色",
            "canonical_name": lookup[:32],
            "aliases": [lookup[:32]],
            "visual_domain": "混合风格",
            "safety_risk_tier": "low",
            "asset_readiness": "adhoc_text",
            "audio_readiness": "missing",
            "supports_dub_reshoot": False,
            "views": [],
            "appearance_features": lookup,
            "absolute_proportions": "自然合理的角色身形与头身比例，保持全片外观一致",
            "preloaded_audio": [],
            "persona_summary": f"自由设定角色：{lookup}",
            "has_local_media": False,
            "is_adhoc": True,
        }
    ]


def _resolve_blueprint_flexible(blueprint_id: str) -> dict[str, Any] | None:
    """Resolve blueprint by exact ID, directory name, or alias; return None to fall back to free_create."""
    if not blueprint_id or blueprint_id == "free_create":
        return None
    try:
        return load_blueprint(blueprint_id)
    except FileNotFoundError:
        pass
    q = blueprint_id.lower().strip()
    for bp in load_all_blueprints().values():
        cands = [bp["blueprint_id"], bp["dir_name"], bp["title"], *bp.get("aliases", [])]
        if any(c and (c.lower() == q or (len(q) >= 2 and q in c.lower())) for c in cands):
            return bp
    if q.startswith("bp_"):
        raise ValueError("找不到可用的所选创作方案，请更换方案或确认是否改为原创")
    return None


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
    _world_style_override: dict[str, Any] | None = None,
    _borrow_structure_only: bool = False,
    _locked_views_override: dict[str, str] | None = None,
    _persist: bool = True,
) -> dict[str, Any]:
    """Compile a clean, dynamic Stage-1 execution state (single blueprint, free_create, or multi-segment blend)."""
    slot_args = dict(slot_args or {})
    custom_ref_ids = [str(x).strip() for x in (custom_refs or []) if str(x).strip()]
    resolved_custom_uploads = [get_upload(uid) for uid in custom_ref_ids]
    policy = load_adapter_policy()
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
        )
        if eff_project_id:
            st_blend["updream_project_id"] = eff_project_id
        if eff_project_url:
            st_blend["updream_project_url"] = eff_project_url
        if eff_project_name:
            st_blend["updream_project_name"] = eff_project_name
        if eff_conv_id:
            st_blend["conversation_id"] = eff_conv_id
        if _persist and (eff_project_id or eff_project_url or eff_project_name or eff_conv_id):
            save_run_state(st_blend)
        return st_blend

    bp = _resolve_blueprint_flexible(blueprint_id)
    if bp is None:
        st_free = _init_free_create_plan(
            run_id=rid,
            topic=topic or (blueprint_id if blueprint_id and blueprint_id != "free_create" else "原创脑洞短片"),
            resolution=resolution,
            style_id=style_id or "style_anime_cel",
            editing_preset_id=editing_preset_id if editing_preset_id in shared["editing_presets"] else "edit_comic_drama_landscape",
            budget_cap=budget_cap,
            max_shots=max_shots or 3,
            hook_title=hook_title,
            policy=policy,
            shared=shared,
            custom_uploads=resolved_custom_uploads,
            slot_args=slot_args,
            aspect_ratio=norm_ar_override or "16:9",
            enable_audio=enable_audio,
            world_style_override=_world_style_override,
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
        if _persist:
            save_run_state(st_free)
        return st_free

    variants = bp["variants"]
    if variant_id and variant_id not in variants:
        raise ValueError("所选创作版本不存在，请选择现有版本")
    if not variant_id:
        variant_id = next(iter(variants.keys()))
    variant = variants[variant_id]
    timeline = bp["timeline"]
    tl_variant = timeline["variants"][variant["timeline_variant_key"]]
    tl_seq_map = {item["shot_id"]: item for item in tl_variant["video_sequence"]}
    slot_meta_map = {s["slot_id"]: s for s in bp.get("slots", [])}
    aspect_ratio_eff = norm_ar_override or ASPECT_RATIO_MAP.get(bp["default_aspect_ratio"], "16:9")
    sound_mode = variant.get("sound_mode_override", bp["sound_mode"])
    if enable_audio is True and sound_mode == "纯音乐后期贴回":
        sound_mode = "用角色预装干声说新台词"
    elif enable_audio is False and sound_mode == "用角色预装干声说新台词":
        sound_mode = "纯音乐后期贴回"
    override_style = shared["styles"].get(style_id) if style_id else None

    # Resolve editing preset gracefully (fallback to blueprint default if unknown)
    chosen_preset_id = editing_preset_id or timeline.get("default_editing_preset") or "edit_mv_beat_sync"
    if chosen_preset_id not in shared["editing_presets"]:
        chosen_preset_id = timeline.get("default_editing_preset") or "edit_mv_beat_sync"
    if chosen_preset_id not in shared["editing_presets"]:
        chosen_preset_id = next(iter(shared["editing_presets"].keys()))

    # Resolve slot characters WITHOUT polluting unreplaced slots with referenced_character_ids
    # Supports library pack_ids (with `#variant_id` pin), auto-matching 画风变体 to effective visual domain,
    # Chinese aliases, user uploads, and ad-hoc text characters
    target_vdom = (_world_style_override or {}).get("visual_domain") or bp.get("base_visual_style")
    bridge_mode = (_world_style_override or {}).get("bridge_mode") or bp.get("default_cross_style_bridge")
    slot_chars: dict[str, list[dict[str, Any]]] = {}
    explicit_slots: set[str] = set(slot_args.keys())
    for sid, spec in slot_args.items():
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
            slot_chars[sid] = _resolve_slot_character_flexible(
                slot["default_character_ref"],
                target_visual_domain=target_vdom,
                bridge_mode=bridge_mode,
                has_style_override=bool(override_style),
            )
    aspect_ratio = aspect_ratio_eff

    # Apply run-wide locked variant overrides (used by blended plans so every segment locks the EXACT same variant per character)
    if _locked_views_override:
        for clist in slot_chars.values():
            for c in clist:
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

    missing_gaps: list[str] = []
    for req_slot in bp.get("retrieval", {}).get("required_slots", []):
        if req_slot not in slot_chars:
            missing_gaps.append(f"缺少必填角色槽位 {req_slot}")

    def _record_missing(entry: dict[str, Any]) -> None:
        key = (entry.get("shot_id"), entry.get("asset_code"), entry.get("asset_type"), entry.get("name"))
        if not any((x.get("shot_id"), x.get("asset_code"), x.get("asset_type"), x.get("name")) == key for x in missing_assets):
            missing_assets.append(entry)

    # ----------------- CLASS 1: 纯视觉替换 -----------------
    if cat == "纯视觉替换":
        shots_map = {s["shot_id"]: s for s in bp["shots"]}
        shot_ids = list(variant["shot_ids"])
        if max_shots and max_shots > 0:
            # Always keep hero smoke shot when slicing for quick verification
            hero = variant.get("hero_smoke_shot_id")
            sliced = shot_ids[:max_shots]
            if hero and hero not in sliced and hero in shot_ids:
                sliced[-1] = hero
            shot_ids = sliced

        for sid in shot_ids:
            shot = shots_map[sid]
            tl_item = tl_seq_map.get(sid, {})
            trim_in = tl_item.get("source_trim_start_ms")
            trim_out = tl_item.get("source_trim_end_ms")
            eff_dur = (
                (float(trim_out) - float(trim_in)) / 1000.0
                if (trim_in is not None and trim_out is not None)
                else float(dur_overrides.get(sid, tl_dur_by_shot.get(sid, shot["duration_sec"])))
            )
            target_dur = round(eff_dur, 3)
            present = set(shot["present_slots"])
            active_slots = [(sl, slot_chars[sl]) for sl in sorted(slot_chars.keys()) if sl in present]

            if not active_slots and shot.get("zero_cost_reuse_when_unreplaced", True):
                video_shots.append(
                    {
                        "shot_id": sid,
                        "index": shot["index"],
                        "title": shot["title"],
                        "duration_sec": target_dur,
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
                        "prompt": "",
                        "reason": f"本镜出场槽位 {shot['present_slots']} 未命中替换槽位，自动 ✦0 复用母版干净切片",
                        "attempts": [],
                    }
                )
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

            prompt_ctx = {
                "原片参考视频": "[参考视频1]" if use_clip_mode else "全能参考分镜构图（无原片输入）",
                "角色参考图": "\n".join(ref_lines),
                "替换角色名与外貌特征": "；".join(char_feats),
                "角色身形比例": "；".join(char_props),
                "禁止替换对象清单": forbidden_list,
                "本镜动作与连续性要求": action_text,
                "跨画风融合要求": style_bridge_desc,
            }
            prompt = _render_template_strict(prompts_cfg["shot_video"]["template"], prompt_ctx)
            if sound_mode == "用角色预装干声说新台词":
                # Strip contradictory silent boilerplate when audio/dialogue is explicitly enabled
                prompt = re.sub(r"[，,；;。]?\s*无需生成背景音乐与对白[。.]?", "", prompt).strip()
                if aud_refs:
                    prompt += f"\n【角色原生配音绑定】\n角色说话音色严格对齐 {_format_ref_audio_binding(aud_refs)}，保持自然口型同步与清晰人声。"
            qc_tpl = (
                _render_template_strict(
                    prompts_cfg["shot_qc_repair"]["template"],
                    {**prompt_ctx, "目标台词或剧情": "[按抽帧质检问题填入定向返修项]"},
                )
                if "shot_qc_repair" in prompts_cfg
                else None
            )
            routes = _resolve_video_routes(policy, eff_gen_mode, effective_risk, target_dur, resolution, aspect_ratio, sound_mode, low_credit=low_credit)
            video_shots.append(
                {
                    "shot_id": sid,
                    "index": shot["index"],
                    "title": shot["title"],
                    "duration_sec": target_dur,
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
                        "trim_source_ms": [trim_in, trim_out] if (use_clip_mode and trim_in is not None and trim_out is not None) else None,
                        "min_ref_image_side_px": policy["preprocess_rules"]["min_ref_image_side_px"],
                    },
                    "source_clip_asset_id": shot.get("clean_clip_cloud_asset_id") if use_clip_mode else None,
                    "source_clip_local": shot.get("clean_clip_local") if use_clip_mode else None,
                    "ref_images": img_refs,
                    "ref_audios": aud_refs if sound_mode == "用角色预装干声说新台词" else [],
                    "prompt": prompt,
                    "qc_repair_prompt_template": qc_tpl,
                    "adapter_routes": routes,
                    "attempts": [],
                }
            )

    # ----------------- CLASS 2B: 带原片借壳改写 -----------------
    elif cat == "借壳改写" and bp["source_video_mode"] == "带原片切片":
        is_rewrite_variant = sound_mode == "用角色预装干声说新台词"
        orig_prop_name = slot_meta_map.get("Slot_Core_Prop", {}).get("default_original_prop_name", "原片核心道具")
        effective_topic = (topic or variant.get("default_original_prop_name") or orig_prop_name) if is_rewrite_variant else orig_prop_name
        kit = bp["reference_assets"].get("scene_and_prop_kit", [])
        kit_by_code = {x["asset_code"]: x for x in kit}
        scene_codes = variant.get("scene_kit_refs")
        scene_items = [x for x in kit if x["asset_type"] == "场景空镜底图"
                       and (scene_codes is None or x["asset_code"] in scene_codes)]
        concrete_scenes = [x for x in scene_items if _is_concrete_ref(x)]
        if not concrete_scenes and scene_items:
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
            hero = variant.get("hero_smoke_shot_id")
            sliced = shot_ids[:max_shots]
            if hero and hero not in sliced and hero in shot_ids:
                sliced[-1] = hero
            shot_ids = sliced

        if "script_rewrite" in prompts_cfg and is_rewrite_variant:
            script_stage = {
                "stage": "script_rewrite",
                "topic": effective_topic,
                "status": "pending",
                "prompt": _render_template_strict(
                    prompts_cfg["script_rewrite"]["template"],
                    {
                        "新道具或主题": effective_topic,
                        "替换角色名与外貌特征": all_char_desc,
                        "角色人设卡": all_persona,
                        "本镜动作与连续性要求": "\n".join(f"{sid}（{shots_map[sid]['duration_sec']}秒）{shots_map[sid]['rewrite_beat_goal']}" for sid in shot_ids),
                    },
                ),
            }
            # NOTE: No hardcoded forced design_core_prop! Default to direct omni-reference ref2v;
            # Agent may call add_ref_image on demand if a specific new prop/scene reference image is genuinely needed.

        for sid in shot_ids:
            shot = shots_map[sid]
            tl_item = tl_seq_map.get(sid, {})
            trim_in = tl_item.get("source_trim_start_ms")
            trim_out = tl_item.get("source_trim_end_ms")
            eff_dur = (
                (float(trim_out) - float(trim_in)) / 1000.0
                if (trim_in is not None and trim_out is not None)
                else float(dur_overrides.get(sid, tl_dur_by_shot.get(sid, shot["duration_sec"])))
            )
            target_dur = round(eff_dur, 3)
            mode = shot.get("generation_mode_by_variant", {}).get(variant_id, shot["generation_mode"])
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

            # Bind ONLY concrete local NPC kit images & audio for unreplaced fixed NPCs; record missing ones cleanly
            if mode in ("多图配干声重拍", "定妆图生视频"):
                for sl in present:
                    if sl in slot_chars:
                        continue
                    smeta = slot_meta_map.get(sl, {})
                    image_codes = shot.get("default_kit_refs_by_slot", {}).get(sl, smeta.get("default_npc_kit_refs", []))
                    for code in image_codes:
                        kitem = kit_by_code.get(code)
                        if kitem:
                            if _is_concrete_ref(kitem):
                                img_refs.append({"role_tag": kitem["asset_code"], "owner_name": kitem["name"], **kitem})
                            else:
                                _record_missing(
                                    {
                                        "shot_id": sid,
                                        "asset_code": code,
                                        "asset_type": kitem.get("asset_type", "固定配角参考图"),
                                        "name": kitem.get("name", code),
                                        "reason": "模板未附带本地配角图；可按需用 add_ref_image 补充或直接由画面文字描述演绎",
                                    }
                                )
                    if image_codes:
                        shot_char_feats.append(f"{smeta.get('role_name', '固定配角')}（{smeta.get('original_anchor', '')}）")
                        shot_char_props.append(f"{smeta.get('role_name', '固定配角')}：保持自然身形比例")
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

            action_text = (
                shot["rewrite_beat_goal"] if is_rewrite_variant and mode == "多图配干声重拍"
                else shot["action_and_continuity"]
            )
            for sl, clist in active_slots:
                action_text = action_text.replace("{{" + sl + "}}", "与".join(c["canonical_name"] for c in clist))
            action_text = action_text.replace("{{Slot_Core_Prop}}", effective_topic)
            for sl in present:
                if "{{" + sl + "}}" in action_text:
                    action_text = action_text.replace("{{" + sl + "}}", slot_meta_map.get(sl, {}).get("role_name", "摊主老板"))

            active_set = {s for s, _ in active_slots}
            rewritable_set = set(shot.get("rewritable_slots", [])) if is_rewrite_variant else set()
            kept_descs = [shot["slot_anchors"].get(sl, sl) for sl in present if sl not in active_set and sl not in rewritable_set]
            forbidden_str = "；".join(kept_descs) or "其他未指定替换的背景与路人"

            ref_img_str = _format_ref_image_binding(img_refs) or "暂无已绑定图片（可在 PLAN 阶段用 add_ref_image / shot_refs 补充场景或角色参考图）"
            ref_aud_str = _format_ref_audio_binding(aud_refs) or "AI 按角色声线自然配音"
            scene_binding_desc = (
                "、".join(f"{x['asset_code']}:{x['name']}" for x in concrete_scenes) + "（已绑定至参考图列表）"
                if concrete_scenes
                else "遵循主世界观统一画风与本镜场景描述（可按需挂载同画风场景参考图）"
            )

            if mode == "原片视觉换角":
                prompt = _render_template_strict(
                    prompts_cfg["shot_video_swap"]["template"],
                    {
                        "原片参考视频": "[参考视频1]",
                        "角色参考图": ref_img_str,
                        "替换角色名与外貌特征": "；".join(shot_char_feats) or "按本镜出场描述",
                        "角色身形比例": "；".join(shot_char_props) or "保持本镜人物比例",
                        "禁止替换对象清单": forbidden_str,
                        "本镜动作与连续性要求": action_text,
                        "跨画风融合要求": style_bridge_desc,
                    },
                )
                if sound_mode == "用角色预装干声说新台词" and aud_refs:
                    prompt += f"\n【角色原生配音绑定】\n角色说话音色严格对齐 {ref_aud_str}，保持自然口型同步与清晰人声。"
            else:
                beat_goal = shot.get("rewrite_beat_goal", "").replace("{{新道具或主题}}", effective_topic)
                prompt = _render_template_strict(
                    prompts_cfg["shot_video_dub_reshoot"]["template"],
                    {
                        "角色参考图": ref_img_str,
                        "替换角色名与外貌特征": "；".join(shot_char_feats) or "按本镜出场描述",
                        "角色身形比例": "；".join(shot_char_props) or "自然生活比例",
                        "场景空镜底图": scene_binding_desc,
                        "新道具或主题": effective_topic,
                        "角色预装干声": ref_aud_str,
                        "本镜动作与连续性要求": action_text,
                        "目标台词或剧情": f"[待 script_rewrite 回填] 本镜目标：{beat_goal}",
                        "禁止替换对象清单": forbidden_str,
                        "跨画风融合要求": style_bridge_desc,
                    },
                )

            qc_tpl = (
                _render_template_strict(
                    prompts_cfg["shot_qc_repair"]["template"],
                    {
                        "角色参考图": ref_img_str,
                        "替换角色名与外貌特征": "；".join(shot_char_feats) or "按本镜出场描述",
                        "角色身形比例": "；".join(shot_char_props) or "保持本镜人物比例",
                        "场景空镜底图": scene_binding_desc,
                        "角色预装干声": ref_aud_str,
                        "禁止替换对象清单": forbidden_str,
                        "本镜动作与连续性要求": action_text,
                        "目标台词或剧情": "[按抽帧质检问题填入定向返修项]",
                        "跨画风融合要求": style_bridge_desc,
                    },
                )
                if "shot_qc_repair" in prompts_cfg
                else None
            )

            routes = _resolve_video_routes(policy, mode, effective_risk, target_dur, resolution, aspect_ratio, sound_mode, low_credit=low_credit)
            video_shots.append(
                {
                    "shot_id": sid,
                    "index": shot["index"],
                    "title": shot["title"],
                    "duration_sec": target_dur,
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
                        "trim_source_ms": [trim_in, trim_out] if (mode == "原片视觉换角" and trim_in is not None and trim_out is not None) else None,
                        "min_ref_image_side_px": policy["preprocess_rules"]["min_ref_image_side_px"],
                    },
                    "source_clip_asset_id": shot.get("clean_clip_cloud_asset_id") if mode == "原片视觉换角" else None,
                    "source_clip_local": shot.get("clean_clip_local") if mode == "原片视觉换角" else None,
                    "ref_images": img_refs,
                    "ref_audios": aud_refs if (mode == "多图配干声重拍" or sound_mode == "用角色预装干声说新台词") else [],
                    "prompt": prompt,
                    "qc_repair_prompt_template": qc_tpl,
                    "prompt_needs_script_fill": mode in ("多图配干声重拍", "定妆图生视频"),
                    "adapter_routes": routes,
                    "attempts": [],
                }
            )

    # ----------------- CLASS 2C: 0 原片借曲反差改写 -----------------
    elif cat == "借壳改写" and bp["source_video_mode"] == "无原片仅借歌曲节拍":
        effective_topic = topic or "两人关系极差见面就打、抢零食互坑"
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
            hero = variant.get("hero_smoke_shot_id")
            sliced = beat_ids[:max_shots]
            if hero and hero not in sliced and hero in beat_ids:
                sliced[-1] = hero
            beat_ids = sliced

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
            qc_tpl = (
                _render_template_strict(
                    prompts_cfg["shot_qc_repair"]["template"],
                    {
                        "镜头序号": str(beat["index"]),
                        "角色参考图": vid_ref_str,
                        "替换角色名与外貌特征": "；".join(shot_feats) or "按本镜出场描述",
                        "角色身形比例": "；".join(shot_props) or "保持本镜人物比例",
                        "场景空镜底图": scene_ref_str,
                        "目标台词或剧情": "[按抽帧质检问题填入定向返修项]",
                        "跨画风融合要求": style_bridge_desc,
                    },
                )
                if "shot_qc_repair" in prompts_cfg
                else None
            )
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
                    "qc_repair_prompt_template": qc_tpl,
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
                    "目标台词或剧情": f"[待 script_writer 回填第 {i} 段 0-3s/3-7s/7-11s 时间码多切剧本，主题：{effective_topic}]",
                    "跨画风融合要求": style_bridge_desc,
                },
            )
            qc_tpl = (
                _render_template_strict(
                    prompts_cfg["shot_qc_repair"]["template"],
                    {
                        "角色参考图": _format_ref_image_binding(shot_refs) or "遵循角色设定描述",
                        "场景空镜底图": scene_ref_str,
                        "角色预装干声": aud_ref_str or "AI 自动匹配角色自然对白声线",
                        "目标台词或剧情": "[按抽帧质检问题填入定向返修项]",
                        "替换角色名与外貌特征": all_char_desc,
                        "角色身形比例": all_char_props,
                        "跨画风融合要求": style_bridge_desc,
                    },
                )
                if "shot_qc_repair" in prompts_cfg
                else None
            )
            gen_mode_3 = "多图配干声重拍" if sound_mode == "用角色预装干声说新台词" else "定妆图生视频"
            routes = _resolve_video_routes(policy, gen_mode_3, effective_risk, shot_dur, resolution, aspect_ratio, sound_mode, low_credit=low_credit)
            video_shots.append(
                {
                    "shot_id": sid,
                    "index": i,
                    "title": f"第 {i} 幕多切时间码镜头（{sv['direction']}视角）",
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
                    "ref_audios": squad_auds if sound_mode == "用角色预装干声说新台词" else [],
                    "prompt": vid_prompt,
                    "qc_repair_prompt_template": qc_tpl,
                    "prompt_needs_script_fill": True,
                    "adapter_routes": routes,
                    "attempts": [],
                }
            )

    # Bind extra user-uploaded custom_refs (images / videos / BGM audio) cleanly
    if resolved_custom_uploads:
        _attach_custom_uploads_to_shots(video_shots, design_image_stage, resolved_custom_uploads)

    # Build post_assembly spec (combining timeline + editing preset)
    aligned_audio = None
    if variant.get("aligned_audio_track_id"):
        track = bp["reference_assets"].get("aligned_audio_tracks", {}).get(variant["aligned_audio_track_id"])
        if track and not track.get("reference_only"):
            aligned_audio = track
    custom_audio = next((u for u in resolved_custom_uploads if u["kind"] == "audio"), None)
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
        "schema_version": "video_agent.run_state/v1",
        "run_id": rid,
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
        "hook_title": hook_title or bp["title"],
        "budget_cap": int(budget_cap),
        "credits_spent": 0,
        "missing_gaps": missing_gaps,
        "missing_assets": missing_assets,
        "style_frames": [],
        "bound_characters": [_bound_char_summary(c) for c in bound_chars],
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

    designs_out: list[dict[str, Any]] = []
    for d in seg_state.get("design_image_stage", []):
        nd = json.loads(json.dumps(d))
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
        nsh["index"] = start_shot_index + offset
        nsh["segment_index"] = seg_idx
        nsh["segment_label"] = seg_label
        nsh["source_blueprint_id"] = seg_state.get("blueprint_id")
        nsh["source_blueprint_title"] = seg_state.get("blueprint_title")
        if nsh.get("depends_on_design_id") in design_id_map:
            nsh["depends_on_design_id"] = design_id_map[nsh["depends_on_design_id"]]
        nsh["depends_on_design_ids"] = [design_id_map.get(did, did) for did in nsh.get("depends_on_design_ids", [])]
        for ref in nsh.get("ref_images", []):
            sr = ref.get("stage_ref")
            if isinstance(sr, str) and sr.startswith("design:"):
                old_k = sr.removeprefix("design:")
                if old_k in design_id_map:
                    ref["stage_ref"] = f"design:{design_id_map[old_k]}"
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
) -> dict[str, Any]:
    """Compose 2+ heterogeneous blueprints with unified primary world-style & single-variant character locking."""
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

    # 2. Pre-compute unified run-wide character variant pins so EVERY segment uses the EXACT same view per pack_id
    unified_char_pins: dict[str, str] = {}
    anchor_vdom = (anchor_world_style or {}).get("visual_domain")
    anchor_bridge = (anchor_world_style or {}).get("bridge_mode")
    # Pass A: honor any explicit `#variant` / `@view` / dict variant pin across all segments
    for seg in segments:
        seg_slots = {**default_slot_args, **(seg.get("slots") or {})}
        for spec in seg_slots.values():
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
    # Pass B: lock remaining characters once against the primary world anchor visual domain
    for seg in segments:
        seg_slots = {**default_slot_args, **(seg.get("slots") or {})}
        for spec in seg_slots.values():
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
    first_preset = editing_preset_id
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

        seg_state = init_run_plan(
            blueprint_id=seg_bp_id,
            variant_id=str(seg.get("variant_id") or ""),
            slot_args=seg_slots,
            topic=str(seg.get("topic") or default_topic),
            resolution=resolution,
            style_id=seg_style_id,
            editing_preset_id=str(seg.get("editing_preset_id") or first_preset),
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
            _persist=False,
        )
        if not first_ar:
            first_ar = seg_state.get("aspect_ratio", "16:9")
        if not first_preset:
            first_preset = seg_state.get("editing_preset_id", "edit_comic_drama_landscape")
        seg_label = str(seg.get("label") or f"第{idx}段·{seg_state['blueprint_title'][:14]}")
        seg_titles.append(seg_state["blueprint_title"])

        prefix = f"seg{idx}_"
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
        if seg_state.get("script_stage") and seg_state["script_stage"].get("prompt"):
            script_prompts.append(f"【{seg_label}】\n{seg_state['script_stage']['prompt']}")
        seg_meta.append(
            {
                "segment_index": idx,
                "label": seg_label,
                "blueprint_id": seg_state["blueprint_id"],
                "blueprint_title": seg_state["blueprint_title"],
                "asset_readiness": (seg_bp or {}).get("asset_readiness", "free_create"),
                "is_world_anchor": idx == anchor_idx,
                "borrow_structure_only": is_borrow,
                "shot_ids": [s["shot_id"] for s in shs],
            }
        )

    # Ensure exactly one hero smoke shot across the unified plan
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

    chosen_preset = first_preset if first_preset in shared["editing_presets"] else "edit_comic_drama_landscape"
    blended_title = " × ".join(dict.fromkeys(seg_titles))[:64] or (default_topic or "多段融合创作方案")
    has_dialogue = any(
        s.get("generation_mode") == "多图配干声重拍"
        or bool((s.get("adapter_routes") or {}).get("primary", {}).get("params", {}).get("sound"))
        for s in all_shots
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

    state: dict[str, Any] = {
        "schema_version": "video_agent.run_state/v1",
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
        "effective_safety_risk_tier": "standard",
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
                "status": "pending",
                "prompt": "\n\n".join(script_prompts),
            }
            if script_prompts
            else None
        ),
        "script_output": None,
        "design_image_stage": all_designs,
        "video_shots": all_shots,
        "subtitles": [],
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
    _recompute_summary(state)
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
                entry = {
                    "kind": "user_upload_image",
                    "upload_id": u["upload_id"],
                    "role_tag": u.get("role_tag", "参考图"),
                    "owner_name": u["filename"],
                    "local_path": u["local_path"],
                    "cloud_asset_id": f"upload://{u['upload_id']}",
                    "desc": u.get("note") or f"用户上传参考图({u['filename']})",
                }
                sh.setdefault("ref_images", []).append(entry)
                added_refs.append((len(sh["ref_images"]), entry))
        if added_refs:
            tags = "、".join(f"[参考图{n}]（{e['role_tag']}：{e['desc']}）" for n, e in added_refs)
            sh["prompt"] = sh["prompt"] + f"\n【用户补充参考图】\n请严格参考 {tags} 的视觉元素。"

        # Bind uploaded video clip if shot has no local source clip yet
        if vid_uploads and not sh.get("source_clip_local"):
            v = vid_uploads[idx % len(vid_uploads)]
            sh["source_clip_local"] = v["local_path"]
            sh["source_clip_asset_id"] = f"upload://{v['upload_id']}"

        # Bind uploaded audio if shot is dub reshoot and has no local audio yet
        if aud_uploads and sh.get("generation_mode") == "多图配干声重拍":
            existing_a = {a.get("upload_id") for a in sh.get("ref_audios", []) if a.get("upload_id")}
            for a in aud_uploads:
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
    slot_args: dict[str, Any] | None = None,
    aspect_ratio: str = "16:9",
    enable_audio: bool | None = None,
    world_style_override: dict[str, Any] | None = None,
    _persist: bool = True,
) -> dict[str, Any]:
    custom_uploads = list(custom_uploads or [])
    img_uploads = [u for u in custom_uploads if u["kind"] == "image"]
    vid_uploads = [u for u in custom_uploads if u["kind"] == "video"]
    aud_uploads = [u for u in custom_uploads if u["kind"] == "audio"]

    # Resolve any optional character slots passed into free_create
    bound_chars: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    target_vdom = (world_style_override or {}).get("visual_domain")
    for spec in (slot_args or {}).values():
        for c in _resolve_slot_character_flexible(spec, target_visual_domain=target_vdom):
            if c["pack_id"] not in seen_cids:
                bound_chars.append(c)
                seen_cids.add(c["pack_id"])

    char_img_refs: list[dict[str, Any]] = []
    char_aud_refs: list[dict[str, Any]] = []
    for c in bound_chars:
        for v in _pick_views(c, ["三视图", "正面"], max_views=1):
            if _is_concrete_ref(v):
                char_img_refs.append({"pack_id": c["pack_id"], "owner_name": c["canonical_name"], **v})
        if enable_audio and c.get("preloaded_audio"):
            local_auds = [a for a in c["preloaded_audio"] if _is_concrete_ref(a)]
            if local_auds:
                char_aud_refs.append({"pack_id": c["pack_id"], "canonical_name": c["canonical_name"], **local_auds[0]})
    char_desc = "；".join(f"{c['canonical_name']}（{c['appearance_features']}）" for c in bound_chars)
    sound_mode = "用角色预装干声说新台词" if enable_audio else "纯音乐后期贴回"

    style = shared["styles"].get(style_id, next(iter(shared["styles"].values())))
    style_desc = (world_style_override or {}).get("desc") or style["prompt_desc"]
    shots = []
    seq = []
    # NOTE: No hardcoded forced per-shot keyframe design images! Direct omni-reference ref2v (or t2v if 0 refs);
    # Agent may call add_ref_image (or supply keyframe_prompt in script) on demand.
    design_stage: list[dict[str, Any]] = []

    for i in range(1, max_shots + 1):
        sid = f"shot_{i:02d}"
        use_vid = vid_uploads[i - 1] if i - 1 < len(vid_uploads) else None
        dur = round(float(use_vid["duration_sec"]), 2) if (use_vid and use_vid.get("duration_sec", 0) > 1.0) else 5.0

        user_img_refs = [
            *[dict(r) for r in char_img_refs],
            *[
                {
                    "kind": "user_upload_image",
                    "upload_id": u["upload_id"],
                    "role_tag": u.get("role_tag", "参考图"),
                    "owner_name": u["filename"],
                    "local_path": u["local_path"],
                    "cloud_asset_id": f"upload://{u['upload_id']}",
                    "desc": u.get("note") or f"用户上传参考图({u['filename']})",
                }
                for u in img_uploads
            ],
        ]
        shot_auds = [dict(a) for a in char_aud_refs] if enable_audio else []
        gen_mode = "原片视觉换角" if use_vid else ("多图配干声重拍" if enable_audio else ("定妆图生视频" if user_img_refs else "文生视频"))
        routes = _resolve_video_routes(policy, gen_mode, "low", dur, resolution, aspect_ratio, sound_mode)

        char_clause = f"；角色设定：{char_desc}" if char_desc else ""
        if use_vid:
            vid_refs = user_img_refs
            ref_txt = f"参考视频 [参考视频1]（{use_vid['filename']}）" + (
                f" 与参考图 {_format_ref_image_binding(vid_refs)}" if vid_refs else ""
            )
            prompt = f"基于 {ref_txt}，围绕主题「{topic}」第 {i} 幕进行视觉风格演绎{char_clause}，画风锁定：{style_desc}，无字幕无水印。"
        else:
            vid_refs = user_img_refs
            ref_parts: list[str] = []
            if vid_refs:
                ref_parts.append(f"严格参考 {_format_ref_image_binding(vid_refs)}")
            if shot_auds:
                ref_parts.append(f"配音音色严格对齐 {_format_ref_audio_binding(shot_auds)}")
            prefix = ("基于 " + "；".join(ref_parts) + "，") if ref_parts else ""
            prompt = (
                f"{prefix}围绕主题「{topic}」第 {i} 幕生成 {aspect_ratio} 流畅视频{char_clause}，"
                f"画风锁定：{style_desc}，无字幕无水印。"
            )

        shots.append(
            {
                "shot_id": sid,
                "index": i,
                "title": f"第 {i} 幕",
                "duration_sec": dur,
                "importance": "核心高光" if i == 1 else "常规动作",
                "generation_mode": gen_mode,
                "shot_state": "generate",
                "status": "pending",
                "is_hero_smoke_shot": i == 1,
                "depends_on_design_id": None,
                "depends_on_design_ids": [],
                "preprocess_actions": {
                    "strip_source_audio": bool(use_vid),
                    "min_ref_image_side_px": policy["preprocess_rules"]["min_ref_image_side_px"],
                },
                "source_clip_local": use_vid["local_path"] if use_vid else None,
                "source_clip_asset_id": f"upload://{use_vid['upload_id']}" if use_vid else None,
                "ref_images": vid_refs,
                "ref_audios": shot_auds,
                "prompt": prompt,
                "adapter_routes": routes,
                "attempts": [],
            }
        )
        seq.append({"shot_id": sid, "target_duration_ms": int(round(dur * 1000)), "transition_in": "硬切", "transition_out": "硬切"})

    aligned_aud = None
    if aud_uploads:
        a0 = aud_uploads[0]
        aligned_aud = {
            "asset_type": "用户上传音轨",
            "title": a0["filename"],
            "duration_ms": int(round(float(a0.get("duration_sec") or 0) * 1000)),
            "local_path": a0["local_path"],
            "upload_id": a0["upload_id"],
        }

    state: dict[str, Any] = {
        "schema_version": "video_agent.run_state/v1",
        "run_id": run_id,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "phase": "PLAN",
        "blueprint_id": "free_create",
        "blueprint_title": f"{topic}",
        "template_category": "自由创作",
        "source_video_mode": "用户参考视频驱动" if vid_uploads else "无原片（自由脑洞）",
        "sound_mode": sound_mode,
        "variant_id": f"free_{max_shots}shot",
        "variant_title": f"{max_shots} 镜创作方案",
        "topic": topic,
        "resolution": resolution,
        "aspect_ratio": aspect_ratio,
        "effective_safety_risk_tier": "low",
        "cross_domain_style_bridge": False,
        "style_bridge_desc": style_desc,
        "world_anchor": {
            "blueprint_id": "free_create",
            "title": topic,
            "base_visual_style": (world_style_override or {}).get("visual_domain") or style.get("name"),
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
        "missing_assets": [],
        "style_frames": [],
        "bound_characters": [_bound_char_summary(c) for c in bound_chars],
        "script_stage": {"stage": "free_script", "topic": topic, "status": "pending", "prompt": f"围绕「{topic}」输出 {max_shots} 镜 JSON 分镜剧本（可含 title/duration_sec/motion_prompt/speaker/new_dialogue/subtitle_hook；按需可另调 add_ref_image 补充参考图）。"},
        "script_output": None,
        "design_image_stage": design_stage,
        "video_shots": shots,
        "subtitles": [],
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
    _recompute_summary(state)
    if _persist:
        save_run_state(state)
    return state


def _resolve_source_ref_specs(state: dict[str, Any], specs: list[Any]) -> list[dict[str, Any]]:
    """Resolve composable ref specs ('frame:<id>', 'char:<pack_id>[#var]', 'upload:<id>', 'design:<id>', or path/dict)."""
    resolved: list[dict[str, Any]] = []
    frames_by_id = {f["frame_id"]: f for f in state.get("style_frames", []) if isinstance(f, dict) and f.get("frame_id")}
    designs_by_id = {d["design_id"]: d for d in state.get("design_image_stage", []) if isinstance(d, dict) and d.get("design_id")}
    bound_by_pid = {bc["pack_id"]: bc for bc in state.get("bound_characters", []) if isinstance(bc, dict) and bc.get("pack_id")}
    all_chars_map = load_all_characters()

    for raw in specs or []:
        if isinstance(raw, dict):
            if _is_concrete_ref(raw):
                resolved.append(dict(raw))
                continue
            raw_str = str(raw.get("ref") or raw.get("id") or raw.get("local_path") or "").strip()
        else:
            raw_str = str(raw or "").strip()
        if not raw_str:
            continue

        if raw_str.startswith("frame:"):
            fid = raw_str.removeprefix("frame:").strip()
            fr = frames_by_id.get(fid)
            if not fr or not fr.get("local_path") or not Path(str(fr["local_path"])).exists():
                raise ValueError(f"Style frame not found or missing on disk: {fid}")
            resolved.append(
                {
                    "kind": "style_frame",
                    "frame_id": fid,
                    "role_tag": "原片风格参考帧",
                    "owner_name": fr.get("label") or fid,
                    "local_path": fr["local_path"],
                    "desc": fr.get("label") or f"原片抽帧({fid})",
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
            if d.get("local_path") and Path(str(d["local_path"])).exists():
                entry["local_path"] = d["local_path"]
            if d.get("result_url"):
                entry["uploaded_url"] = d["result_url"]
            resolved.append(entry)
            continue

        if raw_str.startswith("char:") or raw_str in bound_by_pid or raw_str in all_chars_map:
            cspec = raw_str.removeprefix("char:").strip()
            # Prefer run-locked view when caller didn't pass explicit #variant/@view
            has_explicit_pin = ("#" in cspec) or ("@" in cspec)
            if not has_explicit_pin and cspec in bound_by_pid:
                bc = bound_by_pid[cspec]
                cpack = all_chars_map.get(cspec)
                sel_key = bc.get("selected_view_id") or bc.get("selected_variant_id") or "default"
                lv = (_match_explicit_view_selector(cpack, sel_key) or _canonical_primary_view(cpack)) if cpack else None
                if lv and _is_concrete_ref(lv):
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

        # Fallback: direct existing frame_id, design_id, or local file path
        if raw_str in frames_by_id:
            fr = frames_by_id[raw_str]
            resolved.append(
                {
                    "kind": "style_frame",
                    "frame_id": raw_str,
                    "role_tag": "原片风格参考帧",
                    "owner_name": fr.get("label") or raw_str,
                    "local_path": fr["local_path"],
                    "desc": fr.get("label") or f"原片抽帧({raw_str})",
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


def _bind_design_to_shot(shot: dict[str, Any], design: dict[str, Any]) -> None:
    did = design["design_id"]
    stage_key = f"design:{did}"
    existing = next((r for r in shot.get("ref_images", []) if r.get("stage_ref") == stage_key), None)
    if existing is None:
        entry: dict[str, Any] = {
            "stage_ref": stage_key,
            "role_tag": design.get("role_tag") or "参考图",
            "owner_name": design.get("title") or did,
            "desc": design.get("title") or did,
        }
        if design.get("result_url"):
            entry["uploaded_url"] = design["result_url"]
        if design.get("local_path"):
            entry["local_path"] = design["local_path"]
        shot.setdefault("ref_images", []).append(entry)
    else:
        existing["role_tag"] = design.get("role_tag") or existing.get("role_tag") or "参考图"
        existing["owner_name"] = design.get("title") or existing.get("owner_name") or did
        existing["desc"] = design.get("title") or existing.get("desc") or did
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
    _sync_shot_ref_index_block(shot)


def _unbind_design_from_shot(shot: dict[str, Any], did: str) -> None:
    stage_key = f"design:{did}"
    old_refs = shot.get("ref_images", [])
    new_refs = [r for r in old_refs if r.get("stage_ref") != stage_key]
    if len(new_refs) != len(old_refs):
        shot["ref_images"] = new_refs
    deps = [x for x in _collect_shot_design_deps(shot) if x != did]
    _set_shot_design_deps(shot, deps)
    _sync_shot_ref_index_block(shot)


def patch_run_stage(run_id: str, stage: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Patch run_state dynamically (process- & thread-safe under exclusive file lock)."""
    with _run_state_lock(run_id):
        return _patch_run_stage_unlocked(run_id, stage, payload)


def _patch_run_stage_unlocked(run_id: str, stage: str, payload: dict[str, Any], state=None) -> dict[str, Any]:
    persist = state is None
    if persist:
        state = load_run_state(run_id)
    shared = load_shared_assets()

    if stage == "studio_config":
        for field, params in payload.items():
            if field not in {"budget", "shot_refs", "shot_states"}:
                raise ValueError("Invalid Studio configuration field")
            _patch_run_stage_unlocked(run_id, field, params, state)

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
        policy = load_adapter_policy()
        if payload.get("budget_cap") is not None:
            new_cap = int(payload["budget_cap"])
            if new_cap <= 0:
                raise ValueError("budget_cap must be positive")
            state["budget_cap"] = new_cap
        recompute_routes = False
        if payload.get("resolution") in ("480p", "720p", "1080p"):
            state["resolution"] = str(payload["resolution"])
            recompute_routes = True
        if payload.get("aspect_ratio"):
            ar_raw = str(payload["aspect_ratio"]).strip()
            state["aspect_ratio"] = ASPECT_RATIO_MAP.get(ar_raw, ar_raw)
            recompute_routes = True
        if recompute_routes:
            res_map = {"480p": "480P", "720p": "720P", "1080p": "1080P"}
            for sh in state.get("video_shots", []):
                for rc in (sh.get("adapter_routes") or {}).values():
                    if isinstance(rc, dict) and isinstance(rc.get("params"), dict):
                        rc["params"]["resolution"] = res_map.get(state["resolution"], state["resolution"])
                        if rc["params"].get("aspect_ratio") != "adaptive":
                            rc["params"]["aspect_ratio"] = state["aspect_ratio"]
        _ = policy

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
                        policy_lazy = load_adapter_policy()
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
                        state.get("resolution", "480p"),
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

    elif stage in ("add_ref_image", "add_design_image"):
        policy = load_adapter_policy()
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
        resolved_refs = _resolve_source_ref_specs(state, src_specs)
        require_refs = bool(payload.get("require_source_refs", bool(src_specs)))

        if resolved_refs and "[参考图" not in prompt_txt:
            prompt_txt = f"参考 {_format_ref_image_binding(resolved_refs)}。\n" + prompt_txt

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

        design_entry: dict[str, Any] = {
            "design_id": raw_did,
            "shot_id": bind_sids[0] if len(bind_sids) == 1 else None,
            "title": title,
            "role_tag": role_tag,
            "optional": False,
            "enabled": True,
            "status": "pending",
            "require_source_refs": require_refs,
            "source_ref_specs": [str(x) if not isinstance(x, dict) else x for x in src_specs],
            "ref_images": resolved_refs,
            "prompt": prompt_txt,
            "bind_to_shots": bind_sids,
            "adapter_routes": chosen_routes,
        }
        state.setdefault("design_image_stage", []).append(design_entry)

        shot_map = {s["shot_id"]: s for s in state.get("video_shots", [])}
        for sid in bind_sids:
            if sid not in shot_map:
                raise KeyError(f"Unknown shot_id in bind_to_shots: {sid}")
            _bind_design_to_shot(shot_map[sid], design_entry)

    elif stage in ("update_ref_image", "update_design_image"):
        did = str(payload.get("ref_id") or payload.get("design_id") or "").strip()
        design = next((d for d in state.get("design_image_stage", []) if d["design_id"] == did), None)
        if design is None:
            raise KeyError(f"Unknown ref_id / design_id: {did}")

        changed_gen = False
        if payload.get("title"):
            design["title"] = str(payload["title"])[:80]
        if payload.get("role_tag"):
            design["role_tag"] = str(payload["role_tag"])[:32]
        if "source_refs" in payload or "ref_images" in payload:
            src_specs = list(payload.get("source_refs") if "source_refs" in payload else payload.get("ref_images") or [])
            design["ref_images"] = _resolve_source_ref_specs(state, src_specs)
            design["source_ref_specs"] = [str(x) if not isinstance(x, dict) else x for x in src_specs]
            design["require_source_refs"] = bool(payload.get("require_source_refs", bool(src_specs)))
            changed_gen = True
        if payload.get("prompt"):
            p_txt = str(payload["prompt"]).strip()
            if design.get("ref_images") and "[参考图" not in p_txt:
                p_txt = f"参考 {_format_ref_image_binding(design['ref_images'])}。\n" + p_txt
            design["prompt"] = p_txt
            changed_gen = True
        if changed_gen:
            design["status"] = "pending"
            design.pop("result_url", None)
            design.pop("local_path", None)
            design.pop("repair_note", None)

        shot_map = {s["shot_id"]: s for s in state.get("video_shots", [])}
        if "bind_to_shots" in payload:
            bind_raw = payload["bind_to_shots"]
            if bind_raw == "all":
                new_sids = [s["shot_id"] for s in state.get("video_shots", []) if s.get("shot_state") == "generate"]
            elif isinstance(bind_raw, str) and bind_raw.strip():
                new_sids = [bind_raw.strip()]
            else:
                new_sids = [str(x).strip() for x in (bind_raw or []) if str(x).strip()]
            old_sids = set(design.get("bind_to_shots") or [])
            for sid in old_sids - set(new_sids):
                if sid in shot_map:
                    _unbind_design_from_shot(shot_map[sid], did)
            design["bind_to_shots"] = new_sids
            design["shot_id"] = new_sids[0] if len(new_sids) == 1 else None
            for sid in new_sids:
                if sid not in shot_map:
                    raise KeyError(f"Unknown shot_id in bind_to_shots: {sid}")
                _bind_design_to_shot(shot_map[sid], design)
        elif changed_gen:
            # Clear stale uploaded_url on already-bound shots until regenerated
            for sh in state.get("video_shots", []):
                if any(r.get("stage_ref") == f"design:{did}" for r in sh.get("ref_images", [])):
                    _bind_design_to_shot(sh, design)

    elif stage in ("remove_ref_image", "remove_design_image"):
        did = str(payload.get("ref_id") or payload.get("design_id") or "").strip()
        designs = state.get("design_image_stage", [])
        kept = [d for d in designs if d["design_id"] != did]
        if len(kept) == len(designs):
            raise KeyError(f"Unknown ref_id / design_id: {did}")
        state["design_image_stage"] = kept
        for sh in state.get("video_shots", []):
            _unbind_design_from_shot(sh, did)

    elif stage == "shot_refs":
        policy = load_adapter_policy()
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
                new_dur = round(max(2.0, min(30.0, float(payload["duration_sec"]))), 2)
                sh["duration_sec"] = new_dur
                for rc in (sh.get("adapter_routes") or {}).values():
                    if isinstance(rc, dict) and isinstance(rc.get("params"), dict):
                        rc["params"]["duration"] = max(2, min(30, int(round(new_dur))))

            # Optional generation_mode or enable_audio toggle
            if "enable_audio" in payload or payload.get("generation_mode"):
                en_a = payload.get("enable_audio")
                new_mode = str(payload.get("generation_mode") or sh.get("generation_mode") or "多图配干声重拍")
                if new_mode == "ref2v":
                    new_mode = "多图配干声重拍" if (en_a is not False and (en_a or sh.get("ref_audios"))) else "定妆图生视频"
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
                    state.get("resolution", "480p"),
                    state.get("aspect_ratio", "16:9"),
                    snd_mode,
                )
                if snd_mode == "用角色预装干声说新台词":
                    sh["prompt"] = re.sub(r"[，,；;。]?\s*无需生成背景音乐与对白[。.]?", "", sh.get("prompt", "")).strip()
                elif en_a is False:
                    sh["ref_audios"] = []

            # Remove characters
            if rem_chars_raw:
                sh["ref_images"] = [
                    r
                    for r in sh.get("ref_images", [])
                    if str(r.get("pack_id", "")).lower() not in rem_chars_raw
                    and str(r.get("owner_name", "")).lower() not in rem_chars_raw
                ]
                sh["ref_audios"] = [
                    a
                    for a in sh.get("ref_audios", [])
                    if str(a.get("pack_id", "")).lower() not in rem_chars_raw
                    and str(a.get("canonical_name", "")).lower() not in rem_chars_raw
                ]

            # Add characters (strictly respecting the run's single locked view per pack_id)
            shot_wants_audio = bool(
                payload.get("enable_audio") is True
                or sh.get("generation_mode") == "多图配干声重拍"
                or (sh.get("adapter_routes") or {}).get("primary", {}).get("params", {}).get("sound")
            )
            for cspec in add_chars_raw:
                c_list = _resolve_slot_character_flexible(cspec, target_visual_domain=target_vdom)
                for c in c_list:
                    pid = c["pack_id"]
                    # If already bound in run, strictly reuse the run-locked view
                    if pid in bound_by_pid and "#" not in str(cspec) and "@" not in str(cspec):
                        bc = bound_by_pid[pid]
                        cpack = all_chars_map.get(pid)
                        sel_key = bc.get("selected_view_id") or bc.get("selected_variant_id") or "default"
                        lv = (_match_explicit_view_selector(cpack, sel_key) or _canonical_primary_view(cpack)) if cpack else None
                        if lv:
                            _apply_locked_variant_metadata(c, lv)
                    else:
                        _ensure_locked_view(c)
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

            # Remove explicit refs (by design_id / stage_ref / frame_id / upload_id)
            if rem_refs_raw:
                kept_refs = []
                for r in sh.get("ref_images", []):
                    keys = {
                        str(r.get("stage_ref") or ""),
                        str(r.get("stage_ref") or "").removeprefix("design:"),
                        str(r.get("frame_id") or ""),
                        f"frame:{r.get('frame_id')}" if r.get("frame_id") else "",
                        str(r.get("upload_id") or ""),
                        f"upload:{r.get('upload_id')}" if r.get("upload_id") else "",
                    }
                    if keys & rem_refs_raw:
                        continue
                    kept_refs.append(r)
                sh["ref_images"] = kept_refs
                _set_shot_design_deps(sh, _collect_shot_design_deps(sh))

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
                _set_shot_design_deps(sh, _collect_shot_design_deps(sh))

            if "speakers" in payload:
                sp_raw = payload["speakers"]
                sh["speakers"] = [str(x).strip() for x in (sp_raw if isinstance(sp_raw, list) else [sp_raw]) if str(x).strip()]
            if payload.get("prompt"):
                sh["prompt"] = str(payload["prompt"]).strip()
            _sync_shot_ref_index_block(sh)

    elif stage == "script":
        # Backfill LLM-generated script lines/timecodes into video_shots, design_image_stage & subtitles
        policy = load_adapter_policy()
        items = payload.get("items") or payload.get("scenes") or payload.get("shots") or []
        state["script_output"] = items
        if state.get("script_stage"):
            state["script_stage"]["status"] = "completed"

        shot_map = {s["shot_id"]: s for s in state["video_shots"]}
        design_map = {d.get("shot_id"): d for d in state.get("design_image_stage", []) if d.get("shot_id")}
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
        subtitles: list[dict[str, Any]] = []
        cursor_ms = 0

        for item in items:
            sid = item.get("shot_id") or item.get("beat_id") or item.get("scene_id")
            if sid and sid in shot_map:
                shot = shot_map[sid]
                if item.get("title"):
                    shot["title"] = str(item["title"])[:60]
                if item.get("duration_sec"):
                    try:
                        new_dur = max(2.0, min(30.0, float(item["duration_sec"])))
                        shot["duration_sec"] = round(new_dur, 2)
                        for r_tier in (shot.get("adapter_routes") or {}).values():
                            if isinstance(r_tier, dict) and isinstance(r_tier.get("params"), dict):
                                r_tier["params"]["duration"] = max(2, min(30, int(round(new_dur))))
                    except (TypeError, ValueError):
                        pass

                # Record speakers cleanly so media_ops can filter audio_urls to actual speakers of THIS shot!
                speakers_list: list[str] = []
                if isinstance(item.get("speakers"), list):
                    speakers_list.extend(str(x).strip() for x in item["speakers"] if str(x).strip())
                if item.get("speaker"):
                    sp_single = str(item["speaker"]).strip()
                    if sp_single and sp_single not in speakers_list:
                        speakers_list.append(sp_single)
                if isinstance(item.get("dialogue_lines"), list):
                    for dl_item in item["dialogue_lines"]:
                        if isinstance(dl_item, dict) and dl_item.get("speaker"):
                            sp_d = str(dl_item["speaker"]).strip()
                            if sp_d and sp_d not in speakers_list:
                                speakers_list.append(sp_d)
                if speakers_list:
                    shot["speakers"] = speakers_list

                # Combine BOTH visual_action_note AND speaker + new_dialogue when provided!
                primary_script = (
                    item.get("timeline_script")
                    or item.get("motion_prompt")
                    or item.get("visual_prompt")
                    or item.get("prompt")
                    or ""
                )
                if isinstance(primary_script, list):
                    primary_script = "\n".join(str(x) for x in primary_script)
                vis_note = str(item.get("visual_action_note") or "").strip()
                new_dlg = str(item.get("new_dialogue") or "").strip()
                spk_name = str(item.get("speaker") or "").strip()
                parts_txt: list[str] = []
                if primary_script:
                    parts_txt.append(str(primary_script).strip())
                if vis_note and vis_note not in str(primary_script):
                    parts_txt.append(vis_note)
                if new_dlg and new_dlg not in str(primary_script):
                    dlg_line = f'{spk_name}说：“{new_dlg}”' if spk_name else f'台词：“{new_dlg}”'
                    parts_txt.append(dlg_line)
                script_text = "；".join(p for p in parts_txt if p)

                if script_text:
                    shot["backfilled_script"] = script_text
                    if vis_note or primary_script:
                        shot["visual_summary"] = str(vis_note or primary_script).strip()
                    if new_dlg:
                        shot["dialogue_text"] = f"{spk_name}：{new_dlg}" if spk_name else new_dlg
                    elif item.get("subtitle_hook"):
                        shot["dialogue_text"] = str(item["subtitle_hook"]).strip()
                    p = shot["prompt"]
                    p = re.sub(r"\[待 [^\]]+\][^\n]*", script_text, p)
                    if script_text not in p:
                        p = re.sub(r"\n?【动态回填剧本与台词】[\s\S]*?(?=\n【|$)", "", p).strip()
                        p = p + f"\n【动态回填剧本与台词】\n{script_text}"
                    shot["prompt"] = p
                    shot["prompt_needs_script_fill"] = False

                if item.get("scene_direction") and item["scene_direction"] in dir_view_map:
                    new_dir = item["scene_direction"]
                    dv = dir_view_map[new_dir]
                    old_dir = shot.get("scene_direction", "")
                    shot["scene_direction"] = new_dir
                    shot["scene_direction_view"] = dv
                    for ref in shot.get("ref_images", []):
                        if ref.get("kind") == "scene_direction_view" or str(ref.get("role_tag", "")).startswith("场景·"):
                            old_desc = ref.get("desc", "")
                            ref["direction"] = new_dir
                            ref["role_tag"] = f"场景·{new_dir}"
                            ref["desc"] = dv["desc"]
                            ref["cloud_asset_id"] = dv.get("cloud_asset_id", "")
                            if old_dir and old_dir != new_dir:
                                shot["prompt"] = shot["prompt"].replace(old_dir, new_dir)
                            if old_desc and old_desc != dv["desc"]:
                                shot["prompt"] = shot["prompt"].replace(old_desc, dv["desc"])
                    if old_dir and old_dir != new_dir:
                        shot["prompt"] = shot["prompt"].replace(old_dir, new_dir)

                kf_scene_desc = str(item.get("keyframe_scene_desc") or "").strip()
                kf_explicit = str(item.get("keyframe_prompt") or "").strip()
                if kf_scene_desc:
                    if sid in design_map:
                        design_map[sid]["prompt"] = (
                            design_map[sid]["prompt"] + f"\n【编剧细化首帧画面】\n{kf_scene_desc}"
                        )
                    elif not kf_explicit:
                        # Fold template keyframe_scene_desc directly into omni-reference video prompt
                        # without forcing per-shot design image generation.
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
                            "prompt": (
                                (f"参考 {_format_ref_image_binding(d_refs)}。" if d_refs else "")
                                + f"{kf_explicit}；画风：{state.get('style_bridge_desc', '')}，无字幕无水印。"
                            ),
                            "bind_to_shots": [sid],
                            "adapter_routes": policy["image_routes"]["default_design"],
                        }
                        state.setdefault("design_image_stage", []).append(d_entry)
                        design_map[sid] = d_entry
                        _bind_design_to_shot(shot, d_entry)

                dur_ms = int(round(float(shot["duration_sec"]) * 1000))
                sub_text = item.get("subtitle_hook") or item.get("new_dialogue")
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
                        sub_text = " / ".join(parts)
                    else:
                        sub_text = str(dl)
                if sub_text:
                    subtitles.append(
                        {
                            "shot_id": sid,
                            "start_ms": cursor_ms + 250,
                            "end_ms": cursor_ms + max(1200, dur_ms - 250),
                            "text": str(sub_text),
                        }
                    )
                cursor_ms += dur_ms
        if subtitles:
            state["subtitles"] = subtitles

    elif stage == "design_outputs":
        # Bind generated design/ref image URLs/local_paths into video_shots[].ref_images matching stage_ref
        outputs = payload.get("outputs") or payload
        design_map = {d["design_id"]: d for d in state.get("design_image_stage", [])}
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
            # Also propagate chained stage_ref inside other design_image_stage items
            for d_other in state.get("design_image_stage", []):
                for ref in d_other.get("ref_images", []):
                    if ref.get("stage_ref") == stage_key:
                        if info.get("result_url"):
                            ref["uploaded_url"] = info["result_url"]
                        if info.get("local_path"):
                            ref["local_path"] = info["local_path"]

    elif stage == "editing_preset":
        pid = payload.get("editing_preset_id") or payload.get("preset_id")
        if pid not in shared["editing_presets"]:
            raise ValueError(f"Unknown editing_preset_id: {pid}")
        state["editing_preset_id"] = pid
        if payload.get("hook_title"):
            state["hook_title"] = str(payload["hook_title"])

    elif stage == "subtitles":
        state["subtitles"] = list(payload.get("subtitles", []))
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
            design["status"] = "pending_repair"
            design["repair_note"] = issue
            if "source_refs" in payload:
                src_specs = list(payload.get("source_refs") or [])
                design["ref_images"] = _resolve_source_ref_specs(state, src_specs)
                design["source_ref_specs"] = [str(x) if not isinstance(x, dict) else x for x in src_specs]
                design["require_source_refs"] = bool(payload.get("require_source_refs", bool(src_specs)))
            if payload.get("prompt"):
                p_txt = str(payload["prompt"]).strip()
                if design.get("ref_images") and "[参考图" not in p_txt:
                    p_txt = f"参考 {_format_ref_image_binding(design['ref_images'])}。\n" + p_txt
                design["prompt"] = p_txt
            else:
                base_p = re.sub(r"\n?【参考图返修重点指令】[\s\S]*?(?=\n【|$)", "", design.get("prompt", "")).strip()
                design["prompt"] = base_p + f"\n【参考图返修重点指令】\n请严格修正上一版问题：{issue}"
            # Clear stale cached URL on bound shots until regenerated
            for sh in state.get("video_shots", []):
                if any(r.get("stage_ref") == f"design:{target_id}" for r in sh.get("ref_images", [])):
                    _bind_design_to_shot(sh, design)
        else:
            # 2) Video shot repair — ALWAYS preserve existing backfilled dialogue/script & concrete bindings!
            shot = next((s for s in state["video_shots"] if s["shot_id"] == target_id), None)
            if shot is None:
                raise KeyError(f"Unknown shot_id or design_id: {target_id}")
            shot["shot_state"] = "generate"
            shot["status"] = "pending_repair"
            shot["repair_note"] = issue

            if payload.get("prompt"):
                shot["prompt"] = str(payload["prompt"]).strip()
            else:
                # Preserve existing prompt (including backfilled dialogue & concrete refs); replace prior repair block cleanly
                cur_p = re.sub(r"\n?【单镜返修重点指令】[\s\S]*?(?=\n【|$)", "", shot.get("prompt", "")).strip()
                shot["prompt"] = (
                    cur_p
                    + f"\n【单镜返修重点指令】\n请严格修正上一版瑕疵：{issue}；其余已定台词、动作连贯性与参考图角色外貌保持高度一致。"
                )
            _sync_shot_ref_index_block(shot)

            if payload.get("prefer_route") and payload["prefer_route"] in shot.get("adapter_routes", {}):
                shot["prefer_route"] = payload["prefer_route"]

    elif stage == "bind_uploads":
        # Bind user-uploaded assets to an existing run (images / videos / bgm audio)
        upload_ids = [str(x) for x in (payload.get("upload_ids") or []) if str(x).strip()]
        if payload.get("upload_id"):
            upload_ids.append(str(payload["upload_id"]))
        uploads = [get_upload(uid) for uid in upload_ids]
        target_shot_ids = set(payload.get("shot_ids") or [])
        target_shots = [s for s in state["video_shots"] if not target_shot_ids or s["shot_id"] in target_shot_ids]
        _attach_custom_uploads_to_shots(target_shots, state.get("design_image_stage", []), uploads)
        for u in uploads:
            if u["kind"] == "audio":
                state["post_assembly"]["aligned_audio_track"] = {
                    "asset_type": "用户上传音轨",
                    "title": u["filename"],
                    "duration_ms": int(round(float(u.get("duration_sec") or 0) * 1000)),
                    "local_path": u["local_path"],
                    "upload_id": u["upload_id"],
                }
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

        for d in state.get("design_image_stage", []):
            new_refs, olds = _replace_char_refs(d.get("ref_images", []))
            if olds:
                d["ref_images"] = new_refs
                for old_r in olds:
                    if old_r.get("desc") and new_view.get("desc"):
                        d["prompt"] = d["prompt"].replace(old_r["desc"], new_view["desc"])
                d["prompt"] = _sync_prompt_variant_text(d.get("prompt", ""))

        for sh in state.get("video_shots", []):
            new_refs, olds = _replace_char_refs(sh.get("ref_images", []))
            if olds:
                sh["ref_images"] = new_refs
                for old_r in olds:
                    old_desc = old_r.get("desc") or ""
                    new_desc = new_view.get("desc") or ""
                    if old_desc and new_desc:
                        sh["prompt"] = sh["prompt"].replace(old_desc, new_desc)
                        if sh.get("qc_repair_prompt_template"):
                            sh["qc_repair_prompt_template"] = sh["qc_repair_prompt_template"].replace(old_desc, new_desc)
                    old_tag = f"{cpack['canonical_name']}·{old_r.get('role_tag', '')}"
                    new_tag = f"{cpack['canonical_name']}·{new_view.get('role_tag', '')}"
                    if old_tag != new_tag:
                        sh["prompt"] = sh["prompt"].replace(old_tag, new_tag)
                        if sh.get("qc_repair_prompt_template"):
                            sh["qc_repair_prompt_template"] = sh["qc_repair_prompt_template"].replace(old_tag, new_tag)
                sh["prompt"] = _sync_prompt_variant_text(sh.get("prompt", ""))
                if sh.get("qc_repair_prompt_template"):
                    sh["qc_repair_prompt_template"] = _sync_prompt_variant_text(sh["qc_repair_prompt_template"])

        cpack["_locked_view"] = new_view
        updated_bc = _bound_char_summary(cpack)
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
            resolution=str(state.get("resolution") or "480p"),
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
        policy = load_adapter_policy()
        raw_shots = payload.get("shots") or payload.get("items") or []
        if isinstance(raw_shots, dict):
            raw_shots = [raw_shots]
        if not raw_shots:
            raise ValueError("add_shots requires a non-empty 'shots' list")

        existing_ids = {s["shot_id"] for s in state.get("video_shots", [])}
        ar = state.get("aspect_ratio", "16:9")
        res = state.get("resolution", "480p")
        seg_label = str(payload.get("label") or "自定义增补")
        replace_sid = str(payload.get("replace_shot_id") or "").strip()
        insert_after_sid = str(payload.get("insert_after") or "").strip()

        # Reconstruct 1 locked view + primary preloaded audio per bound character in this run
        bound_char_refs: list[dict[str, Any]] = []
        bound_char_audios: list[dict[str, Any]] = []
        bound_char_feats: list[str] = []
        bound_char_props: list[str] = []
        all_chars_map = load_all_characters()
        for bc in state.get("bound_characters", []):
            pid = bc.get("pack_id")
            if not pid:
                continue
            cpack = all_chars_map.get(pid)
            locked_v: dict[str, Any] | None = None
            if cpack:
                sel_key = bc.get("selected_view_id") or bc.get("selected_variant_id") or "default"
                locked_v = _match_explicit_view_selector(cpack, sel_key) or _canonical_primary_view(cpack)
            if locked_v and _is_concrete_ref(locked_v):
                bound_char_refs.append({"pack_id": pid, "owner_name": bc.get("canonical_name", pid), **locked_v})
            elif bc.get("selected_view_local") and Path(str(bc["selected_view_local"])).exists():
                bound_char_refs.append(
                    {
                        "pack_id": pid,
                        "owner_name": bc.get("canonical_name", pid),
                        "view_id": bc.get("selected_view_id") or "locked",
                        "role_tag": bc.get("selected_view_role_tag") or "三视图",
                        "path": bc.get("selected_view_path") or "",
                        "local_path": bc["selected_view_local"],
                        "desc": bc.get("selected_view_desc") or "",
                        "is_primary": True,
                    }
                )
            elif bc.get("selected_view_url"):
                bound_char_refs.append(
                    {
                        "pack_id": pid,
                        "owner_name": bc.get("canonical_name", pid),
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
            dur = round(max(2.0, min(30.0, float(item.get("duration_sec") or 5.0))), 2)
            title = str(item.get("title") or f"新增分镜 {next_idx}")[:60]
            base_prompt = str(item.get("prompt") or item.get("motion_prompt") or title).strip()
            kf_prompt = str(item.get("keyframe_prompt") or "").strip()
            want_audio = bool(item.get("enable_audio", False))
            extra_ref_specs = list(item.get("extra_refs") or item.get("scene_refs") or item.get("ref_ids") or [])

            # Optional per-shot character filter; defaults to all bound characters in the run
            req_cids = item.get("character_ids") or item.get("characters")
            if isinstance(req_cids, list) and req_cids:
                req_set = {str(x).strip().lower() for x in req_cids if str(x).strip()}
                shot_char_refs = [
                    r
                    for r in bound_char_refs
                    if str(r.get("pack_id", "")).lower() in req_set or str(r.get("owner_name", "")).lower() in req_set
                ] or list(bound_char_refs)
                shot_char_auds = (
                    [
                        a
                        for a in bound_char_audios
                        if str(a.get("pack_id", "")).lower() in req_set or str(a.get("canonical_name", "")).lower() in req_set
                    ]
                    or list(bound_char_audios)
                )
            else:
                shot_char_refs = [dict(r) for r in bound_char_refs]
                shot_char_auds = [dict(a) for a in bound_char_audios]

            dep_ids: list[str] = []
            vid_refs: list[dict[str, Any]] = []
            if kf_prompt:
                dep_id = f"keyframe_{sid}"
                dep_ids.append(dep_id)
                design_refs = [dict(r) for r in shot_char_refs]
                if extra_ref_specs:
                    design_refs.extend(_resolve_source_ref_specs(state, extra_ref_specs))
                design_ref_clause = (
                    f"严格以 {_format_ref_image_binding(design_refs)} 为参考依据；"
                    if design_refs
                    else ""
                )
                style_clause = f"画风约束：{style_desc}；" if style_desc else ""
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
                        "prompt": f"{ar} 参考图：{design_ref_clause}{style_clause}{kf_prompt}；保持画面清晰无字幕无水印无乱码文字。",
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

            vid_auds = [dict(a) for a in shot_char_auds] if want_audio else []
            item_speakers = []
            if isinstance(item.get("speakers"), list):
                item_speakers = [str(x).strip() for x in item["speakers"] if str(x).strip()]
            elif item.get("speaker"):
                item_speakers = [str(item["speaker"]).strip()]

            # Ground reference indices explicitly inside prompt when caller didn't include [参考图...]
            prompt = base_prompt
            prefix_parts: list[str] = []
            if vid_refs and "[参考图" not in prompt:
                prefix_parts.append(f"严格参考 {_format_ref_image_binding(vid_refs)} 保持角色外观、服装、头身比例与场景画风高度一致")
            if vid_auds and "[参考音频" not in prompt:
                prefix_parts.append(f"角色配音音色严格对齐 {_format_ref_audio_binding(vid_auds)}")
            if prefix_parts:
                prompt = "；".join(prefix_parts) + "。\n" + prompt
            if "无字幕" not in prompt and "无水印" not in prompt:
                prompt = prompt + "；保持无字幕、无水印、无看板乱码文字。"

            gen_mode = "多图配干声重拍" if want_audio else ("定妆图生视频" if vid_refs else "文生视频")
            routes = _resolve_video_routes(policy, gen_mode, "low", dur, res, ar, "用角色预装干声说新台词" if want_audio else "纯音乐后期贴回")
            new_shot_obj: dict[str, Any] = {
                "shot_id": sid,
                "index": next_idx,
                "title": title,
                "segment_label": seg_label,
                "duration_sec": dur,
                "importance": "常规动作",
                "generation_mode": gen_mode,
                "shot_state": "generate",
                "status": "pending",
                "is_hero_smoke_shot": False,
                "depends_on_design_id": dep_ids[0] if dep_ids else None,
                "depends_on_design_ids": dep_ids,
                "ref_images": vid_refs,
                "ref_audios": vid_auds,
                "prompt": prompt,
                "visual_summary": base_prompt,
                "dialogue_text": str(item.get("dialogue") or item.get("new_dialogue") or "").strip(),
                "adapter_routes": routes,
                "attempts": [],
            }
            if item_speakers:
                new_shot_obj["speakers"] = item_speakers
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

        # Insert cleanly at replace_shot_id / insert_after position (or append by default)
        shots_list = state.setdefault("video_shots", [])
        seq_list = state["post_assembly"].setdefault("video_sequence", [])
        anchor_sid = replace_sid or insert_after_sid
        if replace_sid:
            for existing_sh in shots_list:
                if existing_sh["shot_id"] == replace_sid:
                    existing_sh["shot_state"] = "skip"
                    existing_sh["status"] = "skipped"
                    break

        inserted_pos = None
        if anchor_sid:
            for i_s, existing_sh in enumerate(shots_list):
                if existing_sh["shot_id"] == anchor_sid:
                    inserted_pos = i_s + 1
                    break
        if inserted_pos is not None:
            shots_list[inserted_pos:inserted_pos] = new_shots
        else:
            shots_list.extend(new_shots)

        seq_pos = None
        if anchor_sid:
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
        for d in state.get("design_image_stage", []):
            if isinstance(d.get("bind_to_shots"), list):
                d["bind_to_shots"] = [sid for sid in d["bind_to_shots"] if sid not in rm_set]

    elif stage == "reorder_shots":
        raw_order = payload.get("shot_ids") or payload.get("order") or []
        if not isinstance(raw_order, list) or not raw_order:
            raise ValueError("reorder_shots requires a non-empty 'shot_ids' list")
        order_ids = [str(x).strip() for x in raw_order if str(x).strip()]
        shots_by_id = {s["shot_id"]: s for s in state.get("video_shots", [])}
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
        else:
            shot = next((s for s in state.get("video_shots", []) if s["shot_id"] == target_id), None)
            if shot is None:
                raise KeyError(f"Unknown shot_id or design_id: {target_id}")
            idx_t, tk = _pick_take(list(shot.get("takes") or []))
            shot["active_take_index"] = idx_t
            shot["status"] = "completed"
            shot["shot_state"] = "generate"
            shot["generated_local_path"] = tk.get("local_path")
            shot["result_url"] = tk.get("result_url")
            shot["model_used"] = tk.get("model")
            shot["route_used"] = tk.get("route_used")
            shot["task_id"] = tk.get("task_id")
            if tk.get("duration_actual_sec") is not None:
                shot["duration_actual_sec"] = tk["duration_actual_sec"]
            shot.pop("repair_note", None)
            shot["latest_qc_report"] = _active_shot_qc(shot, state)

    else:
        raise ValueError(f"Unsupported patch stage: {stage}")

    _recompute_summary(state)
    if persist:
        save_run_state(state)
    return state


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


def _build_readable_shot(sh: dict[str, Any], state: dict[str, Any], idx_1based: int) -> dict[str, Any]:
    intro, sections = _parse_prompt_sections(sh.get("prompt") or "")
    visual = str(sh.get("visual_summary") or "").strip()
    inline_dialogue = ""

    if sh.get("shot_state") == "reuse_clean":
        visual = "保留原片本镜画面，不重新生成。"
    elif sh.get("shot_state") == "skip":
        visual = "已跳过本镜，不计入成片。"
    elif not visual:
        for k in (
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
    sub_entry = next((x for x in (state.get("subtitles") or []) if x.get("shot_id") == sh.get("shot_id") and x.get("text")), None)
    if not dialogue:
        if inline_dialogue:
            dialogue = inline_dialogue
        elif sections.get("动态回填剧本与台词"):
            dialogue = _clean_human_sentence(sections["动态回填剧本与台词"])
        elif sub_entry:
            dialogue = str(sub_entry["text"]).strip()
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
        for bc in state.get("bound_characters") or []:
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
        "ref_images_count": sum(1 for r in (sh.get("ref_images") or []) if r.get("local_path") or r.get("uploaded_url") or r.get("stage_ref")),
        "has_audio": bool((sh.get("adapter_routes") or {}).get("primary", {}).get("params", {}).get("sound")),
        "generated_local_path": sh.get("generated_local_path"),
        "result_url": sh.get("result_url"),
        "source_clip_local": sh.get("source_clip_local"),
        "model_used": sh.get("model_used"),
        "route_used": sh.get("route_used"),
        "active_task_id": sh.get("active_task_id"),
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
    if available is None:
        available = lambda value: bool(value and Path(str(value)).is_file())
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
            artifacts.append(
                {
                    "id": f"frame:{sf.get('frame_id')}",
                    "folder": "refs",
                    "folder_label": "参考图与抽帧",
                    "kind": "image",
                    "label": sf.get("label") or sf.get("frame_id"),
                    "sub": f"原片抽帧 · {sf.get('timestamp_sec', 0)}s",
                    "local_path": lp,
                    "url": None,
                    "status": "confirmed",
                    "ref_token": sf.get("ref_token") or f"frame:{sf.get('frame_id')}",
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
        if lp or url or d.get("status") in ("pending", "pending_repair", "running"):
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
                    "prompt": d.get("prompt") or "",
                    "repair_note": d.get("repair_note") or "",
                    "bind_to_shots": d.get("bind_to_shots") or ([d["shot_id"]] if d.get("shot_id") else []),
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
        "conversation_id": state.get("conversation_id"),
        "updream_project_id": state.get("updream_project_id"),
        "updream_project_url": state.get("updream_project_url"),
        "updream_project_name": state.get("updream_project_name"),
        "phase": state.get("phase", "PLAN"),
        "overview": {
            "title": state.get("blueprint_title") or "视频创作方案",
            "topic": (state.get("topic") or "").strip(),
            "aspect_ratio": state.get("aspect_ratio", "16:9"),
            "resolution": state.get("resolution", "480p"),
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
        "artifacts": artifacts,
        "qc_reports": (state.get("qc_reports") or [])[-20:],
        "post_outputs": state.get("post_outputs") or [],
        "updated_at": state.get("updated_at"),
    }

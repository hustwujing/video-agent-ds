#!/usr/bin/env python3
"""统一三类视频 Agent 模板两阶段编译器（v2.1）：

支持两种模式：
1. compile（默认，兼容旧 CLI 参数）：
   将模型无关的 v2 模板 × 共享角色/小队库 × 平台模型适配层 编译为干净、无伪 URI 污染的
   `template.execution_plan/v2`（同时可选生成初始运行态 `run_state.json`）。
   - Prompt 内严禁出现任何 `pending_upload://` / `local://` / 本地路径，全部统一映射为
     `[参考视频1]`、`[参考图1..N]`、`[参考音频1..N]`，与结构化 `ref_videos`/`ref_images`/`ref_audios`
     按 1-based `ref_index` 严格 1:1 对齐。
   - 所有 3 大类（纯视觉替换 / 借壳改写 2B & 2C / 角色自由演绎）均产出结构化 `design_image_stage.ref_images`、
     完整 `video_shots[].ref_images`（含场景空镜、NPC 配角、定妆图占位与角色多视角图）以及单镜返修模板。
   - 修复串角、NPC 漏绑、原声版错植道具、原始 Slot_* 泄漏、2C 单人镜串入未出场角色、短镜路由重复、
     变体时长冲突与竖屏字幕位置矛盾。

2. hydrate（二阶段动态回填）：
   在 LLM 编剧输出 JSON 与定妆生图阶段返回真实资产后，把台词/时间码剧本/方向视角切换/字幕事件
   与定妆图真实 URL 回填到 `execution_plan.json`，产出零占位、可直接投喂 `updream generate` 的终版计划。
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BLUEPRINTS_DIR = ROOT / "blueprints"
CHARS_DIR = ROOT / "characters"
SHARED_DIR = ROOT / "shared_assets"
ADAPTER_POLICY_PATH = ROOT / "platform" / "model_adapter_policy.json"

ASPECT_RATIO_MAP = {
    "16:9 横屏": "16:9",
    "9:16 竖屏": "9:16",
    "1:1 方形": "1:1",
    "4:3": "4:3",
    "21:9": "21:9",
}


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _render_template(tpl: str, mapping: dict[str, str]) -> str:
    out = tpl
    for k, v in mapping.items():
        out = out.replace("{{" + k + "}}", v)
    leftover = re.findall(r"\{\{([^}]+)\}\}", out)
    if leftover:
        raise RuntimeError(f"提示词渲染后仍存在未替换占位符: {sorted(set(leftover))}")
    return out


def _calc_duration(duration_sec: float, duration_mode: str) -> int:
    if duration_mode == "auto_minus_one":
        return -1
    if duration_mode == "round_clamp_2_30":
        return max(2, min(30, int(round(duration_sec))))
    if duration_mode == "round_clamp_3_10":
        return max(3, min(10, int(round(duration_sec))))
    if duration_mode == "round_clamp_4_30":
        return max(4, min(30, int(round(duration_sec))))
    if duration_mode == "round_clamp_4_15":
        return max(4, min(15, int(round(duration_sec))))
    if duration_mode == "round_clamp_5_15":
        return max(5, min(15, int(round(duration_sec))))
    return max(4, int(round(duration_sec)))


def _resolve_asset_status(base_dir: Path | None, rel_path: str | None, cloud_asset_id: str | None) -> tuple[str, str | None]:
    """返回 (asset_status, local_abs_path)。"""
    if base_dir and rel_path:
        cand = (base_dir / rel_path).resolve()
        if cand.exists():
            return "local_ready", str(cand)
    if cloud_asset_id:
        if cloud_asset_id.startswith("https://") or cloud_asset_id.startswith("http://"):
            return "cloud_ready", None
        if cloud_asset_id.startswith("local_asset://"):
            return "local_missing", None
    return "pending_upload", None


def _parse_pack_spec(pack_spec: str) -> tuple[str, str | None]:
    """解析 `pack_id` 或 `pack_id#variant_id` 语法。"""
    raw = pack_spec.strip()
    if "#" in raw:
        left, right = raw.split("#", 1)
        if left.strip() and right.strip():
            return left.strip(), right.strip()
    return raw, None


def _format_persona_summary(persona: dict[str, Any] | None) -> str:
    """仅拼接有真实内容的字段；全部留空时返回空字符串，严禁输出「性格：；口癖：；禁忌：」。"""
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


def _load_char_or_squad(pack_spec: str) -> list[dict[str, Any]]:
    """加载单角色或自动展开多人小队（全库统一 v2 结构，支持 `#variant_id` 显式变体指定）。"""
    pack_id, explicit_variant = _parse_pack_spec(pack_spec)
    cdir = CHARS_DIR / pack_id
    mp = cdir / "manifest.json"
    if not mp.exists():
        raise FileNotFoundError(f"共享角色/小队包不存在: {mp}")
    data = _load_json(mp)
    if data.get("entry_type") == "多人小队":
        members: list[dict[str, Any]] = []
        for mid in data["member_pack_ids"]:
            members.extend(_load_char_or_squad(mid))
        return members

    va = data["visual_anchors"]
    persona_summary = _format_persona_summary(data.get("persona"))

    default_domain = data["visual_domain"]

    def _hydrate_views(raw_views: list[dict[str, Any]], variant_id: str, variant_label: str, v_domain: str) -> list[dict[str, Any]]:
        out_v: list[dict[str, Any]] = []
        for v in raw_views:
            st, local_p = _resolve_asset_status(cdir, v.get("path"), v.get("cloud_asset_id"))
            out_v.append({
                **v,
                "pack_id": data["pack_id"],
                "canonical_name": data["canonical_name"],
                "variant_id": variant_id,
                "variant_label": variant_label,
                "visual_domain": v_domain,
                "asset_status": st,
                "local_path": local_p,
            })
        return out_v

    views = _hydrate_views(data.get("views", []), "default", f"默认（{default_domain}）", default_domain)

    style_variants: list[dict[str, Any]] = []
    for sv in data.get("style_variants", []):
        sv_id = sv["variant_id"]
        sv_label = sv["label"]
        sv_dom = sv["visual_domain"]
        style_variants.append({
            **sv,
            "views": _hydrate_views(sv.get("views", []), sv_id, sv_label, sv_dom),
        })

    audios: list[dict[str, Any]] = []
    for a in data.get("preloaded_audio", []):
        st, local_p = _resolve_asset_status(cdir, a.get("path"), a.get("cloud_asset_id"))
        audios.append({
            **a,
            "pack_id": data["pack_id"],
            "canonical_name": data["canonical_name"],
            "asset_status": st,
            "local_path": local_p,
        })

    return [
        {
            "pack_id": data["pack_id"],
            "canonical_name": data["canonical_name"],
            "visual_domain": default_domain,
            "safety_risk_tier": data.get("safety_risk_tier", "low"),
            "supports_dub_reshoot": data.get("supports_dub_reshoot", bool(audios)),
            "views": views,
            "default_views": views,
            "style_variants": style_variants,
            "explicit_variant_id": explicit_variant,
            "active_variant_id": "default",
            "active_variant_label": f"默认（{default_domain}）",
            "appearance_features": va["appearance_features"],
            "absolute_proportions": va["absolute_proportions"],
            "preloaded_audio": audios,
            "persona_summary": persona_summary,
        }
    ]


def _apply_character_variant(
    char: dict[str, Any],
    target_visual_domain: str | None = None,
    bridge_mode: str | None = None,
    has_style_override: bool = False,
) -> dict[str, Any]:
    """为角色在整次编译内锁定唯一画风/形态变体，确保同镜与跨镜绝不混用不同画风或服装。"""
    svs = char.get("style_variants") or []
    explicit = char.get("explicit_variant_id")

    chosen: dict[str, Any] | None = None
    if explicit:
        if explicit == "default":
            chosen = None
        else:
            for sv in svs:
                if sv["variant_id"] == explicit or sv["label"] == explicit:
                    chosen = sv
                    break
            if chosen is None:
                avail = ["default", *[sv["variant_id"] for sv in svs]]
                raise ValueError(f"角色 '{char['pack_id']}' 不存在变体 '{explicit}'，可选: {avail}")
    elif (
        target_visual_domain
        and not has_style_override
        and bridge_mode not in ("保留角色原画风破次元贴入", "全片统一转成角色画风")
        and char.get("visual_domain") != target_visual_domain
    ):
        # 仅当存在匹配的「画风变体」时自动切换；「形态/换装变体」绝不静默自动触发
        for sv in svs:
            if sv.get("variant_type") == "画风变体" and sv.get("visual_domain") == target_visual_domain and sv.get("views"):
                chosen = sv
                break

    if chosen is not None:
        char["active_variant_id"] = chosen["variant_id"]
        char["active_variant_label"] = chosen["label"]
        char["visual_domain"] = chosen["visual_domain"]
        char["views"] = chosen["views"]
        if chosen.get("appearance_features"):
            char["appearance_features"] = chosen["appearance_features"]
        if chosen.get("absolute_proportions"):
            char["absolute_proportions"] = chosen["absolute_proportions"]
    else:
        char["active_variant_id"] = "default"
        char["active_variant_label"] = f"默认（{char['visual_domain']}）"
        char["views"] = char.get("default_views", char.get("views", []))
    return char


def _pick_views(char: dict[str, Any], rec_tags: list[str], max_views: int = 2) -> list[dict[str, Any]]:
    active_vid = char.get("active_variant_id", "default")
    pool = [v for v in char.get("views", []) if v.get("variant_id", "default") == active_vid] or char.get("views", [])
    by_tag = {v["role_tag"]: v for v in pool}
    picked: list[dict[str, Any]] = []
    for t in rec_tags:
        if t in by_tag:
            picked.append(by_tag[t])
            if len(picked) >= max_views:
                break
    if not picked and pool:
        picked.append(pool[0])
    return picked


def _build_image_routes(policy: dict[str, Any], route_key: str, aspect_ratio: str) -> dict[str, Any]:
    raw = policy["image_routes"][route_key]
    global_img_map = policy["updream_field_map"]["image"]
    out: dict[str, Any] = {}
    for tier in ("primary", "fallback_1", "fallback_2"):
        rc = raw[tier]
        fmap = rc.get("updream_field_map") or global_img_map
        params = dict(rc.get("params", {}))
        params[fmap.get("aspect_ratio", "ratio")] = aspect_ratio
        out[tier] = {
            "model": rc["model"],
            "params": params,
            "updream_field_map": fmap,
        }
    return out


def _resolve_video_routes(
    policy: dict[str, Any],
    gen_mode: str,
    safety_tier: str,
    duration_sec: float,
    resolution: str,
    aspect_ratio: str,
    low_balance: bool = False,
) -> dict[str, Any]:
    """平台模型适配层路由编译（严格校验异模型唯一性、模型真实参数与 low_credit_explicit_duration 降级）。"""
    mode_routes = policy["video_routes"][gen_mode]
    risk_bucket = "high_risk" if safety_tier in ("high_tactical_ip", "high_copyright_ip", "medium_live_action") else "standard"
    bucket = mode_routes[risk_bucket]
    short_thresh = float(policy["preprocess_rules"]["short_clip_threshold_sec"])
    is_short = gen_mode == "原片视觉换角" and duration_sec < short_thresh

    source_chain = bucket["short_clip_chain"] if (is_short and "short_clip_chain" in bucket) else bucket
    cli_video_map = policy["updream_field_map"]["video"]["by_generate_type"]
    ref_limits = policy["updream_field_map"]["model_reference_limits"]
    low_bal_cfg = policy["low_credit_explicit_duration"]
    low_bal_mode = low_bal_cfg["fallback_duration_mode"]

    resolved: dict[str, Any] = {}
    seen_models: set[str] = set()
    for tier in ("primary", "fallback_1", "fallback_2"):
        rc = source_chain[tier]
        if rc["model"] in seen_models:
            raise RuntimeError(f"适配层路由模型重复: mode={gen_mode}, risk={risk_bucket}, short={is_short}, dup={rc['model']}")
        seen_models.add(rc["model"])

        ar = "adaptive" if rc["aspect_ratio_mode"] == "adaptive" else aspect_ratio
        dur_mode = rc["duration_mode"]
        if low_balance and dur_mode == "auto_minus_one":
            dur_mode = low_bal_mode

        params: dict[str, Any] = {
            "generate_type": rc["generate_type"],
            "aspect_ratio": ar,
            "duration": _calc_duration(duration_sec, dur_mode),
            **rc.get("extra_params", {}),
        }
        if "resolution_map" in rc:
            params["resolution"] = rc["resolution_map"].get(resolution, resolution)
        if "mode_map" in rc:
            params["mode"] = rc["mode_map"].get(resolution, "pro")

        resolved[tier] = {
            "model": rc["model"],
            "params": params,
            "updream_field_map": rc.get("updream_field_map") or cli_video_map.get(rc["generate_type"], {}),
            "reference_limits": ref_limits.get(rc["model"], {}),
            "routed_by": f"risk={risk_bucket}, short_clip={is_short}, low_credit_explicit_duration={low_balance}",
        }
    return resolved


def _style_bridge_text(bp: dict[str, Any], chars: list[dict[str, Any]], override_style: dict[str, Any] | None) -> tuple[bool, str]:
    base_style = bp["base_visual_style"]
    cross_domain = any(c["visual_domain"] != base_style for c in chars)
    bridge_mode = bp["default_cross_style_bridge"]
    if override_style:
        return True, f"全片统一采用共享画风「{override_style['name']}」：{override_style['prompt_desc']}"
    if not cross_domain:
        return False, f"保持统一画风（{bp['base_visual_style_desc']}）"
    if bridge_mode == "保留角色原画风破次元贴入":
        return True, (
            f"采用「保留角色原画风破次元贴入」策略：保留角色自身画风与轮廓辨识度，"
            f"仅让原场景光影与地面阴影自然映射在角色身上，制造高反差破次元喜剧感（底图基准：{bp['base_visual_style_desc']}）"
        )
    if bridge_mode == "全片统一转成角色画风":
        doms = sorted({c["visual_domain"] for c in chars})
        return True, f"采用「全片统一转成角色画风」策略：全片场景与道具统一转为 {'/'.join(doms)} 画风并与角色视觉融为一体"
    return True, (
        f"采用「保角色比例只融原片光影」策略：场景保持{bp['base_visual_style_desc']}，光影笔触自然过渡至角色，"
        "但以参考图为最高视觉依据，严禁拉长畸变角色自身比例"
    )


def _index_refs(items: list[dict[str, Any]], prefix: str) -> list[dict[str, Any]]:
    """为参考素材分配 1-based ref_index 与 [参考图N]/[参考音频N]/[参考视频N] 标签。"""
    indexed: list[dict[str, Any]] = []
    for i, it in enumerate(items, start=1):
        entry = dict(it)
        entry["ref_index"] = i
        entry["ref_tag"] = f"[{prefix}{i}]"
        indexed.append(entry)
    return indexed


def _format_ref_list(indexed_items: list[dict[str, Any]]) -> str:
    parts = []
    for it in indexed_items:
        label = it.get("label") or it.get("role_tag") or it.get("name") or it.get("direction") or it.get("kind", "参考素材")
        desc = it.get("desc", "")
        parts.append(f"{it['ref_tag']}（{label}{('：' + desc) if desc else ''}）")
    return "、".join(parts)


def _char_summary_pair(chars: list[dict[str, Any]]) -> tuple[str, str]:
    dedup: list[dict[str, Any]] = []
    seen: set[str] = set()
    for c in chars:
        if c["pack_id"] not in seen:
            dedup.append(c)
            seen.add(c["pack_id"])
    feats = "；".join(f"{c['canonical_name']}（{c['appearance_features']}）" for c in dedup)
    props = "；".join(f"{c['canonical_name']}：{c['absolute_proportions']}" for c in dedup)
    return feats, props


def _slot_anchor_safe(shot: dict[str, Any], slot_id: str, slot_meta_map: dict[str, dict[str, Any]]) -> str:
    anchor = shot.get("slot_anchors", {}).get(slot_id)
    if anchor:
        return anchor
    meta = slot_meta_map.get(slot_id, {})
    return meta.get("original_anchor") or meta.get("role_name") or "未指定替换对象"


def _build_initial_run_state(plan: dict[str, Any]) -> dict[str, Any]:
    shots_state: dict[str, Any] = {}
    for s in plan["video_shots"]:
        is_reuse = s["action"] == "直接复用原片（0 成本）"
        shots_state[s["shot_id"]] = {
            "action_override": "reuse_clean" if is_reuse else "generate",
            "status": "reused" if is_reuse else "pending",
            "is_hero_smoke_shot": bool(s.get("is_hero_smoke_shot")),
            "node_id": None,
            "attempts": [],
            "selected_take": None,
            "local_path": s.get("source_clip_local") if is_reuse else None,
        }
    return {
        "schema_version": "template.run_state/v1",
        "blueprint_id": plan["blueprint_id"],
        "variant_id": plan["variant_id"],
        "resolution": plan["resolution"],
        "project_id": None,
        "hydration_status": plan["hydration_status"],
        "smoke_test_shot_id": plan["summary"]["hero_smoke_shot_id"],
        "smoke_test_gate": "not_started",
        "require_explicit_user_approval": True,
        "design_images": {
            d["design_id"]: {"status": "pending", "node_id": None, "result_url": None, "local_path": None}
            for d in plan["design_image_stage"]
        },
        "shots": shots_state,
    }


def compile_template(
    blueprint_dir: Path,
    variant_id: str,
    slot_args: dict[str, str],
    topic: str,
    resolution: str,
    style_id: str,
    export_profile: str,
    low_balance: bool = False,
    editing_preset_id: str = "",
) -> dict[str, Any]:
    bp = _load_json(blueprint_dir / "manifest.json")
    if bp.get("schema_version") not in ("template.blueprint/v2", "template.blueprint/v3"):
        raise ValueError(f"仅支持 schema_version=template.blueprint/v2 或 v3，当前为: {bp.get('schema_version')}")

    prompts_cfg = _load_json(blueprint_dir / bp["files"]["prompts"])["prompt_templates"]
    timeline = _load_json(blueprint_dir / bp["files"]["timeline"])
    policy = _load_json(ADAPTER_POLICY_PATH)
    styles_map = {s["style_id"]: s for s in _load_json(SHARED_DIR / "styles.json")["styles"]}
    sub_map = {s["style_id"]: s for s in _load_json(SHARED_DIR / "subtitles.json")["styles"]}
    sfx_map = {s["asset_id"]: s for s in _load_json(SHARED_DIR / "audio_sfx.json")["items"]}
    editing_presets_map = {
        p["preset_id"]: p for p in _load_json(SHARED_DIR / "editing_presets.json")["presets"]
    }

    if variant_id not in bp["variants"]:
        raise ValueError(f"未知版本 '{variant_id}'，可选: {list(bp['variants'].keys())}")
    variant = bp["variants"][variant_id]
    tl_variant = timeline["variants"][variant["timeline_variant_key"]]
    tl_seq_map = {item["shot_id"]: item for item in tl_variant["video_sequence"]}
    slot_meta_map = {s["slot_id"]: s for s in bp.get("slots", [])}

    aspect_ratio = ASPECT_RATIO_MAP[bp["default_aspect_ratio"]]
    sound_mode = variant.get("sound_mode_override", bp["sound_mode"])
    override_style = styles_map[style_id] if style_id else None

    # 仅解析实际绑定的角色：显式 --slot 优先覆盖 slot.default_character_ref；
    # referenced_character_ids 仅用于第三类强制引用小队，绝不串角污染第二类。
    target_visual_domain = bp.get("base_visual_style")
    bridge_mode = bp.get("default_cross_style_bridge")
    slot_chars: dict[str, list[dict[str, Any]]] = {}
    for s_id, pack_id in slot_args.items():
        slot_chars[s_id] = [
            _apply_character_variant(c, target_visual_domain=target_visual_domain, bridge_mode=bridge_mode, has_style_override=bool(override_style))
            for c in _load_char_or_squad(pack_id)
        ]
    for slot in bp.get("slots", []):
        sid = slot["slot_id"]
        if sid not in slot_chars and slot.get("default_character_ref"):
            slot_chars[sid] = [
                _apply_character_variant(c, target_visual_domain=target_visual_domain, bridge_mode=bridge_mode, has_style_override=bool(override_style))
                for c in _load_char_or_squad(slot["default_character_ref"])
            ]

    all_chars: list[dict[str, Any]] = []
    seen_char_ids: set[str] = set()
    for clist in slot_chars.values():
        for c in clist:
            if c["pack_id"] not in seen_char_ids:
                all_chars.append(c)
                seen_char_ids.add(c["pack_id"])
    for ref_id in bp.get("referenced_character_ids", []):
        for c in _load_char_or_squad(ref_id):
            if c["pack_id"] not in seen_char_ids:
                _apply_character_variant(c, target_visual_domain=target_visual_domain, bridge_mode=bridge_mode, has_style_override=bool(override_style))
                all_chars.append(c)
                seen_char_ids.add(c["pack_id"])

    # Effective safety risk tier
    risk_order = {"low": 0, "standard": 1, "medium_live_action": 2, "high_tactical_ip": 3, "high_copyright_ip": 3}
    effective_risk = bp.get("safety_risk_tier", "standard")
    for c in all_chars:
        cr = c.get("safety_risk_tier", "low")
        if risk_order.get(cr, 0) > risk_order.get(effective_risk, 0):
            effective_risk = cr

    cross_domain, style_bridge_desc = _style_bridge_text(bp, all_chars, override_style)
    cat = bp["template_category"]
    need_strip_audio = sound_mode in policy["preprocess_rules"]["auto_strip_audio_for_sound_modes"]

    script_stage: dict[str, Any] | None = None
    design_image_stage: list[dict[str, Any]] = []
    video_shots: list[dict[str, Any]] = []
    hydration_status = "ready_for_video_generation"

    all_char_desc, all_char_props = _char_summary_pair(all_chars)
    all_char_desc = all_char_desc or "原片默认主角"
    all_char_props = all_char_props or "保持原片自然身形比例"
    persona_lines = [f"- {c['canonical_name']}：{c['persona_summary']}" for c in all_chars if c.get("persona_summary")]
    all_persona = "\n".join(persona_lines) or "未预置角色人设卡（请结合本次主题与角色视觉设定自然演绎，勿强行编造固定口癖）"

    if cat == "纯视觉替换":
        shots_data = {s["shot_id"]: s for s in _load_json(blueprint_dir / bp["files"]["shots"])["shots"]}
        for sid in variant["shot_ids"]:
            shot = shots_data[sid]
            tl_item = tl_seq_map[sid]
            trim_in = tl_item.get("source_trim_start_ms")
            trim_out = tl_item.get("source_trim_end_ms")
            eff_dur_sec = (
                (float(trim_out) - float(trim_in)) / 1000.0
                if (trim_in is not None and trim_out is not None)
                else float(tl_item["target_duration_ms"]) / 1000.0
            )
            clip_status, clip_local = _resolve_asset_status(blueprint_dir, shot.get("clip_path"), shot.get("clean_clip_cloud_asset_id"))

            present = set(shot["present_slots"])
            active_slots = [(sl, slot_chars[sl]) for sl in sorted(slot_chars.keys()) if sl in present]
            if not active_slots and shot.get("zero_cost_reuse_when_unreplaced", True):
                video_shots.append({
                    "shot_id": sid,
                    "index": shot["index"],
                    "title": shot["title"],
                    "duration_sec": round(eff_dur_sec, 3),
                    "target_duration_ms": int(tl_item["target_duration_ms"]),
                    "source_trim_start_ms": trim_in,
                    "source_trim_end_ms": trim_out,
                    "action": "直接复用原片（0 成本）",
                    "source_clip_asset_id": shot["clean_clip_cloud_asset_id"],
                    "source_clip_local": clip_local,
                    "source_clip_status": clip_status,
                    "reason": f"本镜出场槽位 {shot['present_slots']} 未命中用户替换槽位，0 成本复用母版干净切片",
                })
                continue

            raw_imgs: list[dict[str, Any]] = []
            slot_view_groups: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []
            present_chars: list[dict[str, Any]] = []
            for sl, clist in active_slots:
                for c in clist:
                    present_chars.append(c)
                    views = _pick_views(c, shot.get("recommended_char_views", ["三视图", "正面"]))
                    slot_view_groups.append((sl, c, views))
                    for v in views:
                        raw_imgs.append({
                            "kind": "character_view",
                            "pack_id": c["pack_id"],
                            "canonical_name": c["canonical_name"],
                            "variant_id": c.get("active_variant_id", "default"),
                            "visual_domain": c.get("visual_domain", ""),
                            "role_tag": v["role_tag"],
                            "label": f"{c['canonical_name']}·{v['role_tag']}",
                            "desc": v["desc"],
                            "path": v.get("path"),
                            "local_path": v.get("local_path"),
                            "cloud_asset_id": v.get("cloud_asset_id"),
                            "asset_status": v.get("asset_status", "pending_upload"),
                        })

            indexed_videos = _index_refs(
                [{
                    "kind": "source_clip",
                    "shot_id": sid,
                    "label": f"原片切片 {sid}",
                    "desc": shot["title"],
                    "path": shot.get("clip_path"),
                    "local_path": clip_local,
                    "cloud_asset_id": shot["clean_clip_cloud_asset_id"],
                    "asset_status": clip_status,
                    "source_trim_start_ms": trim_in,
                    "source_trim_end_ms": trim_out,
                }],
                "参考视频",
            )
            indexed_imgs = _index_refs(raw_imgs, "参考图")

            ref_lines: list[str] = []
            cursor = 0
            for sl, c, views in slot_view_groups:
                anchor = _slot_anchor_safe(shot, sl, slot_meta_map)
                slice_refs = indexed_imgs[cursor : cursor + len(views)]
                cursor += len(views)
                tags_str = _format_ref_list(slice_refs)
                ref_lines.append(f"- 将「{anchor}」替换为 {tags_str} 中的「{c['canonical_name']}」")

            char_feats, char_props = _char_summary_pair(present_chars)
            replaced_set = {sl for sl, _ in active_slots}
            kept_slots = [sl for sl in shot["present_slots"] if sl not in replaced_set]
            forbidden_list = "；".join(_slot_anchor_safe(shot, sl, slot_meta_map) for sl in kept_slots) or "背景场景、灯光、道具与其余路人"

            action_text = shot["action_and_continuity"]
            for sl, clist in active_slots:
                action_text = action_text.replace("{{" + sl + "}}", "与".join(c["canonical_name"] for c in clist))
            for sl in kept_slots:
                action_text = action_text.replace("{{" + sl + "}}", _slot_anchor_safe(shot, sl, slot_meta_map))

            prompt_ctx = {
                "原片参考视频": f"{indexed_videos[0]['ref_tag']}（{shot['title']}原片切片）",
                "角色参考图": "\n".join(ref_lines),
                "替换角色名与外貌特征": char_feats,
                "角色身形比例": char_props,
                "禁止替换对象清单": forbidden_list,
                "本镜动作与连续性要求": action_text,
                "跨画风融合要求": style_bridge_desc,
            }
            prompt = _render_template(prompts_cfg["shot_video"]["template"], prompt_ctx)
            qc_prompt = (
                _render_template(
                    prompts_cfg["shot_qc_repair"]["template"],
                    {**prompt_ctx, "目标台词或剧情": "[按抽帧质检问题填入定向返修项]"},
                )
                if "shot_qc_repair" in prompts_cfg
                else None
            )
            routes = _resolve_video_routes(policy, "原片视觉换角", effective_risk, eff_dur_sec, resolution, aspect_ratio, low_balance=low_balance)
            video_shots.append({
                "shot_id": sid,
                "index": shot["index"],
                "title": shot["title"],
                "duration_sec": round(eff_dur_sec, 3),
                "target_duration_ms": int(tl_item["target_duration_ms"]),
                "source_trim_start_ms": trim_in,
                "source_trim_end_ms": trim_out,
                "importance": shot["importance"],
                "action": "原片视觉换角",
                "is_hero_smoke_shot": sid == variant["hero_smoke_shot_id"],
                "preprocess_actions": {
                    "strip_source_audio": need_strip_audio,
                    "trim_source_ms": [trim_in, trim_out] if (trim_in is not None and trim_out is not None) else None,
                    "min_ref_image_side_px": policy["preprocess_rules"]["min_ref_image_side_px"],
                },
                "ref_videos": indexed_videos,
                "ref_images": indexed_imgs,
                "ref_audios": [],
                "prompt": prompt,
                "qc_repair_prompt_template": qc_prompt,
                "adapter_routes": routes,
            })

    elif cat == "借壳改写" and bp["source_video_mode"] == "带原片切片":
        # 2B: 拆包改写（如华强买瓜）
        is_rewrite_variant = sound_mode == "用角色预装干声说新台词"
        orig_prop_name = slot_meta_map.get("Slot_Core_Prop", {}).get("default_original_prop_name", "原片核心道具")
        effective_topic = (topic or variant.get("default_original_prop_name") or orig_prop_name) if is_rewrite_variant else orig_prop_name

        kit = bp["reference_assets"]["scene_and_prop_kit"]
        kit_by_code = {x["asset_code"]: x for x in kit}
        scene_codes = variant.get("scene_kit_refs")
        scene_kit_items = [x for x in kit if x["asset_type"] == "场景空镜底图"
                           and (scene_codes is None or x["asset_code"] in scene_codes)]

        rewrite_shots = {s["shot_id"]: s for s in _load_json(blueprint_dir / bp["files"]["shots"])["shots"]}
        if is_rewrite_variant and "script_rewrite" in prompts_cfg:
            hydration_status = "needs_script_and_design_hydration"
            script_stage = {
                "stage": "script_rewrite",
                "topic": effective_topic,
                "output_schema_hint": ["shot_id", "speaker", "new_dialogue", "visual_action_note", "subtitle_hook"],
                "prompt": _render_template(
                    prompts_cfg["script_rewrite"]["template"],
                    {
                        "新道具或主题": effective_topic,
                        "替换角色名与外貌特征": all_char_desc,
                        "角色人设卡": all_persona,
                        "本镜动作与连续性要求": "\n".join(f"{sid}（{rewrite_shots[sid]['duration_sec']}秒）{rewrite_shots[sid]['rewrite_beat_goal']}" for sid in variant["shot_ids"]),
                    },
                ),
            }
            design_refs = _index_refs(
                [
                    {
                        "kind": "scene_base",
                        "asset_code": x["asset_code"],
                        "label": x["name"],
                        "desc": x["name"],
                        "cloud_asset_id": x["cloud_asset_id"],
                        "asset_status": _resolve_asset_status(blueprint_dir, x.get("path"), x.get("cloud_asset_id"))[0],
                        "local_path": _resolve_asset_status(blueprint_dir, x.get("path"), x.get("cloud_asset_id"))[1],
                    }
                    for x in scene_kit_items
                ],
                "参考图",
            )
            design_image_stage.append({
                "design_id": "design_core_prop",
                "title": f"新核心道具定妆图：{effective_topic}",
                "ref_images": design_refs,
                "prompt": _render_template(
                    prompts_cfg["design_image"]["template"],
                    {
                        "场景空镜底图": _format_ref_list(design_refs),
                        "新道具或主题": effective_topic,
                        "跨画风融合要求": style_bridge_desc,
                    },
                ),
                "adapter_routes": _build_image_routes(policy, "high_detail_scene_or_style_bridge", aspect_ratio),
            })

        shots_data = {s["shot_id"]: s for s in _load_json(blueprint_dir / bp["files"]["shots"])["shots"]}
        for sid in variant["shot_ids"]:
            shot = shots_data[sid]
            tl_item = tl_seq_map[sid]
            trim_in = tl_item.get("source_trim_start_ms")
            trim_out = tl_item.get("source_trim_end_ms")
            eff_dur_sec = (
                (float(trim_out) - float(trim_in)) / 1000.0
                if (trim_in is not None and trim_out is not None)
                else float(tl_item["target_duration_ms"]) / 1000.0
            )
            mode = shot.get("generation_mode_by_variant", {}).get(variant_id, shot["generation_mode"])
            present = list(shot["present_slots"])
            active_slots = [(sl, slot_chars[sl]) for sl in present if sl in slot_chars]
            clip_status, clip_local = _resolve_asset_status(blueprint_dir, shot.get("clip_path"), shot.get("clean_clip_cloud_asset_id"))

            if mode == "直接复用原片（0 成本）" and not any(sl in slot_args for sl in present):
                video_shots.append({
                    "shot_id": sid,
                    "index": shot["index"],
                    "title": shot["title"],
                    "duration_sec": round(eff_dur_sec, 3),
                    "target_duration_ms": int(tl_item["target_duration_ms"]),
                    "source_trim_start_ms": trim_in,
                    "source_trim_end_ms": trim_out,
                    "action": "直接复用原片（0 成本）",
                    "source_clip_asset_id": shot["clean_clip_cloud_asset_id"],
                    "source_clip_local": clip_local,
                    "source_clip_status": clip_status,
                })
                continue

            if mode == "直接复用原片（0 成本）":
                mode = "原片视觉换角"
            raw_imgs: list[dict[str, Any]] = []
            raw_auds: list[dict[str, Any]] = []
            char_groups: list[tuple[str, str, int, int]] = []  # (slot_id, display_name, start_idx, count)
            present_chars: list[dict[str, Any]] = []
            present_npc_descs: list[str] = []
            present_npc_props: list[str] = []

            # 1) 本镜出场的用户绑定角色
            for sl, clist in active_slots:
                for c in clist:
                    present_chars.append(c)
                    views = _pick_views(c, shot.get("recommended_char_views", ["三视图", "正面"]))
                    start = len(raw_imgs)
                    for v in views:
                        raw_imgs.append({
                            "kind": "character_view",
                            "slot_id": sl,
                            "pack_id": c["pack_id"],
                            "canonical_name": c["canonical_name"],
                            "variant_id": c.get("active_variant_id", "default"),
                            "visual_domain": c.get("visual_domain", ""),
                            "role_tag": v["role_tag"],
                            "label": f"{c['canonical_name']}·{v['role_tag']}",
                            "desc": v["desc"],
                            "path": v.get("path"),
                            "local_path": v.get("local_path"),
                            "cloud_asset_id": v.get("cloud_asset_id"),
                            "asset_status": v.get("asset_status", "pending_upload"),
                        })
                    char_groups.append((sl, c["canonical_name"], start, len(views)))
                    if mode == "多图配干声重拍" and c.get("preloaded_audio"):
                        a0 = c["preloaded_audio"][0]
                        raw_auds.append({
                            "kind": "character_audio",
                            "slot_id": sl,
                            "pack_id": c["pack_id"],
                            "canonical_name": c["canonical_name"],
                            "label": f"{c['canonical_name']}预装干声",
                            "desc": a0.get("desc", ""),
                            "audio_id": a0["audio_id"],
                            "duration_sec": a0.get("duration_sec"),
                            "path": a0.get("path"),
                            "local_path": a0.get("local_path"),
                            "cloud_asset_id": a0.get("cloud_asset_id"),
                            "asset_status": a0.get("asset_status", "pending_upload"),
                        })

            # 2) 重拍模式下，自动补齐本镜未替换固定 NPC 配角的 kit 图像与干声（彻底修复 shot_03 空数组！）
            if mode == "多图配干声重拍":
                for sl in present:
                    if sl in slot_chars:
                        continue
                    smeta = slot_meta_map.get(sl, {})
                    npc_img_codes = shot.get("default_kit_refs_by_slot", {}).get(sl, smeta.get("default_npc_kit_refs", []))
                    npc_aud_codes = smeta.get("default_npc_audio_refs", [])
                    if npc_img_codes:
                        start = len(raw_imgs)
                        for code in npc_img_codes:
                            kitem = kit_by_code[code]
                            st, lp = _resolve_asset_status(blueprint_dir, kitem.get("path"), kitem.get("cloud_asset_id"))
                            raw_imgs.append({
                                "kind": "npc_kit_image",
                                "slot_id": sl,
                                "asset_code": code,
                                "label": kitem["name"],
                                "desc": kitem.get("desc", kitem["name"]),
                                "cloud_asset_id": kitem["cloud_asset_id"],
                                "local_path": lp,
                                "asset_status": st,
                            })
                        char_groups.append((sl, smeta.get("role_name", "固定配角"), start, len(npc_img_codes)))
                        present_npc_descs.append(f"{smeta.get('role_name', '固定配角')}（{smeta.get('original_anchor', '')}）")
                        present_npc_props.append(f"{smeta.get('role_name', '固定配角')}：保持原片自然身形比例")
                    for code in npc_aud_codes:
                        kitem = kit_by_code[code]
                        st, lp = _resolve_asset_status(blueprint_dir, kitem.get("path"), kitem.get("cloud_asset_id"))
                        raw_auds.append({
                            "kind": "npc_kit_audio",
                            "slot_id": sl,
                            "asset_code": code,
                            "label": kitem["name"],
                            "desc": kitem.get("desc", kitem["name"]),
                            "duration_sec": kitem.get("duration_sec"),
                            "cloud_asset_id": kitem["cloud_asset_id"],
                            "local_path": lp,
                            "asset_status": st,
                        })

            # 3) 重拍模式下，将场景空镜 SC01 与新道具定妆图 design_core_prop 正式纳入 ref_images 索引
            scene_start_idx = len(raw_imgs)
            scene_img_count = 0
            if mode == "多图配干声重拍":
                for x in scene_kit_items[:1]:
                    st, lp = _resolve_asset_status(blueprint_dir, x.get("path"), x.get("cloud_asset_id"))
                    raw_imgs.append({
                        "kind": "scene_base",
                        "asset_code": x["asset_code"],
                        "label": x["name"],
                        "desc": x["name"],
                        "cloud_asset_id": x["cloud_asset_id"],
                        "local_path": lp,
                        "asset_status": st,
                    })
                    scene_img_count += 1
                if is_rewrite_variant and "Slot_Core_Prop" in present:
                    raw_imgs.append({
                        "kind": "design_image_output",
                        "design_id": "design_core_prop",
                        "stage_ref": "design:design_core_prop",
                        "label": f"新道具定妆图（{effective_topic}）",
                        "desc": f"由定妆生图阶段 design_core_prop 产出的「{effective_topic}」定妆参考图",
                        "cloud_asset_id": None,
                        "local_path": None,
                        "asset_status": "pending_design_output",
                    })
                    scene_img_count += 1

            indexed_imgs = _index_refs(raw_imgs, "参考图")
            indexed_auds = _index_refs(raw_auds, "参考音频")
            indexed_videos = (
                _index_refs(
                    [{
                        "kind": "source_clip",
                        "shot_id": sid,
                        "label": f"原片切片 {sid}",
                        "desc": shot["title"],
                        "path": shot.get("clip_path"),
                        "local_path": clip_local,
                        "cloud_asset_id": shot["clean_clip_cloud_asset_id"],
                        "asset_status": clip_status,
                        "source_trim_start_ms": trim_in,
                        "source_trim_end_ms": trim_out,
                    }],
                    "参考视频",
                )
                if mode == "原片视觉换角"
                else []
            )

            # 按实际出场人物生成特征描述与参考图映射行
            c_feats, c_props = _char_summary_pair(present_chars)
            shot_char_feats = "；".join([x for x in [c_feats, *present_npc_descs] if x]) or "本镜原片人物"
            shot_char_props = "；".join([x for x in [c_props, *present_npc_props] if x]) or "保持自然写实身形比例"

            ref_lines = []
            for sl, cname, start, cnt in char_groups:
                anchor = _slot_anchor_safe(shot, sl, slot_meta_map)
                slice_refs = indexed_imgs[start : start + cnt]
                if mode == "原片视觉换角":
                    ref_lines.append(f"- 将「{anchor}」替换为 {_format_ref_list(slice_refs)} 中的「{cname}」")
                else:
                    ref_lines.append(f"- 「{cname}」对应 {_format_ref_list(slice_refs)}")
            char_ref_text = "\n".join(ref_lines) or "参考本镜出场人物"
            scene_refs_slice = indexed_imgs[scene_start_idx : scene_start_idx + scene_img_count]
            scene_ref_text = _format_ref_list(scene_refs_slice) or "街头摊位固定环境"
            aud_ref_text = _format_ref_list(indexed_auds) or "保持清晰自然对白人声"

            # 动作与槽位替换（只替本镜实际绑定角色，不把未改写的原声版塞算力卡）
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

            # 禁止替换对象清单：绝不泄漏 Slot_*，且在改词版中自动剔除正在改写的 Slot_Core_Prop
            active_set = {sl for sl, _ in active_slots}
            rewritable_set = set(shot.get("rewritable_slots", [])) if is_rewrite_variant else set()
            kept_slots = [sl for sl in present if sl not in active_set and sl not in rewritable_set]
            forbidden_str = "；".join(_slot_anchor_safe(shot, sl, slot_meta_map) for sl in kept_slots) or "其他未指定替换的背景与路人"

            if mode == "原片视觉换角":
                prompt_ctx = {
                    "原片参考视频": f"{indexed_videos[0]['ref_tag']}（{shot['title']}原片切片）",
                    "角色参考图": char_ref_text,
                    "替换角色名与外貌特征": shot_char_feats,
                    "角色身形比例": shot_char_props,
                    "禁止替换对象清单": forbidden_str,
                    "本镜动作与连续性要求": action_text,
                    "跨画风融合要求": style_bridge_desc,
                }
                prompt = _render_template(prompts_cfg["shot_video_swap"]["template"], prompt_ctx)
            else:
                beat_goal = shot.get("rewrite_beat_goal", "").replace("{{新道具或主题}}", effective_topic)
                prompt_ctx = {
                    "角色参考图": char_ref_text,
                    "替换角色名与外貌特征": shot_char_feats,
                    "角色身形比例": shot_char_props,
                    "场景空镜底图": scene_ref_text,
                    "新道具或主题": effective_topic,
                    "角色预装干声": aud_ref_text,
                    "本镜动作与连续性要求": action_text,
                    "目标台词或剧情": f"[待 hydrate 回填 script_rewrite {sid} 台词；默认节奏目标：{beat_goal}]",
                    "禁止替换对象清单": forbidden_str,
                    "跨画风融合要求": style_bridge_desc,
                }
                prompt = _render_template(prompts_cfg["shot_video_dub_reshoot"]["template"], prompt_ctx)

            qc_prompt = (
                _render_template(
                    prompts_cfg["shot_qc_repair"]["template"],
                    {
                        "角色参考图": char_ref_text,
                        "替换角色名与外貌特征": shot_char_feats,
                        "角色身形比例": shot_char_props,
                        "场景空镜底图": scene_ref_text,
                        "角色预装干声": aud_ref_text if indexed_auds else "原片同步对白",
                        "禁止替换对象清单": forbidden_str,
                        "本镜动作与连续性要求": action_text,
                        "目标台词或剧情": "[按抽帧质检问题填入定向返修项]",
                        "跨画风融合要求": style_bridge_desc,
                    },
                )
                if "shot_qc_repair" in prompts_cfg
                else None
            )

            routes = _resolve_video_routes(policy, mode, effective_risk, eff_dur_sec, resolution, aspect_ratio, low_balance=low_balance)
            video_shots.append({
                "shot_id": sid,
                "index": shot["index"],
                "title": shot["title"],
                "duration_sec": round(eff_dur_sec, 3),
                "target_duration_ms": int(tl_item["target_duration_ms"]),
                "source_trim_start_ms": trim_in,
                "source_trim_end_ms": trim_out,
                "importance": shot["importance"],
                "action": mode,
                "is_hero_smoke_shot": sid == variant["hero_smoke_shot_id"],
                "depends_on_design_ids": ["design_core_prop"] if (mode == "多图配干声重拍" and is_rewrite_variant and "Slot_Core_Prop" in present) else [],
                "pending_stage_fields": ["new_dialogue"] if mode == "多图配干声重拍" else [],
                "preprocess_actions": {
                    "strip_source_audio": need_strip_audio if mode == "原片视觉换角" else False,
                    "trim_source_ms": [trim_in, trim_out] if (mode == "原片视觉换角" and trim_in is not None and trim_out is not None) else None,
                    "min_ref_image_side_px": policy["preprocess_rules"]["min_ref_image_side_px"],
                },
                "ref_videos": indexed_videos,
                "ref_images": indexed_imgs,
                "ref_audios": indexed_auds,
                "prompt": prompt,
                "qc_repair_prompt_template": qc_prompt,
                "adapter_routes": routes,
            })

    elif cat == "借壳改写" and bp["source_video_mode"] == "无原片仅借歌曲节拍":
        # 2C: 0 原片借曲反差重写（如非凡之爱·见面就打）
        hydration_status = "needs_script_and_design_hydration"
        effective_topic = topic or "两人关系极差见面就打、抢零食互坑的反差冤家"
        scene_refs_cfg = bp["reference_assets"]["style_and_scene_refs"]
        beats_data = {b["shot_id"]: b for b in _load_json(blueprint_dir / bp["files"]["beats"])["beats"]}
        script_stage = {
            "stage": "script_rewrite",
            "topic": effective_topic,
            "output_schema_hint": ["beat_id", "keyframe_scene_desc", "motion_prompt", "subtitle_hook"],
            "prompt": _render_template(
                prompts_cfg["script_rewrite"]["template"],
                {
                    "新道具或主题": effective_topic,
                    "替换角色名与外貌特征": all_char_desc,
                    "角色人设卡": all_persona,
                        "本镜动作与连续性要求": "\n".join(f"{sid}（{beats_data[sid]['duration_sec']}秒）{beats_data[sid]['original_trope']} → {beats_data[sid]['subversion_formula']}" for sid in variant["beat_ids"]),
                },
            ),
        }
        for bid_key in variant["beat_ids"]:
            beat = beats_data[bid_key]
            tl_item = tl_seq_map[bid_key]
            eff_dur_sec = float(tl_item["target_duration_ms"]) / 1000.0

            pat_text = beat["parody_beat_pattern"]
            for sl, clist in slot_chars.items():
                pat_text = pat_text.replace("{{" + sl + "}}", "与".join(c["canonical_name"] for c in clist))
            pat_text = re.sub(r"\{\{Slot_[^}]+\}\}", "客串路人", pat_text)

            # 仅提取本拍实际出场角色（彻底修复 beat_04 单人特写塞入未出场角色的 Bug！）
            present_chars: list[dict[str, Any]] = []
            raw_char_imgs: list[dict[str, Any]] = []
            for sl in beat["present_slots"]:
                for c in slot_chars.get(sl, []):
                    present_chars.append(c)
                    for v in _pick_views(c, beat.get("recommended_char_views", ["三视图", "正面"])):
                        raw_char_imgs.append({
                            "kind": "character_view",
                            "slot_id": sl,
                            "pack_id": c["pack_id"],
                            "canonical_name": c["canonical_name"],
                            "variant_id": c.get("active_variant_id", "default"),
                            "visual_domain": c.get("visual_domain", ""),
                            "role_tag": v["role_tag"],
                            "label": f"{c['canonical_name']}·{v['role_tag']}",
                            "desc": v["desc"],
                            "path": v.get("path"),
                            "local_path": v.get("local_path"),
                            "cloud_asset_id": v.get("cloud_asset_id"),
                            "asset_status": v.get("asset_status", "pending_upload"),
                        })

            beat_char_feats, beat_char_props = _char_summary_pair(present_chars)
            beat_char_feats = beat_char_feats or "按本镜出场描述"
            beat_char_props = beat_char_props or "保持本镜人物比例"

            # 1) 定妆首帧生图阶段：角色参考图 + 场景参考图 全部结构化编号
            design_scene_imgs = [
                {
                    "kind": "scene_or_style_ref",
                    "label": x["name"],
                    "desc": x["name"],
                    "cloud_asset_id": x["cloud_asset_id"],
                    "local_path": _resolve_asset_status(blueprint_dir, x.get("path"), x.get("cloud_asset_id"))[1],
                    "asset_status": _resolve_asset_status(blueprint_dir, x.get("path"), x.get("cloud_asset_id"))[0],
                }
                for x in scene_refs_cfg
            ]
            design_all_refs = _index_refs(copy.deepcopy(raw_char_imgs) + design_scene_imgs, "参考图")
            design_char_refs = design_all_refs[: len(raw_char_imgs)]
            design_scene_refs = design_all_refs[len(raw_char_imgs) :]

            design_id = f"keyframe_{bid_key}"
            design_image_stage.append({
                "design_id": design_id,
                "shot_id": bid_key,
                "title": f"第 {beat['index']} 幕首帧定妆图：{beat['title']}",
                "ref_images": design_all_refs,
                "pending_stage_fields": ["keyframe_scene_desc"],
                "prompt": _render_template(
                    prompts_cfg["design_image"]["template"],
                    {
                        "镜头序号": str(beat["index"]),
                        "角色参考图": _format_ref_list(design_char_refs),
                        "替换角色名与外貌特征": beat_char_feats,
                        "角色身形比例": beat_char_props,
                        "目标台词或剧情": f"{beat['title']}（{effective_topic}）：{pat_text}",
                        "场景空镜底图": _format_ref_list(design_scene_refs),
                        "跨画风融合要求": style_bridge_desc,
                    },
                ),
                "adapter_routes": _build_image_routes(policy, "default_design", aspect_ratio),
            })

            # 2) 视频阶段：[参考图1] = 本幕首帧定妆图 keyframe_beat_XX，后续紧跟本幕出场角色参考图
            vid_raw_imgs = [
                {
                    "kind": "first_frame_design",
                    "design_id": design_id,
                    "stage_ref": f"design:{design_id}",
                    "label": f"第 {beat['index']} 幕首帧定妆图",
                    "desc": f"由定妆生图阶段 {design_id} 产出的本幕首帧参考图",
                    "cloud_asset_id": None,
                    "local_path": None,
                    "asset_status": "pending_design_output",
                },
                *copy.deepcopy(raw_char_imgs),
            ]
            vid_indexed_imgs = _index_refs(vid_raw_imgs, "参考图")
            vid_ref_str = _format_ref_list(vid_indexed_imgs)

            vid_prompt = _render_template(
                prompts_cfg["shot_video"]["template"],
                {
                    "镜头序号": str(beat["index"]),
                    "角色参考图": vid_ref_str,
                    "替换角色名与外貌特征": beat_char_feats,
                    "角色身形比例": beat_char_props,
                    "目标台词或剧情": f"音乐节拍点「{beat['music_cue']}」：{pat_text}",
                    "跨画风融合要求": style_bridge_desc,
                },
            )
            qc_prompt = (
                _render_template(
                    prompts_cfg["shot_qc_repair"]["template"],
                    {
                        "镜头序号": str(beat["index"]),
                        "角色参考图": vid_ref_str,
                        "替换角色名与外貌特征": beat_char_feats,
                        "角色身形比例": beat_char_props,
                        "场景空镜底图": f"{vid_indexed_imgs[0]['ref_tag']}首帧定妆构图",
                        "目标台词或剧情": "[按抽帧质检问题填入定向返修项]",
                        "跨画风融合要求": style_bridge_desc,
                    },
                )
                if "shot_qc_repair" in prompts_cfg
                else None
            )
            routes = _resolve_video_routes(policy, "定妆图生视频", effective_risk, eff_dur_sec, resolution, aspect_ratio, low_balance=low_balance)
            video_shots.append({
                "shot_id": bid_key,
                "index": beat["index"],
                "title": beat["title"],
                "duration_sec": round(eff_dur_sec, 3),
                "target_duration_ms": int(tl_item["target_duration_ms"]),
                "importance": beat["importance"],
                "action": "定妆图生视频",
                "is_hero_smoke_shot": bid_key == variant["hero_smoke_shot_id"],
                "depends_on_design_ids": [design_id],
                "pending_stage_fields": ["motion_prompt"],
                "preprocess_actions": {
                    "strip_source_audio": False,
                    "min_ref_image_side_px": policy["preprocess_rules"]["min_ref_image_side_px"],
                },
                "ref_videos": [],
                "ref_images": vid_indexed_imgs,
                "ref_audios": [],
                "prompt": vid_prompt,
                "qc_repair_prompt_template": qc_prompt,
                "adapter_routes": routes,
            })

    elif cat == "角色自由演绎":
        # 第三类：角色/角色团自由演绎（如三角洲干员小队）
        hydration_status = "needs_script_hydration"
        world = _load_json(blueprint_dir / bp["files"]["world_assets"])
        preset = world["story_presets"][0]
        effective_topic = topic or f"{preset['title']}：{preset['premise']}"
        scene_group = next(
            (sg for sg in world["permanent_scenes"] if sg["scene_group_id"] == preset["scene_group_id"]),
            world["permanent_scenes"][0],
        )
        scene_views = scene_group["views"]
        # 编剧提示词只需要方向名与语义描述，不需要 URI！
        scene_desc_summary = "；".join(f"{v['direction']}：{v['desc']}" for v in scene_views)
        scene_count = int(variant["default_scene_count"])

        script_stage = {
            "stage": "script_writer",
            "topic": effective_topic,
            "scene_group_id": scene_group["scene_group_id"],
            "scene_group": scene_group["name"],
            "available_directions": [v["direction"] for v in scene_views],
            "output_schema_hint": ["scene_id", "duration_sec", "scene_direction", "speakers", "timeline_script", "dialogue_lines", "subtitle_hook"],
            "prompt": _render_template(
                prompts_cfg["script_writer"]["template"],
                {
                    "新道具或主题": effective_topic,
                    "替换角色名与外貌特征": all_char_desc,
                    "场景空镜底图": scene_desc_summary,
                    "镜头总数": str(scene_count),
                    "角色人设卡": all_persona,
                },
            ),
        }

        squad_raw_imgs: list[dict[str, Any]] = []
        squad_raw_auds: list[dict[str, Any]] = []
        for c in all_chars:
            for v in _pick_views(c, ["三视图", "正面"], max_views=1):
                squad_raw_imgs.append({
                    "kind": "character_view",
                    "pack_id": c["pack_id"],
                    "canonical_name": c["canonical_name"],
                    "variant_id": c.get("active_variant_id", "default"),
                    "visual_domain": c.get("visual_domain", ""),
                    "role_tag": v["role_tag"],
                    "label": f"{c['canonical_name']}·{v['role_tag']}",
                    "desc": v["desc"],
                    "path": v.get("path"),
                    "local_path": v.get("local_path"),
                    "cloud_asset_id": v.get("cloud_asset_id"),
                    "asset_status": v.get("asset_status", "pending_upload"),
                })
            if c.get("preloaded_audio"):
                a0 = c["preloaded_audio"][0]
                squad_raw_auds.append({
                    "kind": "character_audio",
                    "pack_id": c["pack_id"],
                    "canonical_name": c["canonical_name"],
                    "label": f"{c['canonical_name']}预装干声",
                    "desc": a0.get("desc", ""),
                    "audio_id": a0["audio_id"],
                    "duration_sec": a0.get("duration_sec"),
                    "path": a0.get("path"),
                    "local_path": a0.get("local_path"),
                    "cloud_asset_id": a0.get("cloud_asset_id"),
                    "asset_status": a0.get("asset_status", "pending_upload"),
                })

        # 定妆生图阶段：角色三视图 + 主场景空镜（朝南）全部结构化编号入 ref_images
        design_scene_base = [
            {
                "kind": "scene_direction_view",
                "scene_group_id": scene_group["scene_group_id"],
                "direction": sv["direction"],
                "label": f"{scene_group['name']}·{sv['direction']}",
                "desc": sv["desc"],
                "cloud_asset_id": sv["cloud_asset_id"],
                "local_path": _resolve_asset_status(blueprint_dir, sv.get("path"), sv.get("cloud_asset_id"))[1],
                "asset_status": _resolve_asset_status(blueprint_dir, sv.get("path"), sv.get("cloud_asset_id"))[0],
            }
            for sv in scene_views[:2]
        ]
        design_all_refs = _index_refs(copy.deepcopy(squad_raw_imgs) + design_scene_base, "参考图")
        design_char_refs = design_all_refs[: len(squad_raw_imgs)]
        design_scene_refs = design_all_refs[len(squad_raw_imgs) :]

        design_image_stage.append({
            "design_id": "design_episode_key_visual",
            "title": "本集可选新造型/关键道具定妆图",
            "optional": True,
            "ref_images": design_all_refs,
            "prompt": _render_template(
                prompts_cfg["design_image"]["template"],
                {
                    "场景空镜底图": _format_ref_list(design_scene_refs),
                    "角色参考图": _format_ref_list(design_char_refs),
                    "新道具或主题": effective_topic,
                    "目标台词或剧情": f"展示小队围绕「{effective_topic}」的标志性开场对峙站位与道具细节",
                    "替换角色名与外貌特征": all_char_desc,
                    "角色身形比例": all_char_props,
                    "跨画风融合要求": style_bridge_desc,
                },
            ),
            "adapter_routes": _build_image_routes(policy, "default_design", aspect_ratio),
        })

        for i in range(1, scene_count + 1):
            sid = f"scene_{i:02d}"
            tl_item = tl_seq_map[sid]
            shot_dur = float(tl_item["target_duration_ms"]) / 1000.0
            sv = scene_views[(i - 1) % len(scene_views)]
            sv_status, sv_local = _resolve_asset_status(blueprint_dir, sv.get("path"), sv.get("cloud_asset_id"))
            scene_img_entry = {
                "kind": "scene_direction_view",
                "scene_group_id": scene_group["scene_group_id"],
                "direction": sv["direction"],
                "label": f"{scene_group['name']}·{sv['direction']}",
                "desc": sv["desc"],
                "cloud_asset_id": sv["cloud_asset_id"],
                "local_path": sv_local,
                "asset_status": sv_status,
            }
            # 四向场景空镜正式合并进 ref_images 末尾并分配连续 [参考图N]
            shot_imgs = _index_refs(copy.deepcopy(squad_raw_imgs) + [scene_img_entry], "参考图")
            shot_char_refs = shot_imgs[: len(squad_raw_imgs)]
            shot_scene_ref = shot_imgs[-1]
            shot_auds = _index_refs(copy.deepcopy(squad_raw_auds), "参考音频")

            char_ref_lines = "\n".join(
                f"- 「{it['canonical_name']}」对应 {it['ref_tag']}（{it['role_tag']}：{it['desc']}）"
                for it in shot_char_refs
            )
            scene_ref_str = f"{shot_scene_ref['ref_tag']}（{shot_scene_ref['label']}：{shot_scene_ref['desc']}）"
            aud_ref_str = _format_ref_list(shot_auds)

            vid_prompt = _render_template(
                prompts_cfg["shot_video"]["template"],
                {
                    "角色参考图": char_ref_lines,
                    "替换角色名与外貌特征": all_char_desc,
                    "角色身形比例": all_char_props,
                    "场景空镜底图": scene_ref_str,
                    "角色预装干声": aud_ref_str,
                    "目标台词或剧情": f"[待 hydrate 回填 script_writer {sid} 0-3s/3-7s/7-11s 时间码多切剧本；主题：{effective_topic}]",
                    "跨画风融合要求": style_bridge_desc,
                },
            )
            qc_prompt = (
                _render_template(
                    prompts_cfg["shot_qc_repair"]["template"],
                    {
                        "角色参考图": _format_ref_list(shot_char_refs),
                        "场景空镜底图": scene_ref_str,
                        "角色预装干声": aud_ref_str,
                        "目标台词或剧情": "[按抽帧质检问题填入定向返修项，如：修正构图、服装或站位连贯性]",
                        "替换角色名与外貌特征": all_char_desc,
                        "角色身形比例": all_char_props,
                        "跨画风融合要求": style_bridge_desc,
                    },
                )
                if "shot_qc_repair" in prompts_cfg
                else None
            )
            routes = _resolve_video_routes(policy, "多图配干声重拍", effective_risk, shot_dur, resolution, aspect_ratio, low_balance=low_balance)
            video_shots.append({
                "shot_id": sid,
                "index": i,
                "title": f"第 {i} 幕多切时间码镜头（{sv['direction']}视角）",
                "duration_sec": round(shot_dur, 3),
                "target_duration_ms": int(tl_item["target_duration_ms"]),
                "importance": "核心高光" if sid == variant["hero_smoke_shot_id"] else "常规动作",
                "action": "多图配干声重拍",
                "is_hero_smoke_shot": sid == variant["hero_smoke_shot_id"],
                "scene_direction": sv["direction"],
                "pending_stage_fields": ["timeline_script"],
                "preprocess_actions": {
                    "strip_source_audio": False,
                    "min_ref_image_side_px": policy["preprocess_rules"]["min_ref_image_side_px"],
                },
                "ref_videos": [],
                "ref_images": shot_imgs,
                "ref_audios": shot_auds,
                "prompt": vid_prompt,
                "qc_repair_prompt_template": qc_prompt,
                "adapter_routes": routes,
            })

    # Resolve cloud sandbox post-assembly contract
    selected_export = None
    if timeline.get("export_profiles"):
        ep_key = export_profile or next(iter(timeline["export_profiles"].keys()))
        if ep_key not in timeline["export_profiles"]:
            raise ValueError(f"未知导出配置 '{ep_key}'，可选: {list(timeline['export_profiles'].keys())}")
        selected_export = {"profile_id": ep_key, **timeline["export_profiles"][ep_key]}

    sub_ref = (selected_export or {}).get("subtitle_style_ref") or timeline.get("subtitle_style_ref")
    sub_style = sub_map.get(sub_ref) if sub_ref else None
    effective_sub_pos = (
        (selected_export or {}).get("subtitle_position")
        or (sub_style or {}).get("position")
        or timeline.get("subtitle_position")
    )

    aligned_audio_info = None
    if "aligned_audio_track_id" in variant:
        raw_track = dict(bp["reference_assets"]["aligned_audio_tracks"][variant["aligned_audio_track_id"]])
        t_st, t_lp = _resolve_asset_status(blueprint_dir, raw_track.get("path"), raw_track.get("cloud_asset_id"))
        raw_track["asset_status"] = t_st
        raw_track["local_path"] = t_lp
        if not raw_track.get("reference_only"):
            aligned_audio_info = raw_track

    resolved_tracks = []
    resolved_sfx_cues = []
    for tr in tl_variant["audio_mix"]["tracks"]:
        item = copy.deepcopy(tr)
        if tr.get("shared_bgm_ref"):
            item["resolved_shared_asset"] = sfx_map[tr["shared_bgm_ref"]]
        if tr.get("sfx_cues"):
            track_resolved_cues = []
            for cue in tr["sfx_cues"]:
                rcue = {**cue, "resolved_asset": sfx_map[cue["asset_id"]]}
                track_resolved_cues.append(rcue)
                resolved_sfx_cues.append(rcue)
            item["sfx_cues"] = track_resolved_cues
        if tr.get("aligned_audio_track_id"):
            rt = dict(bp["reference_assets"]["aligned_audio_tracks"][tr["aligned_audio_track_id"]])
            t_st, t_lp = _resolve_asset_status(blueprint_dir, rt.get("path"), rt.get("cloud_asset_id"))
            rt["asset_status"] = t_st
            rt["local_path"] = t_lp
            item["resolved_aligned_track"] = rt
        resolved_tracks.append(item)

    resolved_sub_tracks = []
    for st_tr in tl_variant.get("subtitle_tracks", []):
        tr_copy = copy.deepcopy(st_tr)
        tr_copy["resolved_style"] = sub_map.get(tr_copy["style_ref"])
        if tr_copy.get("source") == "episode_topic_banner" and topic:
            tr_copy["events"] = [
                {"shot_id": "__all__", "start_offset_ms": 0, "end_offset_ms": tl_variant["target_total_duration_ms"], "text": topic}
            ]
        resolved_sub_tracks.append(tr_copy)

    # 从 timeline.json 解析推荐剪辑预设（显式 --editing-preset 优先，其次 export_profile.editing_preset_ref，最后 timeline.default_editing_preset）
    default_preset_id = timeline.get("default_editing_preset", "")
    rec_presets = timeline.get("recommended_editing_presets", [])
    chosen_preset_id = editing_preset_id
    if not chosen_preset_id:
        if selected_export and selected_export.get("editing_preset_ref"):
            chosen_preset_id = selected_export["editing_preset_ref"]
        elif selected_export and selected_export.get("wrapper_mode") == "16:9_centered_in_9:16":
            chosen_preset_id = "edit_douyin_hook_frame"
        else:
            chosen_preset_id = default_preset_id or (rec_presets[0] if rec_presets else "")
    if chosen_preset_id and chosen_preset_id not in editing_presets_map:
        raise ValueError(f"未知剪辑预设 '{chosen_preset_id}'，可选: {list(editing_presets_map.keys())}")
    resolved_editing_preset = editing_presets_map.get(chosen_preset_id) if chosen_preset_id else None

    gen_cnt = sum(1 for s in video_shots if s["action"] != "直接复用原片（0 成本）")
    reuse_cnt = sum(1 for s in video_shots if s["action"] == "直接复用原片（0 成本）")

    plan: dict[str, Any] = {
        "schema_version": "template.execution_plan/v2",
        "hydration_status": hydration_status,
        "blueprint_id": bp["blueprint_id"],
        "blueprint_dir": str(blueprint_dir.resolve()),
        "blueprint_title": bp["title"],
        "asset_readiness": bp.get("asset_readiness", "placeholder"),
        "template_category": cat,
        "source_video_mode": bp["source_video_mode"],
        "sound_mode": sound_mode,
        "variant_id": variant_id,
        "variant_title": variant["title"],
        "resolution": resolution,
        "aspect_ratio": aspect_ratio,
        "low_credit_explicit_duration": low_balance,
        "effective_safety_risk_tier": effective_risk,
        "cross_domain_style_bridge": cross_domain,
        "style_bridge_desc": style_bridge_desc,
        "presentation_policy": bp.get("presentation_policy", {}),
        "retrieval": bp.get("retrieval", {}),
        "bound_characters": [
            {
                "pack_id": c["pack_id"],
                "canonical_name": c["canonical_name"],
                "visual_domain": c["visual_domain"],
                "active_variant_id": c.get("active_variant_id", "default"),
                "active_variant_label": c.get("active_variant_label", ""),
                "available_style_variants": [sv["variant_id"] for sv in c.get("style_variants", [])],
                "preloaded_audio_count": len(c.get("preloaded_audio", [])),
                "supports_dub_reshoot": c.get("supports_dub_reshoot", False),
            }
            for c in all_chars
        ],
        "summary": {
            "total_shots": len(video_shots),
            "generate_shots": gen_cnt,
            "reuse_clean_shots": reuse_cnt,
            "design_image_tasks": len(design_image_stage),
            "has_script_stage": script_stage is not None,
            "hero_smoke_shot_id": variant["hero_smoke_shot_id"],
            "target_total_duration_ms": tl_variant["target_total_duration_ms"],
        },
        "runtime_policies": {
            "error_handling": policy["error_handling_policy"],
            "low_credit_explicit_duration": policy["low_credit_explicit_duration"],
            "canvas_sync": policy["canvas_sync_policy"],
            "run_state_contract": policy["run_state_contract"],
        },
        "script_stage": script_stage,
        "design_image_stage": design_image_stage,
        "video_shots": video_shots,
        "post_assembly": {
            "default_editing_preset": default_preset_id,
            "recommended_editing_presets": rec_presets,
            "editing_preset": resolved_editing_preset,
            "duration_align_mode": timeline["duration_align_mode"],
            "speed_bounds": timeline.get("speed_bounds", {"min_speed_factor": 0.75, "max_speed_factor": 1.35}),
            "skip_shot_audio_policy": timeline.get("skip_shot_audio_policy"),
            "render_profiles": timeline.get("render_profiles", {}),
            "video_sequence": tl_variant["video_sequence"],
            "audio_mix_rule": tl_variant["audio_mix"]["mix_rule"],
            "ducking_db": tl_variant["audio_mix"].get("ducking_db"),
            "audio_sync_note": tl_variant["audio_mix"].get("audio_sync_note"),
            "audio_tracks": resolved_tracks,
            "aligned_audio_track": aligned_audio_info,
            "sfx_cues": resolved_sfx_cues,
            "subtitle_style": sub_style,
            "subtitle_position": effective_sub_pos,
            "subtitle_tracks": resolved_sub_tracks,
            "export_profile": selected_export,
        },
    }
    plan["run_state_seed"] = _build_initial_run_state(plan)
    return plan


def hydrate_plan(
    plan: dict[str, Any],
    script_items: list[dict[str, Any]] | None = None,
    design_assets: dict[str, dict[str, Any] | str] | None = None,
) -> dict[str, Any]:
    """二阶段动态回填：把编剧 JSON 与定妆图真实 URL/路径注入 execution_plan，生成可直接投喂执行器的终版计划。"""
    hydrated = copy.deepcopy(plan)
    bp_dir = Path(hydrated["blueprint_dir"])
    bp = _load_json(bp_dir / "manifest.json")

    script_by_id: dict[str, dict[str, Any]] = {}
    for item in script_items or []:
        key = item.get("shot_id") or item.get("beat_id") or item.get("scene_id")
        if key:
            script_by_id[key] = item

    # 第 3 类加载 world_assets 以支持按编剧输出的 scene_direction 动态切四向空镜
    dir_view_map: dict[str, dict[str, Any]] = {}
    if bp["template_category"] == "角色自由演绎" and "world_assets" in bp["files"]:
        world = _load_json(bp_dir / bp["files"]["world_assets"])
        sg_id = (hydrated.get("script_stage") or {}).get("scene_group_id")
        sg = next((g for g in world["permanent_scenes"] if g["scene_group_id"] == sg_id), world["permanent_scenes"][0])
        for v in sg["views"]:
            dir_view_map[v["direction"]] = {"scene_group_name": sg["name"], **v}

    # 1) 回填 design_image_stage（2C 首帧场景描述）
    for d in hydrated.get("design_image_stage", []):
        sid = d.get("shot_id")
        if sid and sid in script_by_id:
            sc = script_by_id[sid]
            kf_desc = sc.get("keyframe_scene_desc")
            if kf_desc:
                d["prompt"] = re.sub(
                    r"(【本幕反差定格画面】\n).*?(\n【画风与构图】)",
                    lambda m: m[1] + kf_desc + m[2],
                    d["prompt"],
                    flags=re.S,
                )
                d["pending_stage_fields"] = [f for f in d.get("pending_stage_fields", []) if f != "keyframe_scene_desc"]

    # 2) 回填 video_shots：定妆图真实资产 + 剧本对白/时间码 + 场景方向切换
    subtitle_events_hook: list[dict[str, Any]] = []
    subtitle_events_dialogue: list[dict[str, Any]] = []

    for shot in hydrated.get("video_shots", []):
        sid = shot["shot_id"]

        # 回填定妆图产出（支持 design_id 或 stage_ref="design:<id>" 两种键）
        for img in shot.get("ref_images", []):
            did = img.get("design_id")
            sref = img.get("stage_ref")
            val = None
            if design_assets:
                if sref and sref in design_assets:
                    val = design_assets[sref]
                elif did and did in design_assets:
                    val = design_assets[did]
            if val is not None:
                if isinstance(val, str):
                    if val.startswith("http://") or val.startswith("https://"):
                        img["cloud_asset_id"] = val
                        img["asset_status"] = "cloud_ready"
                    else:
                        img["local_path"] = val
                        img["asset_status"] = "local_ready"
                else:
                    if val.get("url"):
                        img["cloud_asset_id"] = val["url"]
                        img["asset_status"] = "cloud_ready"
                    if val.get("local_path"):
                        img["local_path"] = val["local_path"]
                        if img["asset_status"] == "pending_design_output":
                            img["asset_status"] = "local_ready"

        if sid not in script_by_id:
            continue
        sc = script_by_id[sid]

        # 2B 改词回填
        if sc.get("new_dialogue"):
            speaker = sc.get("speaker", "角色")
            vnote = sc.get("visual_action_note", "")
            repl = f"{speaker}台词：「{sc['new_dialogue']}」" + (f"；表演细节：{vnote}" if vnote else "")
            shot["prompt"] = re.sub(r"\[待 hydrate 回填[^\]]+\]", lambda _: repl, shot["prompt"])
            shot["pending_stage_fields"] = [f for f in shot.get("pending_stage_fields", []) if f != "new_dialogue"]

        # 2C 演动指令回填
        if sc.get("motion_prompt"):
            shot["prompt"] = re.sub(
                r"(【反差剧情与动作演动】\n).*?(\n【画风与输出约束】)",
                lambda m: m[1] + sc["motion_prompt"] + m[2],
                shot["prompt"],
                flags=re.S,
            )
            shot["pending_stage_fields"] = [f for f in shot.get("pending_stage_fields", []) if f != "motion_prompt"]

        # 第 3 类时间码剧本 + 场景方向动态切换
        if sc.get("timeline_script"):
            tscript = sc["timeline_script"]
            if isinstance(tscript, list):
                tscript = "\n".join(str(x) for x in tscript)
            shot["prompt"] = re.sub(r"\[待 hydrate 回填[^\]]+\]", lambda _: tscript, shot["prompt"])
            shot["pending_stage_fields"] = [f for f in shot.get("pending_stage_fields", []) if f != "timeline_script"]

        if sc.get("scene_direction") and sc["scene_direction"] in dir_view_map:
            new_dir = sc["scene_direction"]
            dv = dir_view_map[new_dir]
            shot["scene_direction"] = new_dir
            for img in shot.get("ref_images", []):
                if img.get("kind") == "scene_direction_view":
                    old_desc = f"{img['ref_tag']}（{img['label']}：{img['desc']}）"
                    img["direction"] = new_dir
                    img["label"] = f"{dv['scene_group_name']}·{new_dir}"
                    img["desc"] = dv["desc"]
                    img["cloud_asset_id"] = dv["cloud_asset_id"]
                    img["asset_status"], img["local_path"] = _resolve_asset_status(bp_dir, dv.get("path"), dv["cloud_asset_id"])
                    new_desc = f"{img['ref_tag']}（{img['label']}：{img['desc']}）"
                    shot["prompt"] = shot["prompt"].replace(old_desc, new_desc)

        # 收集字幕事件
        if sc.get("subtitle_hook"):
            subtitle_events_hook.append({
                "shot_id": sid,
                "start_offset_ms": 300,
                "end_offset_ms": max(1500, int(shot["target_duration_ms"]) - 400),
                "text": sc["subtitle_hook"],
            })
        for dl in sc.get("dialogue_lines", []):
            subtitle_events_dialogue.append({
                "shot_id": sid,
                "speaker": dl.get("speaker", ""),
                "start_offset_ms": int(dl.get("start_offset_ms", 0)),
                "end_offset_ms": int(dl.get("end_offset_ms", shot["target_duration_ms"])),
                "text": dl["text"],
            })

    # 3) 回填 post_assembly.subtitle_tracks
    for tr in hydrated.get("post_assembly", {}).get("subtitle_tracks", []):
        src = tr.get("source", "")
        if src.endswith("subtitle_hook") and subtitle_events_hook:
            tr["events"] = subtitle_events_hook
        elif src.endswith("dialogue_lines") and subtitle_events_dialogue:
            tr["events"] = subtitle_events_dialogue

    # 计算剩余未闭合依赖
    still_pending_script = any(s.get("pending_stage_fields") for s in hydrated["video_shots"])
    still_pending_script |= any(d.get("pending_stage_fields") for d in hydrated.get("design_image_stage", []))
    still_pending_design = any(
        img.get("asset_status") == "pending_design_output"
        for s in hydrated["video_shots"]
        for img in s.get("ref_images", [])
    )
    if not still_pending_script and not still_pending_design:
        hydrated["hydration_status"] = "ready_for_video_generation"
    elif still_pending_script and still_pending_design:
        hydrated["hydration_status"] = "needs_script_and_design_hydration"
    elif still_pending_script:
        hydrated["hydration_status"] = "needs_script_hydration"
    else:
        hydrated["hydration_status"] = "needs_design_hydration"

    if "run_state_seed" in hydrated:
        hydrated["run_state_seed"]["hydration_status"] = hydrated["hydration_status"]
    return hydrated


def _add_compile_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--blueprint", required=True, help="Blueprint directory path")
    p.add_argument("--variant", required=True, help="Variant ID")
    p.add_argument("--slot", action="append", default=[], help="Slot binding as Slot_ID=char_pack_id (repeatable)")
    p.add_argument("--topic", default="", help="Custom prop/topic/story premise for Class 2 or Class 3")
    p.add_argument("--style-id", default="", help="Optional shared style_id override")
    p.add_argument("--resolution", default="480p", choices=["480p", "720p", "1080p"])
    p.add_argument("--export-profile", default="", help="Optional timeline export profile ID")
    p.add_argument("--editing-preset", default="", help="Optional shared editing_presets.json preset_id override")
    p.add_argument("--low-balance", action="store_true", help="Disable duration=-1 30s prefreeze for low-balance users")
    p.add_argument("--emit-run-state", default="", help="Optional path to emit initial run_state.json")
    p.add_argument("--out", required=True, help="Output execution_plan.json path")


def main() -> None:
    # 兼容直接传 `--blueprint ...`（无子命令）以及显式 `compile` / `hydrate` 子命令
    argv = sys.argv[1:]
    if argv and argv[0] == "hydrate":
        hp = argparse.ArgumentParser(prog="compile_template.py hydrate", description="Hydrate stage-2 script & design outputs into execution_plan.json.")
        hp.add_argument("--plan", required=True, help="Input execution_plan.json path")
        hp.add_argument("--script", default="", help="Optional JSON file containing script_writer/script_rewrite output array")
        hp.add_argument("--designs", default="", help="Optional JSON file mapping design_id -> url or {url, local_path}")
        hp.add_argument("--out", required=True, help="Output hydrated execution_plan.json path")
        args = hp.parse_args(argv[1:])

        base_plan = _load_json(Path(args.plan))
        script_items = json.loads(Path(args.script).read_text(encoding="utf-8")) if args.script else None
        if isinstance(script_items, dict):
            script_items = script_items.get("shots") or script_items.get("scenes") or script_items.get("beats") or []
        design_assets = json.loads(Path(args.designs).read_text(encoding="utf-8")) if args.designs else None
        out_plan = hydrate_plan(base_plan, script_items=script_items, design_assets=design_assets)
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(out_plan, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Hydrated [{out_plan['blueprint_id']}/{out_plan['variant_id']}] -> {out_path} (status={out_plan['hydration_status']})")
        return

    if argv and argv[0] == "compile":
        argv = argv[1:]
    cp = argparse.ArgumentParser(description="Compile any v2 template blueprint (Class 1/2/3) into an execution plan.")
    _add_compile_args(cp)
    args = cp.parse_args(argv)

    slot_map: dict[str, str] = {}
    for item in args.slot:
        if "=" not in item:
            raise SystemExit(f"Invalid --slot format '{item}', expected Slot_ID=pack_id")
        k, v = item.split("=", 1)
        slot_map[k.strip()] = v.strip()

    plan = compile_template(
        blueprint_dir=Path(args.blueprint),
        variant_id=args.variant,
        slot_args=slot_map,
        topic=args.topic,
        resolution=args.resolution,
        style_id=args.style_id,
        export_profile=args.export_profile,
        low_balance=args.low_balance,
        editing_preset_id=args.editing_preset,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.emit_run_state:
        rs_path = Path(args.emit_run_state)
        rs_path.parent.mkdir(parents=True, exist_ok=True)
        rs_path.write_text(json.dumps(plan["run_state_seed"], ensure_ascii=False, indent=2), encoding="utf-8")

    s = plan["summary"]
    print(f"Compiled [{plan['template_category']}] {plan['blueprint_title']} ({plan['variant_id']}) -> {out_path}")
    print(
        f"  Readiness={plan['asset_readiness']} | Hydration={plan['hydration_status']} | "
        f"RiskTier={plan['effective_safety_risk_tier']} | AR={plan['aspect_ratio']} | Res={plan['resolution']} | "
        f"Shots={s['total_shots']} (gen={s['generate_shots']}, reuse0={s['reuse_clean_shots']}) | "
        f"DesignImgs={s['design_image_tasks']} | Script={s['has_script_stage']} | Smoke={s['hero_smoke_shot_id']}"
    )


if __name__ == "__main__":
    main()

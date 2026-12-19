#!/usr/bin/env python3
"""模板体系建库规范 + 正交可组合 v3 契约 + 增量调度 + 模型适配层 + 编译产物全链路校验器（v3.0）。

强制审计：
1. 全库零 v1/v2 豁免：全部蓝图须为 template.blueprint/v3（角色/小队包为 v2），严禁出现具体模型名、像素下限、最短秒数与跨模板对比词。
2. 正交可组合契约（v3 核心）：
   - 每个槽位均须显式声明 layer_kind、supported_modes、default_mode（可选 cross_style_default_mode）；
   - foreground_overlay 层须显式声明 preservation_rule；
   - 每个蓝图须至少声明 1 个 layer_kind="environment" 槽位；
   - manifest 须包含 world_spec（default_scene_env / scene_leak_guards / supports_world_adapt / content_safety_directives）
     与 cast_policy（supported_cast_modes / default_cast_mode / required_slots_by_cast_mode / supports_dynamic_npc_slots）；
   - 对白改词类（用角色预装干声说新台词）须配置 dialogue_timing_policy；
   - shots.json / beats.json 每条记录须含去场景化 motion_primitive、default_scene_detail、qc_must_keep，
     且可选 layer_directives 的槽位键与模式键须严格匹配 manifest.slots 定义。
3. 检索索引面契约：每个 blueprint 与 character/squad 的 manifest.json 均具完整 retrieval
   （trigger_scenarios / negative_boundaries / required_slots / popularity_prior ∈ [0, 1]）。
4. 共享剪辑建议方案契约：shared_assets/editing_presets.json 须包含全部 6 套标准 ID；
   每个 blueprint 的 timeline.json 均具 default_editing_preset、recommended_editing_presets、
   skip_shot_audio_policy（trim_bgm_segment | realign_full_bgm | keep_dialogue_flow）。
5. timeline 后期契约：变体时长与源切片（含裁剪区间）在 speed_bounds 内对齐（支持子集变体 audio_slice_mode="trim_bgm_segment"）；
   关键音效轨使用 sfx_cues: [{asset_id, at_shot_id, offset_ms, volume_db}]（禁止残留孤立 shared_sfx_refs）。
6. model_adapter_policy.json：含 updream_field_map（顶层与每条路由）、error_handling_policy、
   low_credit_explicit_duration；与 common/video/models.py 一致；每条路由链三层模型名严格互异。
7. 全蓝图试编译回归：0 伪 URI、0 未替换占位符、0 原始 Slot_ 泄漏、0 串角、
   2B/2C 含 stage_ref="design:..."、第 3 类含 scene_direction_view 入列 ref_images、全 3 类均具 qc_repair。
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
ROOT = Path(os.environ.get("VIDEO_AGENT_TEMPLATES_ROOT", REPO_ROOT / "templates")).resolve()
BLUEPRINTS_DIR = ROOT / "blueprints"
CHARS_DIR = ROOT / "characters"
SHARED_DIR = ROOT / "shared_assets"
POLICY_PATH = ROOT / "platform" / "model_adapter_policy.json"

sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT))

from build_catalog import build_catalog
import compile_template as compiler  # noqa: E402

VALID_CATEGORIES = {"纯视觉替换", "借壳改写", "角色自由演绎"}
VALID_SOURCE_MODES = {"带原片切片", "无原片仅借歌曲节拍", "无原片（角色与世界观驱动）"}
VALID_SOUND_MODES = {"纯音乐后期贴回", "原声台词对口型", "用角色预装干声说新台词"}
VALID_BRIDGE_MODES = {
    "保角色比例只融原片光影",
    "保留角色原画风破次元贴入",
    "全片统一转成角色画风",
    "保持角色团原画风",
}
VALID_STYLES = {"二维动漫", "二维绘本", "三维卡通", "写实真人", "混合风格"}
VALID_CHAR_DOMAINS = {"二维动漫", "二维绘本", "三维卡通", "写实真人"}
VALID_VIEW_ROLE_TAGS = {"三视图", "正面", "侧面", "背面", "面部特写", "常用表情"}
VALID_VARIANT_TYPES = {"画风变体", "形态/换装变体"}
VALID_RATIOS = {"16:9 横屏", "9:16 竖屏", "1:1 方形", "4:3", "21:9"}
VALID_SHOT_MODES = {"原片视觉换角", "多图配干声重拍", "定妆图生视频", "直接复用原片（0 成本）"}
VALID_IMPORTANCE = {"核心高光", "常规动作", "远景过渡"}
VALID_SKIP_AUDIO_POLICIES = {"trim_bgm_segment", "realign_full_bgm", "keep_dialogue_flow"}
VALID_LAYER_KINDS = {
    "primary_cast",
    "supporting_cast",
    "background_cast",
    "reaction_cutaway",
    "foreground_overlay",
    "rewritable_prop",
    "fixed_prop",
    "environment",
}
VALID_MODES_BY_LAYER_KIND = {
    "primary_cast": {"replace_cast", "keep_original"},
    "supporting_cast": {"keep_original", "replace_cast", "remove_clean", "stylize_match"},
    "background_cast": {"keep_original", "remove_clean", "replace_group_sheet", "replace_cast"},
    "reaction_cutaway": {"keep_original", "stylize_match", "replace_cast", "skip"},
    "foreground_overlay": {"keep_original", "stylize_match", "replace_cast"},
    "rewritable_prop": {"keep_original", "rewrite_prop"},
    "fixed_prop": {"keep_original", "rewrite_prop"},
    "environment": {"keep_original", "replace_scene", "style_transfer_scene"},
}
VALID_CAST_MODES = {"single", "multi"}
VALID_AUDIO_SLICE_MODES = {"full_track", "trim_bgm_segment"}
REQUIRED_EDITING_PRESET_IDS = {
    "edit_mv_beat_sync",
    "edit_kichiku_punch",
    "edit_comic_drama_landscape",
    "edit_douyin_hook_frame",
    "edit_suspense_cctv",
    "edit_clean_draft_fast",
}

STANDARD_PLACEHOLDERS = {
    "原片参考视频",
    "角色参考图",
    "替换角色名与外貌特征",
    "角色身形比例",
    "禁止替换对象清单",
    "跨画风融合要求",
    "本镜动作与连续性要求",
    "新道具或主题",
    "目标台词或剧情",
    "角色预装干声",
    "场景空镜底图",
    "角色人设卡",
    "镜头序号",
    "镜头总数",
}

FORBIDDEN_MODEL_RE = re.compile(
    r"\b(sed2(?:-5|-fast|-mini|-hsr|-5-flash)?|wan-3\.0|kling-v\d[\w-]*|hailuo-h3|"
    r"cheap-banana-2|gpt-image-\d[\w-]*|seedream-[\d.]+[\w-]*|midjourney|vidu-q\d|"
    r"wonder-(?:ultra|pro)|subtitle-erase-pro|video-enhance-pro|300px|320px)\b",
    re.I,
)
FORBIDDEN_CHAR_COMPARISON_RE = re.compile(r"(比.{1,8}(绅士|男主|女主|原片).{0,6}(矮|高|瘦|胖))")
FORBIDDEN_TEMPLATE_LEAK_RE = re.compile(r"(UNICO|ユニコ|独角兽小角|粉蓝渐变|灰太狼|红太狼|奶龙)")
FORBIDDEN_PROMPT_URI_RE = re.compile(r"(pending_upload://|local_asset://|local:///|https?://|/Users/)")
FORBIDDEN_PROMPT_SLOT_LEAK_RE = re.compile(r"\bSlot_[A-Za-z0-9_]+\b")
FORBIDDEN_EMPTY_PERSONA_RE = re.compile(r"(性格：\s*；|口癖：\s*；|禁忌：\s*(?:$|\n))")
FORBIDDEN_EMPTY_PERSONA_BULLET_RE = re.compile(r"^- [^\n：]{1,24}：\s*$", re.M)


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_retrieval_block(owner: str, data: dict, errors: list[str], require_slots_nonempty: bool = False) -> None:
    ret = data.get("retrieval")
    if not isinstance(ret, dict):
        errors.append(f"[Retrieval][{owner}] 缺少 retrieval 检索索引字段块")
        return
    if not isinstance(ret.get("trigger_scenarios"), list) or len(ret["trigger_scenarios"]) == 0:
        errors.append(f"[Retrieval][{owner}] retrieval.trigger_scenarios 必须为非空字符串数组")
    if not isinstance(ret.get("negative_boundaries"), list) or len(ret["negative_boundaries"]) == 0:
        errors.append(f"[Retrieval][{owner}] retrieval.negative_boundaries 必须为非空字符串数组")
    if not isinstance(ret.get("required_slots"), list):
        errors.append(f"[Retrieval][{owner}] retrieval.required_slots 必须为数组")
    elif require_slots_nonempty and len(ret["required_slots"]) == 0:
        errors.append(f"[Retrieval][{owner}] 蓝图 retrieval.required_slots 不能为空")
    prior = ret.get("popularity_prior")
    if not isinstance(prior, (int, float)) or not (0.0 <= float(prior) <= 1.0):
        errors.append(f"[Retrieval][{owner}] retrieval.popularity_prior 必须为 0~1 数值，当前: {prior}")


def _validate_adapter_policy(errors: list[str]) -> None:
    policy = _load_json(POLICY_PATH)
    if policy.get("schema_version") != "platform.model_adapter_policy/v2":
        errors.append(f"[Adapter] model_adapter_policy.json 须为 v2，当前: {policy.get('schema_version')}")

    for req_section in ("updream_field_map", "error_handling_policy", "low_credit_explicit_duration", "canvas_sync_policy", "run_state_contract"):
        if req_section not in policy:
            errors.append(f"[Adapter] model_adapter_policy.json 缺少必选段: {req_section}")

    # 验证 error_handling_policy 覆盖全部关键错误码
    ehp = policy.get("error_handling_policy", {})
    retry_codes = set(ehp.get("retry_same_idempotency_key", {}).get("error_codes", []))
    if not {"NETWORK_ERROR", "TASK_TIMEOUT"}.issubset(retry_codes):
        errors.append("[Adapter] error_handling_policy.retry_same_idempotency_key 缺少 NETWORK_ERROR / TASK_TIMEOUT")
    switch_codes = set(ehp.get("switch_route_with_new_idempotency_key", {}).get("error_codes", []))
    if not {"CONTENT_POLICY", "INVALID_INPUT"}.issubset(switch_codes):
        errors.append("[Adapter] error_handling_policy.switch_route_with_new_idempotency_key 缺少 CONTENT_POLICY / INVALID_INPUT")
    halt_codes = set(ehp.get("halt_immediately_and_report_user", {}).get("error_codes", []))
    if not {"INSUFFICIENT_CREDIT", "FACE_AUDIT_REJECTED"}.issubset(halt_codes):
        errors.append("[Adapter] error_handling_policy.halt_immediately_and_report_user 缺少 INSUFFICIENT_CREDIT / FACE_AUDIT_REJECTED")

    try:
        from common.video.models import VIDEO_EXECUTION_MODEL_CONFIGS
    except ImportError:
        # Xiaobai's provider capabilities are supplied by UpDream and fenced by
        # shared.provider; ai-tool's standalone backend catalog is not an
        # authority in this distributed deployment.
        VIDEO_EXECUTION_MODEL_CONFIGS = {}

    for rname, group in policy.get("image_routes", {}).items():
        for tier in ("primary", "fallback_1", "fallback_2"):
            rc = group.get(tier, {})
            if not rc.get("updream_field_map"):
                errors.append(f"[Adapter][image/{rname}/{tier}] 缺少 updream_field_map")

    for mode_name, buckets in policy.get("video_routes", {}).items():
        for risk_name, bucket in buckets.items():
            chains = [("default", bucket)]
            if "short_clip_chain" in bucket:
                chains.append(("short_clip_chain", bucket["short_clip_chain"]))
            for cname, ch in chains:
                seen_models: set[str] = set()
                for tier in ("primary", "fallback_1", "fallback_2"):
                    rc = ch.get(tier)
                    if not rc:
                        errors.append(f"[Adapter][{mode_name}/{risk_name}/{cname}] 缺少路由 {tier}")
                        continue
                    if not rc.get("updream_field_map"):
                        errors.append(f"[Adapter][{mode_name}/{risk_name}/{cname}/{tier}] 缺少 updream_field_map")
                    if rc["model"] in seen_models:
                        errors.append(f"[Adapter][{mode_name}/{risk_name}/{cname}] 路由链模型重复: {rc['model']}")
                    seen_models.add(rc["model"])

                    if VIDEO_EXECUTION_MODEL_CONFIGS and rc["model"] in VIDEO_EXECUTION_MODEL_CONFIGS:
                        mc = VIDEO_EXECUTION_MODEL_CONFIGS[rc["model"]]
                        if rc["generate_type"] not in mc.get("generate_types", []):
                            errors.append(f"[Adapter][{mode_name}/{risk_name}/{tier}] {rc['model']} 不支持 {rc['generate_type']}")
                        if "resolution_map" in rc:
                            allowed_res = mc.get("resolutions", [])
                            if not allowed_res:
                                errors.append(f"[Adapter][{mode_name}/{risk_name}/{tier}] {rc['model']} 后端 resolutions 为空，不应配置 resolution_map")
                            else:
                                for _, rval in rc["resolution_map"].items():
                                    if rval not in allowed_res:
                                        errors.append(f"[Adapter][{mode_name}/{risk_name}/{tier}] {rc['model']} 不支持分辨率 '{rval}'（允许: {allowed_res}）")
                        if "mode_map" in rc:
                            allowed_modes = mc.get("modes", [])
                            for _, mval in rc["mode_map"].items():
                                if mval not in allowed_modes:
                                    errors.append(f"[Adapter][{mode_name}/{risk_name}/{tier}] {rc['model']} 不支持 mode '{mval}'（允许: {allowed_modes}）")
                        extra = rc.get("extra_params", {})
                        if extra.get("supports_audio") is True and mc.get("supports_audio") is False:
                            errors.append(f"[Adapter][{mode_name}/{risk_name}/{tier}] {rc['model']} 后端 supports_audio=False，不能传 supports_audio=True")


def _check_compiled_plan(label: str, plan: dict, errors: list[str]) -> None:
    texts_to_check: list[tuple[str, str]] = []
    if plan.get("script_stage"):
        texts_to_check.append(("script_stage.prompt", plan["script_stage"]["prompt"]))
    seen_char_variants: dict[str, set[tuple[str, str]]] = {}
    for d in plan.get("design_image_stage", []):
        texts_to_check.append((f"design[{d['design_id']}].prompt", d["prompt"]))
        if not d.get("ref_images"):
            errors.append(f"[CompileCheck][{label}] design_image '{d['design_id']}' 缺少结构化 ref_images")
        for img in d.get("ref_images", []):
            if img.get("kind") == "character_view" and img.get("pack_id"):
                seen_char_variants.setdefault(img["pack_id"], set()).add(
                    (str(img.get("variant_id", "default")), str(img.get("visual_domain", "")))
                )
    for s in plan.get("video_shots", []):
        if s["action"] == "直接复用原片（0 成本）":
            continue
        texts_to_check.append((f"shot[{s['shot_id']}].prompt", s["prompt"]))
        if not s.get("qc_repair_prompt_template"):
            errors.append(f"[CompileCheck][{label}/{s['shot_id']}] 缺少 qc_repair_prompt_template")
        else:
            texts_to_check.append((f"shot[{s['shot_id']}].qc_repair", s["qc_repair_prompt_template"]))
        if not s.get("ref_images"):
            errors.append(f"[CompileCheck][{label}] 生成镜 '{s['shot_id']}' 的 ref_images 为空")
        for i, img in enumerate(s.get("ref_images", []), start=1):
            if img.get("ref_index") != i or img.get("ref_tag") != f"[参考图{i}]":
                errors.append(f"[CompileCheck][{label}/{s['shot_id']}] ref_images 索引错乱: {img.get('ref_tag')}")
            if img.get("kind") == "character_view" and img.get("pack_id"):
                seen_char_variants.setdefault(img["pack_id"], set()).add(
                    (str(img.get("variant_id", "default")), str(img.get("visual_domain", "")))
                )
        routes = s.get("adapter_routes", {})
        models = [routes[t]["model"] for t in ("primary", "fallback_1", "fallback_2") if t in routes]
        if len(models) != len(set(models)):
            errors.append(f"[CompileCheck][{label}/{s['shot_id']}] adapter_routes 存在重复模型: {models}")
        for t in ("primary", "fallback_1", "fallback_2"):
            if t in routes and not routes[t].get("updream_field_map"):
                errors.append(f"[CompileCheck][{label}/{s['shot_id']}/{t}] 缺少 updream_field_map")
    for cpid, vset in seen_char_variants.items():
        if len(vset) > 1:
            errors.append(f"[CompileCheck][{label}] 角色 '{cpid}' 在同一方案中混用了多个画风/形态变体: {sorted(vset)}")

    for field, txt in texts_to_check:
        if m := FORBIDDEN_PROMPT_URI_RE.search(txt):
            errors.append(f"[CompileCheck][{label}/{field}] Prompt 含伪 URI/本地路径污染: {m.group(0)}")
        if m := FORBIDDEN_PROMPT_SLOT_LEAK_RE.search(txt):
            errors.append(f"[CompileCheck][{label}/{field}] Prompt 泄漏原始槽位名: {m.group(0)}")
        if m := re.search(r"\{\{[^}]+\}\}", txt):
            errors.append(f"[CompileCheck][{label}/{field}] Prompt 存在未替换占位符: {m.group(0)}")
        if m := FORBIDDEN_CHAR_COMPARISON_RE.search(txt):
            errors.append(f"[CompileCheck][{label}/{field}] Prompt 含跨模板角色对比词污染: {m.group(0)}")
        if m := FORBIDDEN_EMPTY_PERSONA_RE.search(txt):
            errors.append(f"[CompileCheck][{label}/{field}] Prompt 含空人设残缺模板拼接: {m.group(0)!r}")


def validate_single_blueprint(
    bdir: Path,
    *,
    char_packs: dict[str, dict] | None = None,
    editing_presets_db: set[str] | None = None,
    sub_db: set[str] | None = None,
    sfx_db: set[str] | None = None,
    sub_positions: dict[str, str] | None = None,
    strict_prompt_placeholders: bool = True,
) -> list[str]:
    """Validate a single blueprint directory against strict template.blueprint/v3 rules.

    Reusable by both ``validate_templates.py`` (official ``templates/blueprints/``) and
    ``template_importer.py`` / ``template_upgrader.py`` (external imported blueprints).
    """
    errors: list[str] = []
    if editing_presets_db is None and (SHARED_DIR / "editing_presets.json").exists():
        editing_presets_db = {p["preset_id"] for p in _load_json(SHARED_DIR / "editing_presets.json").get("presets", [])}
    if sub_db is None and (SHARED_DIR / "subtitles.json").exists():
        subs = _load_json(SHARED_DIR / "subtitles.json").get("styles", [])
        sub_db = {s["style_id"] for s in subs}
        sub_positions = {s["style_id"]: s["position"] for s in subs}
    if sfx_db is None and (SHARED_DIR / "audio_sfx.json").exists():
        sfx_db = {s["asset_id"] for s in _load_json(SHARED_DIR / "audio_sfx.json").get("items", [])}
    editing_presets_db = editing_presets_db or set()
    sub_db = sub_db or set()
    sfx_db = sfx_db or set()
    sub_positions = sub_positions or {}

    mp = bdir / "manifest.json"
    if not mp.exists():
        return [f"[Schema][{bdir.name}] 缺少 manifest.json"]
    bp = _load_json(mp)
    bid = bp.get("blueprint_id", bdir.name)
    if bp.get("schema_version") != "template.blueprint/v3":
        errors.append(f"[Schema][{bid}] 必须升级为 template.blueprint/v3，当前: {bp.get('schema_version')}")
        return errors

    if bp.get("template_category") not in VALID_CATEGORIES:
        errors.append(f"[Enum][{bid}] 非法模板类别: {bp.get('template_category')}")
    if bp.get("source_video_mode") not in VALID_SOURCE_MODES:
        errors.append(f"[Enum][{bid}] 非法原片来源方式: {bp.get('source_video_mode')}")
    if bp.get("sound_mode") not in VALID_SOUND_MODES:
        errors.append(f"[Enum][{bid}] 非法声音处理方式: {bp.get('sound_mode')}")
    if bp.get("default_cross_style_bridge") not in VALID_BRIDGE_MODES:
        errors.append(f"[Enum][{bid}] 非法跨画风融合方式: {bp.get('default_cross_style_bridge')}")
    if bp.get("base_visual_style") not in VALID_STYLES:
        errors.append(f"[Enum][{bid}] 非法基准画风: {bp.get('base_visual_style')}")
    if bp.get("default_aspect_ratio") not in VALID_RATIOS:
        errors.append(f"[Enum][{bid}] 非法默认画幅: {bp.get('default_aspect_ratio')}")
    if not bp.get("min_intake_questions"):
        errors.append(f"[Catalog][{bid}] 缺少 min_intake_questions")
    if not bp.get("presentation_policy"):
        errors.append(f"[Catalog][{bid}] 缺少 presentation_policy")
    _validate_retrieval_block(bid, bp, errors, require_slots_nonempty=True)

    # --- v3 Composable Layer Contract on slots[] ---
    slots_list = bp.get("slots", [])
    slot_map: dict[str, dict] = {}
    has_env_layer = False
    for slot in slots_list:
        sl_id = str(slot.get("slot_id") or "").strip()
        if not sl_id:
            errors.append(f"[Schema][{bid}] 存在空 slot_id")
            continue
        if sl_id in slot_map:
            errors.append(f"[Schema][{bid}] 槽位重复定义: {sl_id}")
        slot_map[sl_id] = slot
        if char_packs is not None:
            cid = slot.get("default_character_ref")
            if cid and cid not in char_packs:
                errors.append(f"[Schema][{bid}] 槽位默认角色不存在: {cid}")

        lk = slot.get("layer_kind")
        if lk not in VALID_LAYER_KINDS:
            errors.append(f"[V3Layer][{bid}/{sl_id}] 缺少或非法 layer_kind: {lk!r}（允许: {sorted(VALID_LAYER_KINDS)}）")
            continue
        if lk == "environment":
            has_env_layer = True
        allowed_modes = VALID_MODES_BY_LAYER_KIND[lk]
        sup_modes = slot.get("supported_modes")
        if not isinstance(sup_modes, list) or not sup_modes:
            errors.append(f"[V3Layer][{bid}/{sl_id}] supported_modes 必须为非空数组")
        else:
            bad_m = [m for m in sup_modes if m not in allowed_modes]
            if bad_m:
                errors.append(f"[V3Layer][{bid}/{sl_id}] layer_kind={lk} 包含非法模式: {bad_m}（允许: {sorted(allowed_modes)}）")
            def_mode = slot.get("default_mode")
            if def_mode not in sup_modes:
                errors.append(f"[V3Layer][{bid}/{sl_id}] default_mode={def_mode!r} 必须在 supported_modes={sup_modes} 内")
            cs_mode = slot.get("cross_style_default_mode")
            if cs_mode is not None and cs_mode not in sup_modes:
                errors.append(f"[V3Layer][{bid}/{sl_id}] cross_style_default_mode={cs_mode!r} 必须在 supported_modes={sup_modes} 内")
        if lk == "foreground_overlay" and not str(slot.get("preservation_rule") or "").strip():
            errors.append(f"[V3Layer][{bid}/{sl_id}] foreground_overlay 槽位必须显式声明 preservation_rule")
    if not has_env_layer:
        errors.append(f"[V3Layer][{bid}] 缺少 layer_kind='environment' 场景环境槽位")

    slot_ids_defined = set(slot_map.keys())
    for rslot in bp.get("retrieval", {}).get("required_slots", []):
        if rslot not in slot_ids_defined:
            errors.append(f"[Retrieval][{bid}] required_slots 引用未定义槽位: {rslot}")

    # --- v3 world_spec Contract ---
    wspec = bp.get("world_spec")
    if not isinstance(wspec, dict):
        errors.append(f"[V3World][{bid}] 缺少 world_spec 块")
    else:
        if not str(wspec.get("default_scene_env") or "").strip():
            errors.append(f"[V3World][{bid}] world_spec.default_scene_env 不能为空")
        guards = wspec.get("scene_leak_guards")
        if not isinstance(guards, list) or not [g for g in guards if str(g).strip()]:
            errors.append(f"[V3World][{bid}] world_spec.scene_leak_guards 必须为非空字符串数组")
        if not isinstance(wspec.get("supports_world_adapt"), bool):
            errors.append(f"[V3World][{bid}] world_spec.supports_world_adapt 必须为布尔值")
        if not isinstance(wspec.get("content_safety_directives"), list):
            errors.append(f"[V3World][{bid}] world_spec.content_safety_directives 必须为数组")

    # --- v3 cast_policy Contract ---
    cpol = bp.get("cast_policy")
    if not isinstance(cpol, dict):
        errors.append(f"[V3Cast][{bid}] 缺少 cast_policy 块")
    else:
        smodes = cpol.get("supported_cast_modes")
        if not isinstance(smodes, list) or not smodes or any(m not in VALID_CAST_MODES for m in smodes):
            errors.append(f"[V3Cast][{bid}] cast_policy.supported_cast_modes 须为 {sorted(VALID_CAST_MODES)} 的非空子集")
        elif cpol.get("default_cast_mode") not in smodes:
            errors.append(f"[V3Cast][{bid}] cast_policy.default_cast_mode={cpol.get('default_cast_mode')!r} 必须在 supported_cast_modes 内")
        req_by_cm = cpol.get("required_slots_by_cast_mode")
        if not isinstance(req_by_cm, dict) or not req_by_cm:
            errors.append(f"[V3Cast][{bid}] cast_policy.required_slots_by_cast_mode 必须为非空对象")
        else:
            for cm_k, cm_slots in req_by_cm.items():
                if cm_k not in VALID_CAST_MODES:
                    errors.append(f"[V3Cast][{bid}] 非法 cast_mode 键: {cm_k}")
                for sl_r in cm_slots or []:
                    if sl_r not in slot_ids_defined:
                        errors.append(f"[V3Cast][{bid}] required_slots_by_cast_mode[{cm_k}] 引用未定义槽位: {sl_r}")
        if not isinstance(cpol.get("supports_dynamic_npc_slots"), bool):
            errors.append(f"[V3Cast][{bid}] cast_policy.supports_dynamic_npc_slots 必须为布尔值")

    # --- v3 dialogue_timing_policy Contract ---
    dtp = bp.get("dialogue_timing_policy")
    if bp.get("sound_mode") == "用角色预装干声说新台词":
        if not isinstance(dtp, dict):
            errors.append(f"[V3Dialogue][{bid}] 对白改词模板必须配置 dialogue_timing_policy")
        else:
            for num_k in ("cjk_chars_per_sec", "en_words_per_sec", "breathing_buffer_sec", "min_shot_duration_sec", "max_shot_duration_sec"):
                if not isinstance(dtp.get(num_k), (int, float)) or float(dtp[num_k]) <= 0:
                    errors.append(f"[V3Dialogue][{bid}] dialogue_timing_policy.{num_k} 须为正数")

    for fpath in sorted(bdir.glob("*")):
        if not fpath.is_file():
            continue
        txt = fpath.read_text(encoding="utf-8")
        if m := FORBIDDEN_MODEL_RE.search(txt):
            errors.append(f"[Rule1][{bid}/{fpath.name}] 模板禁止绑定具体模型或像素下限: {m.group(0)}")
        if fpath.suffix == ".json" and (m := FORBIDDEN_TEMPLATE_LEAK_RE.search(txt)):
            errors.append(f"[Rule2][{bid}/{fpath.name}] 模板禁止残留测试角色外貌/名称词: {m.group(0)}")

    files_cfg = bp.get("files") or {}
    if files_cfg.get("prompts") and (bdir / files_cfg["prompts"]).exists():
        prompts_data = _load_json(bdir / files_cfg["prompts"])
        ptpls = prompts_data.get("prompt_templates", {})
        if "shot_qc_repair" not in ptpls:
            errors.append(f"[Rule3][{bid}/prompts] 缺少单镜返修提示词模板 shot_qc_repair")
        if strict_prompt_placeholders:
            for pkey, pobj in ptpls.items():
                phs = set(re.findall(r"\{\{([^}]+)\}\}", pobj["template"]))
                unknown = phs - STANDARD_PLACEHOLDERS
                if unknown:
                    errors.append(f"[Rule3][{bid}/prompts.{pkey}] 存在非标准占位符: {sorted(unknown)}")
                if not phs:
                    errors.append(f"[Rule3][{bid}/prompts.{pkey}] 提示词模板缺少占位符")

    cat = bp["template_category"]
    if cat == "角色自由演绎":
        if not bp.get("referenced_character_ids"):
            errors.append(f"[Rule4][{bid}] 第三类模板必须通过 referenced_character_ids 引用共享角色/小队库")
        if char_packs is not None:
            for cid in bp.get("referenced_character_ids", []):
                if cid not in char_packs:
                    errors.append(f"[Rule4][{bid}] 引用的共享角色/小队不存在: {cid}")
    elif bp.get("referenced_character_ids"):
        errors.append(f"[Rule4][{bid}] 第 1/2 类模板禁止在 referenced_character_ids 强绑角色（请用 slots[].default_character_ref）")

    tl = _load_json(bdir / files_cfg["timeline"])
    if tl.get("default_editing_preset") not in editing_presets_db:
        errors.append(f"[Timeline][{bid}] 非法或缺失 default_editing_preset: {tl.get('default_editing_preset')}")
    rec_eps = tl.get("recommended_editing_presets", [])
    if not rec_eps:
        errors.append(f"[Timeline][{bid}] 缺少 recommended_editing_presets")
    for ep_id in rec_eps:
        if ep_id not in editing_presets_db:
            errors.append(f"[Timeline][{bid}] recommended_editing_presets 引用未知预设: {ep_id}")
    if tl.get("skip_shot_audio_policy") not in VALID_SKIP_AUDIO_POLICIES:
        errors.append(f"[Timeline][{bid}] 非法或缺失 skip_shot_audio_policy: {tl.get('skip_shot_audio_policy')}")
    if tl.get("subtitle_style_ref") and tl["subtitle_style_ref"] not in sub_db:
        errors.append(f"[SharedRef][{bid}] 未知字幕样式引用: {tl['subtitle_style_ref']}")
    elif tl.get("subtitle_style_ref") and tl.get("subtitle_position"):
        exp_pos = sub_positions.get(tl["subtitle_style_ref"])
        if exp_pos and tl["subtitle_position"] != exp_pos:
            errors.append(
                f"[Timeline][{bid}] subtitle_position({tl['subtitle_position']}) 与 {tl['subtitle_style_ref']} 定义({exp_pos})不一致"
            )

    speed_bounds = tl.get("speed_bounds", {"min_speed_factor": 0.75, "max_speed_factor": 1.35})
    min_spd = float(speed_bounds.get("min_speed_factor", speed_bounds.get("min", 0.75)))
    max_spd = float(speed_bounds.get("max_speed_factor", speed_bounds.get("max", 1.35)))

    aligned_tracks = bp.get("reference_assets", {}).get("aligned_audio_tracks", {})
    if bp.get("asset_readiness") == "ready":
        for tid, tinfo in aligned_tracks.items():
            if not tinfo.get("path") or not (bdir / tinfo["path"]).exists():
                errors.append(f"[Asset][{bid}] 声明 ready 但本地对齐音轨不存在: {tid}")

    shot_dur_ms_map: dict[str, int] = {}
    sdata = None
    bdata = None
    if "shots" in files_cfg and (bdir / files_cfg["shots"]).exists():
        sdata = _load_json(bdir / files_cfg["shots"])
        for s in sdata["shots"]:
            shot_dur_ms_map[s["shot_id"]] = int(round(float(s["duration_ms"])))
            if s["generation_mode"] not in VALID_SHOT_MODES:
                errors.append(f"[Enum][{bid}/{s['shot_id']}] 非法镜头生成方式: {s['generation_mode']}")
            if s["importance"] not in VALID_IMPORTANCE:
                errors.append(f"[Enum][{bid}/{s['shot_id']}] 非法镜头重要程度: {s['importance']}")
            for psl in s.get("present_slots", []):
                if psl not in s.get("slot_anchors", {}):
                    errors.append(f"[Schema][{bid}/{s['shot_id']}] slot_anchors 漏写 '{psl}'")
            if bp.get("asset_readiness") == "ready":
                cpath = s.get("clip_path") or s.get("source_clip_path")
                if not cpath or not (bdir / cpath).exists():
                    errors.append(f"[Asset][{bid}/{s['shot_id']}] 声明 ready 但本地切片不存在: {cpath}")
    elif "beats" in files_cfg and (bdir / files_cfg["beats"]).exists():
        bdata = _load_json(bdir / files_cfg["beats"])
        for b in bdata["beats"]:
            shot_dur_ms_map[b["shot_id"]] = int(round(float(b["duration_ms"])))

    rows = sdata["shots"] if sdata is not None else bdata["beats"] if bdata is not None else []
    for row in rows:
        sid = row["shot_id"]
        st_i = int(round(float(row["start_ms"])))
        en_i = int(round(float(row["end_ms"])))
        du_i = int(round(float(row["duration_ms"])))
        if abs((en_i - st_i) - du_i) > 2 or abs(round(float(row["duration_sec"]) * 1000) - du_i) > 2:
            errors.append(f"[Timing][{bid}/{sid}] 起止与时长不一致")
        for slot in row.get("present_slots", []):
            if slot not in slot_ids_defined or not re.search(r"[一-鿿]", row.get("slot_anchors", {}).get(slot, "")):
                errors.append(f"[Schema][{bid}/{sid}] 槽位未定义或缺少中文锚点: {slot}")

        # --- v3 Shot/Beat Composable Fields ---
        if not str(row.get("motion_primitive") or "").strip():
            errors.append(f"[V3Shot][{bid}/{sid}] 缺少去场景化的 motion_primitive")
        if not str(row.get("default_scene_detail") or "").strip():
            errors.append(f"[V3Shot][{bid}/{sid}] 缺少 default_scene_detail")
        qmk = row.get("qc_must_keep")
        if not isinstance(qmk, list) or not [x for x in qmk if str(x).strip()]:
            errors.append(f"[V3Shot][{bid}/{sid}] qc_must_keep 必须为非空字符串数组")
        ldirs = row.get("layer_directives")
        if ldirs is not None:
            if not isinstance(ldirs, dict):
                errors.append(f"[V3Shot][{bid}/{sid}] layer_directives 必须为对象")
            else:
                for l_slot, mode_map in ldirs.items():
                    if l_slot not in slot_map:
                        errors.append(f"[V3Shot][{bid}/{sid}] layer_directives 引用未定义槽位: {l_slot}")
                        continue
                    if not isinstance(mode_map, dict):
                        errors.append(f"[V3Shot][{bid}/{sid}] layer_directives[{l_slot}] 必须为对象")
                        continue
                    allowed_sm = set(slot_map[l_slot].get("supported_modes") or [])
                    for mk in mode_map.keys():
                        if mk not in allowed_sm:
                            errors.append(f"[V3Shot][{bid}/{sid}] layer_directives[{l_slot}] 包含非法模式 {mk!r}（允许: {sorted(allowed_sm)}）")

    for vid, vcfg in bp.get("variants", {}).items():
        tl_key = vcfg["timeline_variant_key"]
        if tl_key not in tl.get("variants", {}):
            errors.append(f"[Rule4][{bid}/{vid}] timeline.json 缺少对应版本: {tl_key}")
            continue
        tlv = tl["variants"][tl_key]
        seq = tlv["video_sequence"]
        sum_ms = sum(int(round(float(item["target_duration_ms"]))) for item in seq)
        if abs(sum_ms - int(round(float(tlv["target_total_duration_ms"])))) > 5:
            errors.append(
                f"[Rule4][{bid}/{vid}] 时间轴镜头总时长({sum_ms}ms) != target_total_duration_ms({tlv['target_total_duration_ms']}ms)"
            )
        audio_slice_mode = vcfg.get("audio_slice_mode", "full_track")
        if audio_slice_mode not in VALID_AUDIO_SLICE_MODES:
            errors.append(f"[Rule4][{bid}/{vid}] 非法 audio_slice_mode: {audio_slice_mode}")
        if "aligned_audio_track_id" in vcfg:
            tid = vcfg["aligned_audio_track_id"]
            if tid not in aligned_tracks:
                errors.append(f"[Rule4][{bid}/{vid}] 对齐音轨 {tid} 未定义")
            else:
                track_ms = int(round(float(aligned_tracks[tid].get("duration_ms") or 0)))
                target_tot = int(round(float(tlv["target_total_duration_ms"])))
                if audio_slice_mode == "trim_bgm_segment":
                    if tl.get("skip_shot_audio_policy") != "trim_bgm_segment":
                        errors.append(f"[Rule4][{bid}/{vid}] audio_slice_mode=trim_bgm_segment 要求 timeline.skip_shot_audio_policy=trim_bgm_segment")
                    if track_ms and target_tot > track_ms:
                        errors.append(f"[Rule4][{bid}/{vid}] 子集变体时长({target_tot}ms)超过母版音轨({track_ms}ms)")
                elif track_ms and abs(track_ms - target_tot) > 50:
                    errors.append(
                        f"[Rule4][{bid}/{vid}] 版本音轨时长({track_ms}ms)与时间轴总时长({target_tot}ms)未对齐"
                    )

        seq_shot_ids = {item["shot_id"] for item in seq}
        if vcfg.get("hero_smoke_shot_id") not in seq_shot_ids:
            errors.append(f"[Timing][{bid}/{vid}] 试拍镜不在时间轴中")
        if bp["source_video_mode"] == "带原片切片":
            for item in seq:
                sid = item["shot_id"]
                t_ms = int(round(float(item["target_duration_ms"])))
                if item.get("source_trim_start_ms") is not None and item.get("source_trim_end_ms") is not None:
                    src_ms = int(round(float(item["source_trim_end_ms"]) - float(item["source_trim_start_ms"])))
                    orig_ms = shot_dur_ms_map.get(sid, src_ms)
                    # Allow both clip-relative trim (<= orig_ms) and cumulative timeline trim (where window <= orig_ms + 50ms)
                    if int(round(float(item["source_trim_end_ms"]))) > orig_ms and src_ms > orig_ms + 50:
                        errors.append(f"[Timing][{bid}/{vid}/{sid}] source_trim 区间({src_ms}ms) 超过原片时长({orig_ms}ms)")
                else:
                    src_ms = shot_dur_ms_map.get(sid, t_ms)
                spd = src_ms / t_ms if t_ms > 0 else 1.0
                if spd < min_spd or spd > max_spd:
                    errors.append(f"[Timing][{bid}/{vid}/{sid}] 变速比 {spd:.2f}x 超出范围 [{min_spd}, {max_spd}]")

        for tr in tlv.get("audio_mix", {}).get("tracks", []):
            if tr.get("shared_bgm_ref") and tr["shared_bgm_ref"] not in sfx_db:
                errors.append(f"[SharedRef][{bid}/{vid}] 未知共享配乐: {tr['shared_bgm_ref']}")
            if "shared_sfx_refs" in tr:
                errors.append(f"[Timeline][{bid}/{vid}] 关键音效轨禁止再使用无时间点的 shared_sfx_refs，请改用 sfx_cues")
            if tr.get("track_type") == "关键音效":
                cues = tr.get("sfx_cues", [])
                if not cues:
                    errors.append(f"[Timeline][{bid}/{vid}] 关键音效轨缺少 sfx_cues 触发锚点")
                for cue in cues:
                    for req_k in ("asset_id", "at_shot_id", "offset_ms", "volume_db"):
                        if req_k not in cue:
                            errors.append(f"[Timeline][{bid}/{vid}] sfx_cues 缺少字段 {req_k}: {cue}")
                    if cue.get("asset_id") not in sfx_db:
                        errors.append(f"[Timeline][{bid}/{vid}] sfx_cues 引用未知音效: {cue.get('asset_id')}")
                    target = next((item for item in seq if item["shot_id"] == cue.get("at_shot_id")), None)
                    if target and not 0 <= cue.get("offset_ms", -1) < target["target_duration_ms"]:
                        errors.append(f"[Timing][{bid}/{vid}] 音效偏移超出分镜: {cue}")
                    if cue.get("at_shot_id") not in seq_shot_ids:
                        errors.append(f"[Timeline][{bid}/{vid}] sfx_cues.at_shot_id 不在当前变体中: {cue.get('at_shot_id')}")

        if shot_dur_ms_map:
            v_shots = vcfg.get("shot_ids") or vcfg.get("beat_ids") or []
            tl_shots = [item["shot_id"] for item in seq]
            if v_shots != tl_shots:
                errors.append(f"[Rule4][{bid}/{vid}] 版本镜头序列与 timeline.video_sequence 不一致")

    return errors


def validate_all() -> list[str]:
    errors: list[str] = []

    styles_db = {s["style_id"] for s in _load_json(SHARED_DIR / "styles.json")["styles"]}
    sub_db = {s["style_id"] for s in _load_json(SHARED_DIR / "subtitles.json")["styles"]}
    sfx_db = {s["asset_id"] for s in _load_json(SHARED_DIR / "audio_sfx.json")["items"]}

    editing_presets_path = SHARED_DIR / "editing_presets.json"
    editing_presets_db: set[str] = set()
    if not editing_presets_path.exists():
        errors.append("[SharedAssets] 缺少 shared_assets/editing_presets.json")
    else:
        ep_data = _load_json(editing_presets_path)
        if ep_data.get("schema_version") != "shared.editing_presets/v1":
            errors.append(f"[SharedAssets] editing_presets.json schema_version 须为 shared.editing_presets/v1")
        for p in ep_data.get("presets", []):
            pid = p["preset_id"]
            editing_presets_db.add(pid)
            if p.get("subtitle_style_ref") and p["subtitle_style_ref"] not in sub_db:
                errors.append(f"[SharedAssets][editing_preset:{pid}] 引用未知字幕样式: {p['subtitle_style_ref']}")
            if p.get("dialogue_subtitle_style_ref") and p["dialogue_subtitle_style_ref"] not in sub_db:
                errors.append(f"[SharedAssets][editing_preset:{pid}] 引用未知对白字幕样式: {p['dialogue_subtitle_style_ref']}")
            if p.get("skip_shot_audio_policy") not in VALID_SKIP_AUDIO_POLICIES:
                errors.append(f"[SharedAssets][editing_preset:{pid}] 非法 skip_shot_audio_policy: {p.get('skip_shot_audio_policy')}")
            for sref in p.get("recommended_sfx_refs", []):
                if sref not in sfx_db:
                    errors.append(f"[SharedAssets][editing_preset:{pid}] 引用未知推荐音效: {sref}")
        missing_eps = REQUIRED_EDITING_PRESET_IDS - editing_presets_db
        if missing_eps:
            errors.append(f"[SharedAssets] editing_presets.json 缺少标准契约预设 ID: {sorted(missing_eps)}")

    _validate_adapter_policy(errors)

    # Source supports clean clones without local media packs. Xiaobai's live
    # material catalog is SQL/Milvus, so this offline check neither requires
    # nor rebuilds a local catalog_index.json, and cannot certify readiness.
    if not CHARS_DIR.exists() and not BLUEPRINTS_DIR.exists():
        return errors

    # 1. Validate ALL character & squad packs
    char_packs: dict[str, dict] = {}
    for cdir in sorted(CHARS_DIR.iterdir()) if CHARS_DIR.is_dir() else []:
        if not cdir.is_dir():
            continue
        mp = cdir / "manifest.json"
        if not mp.exists():
            continue
        data = _load_json(mp)
        pid = data.get("pack_id", cdir.name)
        if data.get("schema_version") != "template.character/v2":
            errors.append(f"[Schema][char:{pid}] 必须升级为 template.character/v2，当前: {data.get('schema_version')}")
            continue
        if pid != cdir.name or pid in char_packs:
            errors.append(f"[Schema] 角色目录与 pack_id 不一致或重复: {cdir.name}/{pid}")
        char_packs[pid] = data
        _validate_retrieval_block(f"char:{pid}", data, errors, require_slots_nonempty=False)

        raw_text = mp.read_text(encoding="utf-8")
        if m := FORBIDDEN_MODEL_RE.search(raw_text):
            errors.append(f"[Rule1][char:{pid}] 禁止出现具体模型名或像素下限: {m.group(0)}")
        if m := FORBIDDEN_CHAR_COMPARISON_RE.search(raw_text):
            errors.append(f"[Rule2][char:{pid}] 角色包禁止包含针对特定模板的对比词: {m.group(0)}")

        if data.get("entry_type") == "多人小队":
            if data.get("views") or data.get("preloaded_audio") or data.get("style_variants"):
                errors.append(f"[Rule4][squad:{pid}] 多人小队禁止重复存放 views、style_variants 或 preloaded_audio")
            if not data.get("member_pack_ids"):
                errors.append(f"[Rule4][squad:{pid}] 多人小队必须配置 member_pack_ids")
        elif data.get("entry_type") == "单角色":
            if not data.get("views"):
                errors.append(f"[Schema][char:{pid}] 单角色缺少多角度 views")
            if data.get("supports_dub_reshoot", True) and not data.get("preloaded_audio"):
                errors.append(f"[Schema][char:{pid}] 声明支持配音重拍的单角色缺少预装干声 preloaded_audio")
            seen_view_keys: set[str] = set()
            for v in data.get("views", []):
                if v.get("role_tag") not in VALID_VIEW_ROLE_TAGS:
                    errors.append(f"[Schema][char:{pid}] views 非法 role_tag: {v.get('role_tag')}")
                vpath = str(v.get("path") or "").strip()
                vcloud = str(v.get("cloud_asset_id") or "").strip()
                vkey = vpath or vcloud
                if not vkey:
                    errors.append(f"[Schema][char:{pid}] views 缺少 path 与 cloud_asset_id")
                elif vkey in seen_view_keys:
                    errors.append(f"[Schema][char:{pid}] views 重复引用图片资源: {vkey}")
                seen_view_keys.add(vkey)
                has_local_v = bool(vpath and (cdir / vpath).exists())
                has_https_v = vcloud.startswith("https://")
                if data.get("asset_readiness") == "ready" and not (has_local_v or has_https_v):
                    errors.append(f"[Asset][char:{pid}] 声明 ready 但本地图片不存在且无有效 HTTPS URL: path={vpath!r}, cloud={vcloud!r}")
            for a in data.get("preloaded_audio", []):
                apath = str(a.get("path") or "").strip()
                acloud = str(a.get("cloud_asset_id") or "").strip()
                has_local_a = bool(apath and (cdir / apath).exists())
                has_https_a = acloud.startswith("https://")
                if data.get("audio_readiness") == "ready" and not (has_local_a or has_https_a):
                    errors.append(f"[Asset][char:{pid}] 声明 audio_readiness=ready 但音频不存在且无有效 HTTPS URL: {a.get('audio_id')}")
            svs = data.get("style_variants")
            if svs is not None:
                if not isinstance(svs, list):
                    errors.append(f"[Schema][char:{pid}] style_variants 必须为数组")
                else:
                    seen_vids: set[str] = set()
                    for sv in svs:
                        vid = sv.get("variant_id", "")
                        if not re.fullmatch(r"[a-z0-9_]+", str(vid)) or vid == "default":
                            errors.append(f"[Schema][char:{pid}] style_variants 非法 variant_id: {vid!r}")
                        elif vid in seen_vids:
                            errors.append(f"[Schema][char:{pid}] style_variants 重复 variant_id: {vid}")
                        seen_vids.add(vid)
                        if not sv.get("label"):
                            errors.append(f"[Schema][char:{pid}/{vid}] style_variants 缺少 label")
                        if sv.get("variant_type") not in VALID_VARIANT_TYPES:
                            errors.append(f"[Schema][char:{pid}/{vid}] 非法 variant_type: {sv.get('variant_type')}")
                        if sv.get("visual_domain") not in VALID_CHAR_DOMAINS:
                            errors.append(f"[Schema][char:{pid}/{vid}] 非法 visual_domain: {sv.get('visual_domain')}")
                        if not isinstance(sv.get("trigger_keywords"), list) or not sv["trigger_keywords"]:
                            errors.append(f"[Schema][char:{pid}/{vid}] trigger_keywords 必须为非空数组")
                        if not isinstance(sv.get("views"), list) or not sv["views"]:
                            errors.append(f"[Schema][char:{pid}/{vid}] style_variant 缺少 views")
                        else:
                            for svv in sv["views"]:
                                if svv.get("role_tag") not in VALID_VIEW_ROLE_TAGS:
                                    errors.append(f"[Schema][char:{pid}/{vid}] 非法 role_tag: {svv.get('role_tag')}")
                                svpath = str(svv.get("path") or "").strip()
                                svcloud = str(svv.get("cloud_asset_id") or "").strip()
                                svkey = svpath or svcloud
                                if not svkey:
                                    errors.append(f"[Schema][char:{pid}/{vid}] views 缺少 path 与 cloud_asset_id")
                                elif svkey in seen_view_keys:
                                    errors.append(f"[Schema][char:{pid}/{vid}] 图片资源与主视图或其他变体重复: {svkey}")
                                seen_view_keys.add(svkey)
                                has_local_sv = bool(svpath and (cdir / svpath).exists())
                                has_https_sv = svcloud.startswith("https://")
                                if data.get("asset_readiness") == "ready" and not (has_local_sv or has_https_sv):
                                    errors.append(f"[Asset][char:{pid}/{vid}] 声明 ready 但本地图片不存在且无有效 HTTPS URL: {svkey}")
        else:
            errors.append(f"[Schema][char:{pid}] 非法条目类型: {data.get('entry_type')}")

    for pid, data in char_packs.items():
        if data.get("entry_type") == "多人小队":
            for mid in data.get("member_pack_ids", []):
                if mid not in char_packs:
                    errors.append(f"[Rule4][squad:{pid}] 引用的成员 pack_id 不存在: {mid}")

    # 2. Validate ALL blueprints against strict v3 contract
    sub_positions = {s["style_id"]: s["position"] for s in _load_json(SHARED_DIR / "subtitles.json")["styles"]}
    v3_bp_count = 0
    for bdir in sorted(BLUEPRINTS_DIR.iterdir()) if BLUEPRINTS_DIR.is_dir() else []:
        if not bdir.is_dir():
            continue
        mp = bdir / "manifest.json"
        if not mp.exists():
            continue
        bp_errs = validate_single_blueprint(
            bdir,
            char_packs=char_packs,
            editing_presets_db=editing_presets_db,
            sub_db=sub_db,
            sfx_db=sfx_db,
            sub_positions=sub_positions,
            strict_prompt_placeholders=True,
        )
        errors.extend(bp_errs)
        if _load_json(mp).get("schema_version") == "template.blueprint/v3":
            v3_bp_count += 1

    # 3. 全蓝图试编译体检 + 专项回归检查
    smoke_compile_cases = [
        ("tian_xia_dual", BLUEPRINTS_DIR / "tian_xia_di_yi_hao", "opening_7shot", {"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"}, "", ""),
        ("tian_xia_single", BLUEPRINTS_DIR / "tian_xia_di_yi_hao", "highlight_3shot", {"Slot_Lead_A": "char_dafeiyu"}, "", ""),
        ("feifan_dafeiyu_full", BLUEPRINTS_DIR / "feifan_zhi_ai", "full_10shot", {"Slot_B": "char_dafeiyu"}, "", ""),
        ("feifan_hutao_chorus", BLUEPRINTS_DIR / "feifan_zhi_ai", "chorus_highlight_6shot", {"Slot_B": "char_genshin_hutao"}, "", ""),
        ("tm_full_dual", BLUEPRINTS_DIR / "trouble_maker", "full_10shot", {"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"}, "", ""),
        ("tm_chorus_single", BLUEPRINTS_DIR / "trouble_maker", "chorus_5shot", {"Slot_Lead_A": "char_dafeiyu"}, "", ""),
        ("maigua_rewrite_zhongli", BLUEPRINTS_DIR / "huaqiang_maigua", "shell_rewrite_prop", {"Slot_Buyer": "char_genshin_zhongli"}, "二手矿卡改标的 AI 算力卡", ""),
        ("maigua_orig_dafeiyu", BLUEPRINTS_DIR / "huaqiang_maigua", "original_dub_swap", {"Slot_Buyer": "char_dafeiyu"}, "", ""),
        ("feifan_parody_6beat", BLUEPRINTS_DIR / "feifan_parody_beat", "chorus_6beat", {"Slot_Char_A": "char_genshin_zhongli", "Slot_Char_B": "char_genshin_hutao"}, "往生堂催账记账反差喜剧", ""),
        ("dafeiyu_comedy_dy", BLUEPRINTS_DIR / "dafeiyu_pet_comedy", "comedy_4scene", {"Slot_Partner": "char_doubao"}, "偷吃零食当场被抓包", "douyin_vertical_frame_9_16"),
        ("feifan_doubao_auto_2d", BLUEPRINTS_DIR / "feifan_zhi_ai", "chorus_highlight_6shot", {"Slot_B": "char_doubao"}, "", ""),
        ("feifan_doubao_pin_default", BLUEPRINTS_DIR / "feifan_zhi_ai", "chorus_highlight_6shot", {"Slot_B": "char_doubao#default"}, "", ""),
        ("maigua_doubao_break_dim", BLUEPRINTS_DIR / "huaqiang_maigua", "original_dub_swap", {"Slot_Buyer": "char_doubao"}, "", ""),
        ("maigua_dafeiyu_chibi", BLUEPRINTS_DIR / "huaqiang_maigua", "original_dub_swap", {"Slot_Buyer": "char_dafeiyu#chibi"}, "", ""),
        ("maigua_dafeiyu_chibi_3d", BLUEPRINTS_DIR / "huaqiang_maigua", "original_dub_swap", {"Slot_Buyer": "char_dafeiyu#chibi_3d"}, "", ""),
    ]
    for variant_id in ("shaoxin_food_full", "shaoxin_food_highlight", "shaoxin_homework_full", "shaoxin_homework_highlight"):
        smoke_compile_cases.append((
            variant_id, BLUEPRINTS_DIR / "shaoxin_2b", variant_id,
            {"Slot_Defender": "char_doubao", "Slot_Challenger": "char_naiwa"}, "交付件为什么只有半页", "",
        ))
    for label, bdir, vid, slots, topic, ep in smoke_compile_cases:
        try:
            plan = compiler.compile_template(bdir, vid, slots, topic, "480p", "", ep)
            _check_compiled_plan(label, plan, errors)
            if label == "maigua_orig_dafeiyu":
                for s in plan["video_shots"]:
                    if s["action"] == "直接复用原片（0 成本）":
                        continue
                    if "刘华强" in s["prompt"]:
                        errors.append(f"[Regression][{label}/{s['shot_id']}] 替换大肥鱼后仍串角出现刘华强")
                    if "算力卡" in s["prompt"]:
                        errors.append(f"[Regression][{label}/{s['shot_id']}] 原声换角版被误植默认 AI 算力卡")
                s07 = next(s for s in plan["video_shots"] if s["shot_id"] == "shot_07")
                if s07["action"] != "直接复用原片（0 成本）":
                    errors.append(f"[Regression][{label}/shot_07] 原声版纯摊主反打镜应走 0 成本复用原片")
            if label == "maigua_rewrite_zhongli":
                s02 = next(s for s in plan["video_shots"] if s["shot_id"] == "shot_02")
                if not any(i.get("stage_ref") == "design:design_core_prop" for i in s02["ref_images"]):
                    errors.append(f"[Regression][{label}/shot_02] 缺少 stage_ref='design:design_core_prop' 依赖")
                for npc_sid in ("shot_03", "shot_07"):
                    sn = next(s for s in plan["video_shots"] if s["shot_id"] == npc_sid)
                    npc_img = next((i for i in sn["ref_images"] if i.get("asset_code") == "CH_NPC_01"), None)
                    npc_aud = next((a for a in sn["ref_audios"] if a.get("asset_code") == "AUD_NPC_SELLER"), None)
                    if not npc_img or npc_img.get("asset_status") != "local_ready":
                        errors.append(f"[Regression][{label}/{npc_sid}] 摊主 CH_NPC_01 未就绪或漏绑: {npc_img}")
                    if not npc_aud or npc_aud.get("asset_status") != "local_ready":
                        errors.append(f"[Regression][{label}/{npc_sid}] 摊主 AUD_NPC_SELLER 未就绪或漏绑: {npc_aud}")
            if label == "feifan_parody_6beat":
                b01 = next(s for s in plan["video_shots"] if s["shot_id"] == "beat_01")
                if not any(i.get("stage_ref") == "design:keyframe_beat_01" for i in b01["ref_images"]):
                    errors.append(f"[Regression][{label}/beat_01] 缺少 stage_ref='design:keyframe_beat_01' 依赖")
                b04 = next(s for s in plan["video_shots"] if s["shot_id"] == "beat_04")
                if "钟离" in b04["prompt"]:
                    errors.append(f"[Regression][{label}/beat_04] 单人特写镜混入未出场角色钟离")
            if label == "dafeiyu_comedy_dy":
                sc01 = plan["video_shots"][0]
                if not any(i.get("kind") == "scene_direction_view" for i in sc01["ref_images"]):
                    errors.append(f"[Regression][{label}/scene_01] 四向空镜未入列 ref_images")
                if plan["post_assembly"]["subtitle_position"] != "顶部标题区":
                    errors.append(f"[Regression][{label}] 抖音竖屏导出配置 subtitle_position 冲突")
                if plan["post_assembly"]["editing_preset"]["preset_id"] != "edit_douyin_hook_frame":
                    errors.append(f"[Regression][{label}] 抖音竖屏未绑定 edit_douyin_hook_frame")
            if label == "feifan_doubao_auto_2d":
                bc = next(c for c in plan["bound_characters"] if c["pack_id"] == "char_doubao")
                if bc.get("active_variant_id") != "style_2d" or bc.get("visual_domain") != "二维绘本":
                    errors.append(f"[Regression][{label}] 豆包在二维绘本模板未自动匹配 style_2d: {bc}")
                for s in plan["video_shots"]:
                    for img in s.get("ref_images", []):
                        if img.get("pack_id") == "char_doubao" and img.get("path") != "views/style_2d.png":
                            errors.append(f"[Regression][{label}/{s['shot_id']}] 混入非 style_2d 图: {img.get('path')}")
            if label == "feifan_doubao_pin_default":
                bc = next(c for c in plan["bound_characters"] if c["pack_id"] == "char_doubao")
                if bc.get("active_variant_id") != "default" or bc.get("visual_domain") != "三维卡通":
                    errors.append(f"[Regression][{label}] #default 未强制锁定主画风: {bc}")
            if label == "maigua_doubao_break_dim":
                bc = next(c for c in plan["bound_characters"] if c["pack_id"] == "char_doubao")
                if bc.get("active_variant_id") != "default":
                    errors.append(f"[Regression][{label}] 破次元贴入模板不应自动切换画风变体: {bc}")
            if label == "maigua_dafeiyu_chibi":
                bc = next(c for c in plan["bound_characters"] if c["pack_id"] == "char_dafeiyu")
                if bc.get("active_variant_id") != "chibi" or bc.get("visual_domain") != "二维动漫":
                    errors.append(f"[Regression][{label}] #chibi 未命中二维Q版形态变体: {bc}")
                gen_shots = [s for s in plan["video_shots"] if s["action"] != "直接复用原片（0 成本）"]
                if not gen_shots or "二点五头身" not in gen_shots[0]["prompt"]:
                    errors.append(f"[Regression][{label}] #chibi 未覆写 absolute_proportions 至 prompt")
            if label == "maigua_dafeiyu_chibi_3d":
                bc = next(c for c in plan["bound_characters"] if c["pack_id"] == "char_dafeiyu")
                if bc.get("active_variant_id") != "chibi_3d" or bc.get("visual_domain") != "三维卡通":
                    errors.append(f"[Regression][{label}] #chibi_3d 未命中三维盲盒Q版形态变体: {bc}")
        except Exception as exc:
            errors.append(f"[CompileCheck][{label}] 试编译异常: {exc}")

    # 4. 校验统一目录索引 templates/catalog_index.json 存在且同步
    catalog_path = ROOT / "catalog_index.json"
    if not catalog_path.exists():
        errors.append("[Catalog] 缺少统一的 templates/catalog_index.json（请运行 build_catalog.py）")
    else:
        cat_data = _load_json(catalog_path)
        if cat_data != build_catalog():
            errors.append("[Catalog] 索引与磁盘内容不一致，请运行 build_catalog.py")

    if v3_bp_count == 0:
        errors.append("未找到任何 schema_version=template.blueprint/v3 的模板包")
    else:
        print(
            f"Validated {v3_bp_count} v3 blueprints, {len(char_packs)} v2 character/squad packs, "
            f"{len(styles_db)} styles, {len(sfx_db)} audio_sfx, {len(sub_db)} subtitle styles, "
            f"{len(editing_presets_db)} editing_presets, catalog_index.json, adapter_policy/v2, "
            f"and {len(smoke_compile_cases)} dry-compile suites."
        )
    return errors


def main() -> None:
    errs = validate_all()
    if errs:
        print(f"VALIDATION FAILED ({len(errs)} issues):")
        for e in errs:
            print("  -", e)
        sys.exit(1)
    if not CHARS_DIR.exists() and not BLUEPRINTS_DIR.exists():
        print("VALIDATION PASSED: shared assets and adapter policy; local packs and centralized material index not checked.")
    else:
        print("VALIDATION PASSED: 0 errors across all hard rules, incremental schema contracts, adapter policy, and regression checks.")


if __name__ == "__main__":
    main()

"""Bounded, exact material-view context; online analysis identity is resolved by DSH."""
from copy import deepcopy
from pathlib import Path
import re
from typing import Any

from shared.runtime_config import value
from .loader import load_adapter_policy, load_blueprint, load_character_pack
from .script_validation import bounded_json, validate_writer_brief


def _persona_text(path):
    with path.open('rb') as stream:
        raw = stream.read(value('SCRIPT_WRITER_FIELD_BYTES') + 1)
    if len(raw) > value('SCRIPT_WRITER_FIELD_BYTES'):
        raise ValueError('角色说明超过编剧文本字节上限')
    return raw.decode('utf-8')


def _persona(pack: dict) -> str:
    parts = [str(pack.get("persona_summary") or "")]
    if pack.get("pack_dir"):
        path = Path(pack["pack_dir"]) / "persona.md"
        if path.is_file() and not path.is_symlink():
            sections = re.split(r"^##\s+(.+?)\s*$", _persona_text(path), flags=re.M)
            for title, body in zip(sections[1::2], sections[2::2]):
                if re.search(r"时期|边界|限制|禁忌|性格|口癖|关系|角色概述", title):
                    parts.append(f"{title}：{body.strip()[:500]}")
    return "\n".join(filter(None, parts))


def _cast(assets: Any) -> list[dict]:
    rows = []
    if not isinstance(assets, list) or len(assets) > value('SCRIPT_WRITER_CAST_LIMIT') or any(not isinstance(row, dict) for row in assets):
        raise ValueError('cast_assets 必须是有界的角色对象列表')
    for item in assets:
        row = {k: item[k] for k in ("slot_id", "name", "role", "persona", "appearance", "visual_domain",
                                     "has_audio", "voice_mode", "direct_use_verified") if k in item}
        tokens = []
        for key in ("ref_token", "research_img", "pack_id"):
            if key not in item or item[key] is None:
                continue
            if not isinstance(item[key], str):
                raise ValueError(f"无效角色素材 {key}")
            token_value = item[key].strip()
            if token_value:
                tokens.append("char:" + token_value if key == "pack_id" else token_value)
        token = tokens[0] if tokens else ""
        if token and (not re.fullmatch(r"(?:char:[\w.-]+(?:#[\w.-]+)?|(?:research_img|upload):[\w.-]+)", token)
                      or ".." in token or any(value != token for value in tokens)):
            raise ValueError("请为每个角色传入唯一有效的 ref_token")
        if token.startswith("char:"):
            pack = load_character_pack(token[5:].split("#", 1)[0])
            row["name"] = row.get("name") or pack["canonical_name"]
            row["persona_summary"] = _persona(pack)
            row["has_audio"] = bool(pack.get("has_ready_audio"))
        if token:
            row["ref_token"] = token
        for field in ("slot_id", "name"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ValueError("cast_assets 需要有效的 slot_id 及角色名")
            row[field] = row[field].strip()
        if any(r["slot_id"] == row["slot_id"] for r in rows):
            raise ValueError("cast_assets 需要唯一的 slot_id")
        rows.append(row)
    if assets and (not rows or isinstance(assets, list) and len(rows) != len(assets)):
        raise ValueError("cast_assets 需要有效的角色列表")
    return rows


def _blueprint_inputs(bp: dict, requested_variant: str) -> dict:
    variants = bp["variants"]
    variant_id = requested_variant or next(iter(variants))
    if variant_id not in variants:
        raise ValueError("当前蓝图不存在指定版本")
    variant = variants[variant_id]
    timeline = bp["timeline"]
    sequence = timeline["variants"][variant["timeline_variant_key"]]["video_sequence"]
    by_id = {entry["shot_id"]: entry for entry in sequence}
    overrides = timeline.get("variant_shot_duration_overrides", {}).get(variant_id, {})
    items = {s["shot_id"]: s for s in [*bp["shots"], *bp.get("beats", [])]}
    if len(items) > value('SCRIPT_WRITER_SCENE_LIMIT'):
        raise ValueError('蓝图场景超过编剧场景上限')
    shots = []
    for key in variant.get("shot_ids") or variant.get("beat_ids") or []:
        source, timing = items[key], by_id.get(key, {})
        start, end = timing.get("source_trim_start_ms"), timing.get("source_trim_end_ms")
        duration = (end - start if start is not None and end is not None and end > start else 0) / 1000
        duration = duration or overrides.get(key) or timing.get("target_duration_ms", 0) / 1000 or source["duration_sec"]
        row = {k: source[k] for k in ("shot_id", "rewrite_beat_goal", "title", "present_slots",
                                       "original_trope", "subversion_formula") if k in source}
        shots.append({**row, "duration_sec": duration})
    if not shots and "default_scene_count" in variant:
        if type(variant['default_scene_count']) is not int or not 1 <= variant['default_scene_count'] <= value('SCRIPT_WRITER_SCENE_LIMIT'):
            raise ValueError('蓝图场景数量超过编剧上限')
        shots = [{"duration_sec": variant["default_shot_duration_sec"]} for _ in range(int(variant["default_scene_count"]))]
    return {"title": bp["title"], "variant_id": variant_id, "shots": shots,
            "scene_leak_guards": (bp.get("adaptability") or {}).get("scene_leak_guards_when_overridden", [])}


def video_bounds(model):
    """Use only registered adapters from the exact pinned platform view."""
    nodes = [load_adapter_policy()['video_routes']]
    bounds = set()
    count = 0
    while nodes:
        node = nodes.pop()
        count += 1
        if count > 2048:
            raise ValueError('视频模型适配表超过遍历上限')
        if isinstance(node, dict):
            if node.get('model') == model:
                match = re.fullmatch(r'round_clamp_([0-9]+)_([0-9]+)', node.get('duration_mode', ''))
                if match:
                    bounds.add(tuple(map(int, match.groups())))
            nodes.extend(item for item in node.values() if isinstance(item, (dict, list)))
        elif isinstance(node, list):
            nodes.extend(node)
        if len(nodes) > 2048:
            raise ValueError('视频模型适配表超过节点上限')
    if not bounds:
        raise ValueError('所选视频模型没有已登记的单段时长范围')
    low, high = max(pair[0] for pair in bounds), min(pair[1] for pair in bounds)
    if not 0 < low <= high:
        raise ValueError('视频模型适配时长范围不一致')
    return {'active_video_model': model, 'min_single_segment_sec': low, 'max_single_segment_sec': high}


def hydrate_writer_brief(brief, generation, analysis=None):
    validate_writer_brief(brief)
    protected = {'reference_analysis', 'active_video_model', 'min_single_segment_sec', 'max_single_segment_sec',
                 'blueprint', 'dialogue_timing_policy', 'system_prompt', 'settings_hash', 'script_confirmed'}
    if any(key.startswith('_') or key in protected for key in brief):
        raise ValueError('brief 不能覆盖宿主解析的版本、权限或模型上下文')
    ctx = deepcopy(brief)
    ctx.setdefault('production_mode', 'script')
    if ctx.get('sound_mode') == 'silent_visual':
        ctx['enable_audio'] = False
    if ctx.get('cast_assets'):
        ctx['cast_assets'] = _cast(ctx['cast_assets'])
    # Retain the selected generation policy even for scripts converted later.
    ctx['generation_settings'] = deepcopy(generation)
    ctx.update(video_bounds(generation['video']['model']))
    blueprint_id = ctx.get('blueprint_id')
    if blueprint_id and blueprint_id != 'free_create':
        if not isinstance(blueprint_id, str) or not re.fullmatch(r'[\w.-]{1,128}', blueprint_id) or '..' in blueprint_id:
            raise ValueError('请传入准确的蓝图 ID')
        bp = load_blueprint(blueprint_id)
        ctx['dialogue_timing_policy'] = (bp.get('adaptability') or {}).get('dialogue_timing_policy') or {}
        ctx['blueprint'] = _blueprint_inputs(bp, ctx.get('variant_id', ''))
        ctx['variant_id'] = ctx['blueprint']['variant_id']
        text_slots = {slot['slot_id'] for slot in bp.get('slots', []) if slot.get('slot_type') in ('场景', '核心道具')
                      or slot.get('layer_kind') in ('environment', 'rewritable_prop', 'fixed_prop')}
        overrides = ctx.get('blueprint_slots', {})
        if (not isinstance(overrides, dict) or not overrides.keys() <= text_slots or any(
                not isinstance(item, str) or not item.strip() or item.strip().lower().startswith(
                    ('upload:', 'upl_', 'research_img:', 'char:', 'char_', 'squad_')) for item in overrides.values())):
            raise ValueError('blueprint_slots 仅接受当前蓝图的场景与道具描述')
    elif ctx.get('blueprint_slots'):
        raise ValueError('请先指定蓝图再传入场景与道具描述')
    if ctx.get('research_ref_id'):
        if (not analysis or analysis.get('task_id') != ctx['research_ref_id']
                or type(ctx.get('research_revision')) is not int
                or (analysis.get('snapshot') or {}).get('revision') != ctx['research_revision']):
            raise ValueError('缺少宿主验证的原片解析版本；不能读取本地会话猜测身份')
        ctx['reference_analysis'] = deepcopy(analysis['summary'])
        ctx['_reference_snapshot'] = deepcopy(analysis['snapshot'])
    elif analysis:
        raise ValueError('原片快照与 brief 绑定不一致')
    bounded_json(ctx, value('SCRIPT_WRITER_INPUT_BYTES'))
    return ctx

"""Normalize screenplays before saving a writer revision or accepting an edit."""

from __future__ import annotations

import json
import math
import re
import sys
from copy import deepcopy
from typing import Any

from shared.runtime_config import value

from .loader import ASPECT_RATIO_MAP
from .orchestrator import VALID_DIALOGUE_MODES
from .shot_compiler import estimate_dialogue_timing


_MEDIA_TOKEN = re.compile(r"@(?:img|audio|video)\s*\{|\[\s*参考(?:图|音频|视频)\s*\d+\s*\]", re.I)
_ID = re.compile(r"[\w.-]+")
_PREFIX = re.compile(r"^([^：:\n]{1,64})[：:]\s*(.*)$")


def _text(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path} 需要非空文本")
    from shared.runtime_config import value as configured
    if len(value.encode('utf-8')) > configured('SCRIPT_WRITER_FIELD_BYTES'):
        raise ValueError(f'{path} 超过文本字节上限')
    return value.strip()


def _list(value: Any, path: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{path} 需要数组")
    from shared.runtime_config import value as configured
    limit = configured('SCRIPT_WRITER_LINE_LIMIT')
    if path == 'scenes':
        limit = configured('SCRIPT_WRITER_SCENE_LIMIT')
    elif path in {'characters_bible', 'cast_assets', 'present_slots'}:
        limit = configured('SCRIPT_WRITER_CAST_LIMIT')
    if len(value) > limit:
        raise ValueError(f'{path} 超过条数上限 {limit}')
    return value


def _rows(value: Any, path: str) -> list[dict[str, Any]]:
    rows = _list(value, path)
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"{path} 每项都应为对象")
    return rows


def _copy_texts(row: dict, *keys: str) -> dict[str, str]:
    return {k: _text(row[k], k) for k in keys if row.get(k) not in (None, "")}


def _seconds(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= sys.float_info.max:
        raise ValueError(f"{path} 必须是正数秒")
    return float(value)


def validate_writer_brief(brief: dict) -> None:
    """Reject impossible production inputs before making a paid model request."""
    if not isinstance(brief, dict):
        raise ValueError('brief 必须是对象')
    bounded_json(brief, value('SCRIPT_WRITER_INPUT_BYTES'))
    if brief.get("production_mode", "script") not in ("script", "video"):
        raise ValueError("production_mode 必须为 script 或 video")
    if brief.get("duration_sec") is not None:
        _seconds(brief["duration_sec"], "brief.duration_sec")
    ratio = brief.get("aspect_ratio")
    if ratio is not None and (not isinstance(ratio, str) or ratio not in ASPECT_RATIO_MAP):
        raise ValueError("brief.aspect_ratio 不支持该画幅")
    for key in ("enable_audio", "needs_storyboard"):
        if brief.get(key) is not None and not isinstance(brief[key], bool):
            raise ValueError(f"brief.{key} 必须是布尔值")
    if brief.get("sound_mode") == "silent_visual" and brief.get("enable_audio") is True:
        raise ValueError("无声创作与 enable_audio=true 冲突")
    for key in ("target_style", "tone"):
        if brief.get(key) is not None:
            _text(brief[key], key)
    if "target_shot_count" in brief and (type(brief["target_shot_count"]) is not int or brief["target_shot_count"] < 1):
        raise ValueError("target_shot_count 需要正整数")
    if "dialogue_timing_policy" in brief:
        raise ValueError("请使用蓝图的 dialogue_timing_policy，不能通过 brief 覆盖")
    for row in _rows(brief.get("locked_dialogue", []), "locked_dialogue"):
        _text(row.get("slot_id"), "locked_dialogue.slot_id")
        _text(row.get("text"), "locked_dialogue.text")
        if "delivery" in row and row["delivery"] not in VALID_DIALOGUE_MODES:
            raise ValueError("locked_dialogue.delivery 不支持该发声方式")


def _normalize_ids(rows: list[dict], prefix: str, warnings: list[str]) -> None:
    """Preserve valid IDs, reserving later IDs before allocating missing or repeated ones."""
    key = f"{prefix}_id"
    reserved = {r[key] for r in rows if isinstance(r.get(key), str)}
    seen: set[str] = set()
    serial = 1
    for index, row in enumerate(rows, 1):
        value = row.get(key)
        if not isinstance(value, str) or len(value) > 128 or not _ID.fullmatch(value) or value in seen:
            while (value := f"{prefix}_{serial:03}") in reserved:
                serial += 1
            reserved.add(value)
            warnings.append(f"第 {index} 项的 {key} 已补为 {value}")
        row[key] = value
        seen.add(value)


def _characters(raw: Any, brief: dict) -> tuple[list[dict], dict[str, str]]:
    cast = []
    names: dict[str, str] = {}
    for row in _rows(raw, "characters_bible"):
        slot = _text(row.get("slot_id"), "characters_bible.slot_id")
        name = _text(row.get("name"), f"{slot}.name")
        if slot in names:
            raise ValueError(f"characters_bible 中 slot_id 重复 {slot}")
        names[slot] = name
        character = {"slot_id": slot, "name": name, **_copy_texts(row, "role", "persona")}
        if "key_props" in row:
            character["key_props"] = [_text(p, "key_props") for p in _list(row["key_props"], "key_props")]
        cast.append(character)
    for asset in _rows(brief.get("cast_assets") or [], "cast_assets"):
        slot = _text(asset.get("slot_id"), "cast_assets.slot_id")
        name = asset.get("name")
        if slot not in names or (name and name != names[slot]):
            raise ValueError(f"必须保留已指定角色 {slot} {name or ''}")
    return cast, names


def _line(row: dict, scene_id: str, names: dict[str, str]) -> dict:
    slot = _text(row.get("slot_id"), f"{scene_id}.dialogue_lines.slot_id")
    if slot not in names:
        raise ValueError(f"{scene_id} 的台词使用了未知角色 {slot}")
    delivery = row.get("delivery", "spoken")
    if delivery not in VALID_DIALOGUE_MODES:
        raise ValueError(f"{scene_id} 的 delivery 必须为 {'/'.join(VALID_DIALOGUE_MODES)}")
    text = _text(row.get("text"), f"{scene_id}.dialogue_lines.text")
    if "\n" in text or "\r" in text:
        raise ValueError(f"{scene_id} 每条对白只允许一行纯台词")
    if re.search(r"\s[/／]\s", text) and re.search(r"[\u4e00-\u9fff]", text) and re.search(r"[a-zA-Z]", text):
        raise ValueError(f"{scene_id} 请勿用斜杠拼接双语对白")
    # Only strip a label that belongs to this speaker. Preserve speech such as 「记住：别回头」.
    while match := _PREFIX.match(text):
        speaker = match[1].strip()
        if speaker in {slot, names[slot]}:
            text = _text(match[2], f"{scene_id}.dialogue_lines.text")
        elif speaker in names or speaker in names.values() or speaker.startswith("Slot_"):
            raise ValueError(f"{scene_id} 对白前缀 {speaker} 与 {slot} 不匹配")
        else:
            break
    return {
        "line_id": row.get("line_id"), "slot_id": slot, "text": text, "delivery": delivery,
        **_copy_texts(row, "subtext", "emotion"),
    }


def _writer_times_scenes(brief: dict) -> bool:
    return brief.get("production_mode") == "video" and brief.get("needs_storyboard") is False


def _scene_timing(scene: dict, duration: float, brief: dict) -> dict:
    dialogue = "\n".join(line["text"] for line in scene["dialogue_lines"])
    return estimate_dialogue_timing(dialogue, duration, brief.get("dialogue_timing_policy"))


def _scene(row: dict, names: dict[str, str], brief: dict) -> dict:
    sid = row.get("scene_id") or "scene"
    present = [_text(s, "present_slots") for s in _list(row.get("present_slots", []), "present_slots")]
    unknown = set(present) - names.keys()
    if unknown:
        raise ValueError(f"{sid} 的 present_slots 含未知角色 {sorted(unknown)}")
    lines = [_line(line, sid, names) for line in _rows(row.get("dialogue_lines", []), "dialogue_lines")]
    scene = {
        "scene_id": row.get("scene_id"),
        "action_beat": _text(row.get("action_beat"), f"{sid}.action_beat"),
        "present_slots": list(dict.fromkeys(present)),
        "dialogue_lines": lines,
        **_copy_texts(row, "title", "location", "value_shift", "hook_note", "sound_mode"),
    }
    if lines and (scene.get("sound_mode") == "silent_visual" or brief.get("sound_mode") == "silent_visual"
                  or brief.get("enable_audio") is False):
        raise ValueError(f"{sid} 无声场景不允许有台词")
    if _writer_times_scenes(brief):
        duration = _seconds(row.get("est_duration_sec"), f"{sid}.est_duration_sec")
        scene["est_duration_sec"] = duration
        timing = _scene_timing(scene, duration, brief)
        if timing["overflow"]:
            raise ValueError(f"{sid} 台词预计需 {timing['estimated_sec']}s，超过场景时长 {duration:g}s")
    return scene


def _script_doc(raw: Any, scenes: list[dict], brief: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("缺少 script_doc 对象")
    doc: dict[str, Any] = {
        "title": _text(raw.get("title"), "script_doc.title"),
        "concept_direction": _text(raw.get("concept_direction"), "script_doc.concept_direction"),
        "highlights": [_text(t, "highlights") for t in _list(raw.get("highlights", []), "highlights")],
    }
    raw_specs = raw.get("video_specs", {})
    if not isinstance(raw_specs, dict):
        raise ValueError("video_specs 必须是对象")
    specs: dict[str, Any] = _copy_texts(raw_specs, "task_type", "style_name", "tone")
    # The review card and director must see the same user-specified production settings.
    if brief.get("target_style"):
        specs["style_name"] = brief["target_style"]
    if brief.get("tone"):
        specs["tone"] = brief["tone"]
    if brief.get("enable_audio") is not None:
        specs["enable_audio"] = brief["enable_audio"]
    if brief.get("sound_mode") == "silent_visual":
        specs["enable_audio"] = False
    video = brief.get("production_mode") == "video"
    if video or raw_specs.get("duration_sec") is not None:
        duration = _seconds(raw_specs.get("duration_sec"), "video_specs.duration_sec")
        if _writer_times_scenes(brief):
            total = sum(s["est_duration_sec"] for s in scenes)
            if not math.isclose(total, duration, abs_tol=1e-6):
                raise ValueError(f"场景时长合计 {total:g}s 与 video_specs.duration_sec={duration:g}s 不符")
        elif video:
            # Each speaking scene includes its own breathing buffer. Apply tolerance only once.
            total_speech = round(sum(_scene_timing(s, duration, brief)["estimated_sec"] for s in scenes), 2)
            has_quiet_scene = any(not s["dialogue_lines"] for s in scenes)
            if total_speech > duration + 0.35 or (has_quiet_scene and total_speech >= duration):
                reason = "需为无对白场景留出时间，" if has_quiet_scene else ""
                raise ValueError(f"台词总用时预计 {total_speech:g}s，{reason}全片将超过总时长 {duration:g}s，"
                                 "请延长时长或先改稿")
        if brief.get("duration_sec") is not None and not math.isclose(duration, brief["duration_sec"]):
            raise ValueError(f"总时长必须为指定的 {brief['duration_sec']}s")
        specs["duration_sec"] = duration
    if video or raw_specs.get("aspect_ratio"):
        ratio = _text(raw_specs.get("aspect_ratio"), "video_specs.aspect_ratio")
        expected = brief.get("aspect_ratio")
        if ratio not in ASPECT_RATIO_MAP or (expected and ASPECT_RATIO_MAP[ratio] != ASPECT_RATIO_MAP[expected]):
            raise ValueError(f"画幅 aspect_ratio 无效或与指定值 {expected} 不符")
        specs["aspect_ratio"] = ASPECT_RATIO_MAP[ratio]
    if specs:
        doc["video_specs"] = specs
    return doc


def validate_script_artifact(artifact: dict, context_bundle: dict) -> tuple[dict, list[str]]:
    """Return a new artifact containing only writer-owned fields. Never trust model state or asset metadata."""
    if not isinstance(artifact, dict):
        raise ValueError("completed 需要 artifact 对象")
    encoded = bounded_json(artifact, value('SCRIPT_WRITER_RESPONSE_BYTES'))
    if _MEDIA_TOKEN.search(encoded):
        raise ValueError("剧本禁止媒体绑定令牌 @img、@audio、@video 或参考图编号")
    cast, names = _characters(artifact.get("characters_bible", []), context_bundle)
    scenes = [_scene(row, names, context_bundle) for row in _rows(artifact.get("scenes"), "scenes")]
    if not scenes:
        raise ValueError("scenes 至少需要一个场景")
    lines = [line for scene in scenes for line in scene["dialogue_lines"]]
    if len(lines) > value('SCRIPT_WRITER_LINE_LIMIT'):
        raise ValueError('全片对白总行数超过上限')
    warnings: list[str] = []
    _normalize_ids(scenes, "scene", warnings)
    _normalize_ids(lines, "line", warnings)
    remaining = iter(lines)
    for locked in context_bundle.get("locked_dialogue") or []:
        if not any(
            line["slot_id"] == locked["slot_id"] and line["text"] == locked["text"]
            and ("delivery" not in locked or line["delivery"] == locked["delivery"])
            for line in remaining
        ):
            raise ValueError(f"必须按原顺序保留 locked_dialogue 中 {locked['slot_id']} 的台词 {locked['text']}")
    normalized: dict[str, Any] = {
        "script_doc": _script_doc(artifact.get("script_doc"), scenes, context_bundle),
        "characters_bible": cast,
        "scenes": scenes,
    }
    if isinstance(artifact.get("dramatic_spine"), dict):
        normalized["dramatic_spine"] = _copy_texts(
            artifact["dramatic_spine"], "story_form", "controlling_idea", "inciting_incident", "climax_turn"
        )
    return normalized, warnings


def bounded_json(data: Any, maximum: int) -> str:
    """Check finite JSON incrementally, avoiding an additional unbounded buffer."""
    chunks, size = [], 0
    try:
        for chunk in json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':')).iterencode(data):
            size += len(chunk.encode('utf-8'))
            if size > maximum:
                raise ValueError('编剧协议内容超过字节上限')
            chunks.append(chunk)
    except (RecursionError, TypeError) as exc:
        raise ValueError('编剧协议必须是有界 JSON 数据') from exc
    return ''.join(chunks)


def edit_dialogue(artifact: dict, edits: list[dict], context: dict, *, allowed_ids: list[str] | None = None):
    """Patch the text of existing lines by ID. No other field comes from the patch."""
    draft = deepcopy(artifact)
    lines = {line["line_id"]: line for scene in draft["scenes"] for line in scene["dialogue_lines"]}
    changed = set()
    for edit in _rows(edits, "dialogue_edits"):
        if set(edit) != {"line_id", "text"}:
            raise ValueError("dialogue_edits 仅接受 line_id 和 text")
        key = _text(edit["line_id"], "line_id")
        if key not in lines or key in changed:
            raise ValueError(f"台词编号 {key} 重复或不存在")
        changed.add(key)
        line = lines[key]
        text = _text(edit["text"], "text")
        if text != line["text"]:
            line["text"] = text
            line.pop("emotion", None)
            line.pop("subtext", None)
    if not changed or (allowed_ids is not None and changed != set(allowed_ids)):
        raise ValueError("请逐句返回指定的台词，不能增删或改动其他句子")
    return validate_script_artifact(draft, context)


def edit_screenplay(artifact: dict, edits: dict, context: dict):
    """Apply user edits without granting a model a broader constrained rewrite."""
    from shared.script_edits import validate
    validate(edits, artifact=artifact)
    draft = deepcopy(artifact)
    for field in ('title', 'concept_direction', 'highlights'):
        if field in edits:
            draft['script_doc'][field] = deepcopy(edits[field])
    for row in edits.get('highlight_edits', []):
        draft['script_doc']['highlights'][row['index']] = row['text']
    if 'dialogue_edits' in edits:
        return edit_dialogue(draft, edits['dialogue_edits'], context)
    scenes = {scene['scene_id']: scene for scene in draft['scenes']}
    lines = {line['line_id']: line for scene in draft['scenes'] for line in scene['dialogue_lines']}
    deleted = set()
    for operation in edits.get('dialogue_ops', []):
        key = operation['line_id']
        if operation['op'] == 'delete':
            deleted.add(key)
        elif operation['op'] == 'insert':
            scenes[operation['scene_id']]['dialogue_lines'].append({
                field: operation[field] for field in ('line_id', 'slot_id', 'delivery', 'text')})
        else:
            line = lines[key]
            changes = {field: operation[field] for field in ('text', 'slot_id', 'delivery') if field in operation}
            if any(line.get(field) != content for field, content in changes.items()):
                line.pop('emotion', None)
                line.pop('subtext', None)
            line.update(changes)
    for scene in draft['scenes']:
        scene['dialogue_lines'] = [line for line in scene['dialogue_lines'] if line['line_id'] not in deleted]
    return validate_script_artifact(draft, context)


def prepare_video_script(artifact: dict, context: dict):
    """Convert a completed script in place in the workflow, preserving the source version."""
    draft = deepcopy(artifact)
    specs = draft["script_doc"].setdefault("video_specs", {})
    scenes = draft["scenes"]
    lengths = [scene.get("est_duration_sec", 0) for scene in scenes]
    total = context.get("duration_sec") or specs.get("duration_sec") or (sum(lengths) if all(lengths) else None)
    ratio = context.get("aspect_ratio") or specs.get("aspect_ratio")
    if not total or not ratio:
        raise ValueError("转为视频请先补齐 duration_sec 和 aspect_ratio，原稿已保留")
    specs.update(duration_sec=total, aspect_ratio=ratio)
    if _writer_times_scenes(context) and (not all(lengths) or not math.isclose(sum(lengths), total)):
        # Reserve speech first, then distribute the remaining time in proportion to the
        # original scene lengths. Never shorten dialogue just to satisfy the requested runtime.
        required = [_scene_timing(scene, total, context)["estimated_sec"] for scene in scenes]
        available = total - sum(required)
        if available < 0 or (not available and 0 in required):
            raise ValueError(f"原稿对白预计需 {sum(required):g} 秒，请延长时长或先改稿，原稿已保留")
        weights = lengths if all(lengths) else [1] * len(scenes)
        weight = sum(weights)
        for scene, minimum, portion in zip(scenes, required, weights, strict=True):
            scene["est_duration_sec"] = round(minimum + available * portion / weight, 3)
        rounding = total - sum(scene["est_duration_sec"] for scene in scenes)
        scenes[-1]["est_duration_sec"] += rounding
    return validate_script_artifact(draft, context)

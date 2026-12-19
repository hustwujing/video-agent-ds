"""Deterministic Structured Shot Compiler, Dialogue Timing Engine & Dynamic QC Rubric Builder.

Replaces brittle stacked-regex prompt mutation on frozen strings with structured ``shot_spec``
recompilation:
  1. Zero contradictions: original stage/dancer/silent clauses are emitted ONLY when active.
  2. Zero art-domain mixing: stylized ``design:<id>`` entries with ``replaces_pack_id`` supersede
     the raw character ``char:<pack_id>`` reference in video generation (preserving raw refs in
     ``superseded_ref_images`` for rollback).
  3. Exact 1-based ``[参考图1..K]`` / ``[参考视频1]`` / ``[参考音频1..M]`` index alignment derived
     directly from live ``ref_images`` / ``ref_audios``.
  4. Compact high-signal prompts (~260-600 chars) tuned to empirical video-model sweet spots.
  5. Machine-readable ``qc_rubric`` dynamically reflecting active cast, scene, style & audio intent.
  6. Dialogue speech-rate estimator & auto-duration adjustment for Class 2B/3/dialogue-parody shots.
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any


_VIDEO_TAG = re.compile(r"\[\s*参考视频\s*(\d+)\s*\]")
_BINDING_HEADER = re.compile(
    r"(?m)^【当前实绑参考索引】(?:\n- 参考(?:视频|图|音频)（按提交顺序严格对应）：[^\n]*)*\n?"
)


def slot_subject_kind(slot_id: str, spec: dict[str, Any], state: dict[str, Any] | None = None) -> str:
    """Use declared layer semantics, including stored plans created before typed binding fixes."""
    kind = (spec.get("layer_kinds") or {}).get(slot_id)
    if not kind:
        kind = (((state or {}).get("blueprint_layers") or {}).get(slot_id) or {}).get("kind")
    return {"rewritable_prop": "prop", "fixed_prop": "prop", "environment": "scene"}.get(kind, "character")


def _binding_name(entry: dict[str, Any], slot_id: str, spec: dict[str, Any], state: dict[str, Any] | None = None) -> str:
    if slot_subject_kind(slot_id, spec, state) != "character":
        override = (spec.get("slot_text_overrides") or {}).get(slot_id)
        if override:
            return str(override)
    return str(entry.get("name") or slot_id)


def is_concrete_ref(ref: dict[str, Any] | None) -> bool:
    """Return True if a ref dict points to a real local file, verified HTTPS URL, or pending design stage."""
    if not isinstance(ref, dict):
        return False
    lp = ref.get("local_path")
    if lp and Path(str(lp)).exists():
        return True
    up = str(ref.get("uploaded_url") or "").strip()
    if up.startswith("https://") or up.startswith("http://"):
        return True
    cid = str(ref.get("cloud_asset_id") or "").strip()
    if cid.startswith("https://") or cid.startswith("http://"):
        return True
    sr = str(ref.get("stage_ref") or "").strip()
    if sr.startswith("design:"):
        return True
    return False


def image_binding_label(ref: dict[str, Any], *, include_description: bool = False) -> str:
    """Avoid leaking search titles, repeated names or descriptions into the generation prompt."""
    owner = str(ref.get("owner_name") or ref.get("pack_id") or "").strip()
    role = str(ref.get("role_tag") or "参考图").strip()
    desc = str(ref.get("desc") or "").strip()
    if ref.get("kind") == "research_image" or ref.get("research_image_id"):
        return str(ref.get("label") or ref.get("character_name") or role)
    label = str(ref.get("label") or owner or role).strip()
    if not ref.get("label") and role not in label:
        label += f"·{role}"
    if include_description and desc and desc not in label:
        label += f"：{desc}"
    return label


def is_character_sheet(ref: dict[str, Any]) -> bool:
    if ref.get("layer_role") in ("prop", "scene", "scene_anchor", "keyframe"):
        return False
    label = " ".join(str(ref.get(k) or "") for k in ("owner_name", "label", "role_tag", "desc"))
    return any(word in label for word in ("三视图", "设定图", "角色设定", "角色转绘", "定妆图"))


def _authored_visual(shot: dict[str, Any]) -> str:
    if shot.get("custom_prompt_override"):
        return _BINDING_HEADER.sub("", str(shot.get("prompt") or "")).strip()
    spec = shot.get("shot_spec") or {}
    return "\n".join(str(spec.get(key) or "") for key in ("motion_and_camera", "custom_instructions"))


def needs_source_video(shot: dict[str, Any]) -> bool:
    body = _authored_visual(shot)
    if _VIDEO_TAG.search(body):
        return True
    if shot.get("requires_source_video") is not None:
        return shot["requires_source_video"]
    # Compatibility for unannotated manual prompts. Never match the generated binding header.
    return bool(shot.get("custom_prompt_override") and re.search(
        r"(?:按|沿用|延续|照搬|照着|复刻|参考|模仿|跟随|还原)(?:该|这段)?(?:原片|原视频|参考视频)",
        _POSITIVE_NEG_CLAUSE_RE.sub("", body),
    ))


def _no_dialogue(shot: dict[str, Any]) -> bool:
    spec = shot.get("shot_spec") or {}
    return str(shot.get("dialogue_mode") or spec.get("dialogue_mode") or "spoken").strip().lower() == "none"


def validate_no_dialogue(shot: dict[str, Any]) -> None:
    spec = shot.get("shot_spec") or {}
    if _no_dialogue(shot) and any((shot.get("dialogue_text"), shot.get("dialogue_lines"),
                                 shot.get("speakers"), spec.get("dialogue_lines"), spec.get("dialogue_goal"))):
        raise ValueError("dialogue_mode=none 表示无对白；请清空台词、说话人和对白情境，或改用对白模式。")


def apply_submission_defaults(shot: dict[str, Any], prompt: str, images: list[dict[str, Any]],
                              audio_enabled: bool, state: dict[str, Any] | None = None) -> str:
    """Compose against the director's inputs, never the compiler's own text or the project topic."""
    validate_no_dialogue(shot)
    cues = []
    if audio_enabled and _no_dialogue(shot):
        cues.append("无对白，不生成台词；仅按本镜声音说明生成配乐或环境音。")
    visual = _authored_visual(shot)
    if shot.get("custom_prompt_override"):
        designs = {d["design_id"]: d for d in (state or {}).get("design_image_stage", [])}
        scenes, sheets = [], []
        for i, ref in enumerate(images, 1):
            role = _classify_ref_role(ref, designs)
            if role == "scene":
                scenes.append(f"[参考图{i}]")
            elif is_character_sheet(ref):
                sheets.append(f"[参考图{i}]")
        if sheets and "排版" not in visual and "分屏" not in visual:
            cues.append(f"{'、'.join(sheets)}只取角色外貌、服饰和比例，纯色背景和多视角排版不入画。")
        if scenes and "机位" not in visual and "构图" not in visual:
            cues.append(f"{'、'.join(scenes)}用于统一场景陈设和空间关系，机位以本镜描述为准。")

    dialogue = bool(audio_enabled and shot.get("dialogue_text"))
    bgm = shot.get("native_bgm")
    subtitles = shot.get("native_subtitles")
    # Older plans have no explicit options. Only honor direct instructions in authored fields.
    authored = f"{visual}\n{shot.get('voice_direction') or ''}"
    if audio_enabled and bgm is True:
        cues.append("按本镜要求配乐。")
    elif audio_enabled and (bgm is False or (dialogue and not any(
            term in authored.casefold() for term in ("bgm", "配乐", "伴奏")))):
        cues.append("无 BGM、无配乐。")
    if subtitles is True:
        cues.append("按本镜要求显示字幕。")
    elif subtitles is False or (dialogue and "字幕" not in authored and "歌词" not in authored):
        cues.append("无画面字幕。")
    return "\n".join([prompt, *cues])


def format_ref_image_binding(refs: list[dict[str, Any]]) -> str:
    concrete = [r for r in (refs or []) if is_concrete_ref(r)]
    parts: list[str] = []
    for i, r in enumerate(concrete, start=1):
        label = image_binding_label(r)
        parts.append(f"[参考图{i}]（{label}）")
    return "、".join(parts)


def format_ref_audio_binding(auds: list[dict[str, Any]]) -> str:
    concrete = [a for a in (auds or []) if is_concrete_ref(a) and not a.get("inactive_for_shot")]
    parts: list[str] = []
    for i, a in enumerate(concrete, start=1):
        name = a.get("canonical_name") or a.get("pack_id", "角色")
        parts.append(f"[参考音频{i}]（{name}干声）")
    return "；".join(parts)


_NON_SPEAKER_COLON_PREFIXES = {
    "时间", "地点", "日期", "人物", "原因", "结果", "步骤", "目标", "主题", "场景",
    "记住", "注意", "提示", "警告", "说明", "重点", "提醒", "总结", "结论", "比如", "例如", "听着", "听好了", "看好了", "老实说",
    "出厂日期", "生产日期", "保质期", "保修期", "有效期", "配料表", "价格", "售价", "原价", "现价",
    "型号", "规格", "编号", "产地", "地址", "电话", "密码", "口令", "答案", "理由", "问题", "办法",
    "秘诀", "真相", "事实", "消息", "通知", "声明", "条件", "规则",
}


_NON_SPEAKER_SUBTITLE_PREFIXES = {
    *_NON_SPEAKER_COLON_PREFIXES,
    "画面", "旁白", "画外音", "内心独白", "字幕", "标题",
    "http", "https", "ftp", "mailto",
}

_SLOT_ID_PREFIX_RE = re.compile(r"^Slot_[A-Za-z0-9_]+$", re.IGNORECASE)
_NON_SPEAKER_NOUN_SUFFIX_RE = re.compile(
    r"(?:日期|时间|地点|地址|电话|编号|型号|规格|价格|售价|原价|单价|总价|产地|成分|配料|配料表|"
    r"保质期|保修期|有效期|密码|口令|规则|条件|原因|理由|结果|结论|总结|重点|提示|警告|说明|步骤|"
    r"方法|办法|目标|主题|标题|字幕|答案|真相|消息|通知|清单|名单|指标|参数|评分|等级|年限|版本|"
    r"批次|货号|品名|名称|[的是为叫])$"
)


def _is_non_speaker_colon_prefix(prefix: str) -> bool:
    p = str(prefix or "").strip()
    if not p:
        return True
    return p.lower() in _NON_SPEAKER_SUBTITLE_PREFIXES or bool(_NON_SPEAKER_NOUN_SUFFIX_RE.search(p))


def _subtitle_segment(text: str, depth: int = 0) -> tuple[str, bool]:
    """Return the spoken text and whether the segment had a speaker label."""
    text = text.strip()
    match = re.match(r"^([^：:\n]{1,24})[：:]\s*(.+)$", text)
    if match:
        name = re.sub(r"[（(][^）)]*[）)]\s*$", "", match[1]).strip()
        if name and _SLOT_ID_PREFIX_RE.match(name):
            # Strip raw slot IDs recursively if chained (e.g. Slot_Host：...)
            if depth >= 4:
                raise ValueError("字幕说话人标识嵌套过深，请检查原台词")
            inner_text, _ = _subtitle_segment(match[2].strip(), depth + 1)
            return inner_text, True
        if (
            name and len(name) <= 14
            and not re.fullmatch(r"[\d\s.\-]+", name)
            and not any(ch in name for ch in "，。！？!?,.、/／\\")
            and not _is_non_speaker_colon_prefix(name)
        ):
            rest = match[2].strip()
            # Also peel a chained raw slot ID right after character name (e.g. 钟离：Slot_Host：台词)
            m_slot = re.match(r"^(Slot_[A-Za-z0-9_]+)[：:]\s*(.+)$", rest, re.IGNORECASE)
            if m_slot:
                rest = m_slot.group(2).strip()
            return rest, True
    return text, False


def _subtitle_turns(text: str) -> list[str]:
    """Keep line wraps and ordinary slashes unless a separator marks a new turn."""
    raw = str(text or "")
    if len(raw) > 16384 or sum(raw.count(ch) for ch in "\n/／") > 2048:
        raise ValueError("单条字幕内容过长或分隔过多，请分段处理")
    raw = "\n".join(line.strip() for line in raw.splitlines() if line.strip())
    # Start a whitespace run only once, even on long captions with no slash.
    parts = re.split(r"(\n|(?<![^\S\n])[^\S\n]*[/／][^\S\n]*|[/／][^\S\n]*)", raw)
    previous, labelled = _subtitle_segment(parts[0])
    turns = [previous]
    endings = tuple("。！？!?")
    for separator, part in zip(parts[1::2], parts[2::2]):
        body, next_labelled = _subtitle_segment(part)
        both_spoken = previous.endswith(endings) and body.endswith(endings)
        # A bare full-width slash may be part of a ratio such as 16／9.
        spaced_slash = separator.strip() in ("/", "／") and len(separator) > 1
        new_turn = next_labelled or (spaced_slash and labelled) or (separator != "\n" and both_spoken)
        ratio = separator != "\n" and previous[-1:].isdigit() and part.strip()[:1].isdigit()
        if new_turn and not ratio and previous and body:
            turns.append(body)
        else:
            turns[-1] += separator + body
        previous, labelled = body, next_labelled
    return [turn for turn in turns if turn]


def _strip_multiline_speaker_prefixes(
    raw: str,
    *,
    known_speakers: set[str] | list[str] | tuple[str, ...] | None = None,
    strict_known_only: bool = False,
) -> str:
    """Strip speaker/slot labels (e.g. '豆包：', 'Slot_Host：') without eating non-speaker colon phrases like '出厂日期：昨天。'."""
    known_low = {str(x).strip().casefold() for x in (known_speakers or ()) if str(x).strip()}
    out_lines: list[str] = []
    for line in str(raw or "").splitlines():
        s = line.strip()
        if not s:
            continue
        for _ in range(3):
            m = re.match(r"^([^：:\n]{1,24})[：:]\s*(.*)$", s)
            if not m:
                break
            prefix = m.group(1).strip()
            rest = m.group(2).strip()
            if not rest:
                break
            is_slot = bool(_SLOT_ID_PREFIX_RE.match(prefix))
            is_known = bool(known_low and prefix.casefold() in known_low)
            looks_like_speaker = (
                not strict_known_only
                and len(prefix) <= 12
                and not re.fullmatch(r"[\d\s.\-]+", prefix)
                and not any(ch in prefix for ch in "，。！？!?,.、/／\\ ")
                and not _is_non_speaker_colon_prefix(prefix)
            )
            if is_slot or is_known or looks_like_speaker:
                s = rest
                continue
            break
        if s:
            out_lines.append(s)
    return "\n".join(out_lines)


def _spoken_cue(line: str, *, sound_only: bool = False) -> re.Pattern[str]:
    """Match a scripted utterance without confusing an onscreen quotation with speech."""
    spoken = _strip_multiline_speaker_prefixes(line)
    cue = r"台词|对白|旁白|(?:说|问|答|念|唱)(?:道|出)?|回答|\b(?:says?|asks?|sings?|replies|dialogue)"
    if line != spoken:
        speaker = re.split(r"[:：]", line, maxsplit=1)[0].strip()
        cue += "|" + re.escape(speaker)
    opening_quote = """[“‘「『"']"""
    closing_quote = """[”’」』"']"""
    prefix = rf"(?:(?:{cue})\s*[：:,，]?\s*{opening_quote}?|^\s*)"
    if sound_only:
        # The voice direction can quote the line without a reporting verb.
        prefix = rf"(?:{prefix}|{opening_quote})"
    return re.compile(
        rf"{prefix}(?P<text>{re.escape(spoken)})(?={closing_quote}|[。！？；，,.!?\n]|$)",
        re.MULTILINE | re.IGNORECASE,
    )


def missing_dialogue(prompt: str, dialogue: str, voice_direction: str = "") -> str:
    """Account for repeated scripted lines when filling speech cues absent from the request."""
    visual = prompt.replace(voice_direction, "", 1) if voice_direction else prompt
    directions = voice_direction
    missing = []
    for line in dialogue.splitlines():
        if not line.strip():
            continue
        match = _spoken_cue(line, sound_only=True).search(directions)
        if match:
            directions = directions[:match.start()] + "\n" + directions[match.end():]
            continue
        match = _spoken_cue(line).search(visual)
        if match:
            visual = visual[:match.start()] + "\n" + visual[match.end():]
        else:
            missing.append(line)
    return "\n".join(missing)


def replace_dialogue_cues(text: str, old: str, new: str, *, sound_only: bool) -> str:
    """Update identifiable inline speech when a structured edit changes its script."""
    new_lines = new.splitlines()
    cursor = 0
    parts = []
    for index, line in enumerate(old.splitlines()):
        if not line.strip():
            continue
        match = _spoken_cue(line, sound_only=sound_only).search(text, cursor)
        if match:
            parts.append(text[cursor:match.start("text")])
            if index < len(new_lines):
                parts.append(_strip_multiline_speaker_prefixes(new_lines[index]))
            cursor = match.end("text")
    parts.append(text[cursor:])
    return "".join(parts)


def estimate_dialogue_timing(
    dialogue_text: str,
    current_duration_sec: float,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Estimate natural spoken duration for Chinese/English dialogue & recommend duration adjustments."""
    cfg = dict(policy or {})
    cjk_cps = float(cfg.get("cjk_chars_per_sec", 4.2))
    en_wps = float(cfg.get("en_words_per_sec", 2.4))
    buffer_sec = float(cfg.get("breathing_buffer_sec", 0.9))
    min_dur = float(cfg.get("min_shot_duration_sec", 3.0))
    max_dur = float(cfg.get("max_shot_duration_sec", math.inf))

    raw = str(dialogue_text or "").strip()
    if not raw:
        return {
            "has_dialogue": False,
            "cjk_chars": 0,
            "en_words": 0,
            "estimated_sec": 0.0,
            "current_duration_sec": round(float(current_duration_sec), 2),
            "recommended_duration_sec": round(float(current_duration_sec), 2),
            "overflow": False,
            "needs_split": False,
            "warning": None,
        }

    # Strip speaker prefixes per line like "豆包：" / "老板：" while keeping spoken imperatives like "记住："
    spoken = _strip_multiline_speaker_prefixes(raw)
    cjk_chars = len(re.findall(r"[\u4e00-\u9fff]", spoken))
    en_words = len(re.findall(r"[A-Za-z0-9']+", spoken))
    pauses = len(re.findall(r"[，,。！？!?；;…—]", spoken)) * 0.18 + len(re.findall(r"[/｜|]", spoken)) * 0.45
    est = round((cjk_chars / max(1.0, cjk_cps)) + (en_words / max(1.0, en_wps)) + pauses + buffer_sec, 2)

    cur = float(current_duration_sec or min_dur)
    overflow = est > (cur + 0.35)
    needs_split = est > max_dur
    rec = max(cur, min(max_dur, float(math.ceil(est)))) if overflow else cur
    rec = round(max(min_dur, min(max_dur, rec)), 2)

    warning = None
    if needs_split:
        warning = (
            f"本镜台词预计需 {est:.1f}s（{cjk_chars}字），已超出单镜上限 {max_dur:.0f}s，"
            "建议拆镜或精简台词。"
        )
    elif overflow:
        warning = (
            f"本镜台词预计需 {est:.1f}s（{cjk_chars}字），超出当前 {cur:.1f}s，"
            f"建议精简台词或显式将 duration_sec 调整至约 {rec:.1f}s 以避免语速过快或截断。"
        )

    return {
        "has_dialogue": True,
        "cjk_chars": cjk_chars,
        "en_words": en_words,
        "estimated_sec": est,
        "current_duration_sec": round(cur, 2),
        "recommended_duration_sec": rec,
        "overflow": overflow,
        "needs_split": needs_split,
        "warning": warning,
    }


def _short_desc(text: str, limit: int = 44) -> str:
    s = re.sub(r"\s+", " ", str(text or "").strip())
    if len(s) <= limit:
        return s
    return s[: limit - 1].rstrip("，,；;、 ") + "…"


def deduplicate_superseded_refs(shot: dict[str, Any], state: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Exclude raw character pack refs when a stylized design:<id> explicitly supersedes that pack_id.

    Superseded raw refs are stashed in ``shot['superseded_ref_images']`` so removing the stylized
    design later can seamlessly restore the raw character reference.
    """
    designs_by_id = {
        d["design_id"]: d
        for d in ((state or {}).get("design_image_stage") or [])
        if isinstance(d, dict) and d.get("design_id")
    }
    refs = list(shot.get("ref_images") or [])
    superseded_packs: set[str] = set()
    has_override_scene_design = False
    for r in refs:
        sr = str(r.get("stage_ref") or "")
        if sr.startswith("design:"):
            did = sr.removeprefix("design:")
            d_obj = designs_by_id.get(did) or {}
            if (r.get("layer_role") or d_obj.get("layer_role")) == "scene":
                has_override_scene_design = True
            rep_single = r.get("replaces_pack_id") or d_obj.get("replaces_pack_id")
            if rep_single:
                superseded_packs.add(str(rep_single))
            for rp in (r.get("replaces_pack_ids") or d_obj.get("replaces_pack_ids") or []):
                if rp:
                    superseded_packs.add(str(rp))

    # Restore any previously stashed raw refs whose superseding design is no longer present on the shot
    stashed = list(shot.get("superseded_ref_images") or [])
    if stashed:
        restored: list[dict[str, Any]] = []
        still_stashed: list[dict[str, Any]] = []
        active_ids = {
            str(r.get("pack_id") or r.get("asset_code"))
            for r in refs
            if (r.get("pack_id") or r.get("asset_code")) and not r.get("stage_ref")
        }
        for sr_ref in stashed:
            ref_id = str(sr_ref.get("pack_id") or sr_ref.get("asset_code") or "").strip()
            is_orig_scene = not sr_ref.get("stage_ref") and (
                str(sr_ref.get("asset_code") or "").startswith("SC")
                or str(sr_ref.get("role_tag") or "").startswith("SC")
                or sr_ref.get("asset_type") == "场景空镜底图"
            )
            if is_orig_scene:
                if not has_override_scene_design:
                    restored.append(sr_ref)
                else:
                    still_stashed.append(sr_ref)
            elif ref_id and ref_id not in superseded_packs and ref_id not in active_ids:
                restored.append(sr_ref)
                active_ids.add(ref_id)
            else:
                still_stashed.append(sr_ref)
        if restored:
            refs = [*restored, *refs]
        stashed = still_stashed

    if not superseded_packs and not has_override_scene_design:
        shot["ref_images"] = refs
        if stashed:
            shot["superseded_ref_images"] = stashed
        else:
            shot.pop("superseded_ref_images", None)
        return refs

    kept: list[dict[str, Any]] = []
    stashed_keys = {(x.get("pack_id"), x.get("asset_code"), x.get("local_path")) for x in stashed}
    for r in refs:
        pid = r.get("pack_id")
        acode = r.get("asset_code")
        ref_id = str(pid or acode or "").strip()
        is_orig_scene = (
            has_override_scene_design
            and not r.get("stage_ref")
            and (
                str(acode or "").startswith("SC")
                or str(r.get("role_tag") or "").startswith("SC")
                or r.get("asset_type") == "场景空镜底图"
            )
        )
        if (ref_id and not r.get("stage_ref") and ref_id in superseded_packs) or is_orig_scene:
            k = (pid, acode, r.get("local_path"))
            if k not in stashed_keys:
                stashed.append(r)
                stashed_keys.add(k)
            continue
        kept.append(r)

    shot["ref_images"] = kept
    if stashed:
        shot["superseded_ref_images"] = stashed
    return kept


def _classify_ref_role(ref: dict[str, Any], designs_by_id: dict[str, dict[str, Any]]) -> str:
    """Return semantic role of a ref entry: 'lead' | 'dancer_sheet' | 'crowd' | 'scene' | 'prop' | 'other'."""
    sr = str(ref.get("stage_ref") or "")
    d_obj = designs_by_id.get(sr.removeprefix("design:")) if sr.startswith("design:") else {}
    layer = str(ref.get("layer_role") or (d_obj or {}).get("layer_role") or "").strip().lower()
    if layer == "scene_anchor":
        return "scene"
    if layer in ("lead", "dancer_sheet", "crowd", "scene", "prop", "style", "keyframe"):
        return layer
    role_tag = str(ref.get("role_tag") or (d_obj or {}).get("role_tag") or "")
    title = str(ref.get("owner_name") or (d_obj or {}).get("title") or "")
    combined = f"{role_tag} {title}"
    if ref.get("replaces_pack_id") or (d_obj or {}).get("replaces_pack_id"):
        return "lead"
    if any(k in combined for k in ("伴舞", "群舞", "dancer")):
        return "dancer_sheet"
    if any(k in combined for k in ("观众", "crowd")):
        return "crowd"
    if any(k in combined for k in ("场景", "空镜", "舞台", "街景", "背景", "SC0", "SC_")) or ref.get("kind") in ("scene_or_style_ref", "scene_direction_view"):
        return "scene"
    if any(k in combined for k in ("道具", "商品", "prop", "PR0", "PR_")):
        return "prop"
    if ref.get("pack_id"):
        return "lead"
    return "other"


def _sync_manual_binding_header(
    shot: dict[str, Any],
    concrete_refs: list[dict[str, Any]],
    auds: list[dict[str, Any]],
    has_clip: bool,
    designs_by_id: dict[str, dict[str, Any]],
) -> None:
    """Keep the neutral 【当前实绑参考索引】 header synced for non-shot_spec / custom_prompt_override shots."""
    raw = str(shot.get("prompt") or "")
    body = re.sub(r"^【当前实绑参考索引】[\s\S]*?(?:\n\n|\Z)", "", raw).strip()
    if not body:
        return
    idx_lines: list[str] = []
    if has_clip:
        idx_lines.append("- [参考视频1] = 原片参考视频（主体动作轨迹与运镜基准）")
    for i, r in enumerate(concrete_refs, start=1):
        design = designs_by_id.get(str(r.get("stage_ref") or "").removeprefix("design:")) or {}
        label = image_binding_label({**r, "owner_name": design.get("title") or r.get("owner_name") or r.get("canonical_name")})
        idx_lines.append(f"- [参考图{i}] = {label}")
    for ai, a in enumerate(auds, start=1):
        aname = str(a.get("canonical_name") or a.get("pack_id") or "角色").strip()
        idx_lines.append(f"- [参考音频{ai}] = {aname}参考干声")
    if idx_lines:
        shot["prompt"] = "【当前实绑参考索引】\n" + "\n".join(idx_lines) + "\n\n" + body
    else:
        shot["prompt"] = body


_META_SLOT_ANCHOR_RE = re.compile(
    r"(?:仅按本次独立角色图|不默认沿用示范人物|按本次独立角色图和音色识别|运行时按用户世界定妆)"
)
_UNBOUND_SLOT_TOKEN_RE = re.compile(r"\{\{(Slot_[^}]+)\}\}")
_HARDCODED_SLOT_COUNT_RE = re.compile(r"([二两三四五六七八九十\d]+)人身份对应([二两三四五六七八九十\d]+)个槽位")
_CN_COUNT_MAP = {"二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def _short_prop_label(raw_prop: str, fallback: str = "开场关键道具") -> str:
    txt = str(raw_prop or "").strip()
    if not txt:
        return fallback
    if len(txt) <= 28 and not re.search(r"[。！？!?；;\n]", txt):
        return txt
    return fallback


def _is_meta_slot_anchor(text: str) -> bool:
    return bool(_META_SLOT_ANCHOR_RE.search(str(text or "")))


def _resolve_slot_placeholders(
    text: str, spec: dict[str, Any], ref_index_by_slot: dict[str, str], state: dict[str, Any] | None = None,
) -> str:
    """Replace {{Slot_*}} placeholders purely from structured ``spec`` metadata (zero hardcoded slot names)."""
    out = str(text or "")
    slot_bindings = spec.get("slot_bindings") or {}
    for sl, entries in slot_bindings.items():
        if not entries:
            continue
        names = "与".join(_binding_name(e, sl, spec, state) for e in entries)
        out = out.replace("{{" + sl + "}}", names)
    # Explicit text overrides per slot
    for sl, txt_val in (spec.get("slot_text_overrides") or {}).items():
        if txt_val:
            out = out.replace("{{" + sl + "}}", str(txt_val))
    # Dynamic layer_kind-based placeholder resolution (zero hardcoded slot names!)
    layer_kinds = spec.get("layer_kinds") or {}
    prop_name = _short_prop_label(str(spec.get("core_prop_name") or "").strip(), fallback="")
    bd_desc = str(spec.get("backup_dancers_label") or "后排群演/伴舞").strip()
    cr_desc = str(spec.get("crowd_label") or "反切反应人物").strip()
    nullable_single = set(spec.get("single_mode_nullable_slots") or [])
    single_ph_map = spec.get("single_mode_placeholders") or {}
    lead_fallback = ""
    for sl_b, entries_b in slot_bindings.items():
        if entries_b and layer_kinds.get(sl_b) == "primary_cast":
            lead_fallback = "与".join(str(e.get("name") or sl_b) for e in entries_b)
            break
    for sl, kind in layer_kinds.items():
        tok = "{{" + sl + "}}"
        if tok not in out:
            continue
        if kind == "rewritable_prop":
            out = out.replace(tok, prop_name or "关键道具")
        elif kind == "background_cast":
            out = out.replace(tok, bd_desc)
        elif kind == "reaction_cutaway":
            out = out.replace(tok, cr_desc)
        elif spec.get("cast_mode") == "single" and sl in nullable_single:
            out = out.replace(tok, str(single_ph_map.get(sl) or "规则/环境阻碍"))
        elif kind == "supporting_cast" and sl not in slot_bindings:
            # Unbound optional supporting cast slot: never emit boilerplate meta-instructions!
            kept_lbl = str((spec.get("kept_slot_labels") or {}).get(sl) or "").strip()
            if kept_lbl and not _is_meta_slot_anchor(kept_lbl) and not kept_lbl.startswith(("可选配角", "本次配角")):
                out = out.replace(tok, kept_lbl)
            else:
                out = out.replace(tok, "")
    # Fallback cleanup for any remaining kept slot anchors (skipping meta-instruction boilerplate)
    kept_anchors = spec.get("kept_slot_labels") or {}
    for sl, lbl in kept_anchors.items():
        lbl_s = str(lbl or "").strip()
        if not lbl_s or _is_meta_slot_anchor(lbl_s):
            out = out.replace("{{" + sl + "}}", "")
        else:
            out = out.replace("{{" + sl + "}}", lbl_s)
    out = re.sub(r"\{\{Slot_[^}]+\}\}", lead_fallback or "同场角色", out)
    # Clean up dangling punctuation left when unbound optional NPC tokens were omitted
    out = re.sub(r"([、，,])\1+", r"\1", out)
    out = re.sub(r"(?:^|(?<=[，。；]))[、，,]+", "", out)
    out = re.sub(r"与(?=[外貌动作身形跟着和，。；]|$)", "", out)
    out = re.sub(r"(?:^|(?<=[，。；]))(?:与|和)(?=[A-Za-z\u4e00-\u9fff])", "", out)
    out = re.sub(r"^[、，,；;\s]+", "", out)
    return out.strip()


_GUARD_LEADING_PREFIX_RE = re.compile(r"^(?:严禁残留|不得残留|禁止残留|不可残留|不得出现|严禁出现)+")
_POSITIVE_NEG_CLAUSE_RE = re.compile(
    r"(?:(?:把|将)原片[^，。；\n]*?(?:替换为|改为|换成)|(?:不要|严禁|不得|禁止|去除|清空|无|勿)[^，。；\n]*)"
)
_GUARD_GENERIC_NOISE = (
    "原片",
    "默认背景",
    "背景",
    "画面",
    "前景",
    "穿帮",
    "元素",
    "结构",
    "风格",
    "示范",
    "人物",
    "装扮",
    "作为",
    "默认",
    "分层",
    "贫民窟",
    "机位",
    "镜头",
    "夸张",
    "宣布",
    "启动",
    "面向",
    "黑色",
    "白色",
    "红色",
    "蓝色",
    "绿色",
    "黄色",
    "金色",
    "银色",
    "暗色",
    "亮色",
    "暖橙",
    "左侧",
    "右侧",
    "上方",
    "下方",
    "上层",
    "下层",
    "发饰",
    "服饰",
    "造型",
    "服装",
    "细节",
    "材质",
    "光影",
    "色调",
    "色彩",
    "环境",
    "空间",
    "比例",
    "线条",
    "质感",
    "道具",
    "位置",
    "方向",
    "关系",
    "状态",
    "破屋",
    "隔海",
    "等等",
    "等",
)


def _extract_positive_intent_text(
    shot: dict[str, Any],
    spec: dict[str, Any],
    state: dict[str, Any] | None,
) -> str:
    """Collect intentionally requested scene & character features (excluding negated/replaced phrases)."""
    world = (state or {}).get("world_adaptation") or {}
    designs_by_id = {
        str(d.get("design_id") or ""): d
        for d in ((state or {}).get("design_image_stage") or [])
        if isinstance(d, dict) and d.get("design_id")
    }
    raw_parts: list[str] = [
        str(spec.get("scene_override_desc") or ""),
        str(world.get("scene_override_desc") or ""),
        str(spec.get("visual_action_override") or ""),
        str(shot.get("title") or ""),
        _resolve_slot_placeholders(str(spec.get("motion_and_camera") or ""), spec, {}, state),
    ]
    if shot.get("custom_prompt_override") and shot.get("prompt"):
        custom_body = re.sub(r"^【当前实绑参考索引】(?:\n-[^\n]*)*\n*", "", str(shot.get("prompt") or "")).strip()
        if custom_body:
            raw_parts.append(custom_body)
    for d in designs_by_id.values():
        if str(d.get("layer_role") or "").lower() in ("scene", "lead", "supporting", "crowd", "dancer_sheet"):
            raw_parts.append(str(d.get("prompt") or ""))
    for bc in (state or {}).get("bound_characters") or []:
        if isinstance(bc, dict):
            raw_parts.append(str(bc.get("canonical_name") or ""))
            raw_parts.append(str(bc.get("appearance_features") or ""))
            raw_parts.append(str(bc.get("selected_view_desc") or ""))
    for r in shot.get("ref_images") or []:
        if isinstance(r, dict) and is_concrete_ref(r):
            raw_parts.append(str(r.get("owner_name") or ""))
            raw_parts.append(str(r.get("desc") or ""))
    cleaned = [_POSITIVE_NEG_CLAUSE_RE.sub(" ", p) for p in raw_parts if p and p.strip()]
    return " ".join(cleaned)


def _guard_item_conflicts_with_intent(item: str, positive_text: str) -> bool:
    if not item or not positive_text:
        return False
    core = _GUARD_LEADING_PREFIX_RE.sub("", item)
    # Direct 4-char CJK phrase check before generic noise stripping (catches e.g. "面向镜头夸张宣布启动" verbatim in shot intent)
    pre_orig = re.split(r"的原片|等前景|等分层", core, maxsplit=1)[0].strip()
    for m4 in re.findall(r"[\u4e00-\u9fff]{4,}", pre_orig):
        for idx in range(len(m4) - 3):
            if m4[idx : idx + 4] in positive_text:
                return True
    for nw in _GUARD_GENERIC_NOISE:
        core = core.replace(nw, " ")
    cjk_runs = re.findall(r"[\u4e00-\u9fff]{2,}", core)
    for run in cjk_runs:
        if run in positive_text:
            return True
        if len(run) >= 3:
            for idx in range(len(run) - 1):
                bg = run[idx : idx + 2]
                if bg in positive_text:
                    return True
    return False


def _filter_active_scene_leak_guards(
    raw_guards: list[Any],
    shot: dict[str, Any],
    spec: dict[str, Any],
    state: dict[str, Any] | None,
) -> list[str]:
    """Normalize scene_leak_guards (no double negation) and drop rules contradicting active scene/character intent."""
    positive_text = _extract_positive_intent_text(shot, spec, state)
    out: list[str] = []
    for raw in raw_guards or []:
        g = _GUARD_LEADING_PREFIX_RE.sub("", str(raw or "").strip()).strip("。；; ")
        if not g:
            continue
        # Strip conditional tail like "，除非用户场景明确包含海景" before checking overlap
        body = re.split(r"[，,]\s*除非", g, maxsplit=1)[0].strip("。；; ")
        sub_items = [s.strip() for s in re.split(r"[、，,]+|(?<=[\u4e00-\u9fff])(?:或|和)(?=[\u4e00-\u9fff])", body) if s.strip()]
        if len(sub_items) <= 1:
            if _guard_item_conflicts_with_intent(body, positive_text):
                continue
            cleaned = g
        else:
            kept_subs = [s for s in sub_items if not _guard_item_conflicts_with_intent(s, positive_text)]
            if not kept_subs:
                continue
            if len(kept_subs) == len(sub_items):
                cleaned = g
            else:
                # If the remaining sub-item is only a generic wrap-up tail (e.g. "原片船艇元素"), drop the whole guard
                meaningful_kept = [
                    s for s in kept_subs
                    if re.search(r"[\u4e00-\u9fff]{2,}", "".join(
                        s_part for s_part in [s]
                    ).replace("原片", "").replace("元素", "").replace("结构", "").replace("船艇", "").replace("场景", ""))
                ]
                if not meaningful_kept or (len(kept_subs) <= 1 and len(sub_items) >= 3):
                    continue
                cleaned = "、".join(kept_subs)
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


_POST_EDIT_RULE = re.compile(r"鬼畜卡点|硬切卡点|花字|字幕条|闪白转场|后期特效")


def _raw_video_rule(rule: str) -> str:
    """Keep independently judgeable shot requirements in mixed editing notes."""
    if not _POST_EDIT_RULE.search(rule):
        return rule
    kept = []
    for clause in re.split(r"[，,。；;、/]+", rule):
        clause = re.sub(r"(?<=机位)(?:鬼畜|硬切)卡点$", "", clause.strip())
        if clause and not _POST_EDIT_RULE.search(clause):
            kept.append(clause)
    return "，".join(kept)


def build_qc_rubric(
    shot: dict[str, Any],
    spec: dict[str, Any],
    state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute machine-readable QC rubric dynamically from the shot's active spec & world state."""
    world = (state or {}).get("world_adaptation") or {}
    scene_mode = spec.get("scene_mode") or world.get("scene_mode") or "keep_original"
    style_mode = spec.get("style_mode") or world.get("style_mode") or "original_preserve"
    bd_mode = spec.get("backup_dancers_mode") or world.get("backup_dancers_mode") or "keep_original"
    crowd_mode = spec.get("crowd_mode") or world.get("crowd_mode") or "keep_original"
    audio_enabled = bool(spec.get("audio_enabled"))

    slot_bindings = spec.get("slot_bindings") or {}
    layer_kinds = spec.get("layer_kinds") or {}
    bound_names = [
        str(e.get("name") or sl).strip()
        for sl, entries in slot_bindings.items()
        for e in (entries or [])
        if slot_subject_kind(sl, spec, state) == "character" and str(e.get("name") or sl).strip()
    ]
    unbound_supporting_slots = {
        sl for sl in (spec.get("present_slots") or [])
        if layer_kinds.get(sl) == "supporting_cast" and sl not in slot_bindings
    }
    base_mk: list[str] = []
    for raw_mk in (spec.get("base_must_keep") or spec.get("qc_must_keep") or []):
        mk_str = _raw_video_rule(str(raw_mk or "").strip())
        if not mk_str:
            continue
        # Drop rubric items whose sole subject is an unbound optional supporting cast slot
        tokens_in_mk = _UNBOUND_SLOT_TOKEN_RE.findall(mk_str)
        if tokens_in_mk and all(tok in unbound_supporting_slots for tok in tokens_in_mk):
            continue
        # Drop hardcoded "两位帮助者招手引导" when optional helper NPC slots are unbound
        if "帮助者" in mk_str and unbound_supporting_slots and not any(
            sl in slot_bindings for sl in (spec.get("present_slots") or []) if layer_kinds.get(sl) == "supporting_cast" and sl not in ("Slot_NPC_1",)
        ):
            continue
        resolved_mk = _resolve_slot_placeholders(mk_str, spec, {}, state)
        if not resolved_mk or _is_meta_slot_anchor(resolved_mk):
            continue
        # Dynamically reconcile hardcoded headcount rubrics (e.g. "四人身份对应四个槽位") with actual bound cast count
        m_cnt = _HARDCODED_SLOT_COUNT_RE.search(resolved_mk)
        if m_cnt and bound_names:
            raw_n = m_cnt.group(1)
            expected_n = int(raw_n) if raw_n.isdigit() else _CN_COUNT_MAP.get(raw_n, 0)
            if expected_n and expected_n != len(bound_names):
                resolved_mk = f"已绑定角色（{'、'.join(bound_names)}）身份与外观各自清晰对应"
        if resolved_mk not in base_mk:
            base_mk.append(resolved_mk)
    visual_action = _raw_video_rule(str(spec.get("visual_action_override") or ""))
    if visual_action:
        must_keep: list[str] = [f"准确演绎本镜动作：{_short_desc(visual_action, 72)}"]
        for bm in base_mk:
            if bm not in must_keep:
                must_keep.append(bm)
    else:
        must_keep = base_mk
        if not must_keep:
            if shot.get("source_clip_local") or shot.get("source_clip_asset_id"):
                must_keep.append("严格还原原片动作轨迹、走位与镜头切换节奏")
            else:
                must_keep.append("画面动作与运镜连贯流畅")

    must_replace: list[str] = []
    expected_chars = 0
    for sl, entries in (spec.get("slot_bindings") or {}).items():
        for e in entries:
            nm = _binding_name(e, sl, spec, state)
            subject_kind = slot_subject_kind(sl, spec, state)
            if subject_kind == "prop":
                must_replace.append(f"道具「{nm}」的外形、颜色与结构符合设定，物理接触自然")
            elif subject_kind == "scene":
                must_replace.append(f"场景「{nm}」的布局、材质与光影符合设定")
            else:
                must_replace.append(f"锁定角色「{nm}」的五官、发型、服饰与原始头身比")
                expected_chars += 1
    for sl, description in (spec.get("slot_text_overrides") or {}).items():
        if not description or sl in slot_bindings or sl not in (spec.get("present_slots") or []):
            continue
        subject_kind = slot_subject_kind(sl, spec, state)
        if subject_kind == "prop":
            must_replace.append(f"道具「{description}」的外形、颜色与结构符合设定，物理接触自然")
        elif subject_kind == "scene":
            must_replace.append(f"场景「{description}」的布局、材质与光影符合设定")

    if style_mode != "original_preserve" and (spec.get("target_style_name") or world.get("target_style_name")):
        sname = spec.get("target_style_name") or world.get("target_style_name")
        must_replace.append(f"全画幅统一呈现「{sname}」视觉画风与色彩光影")
    if scene_mode != "keep_original" and (spec.get("scene_override_desc") or world.get("scene_override_desc")):
        sdesc = _short_desc(spec.get("scene_override_desc") or world.get("scene_override_desc") or "", 40)
        must_replace.append(f"环境背景替换为：{sdesc}")
    if spec.get("has_dancers"):
        if bd_mode == "remove_clean":
            must_replace.append("清空原片后排伴舞人员，画面仅保留指定主角")
        elif bd_mode in ("replace_group_sheet", "replace_cast"):
            must_replace.append(f"后排伴舞替换为：{spec.get('backup_dancers_label') or '指定伴舞团'}，且不出现多余分身")
    if spec.get("is_crowd_shot"):
        if crowd_mode == "stylize_match":
            must_replace.append("台下观众席人物与背景完整转绘为目标画风，不保留原片写实画面")
        elif crowd_mode == "replace_cast":
            must_replace.append(f"观众席人物替换为：{spec.get('crowd_label') or '指定客串角色'}")
    fixed_prop_refs = [
        ref for ref in (shot.get("ref_images") or [])
        if is_concrete_ref(ref) and str(ref.get("asset_code") or ref.get("role_tag") or "").startswith("PR_")
    ]
    if spec.get("is_rewrite_prop"):
        for ref in fixed_prop_refs:
            label=str(ref.get('owner_name') or ref.get('name') or ref.get('asset_code') or ref.get('role_tag')).strip()
            rule=f"核心道具清晰呈现「{label}」且物理接触自然"
            if label and rule not in must_replace:must_replace.append(rule)
    fg_overlays = spec.get("foreground_overlays") or []
    replaced_slots = set((spec.get("slot_bindings") or {}).keys())
    removed_fg_slots = set(spec.get("removed_foreground_slots") or [])
    for fg in fg_overlays:
        if not isinstance(fg, dict):
            continue
        fg_sid = str(fg.get("slot_id") or "")
        if fg_sid and (fg_sid in replaced_slots or fg_sid in removed_fg_slots):
            continue
        prule = str(fg.get("preservation_rule") or "").strip()
        if prule:
            must_keep.append(prule)
        else:
            must_keep.append(f"完整保留前景元素「{fg.get('role_name') or fg.get('slot_id')}」并与主体动作协调，绝不消除或混淆")
    if fixed_prop_refs:
        must_keep.append("固定核心道具外形、颜色与结构严格对齐参考图，不得变形为无关物件")

    forbid_leaks: list[str] = ["串脸/变回原片人物", "多手多脚/肢体穿模/角色克隆分身", "未要求的画面文字、乱码或水印"]
    for fg in fg_overlays:
        if not isinstance(fg, dict):
            continue
        frule = str(fg.get("forbid_leak_rule") or "").strip()
        if frule and frule not in forbid_leaks:
            forbid_leaks.append(frule)
    if spec.get("cast_mode") == "single":
        forbid_leaks.append("单人模式下凭空生成未绑定的第二名人物或画外对手")
    if scene_mode != "keep_original" or style_mode != "original_preserve":
        for g in _filter_active_scene_leak_guards(spec.get("scene_leak_guards") or [], shot, spec, state):
            if g not in forbid_leaks:
                forbid_leaks.append(g)
    if spec.get("has_dancers") and bd_mode == "remove_clean":
        bg_leaks = [str(x).strip() for x in (spec.get("background_cast_forbid_leaks") or []) if str(x).strip()] or [
            "原片未清理的背景群演/伴舞残留"
        ]
        for bl in bg_leaks:
            if bl not in forbid_leaks:
                forbid_leaks.append(bl)
    for cs_dir in spec.get("content_safety_directives") or []:
        cs_s = str(cs_dir).strip()
        if cs_s and cs_s not in forbid_leaks:
            forbid_leaks.append(cs_s)
    if audio_enabled and (shot.get("dialogue_text") or spec.get("dialogue_goal")):
        forbid_leaks.append("有声对白镜头静音或漏说核心台词")

    rubric: dict[str, Any] = {
        "must_keep": [clean for item in must_keep if (clean := _raw_video_rule(item))],
        "must_replace": must_replace,
        "forbid_leaks": forbid_leaks,
        "expected_audio": audio_enabled,
        "expected_dialogue": str(shot.get("dialogue_text") or "").strip(),
    }
    explicit_cnt = spec.get("expected_character_count")
    if isinstance(explicit_cnt, int) and explicit_cnt > 0:
        rubric["expected_character_count"] = explicit_cnt
    return rubric


def _format_staging_bible(staging_bible: Any, present_slots: list[str] | None = None) -> str:
    """Format run-wide spatial layout, lighting key, and axis lock into a compact prompt section."""
    if not staging_bible:
        return ""
    if isinstance(staging_bible, str):
        return staging_bible.strip()
    if not isinstance(staging_bible, dict):
        return ""
    allowed_slots = {str(s).strip() for s in present_slots if str(s).strip()} if present_slots is not None else None
    parts: list[str] = []
    field_labels = (
        ("setting", "主场景"),
        ("layout_axes", "空间左右方位"),
        ("lighting_key", "主光源方向"),
        ("camera_line", "轴线与机位规则"),
        ("cast_anchors", "固定站位/造型锚点"),
    )
    for key, label in field_labels:
        val = staging_bible.get(key)
        if isinstance(val, list):
            val_s = "；".join(str(x).strip() for x in val if str(x).strip())
        elif isinstance(val, dict):
            items = val.items()
            if key == "cast_anchors" and allowed_slots is not None:
                items = [(k, v) for k, v in items if str(k).strip() in allowed_slots]
            val_s = "；".join(f"{k}：{v}" for k, v in items if str(v).strip())
        else:
            val_s = str(val or "").strip()
        if val_s:
            parts.append(f"- {label}：{val_s}")
    if not parts:
        # Preserve any arbitrary non-empty keys gracefully
        for k, v in staging_bible.items():
            vs = str(v or "").strip()
            if vs:
                parts.append(f"- {k}：{vs}")
    return "\n".join(parts)


def _format_shot_blocking(blocking: Any) -> str:
    """Format explicit per-shot foreground/background, screen-left/right, and gaze vectors."""
    if not blocking:
        return ""
    if isinstance(blocking, str):
        return blocking.strip()
    if isinstance(blocking, list):
        return "；".join(str(x).strip() for x in blocking if str(x).strip())
    if not isinstance(blocking, dict):
        return ""
    parts: list[str] = []
    for k, v in blocking.items():
        if isinstance(v, list):
            vs = "、".join(str(x).strip() for x in v if str(x).strip())
        else:
            vs = str(v or "").strip()
        if vs:
            parts.append(f"{k}：{vs}")
    return "；".join(parts)


def _format_shot_beats(beats: Any) -> str:
    """Format timecoded beat progression [{t, shot_size, camera, action, gaze, dialogue}] for multi-beat/long shots."""
    if not isinstance(beats, list) or not beats:
        return ""
    lines: list[str] = []
    for idx, b in enumerate(beats, start=1):
        if isinstance(b, str):
            bs = b.strip()
            if bs:
                lines.append(f"- {bs}")
            continue
        if not isinstance(b, dict):
            continue
        t_lbl = str(b.get("t") or b.get("time") or b.get("time_range") or f"第{idx}拍").strip()
        shot_sz = str(b.get("shot_size") or b.get("framing") or "").strip()
        cam = str(b.get("camera") or b.get("camera_movement") or "").strip()
        act = str(b.get("action") or b.get("visual") or "").strip()
        gaze = str(b.get("gaze") or b.get("eyeline") or "").strip()
        dlg = str(b.get("dialogue") or "").strip()
        meta_bits = [x for x in (shot_sz, cam) if x]
        prefix = f"[{t_lbl}]" + (f"（{' · '.join(meta_bits)}）" if meta_bits else "")
        body_bits = [x for x in (act, f"视线：{gaze}" if gaze else "", f"台词：{dlg}" if dlg else "") if x]
        if body_bits:
            lines.append(f"- {prefix} " + "；".join(body_bits))
    return "\n".join(lines)


def recompile_shot(shot: dict[str, Any], state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Deterministically recompile ``shot['prompt']`` and ``shot['qc_rubric']`` from ``shot['shot_spec']``.

    Safe to call after ANY plan mutation. If ``shot`` has no ``shot_spec`` (legacy/free_create shot)
    or has ``custom_prompt_override=True``, still deduplicates superseded refs and keeps the
    ``【当前实绑参考索引】`` header synced without clobbering manual director prose.
    """
    validate_no_dialogue(shot)
    designs_by_id = {
        d["design_id"]: d
        for d in ((state or {}).get("design_image_stage") or [])
        if isinstance(d, dict) and d.get("design_id")
    }

    # 1. Always deduplicate superseded raw char refs before indexing
    deduplicate_superseded_refs(shot, state)

    raw_refs = list(shot.get("ref_images") or [])
    concrete_refs = [r for r in raw_refs if is_concrete_ref(r)]
    spec = shot.get("shot_spec")

    has_clip = bool(shot.get("source_clip_local") or shot.get("source_clip_asset_id") or shot.get("uploaded_clip_url"))
    auds = [a for a in (shot.get("ref_audios") or []) if is_concrete_ref(a) and not a.get("inactive_for_shot")]

    # Track ref budget warning (>4 images with video degrades multi-subject consistency)
    if has_clip and len(concrete_refs) > 4:
        shot["ref_budget_warning"] = f"本镜带原片且绑定了 {len(concrete_refs)} 张参考图（建议 <=4 张，优先用群像合图减少参考图数量）"
    else:
        shot.pop("ref_budget_warning", None)

    if not isinstance(spec, dict):
        _sync_manual_binding_header(shot, concrete_refs, auds, has_clip, designs_by_id)
        return shot

    # Always refresh qc_rubric even if custom_prompt_override is set
    shot["qc_rubric"] = build_qc_rubric(shot, spec, state)

    if shot.get("shot_state") in ("reuse_clean", "skip") and not spec.get("force_compile"):
        return shot

    if shot.get("custom_prompt_override"):
        _sync_manual_binding_header(shot, concrete_refs, auds, has_clip, designs_by_id)
        return shot

    if spec.get('raw_prompt') or shot.get('raw_prompt'):
        from .raw_prompt import thin_bind_raw_prompt
        shot['prompt'], shot['raw_prompt_binding'] = thin_bind_raw_prompt(shot, state)
        return shot

    world = (state or {}).get("world_adaptation") or {}
    scene_mode = spec.get("scene_mode") or world.get("scene_mode") or "keep_original"
    style_mode = spec.get("style_mode") or world.get("style_mode") or "original_preserve"
    bd_mode = spec.get("backup_dancers_mode") or world.get("backup_dancers_mode") or "keep_original"
    crowd_mode = spec.get("crowd_mode") or world.get("crowd_mode") or "keep_original"
    audio_enabled = bool(spec.get("audio_enabled"))
    mode = str(shot.get("generation_mode") or spec.get("mode") or ("原片视觉换角" if has_clip else "定妆图生视频"))

    # Build lookup maps from 1-based ref indices (supporting multi-view packs without clobbering index 1!)
    idxs_by_pack: dict[str, list[int]] = {}
    idx_by_design: dict[str, int] = {}
    idx_by_role: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for i, r in enumerate(concrete_refs, start=1):
        role = _classify_ref_role(r, designs_by_id)
        idx_by_role.setdefault(role, []).append((i, r))
        if r.get("pack_id"):
            idxs_by_pack.setdefault(str(r["pack_id"]), []).append(i)
        sr = str(r.get("stage_ref") or "")
        if sr.startswith("design:"):
            did = sr.removeprefix("design:")
            idx_by_design[did] = i
            d_obj = designs_by_id.get(did) or {}
            rp = r.get("replaces_pack_id") or d_obj.get("replaces_pack_id")
            if rp:
                idxs_by_pack[str(rp)] = [i]
            for rp2 in (r.get("replaces_pack_ids") or d_obj.get("replaces_pack_ids") or []):
                if rp2:
                    idxs_by_pack[str(rp2)] = [i]

    # Build header
    header_lines: list[str] = []
    if has_clip:
        header_lines.append("- 参考视频（按提交顺序严格对应）：[参考视频1]（原片动作/运镜/节奏参考切片）")
    if concrete_refs:
        header_lines.append(f"- 参考图（按提交顺序严格对应）：{format_ref_image_binding(concrete_refs)}")
    if auds and audio_enabled:
        header_lines.append(f"- 参考音频（按提交顺序严格对应）：{format_ref_audio_binding(auds)}")

    sections: list[str] = []
    if header_lines:
        sections.append("【当前实绑参考索引】\n" + "\n".join(header_lines))

    # Opening objective line (strictly aligned with active mode + overrides — ZERO stale neon/stage text!)
    if has_clip:
        if style_mode != "original_preserve" or scene_mode != "keep_original":
            style_lbl = spec.get("target_style_name") or world.get("target_style_name") or "目标画风"
            sections.append(
                f"基于[参考视频1]的动作编排、走位与镜头快切节奏，将人物、场景与整体画面完整重构为「{style_lbl}」："
            )
        else:
            raw_env = str(spec.get("default_scene_detail") or spec.get("default_scene_env") or "原片舞台光影与背景").strip()
            if "以本模板实际参考" in raw_env or not raw_env:
                raw_env = "原片光影、镜位与场景材质"
            default_env = _short_desc(raw_env, 120)
            sections.append(
                f"对[参考视频1]执行精准人物替换：严格保留原片动作轨迹、走位、运镜与{default_env}，仅替换指定角色。"
            )
    else:
        if concrete_refs and auds and audio_enabled:
            sections.append("基于全能参考图与绑定的音频拍摄本镜：")
        elif concrete_refs:
            sections.append("基于全能参考图直接生成本镜，保持角色外观与画面风格高度统一：")
        elif audio_enabled:
            sections.append("直接生成本镜有声画面：")
        else:
            sections.append("直接生成本镜流畅视频画面，保持角色外观与画面风格统一：")

    # Subject mapping block (compact & exact!)
    subj_lines: list[str] = []
    referenced_indices: set[int] = set()
    slot_bindings = spec.get("slot_bindings") or {}
    ref_index_by_slot: dict[str, str] = {}
    for sl, entries in slot_bindings.items():
        for e in entries:
            pid = str(e.get("pack_id") or "")
            nm = _binding_name(e, sl, spec, state)
            subject_kind = slot_subject_kind(sl, spec, state)
            subject_label = {"prop": "道具", "scene": "场景", "character": "角色"}[subject_kind]
            anchor = str(e.get("anchor") or "")
            p_idxs = idxs_by_pack.get(pid) or []
            tag = "、".join(f"[参考图{idx}]" for idx in p_idxs)
            referenced_indices.update(p_idxs)
            if tag:
                ref_index_by_slot[sl] = tag
            has_subject_override = subject_kind != "character" and (spec.get("slot_text_overrides") or {}).get(sl)
            feat = "" if has_subject_override else _short_desc(e.get("features") or "", 120)
            prop = _short_desc(e.get("proportions") or "", 120) if subject_kind == "character" else ""
            if has_clip and anchor:
                rep_lbl = f"{tag}（{nm}）" if tag else f"{subject_label}「{nm}」"
                subj_lines.append(f"- 将「{anchor}」替换为{rep_lbl}" + (f"，{feat}" if feat else "") + (f"，{prop}" if prop else ""))
            elif tag:
                subj_lines.append(f"- {tag}（{nm}）" + (f"：{feat}" if feat else "") + (f"；{prop}" if prop else ""))
            else:
                subj_lines.append(f"- {subject_label}（{nm}）" + (f"：{feat}" if feat else "") + (f"；{prop}" if prop else ""))

    # Unreplaced fixed NPC kit refs (raw or stylized) & fixed prop kit refs (e.g. CH_NPC_01, PR_FILTER_BLUE_CLEAN_DESIGN)
    for i, r in enumerate(concrete_refs, start=1):
        if i in referenced_indices:
            continue
        acode = str(r.get("asset_code") or r.get("role_tag") or "")
        sr_str = str(r.get("stage_ref") or "")
        d_obj_r = designs_by_id.get(sr_str.removeprefix("design:")) if sr_str.startswith("design:") else {}
        rep_id_r = str(r.get("replaces_pack_id") or (d_obj_r or {}).get("replaces_pack_id") or "")
        if acode.startswith("CH_NPC_") and not r.get("pack_id"):
            npc_name = str(r.get("owner_name") or "固定配角").split("（", 1)[0].strip()
            subj_lines.append(f"- [参考图{i}]（{npc_name}）：固定配角，严格保持形象与服饰一致")
            referenced_indices.add(i)
        elif rep_id_r.startswith("CH_NPC_"):
            npc_name = str(r.get("owner_name") or (d_obj_r or {}).get("title") or "固定配角").split("（", 1)[0].strip()
            subj_lines.append(f"- [参考图{i}]（{npc_name}）：固定配角转绘定妆图，严格保持形象与服饰一致")
            referenced_indices.add(i)
        elif acode.startswith("PR_") and not r.get("pack_id"):
            prop_label = _short_desc(str(r.get("owner_name") or acode), 80)
            subj_lines.append(f"- [参考图{i}]（{prop_label}）：固定核心道具定妆图，外形与结构严格按[参考图{i}]还原")
            referenced_indices.add(i)

    # Foreground overlay layer (skip any foreground slot explicitly replaced in slot_bindings or removed!)
    fg_overlays = spec.get("foreground_overlays") or []
    removed_fg_slots = set(spec.get("removed_foreground_slots") or [])
    for fg in fg_overlays:
        if not isinstance(fg, dict):
            continue
        fg_sid = str(fg.get("slot_id") or "")
        if fg_sid and (fg_sid in slot_bindings or fg_sid in removed_fg_slots):
            continue
        fg_name = str(fg.get("role_name") or fg.get("slot_id") or "前景元素").strip()
        prule = str(fg.get("preservation_rule") or "").strip() or f"完整保留[参考视频1]前景「{fg_name}」的位置与互动节奏，绝不消除或与主体混淆"
        if style_mode != "original_preserve" or scene_mode != "keep_original":
            sname = spec.get("target_style_name") or world.get("target_style_name") or "目标画风"
            subj_lines.append(f"- 前景元素（{fg_name}）：{prule}；前景材质与线条同步转绘为「{sname}」")
        else:
            subj_lines.append(f"- 前景元素（{fg_name}）：{prule}")

    # Backup dancers layer
    if spec.get("has_dancers"):
        if bd_mode == "remove_clean":
            subj_lines.append("- 后排伴舞：彻底清空原片伴舞人员，画面仅保留指定主角，背景干净无路人")
        elif bd_mode in ("replace_group_sheet", "replace_cast"):
            dancer_refs = idx_by_role.get("dancer_sheet") or []
            if dancer_refs:
                dtags = "、".join(f"[参考图{i}]" for i, _ in dancer_refs)
                referenced_indices.update(i for i, _ in dancer_refs)
                subj_lines.append(f"- 后排伴舞：替换为{dtags}中的{spec.get('backup_dancers_label') or '指定伴舞团'}，位置退居主角后方、人数固定不复制分身")
            else:
                subj_lines.append(f"- 后排伴舞：替换为{spec.get('backup_dancers_label') or '指定伴舞团'}，位于主角后方随拍伴舞")
        else:
            subj_lines.append("- 后排伴舞：严格保持[参考视频1]原样，不混入主角特征")

    # Crowd layer (for reaction cutaway shots like shot_04/shot_07)
    if spec.get("is_crowd_shot"):
        crowd_refs = idx_by_role.get("crowd") or []
        if crowd_mode == "replace_cast":
            ctags = "、".join(f"[参考图{i}]" for i, _ in crowd_refs)
            referenced_indices.update(i for i, _ in crowd_refs)
            if not ctags:
                lead_refs = idx_by_role.get("lead") or []
                ctags = "、".join(f"[参考图{i}]" for i, _ in lead_refs)
                referenced_indices.update(i for i, _ in lead_refs)
            subj_lines.append(f"- 反应席人物：替换为{ctags}（{spec.get('crowd_label') or '指定客串角色'}），还原惊喜捂嘴/微笑鼓掌反应")
        elif crowd_mode == "stylize_match":
            sname = spec.get("target_style_name") or world.get("target_style_name") or "目标画风"
            subj_lines.append(f"- 反应席人物：保留原片观众惊喜鼓掌姿态与切镜节奏，完整转绘为「{sname}」，严禁残留写实真人")

    # Scene & Prop binding
    scene_refs = idx_by_role.get("scene") or []
    prop_refs = idx_by_role.get("prop") or []
    user_scene_refs = [
        (i, r) for i, r in scene_refs
        if r.get("upload_id") or r.get("from_custom_ref") or str(r.get("stage_ref") or "").startswith(("design:", "frame:", "scratch_frame:"))
    ]
    if scene_mode != "keep_original":
        stags = "、".join(f"[参考图{i}]" for i, _ in scene_refs)
        referenced_indices.update(i for i, _ in scene_refs)
        sdesc = _short_desc(spec.get("scene_override_desc") or world.get("scene_override_desc") or "目标新场景", 240)
        subj_lines.append(f"- 背景环境：彻底替换原片背景为{stags + '所示的' if stags else ''}{sdesc}，统一环境光影与地面材质")
    elif user_scene_refs:
        stags = "、".join(f"[参考图{i}]" for i, _ in user_scene_refs)
        referenced_indices.update(i for i, _ in user_scene_refs)
        labels = "、".join(str(r.get("owner_name") or r.get("label") or "目标背景").strip() for _, r in user_scene_refs)
        subj_lines.append(f"- 背景环境：参考{stags}（{labels}）替换或重构本镜背景环境，统一画面光影与透视")
    elif scene_refs and not has_clip:
        stags = "、".join(f"[参考图{i}]" for i, _ in scene_refs)
        referenced_indices.update(i for i, _ in scene_refs)
        subj_lines.append(f"- 场景底图：参考{stags}的场景结构与光线")

    if spec.get("core_prop_name") and spec.get("is_rewrite_prop"):
        non_fixed_props = [(i, r) for i, r in prop_refs if not str(r.get("asset_code") or r.get("role_tag") or "").startswith("PR_")]
        ptags = "、".join(f"[参考图{i}]" for i, _ in non_fixed_props)
        referenced_indices.update(i for i, _ in non_fixed_props)
        raw_prop = str(spec["core_prop_name"]).strip()
        if len(raw_prop) <= 28 and not re.search(r"[。！？!?；;\n]", raw_prop):
            subj_lines.append(f"- 本次剧情道具/主题：「{raw_prop}」" + (f"（参考{ptags}）" if ptags else "") + "，清晰呈现在画面与交互动作中")
        elif ptags:
            subj_lines.append(f"- 本次剧情道具：参考{ptags}，清晰呈现在画面与交互动作中")

    # Emit any remaining supplementary user/style/other concrete refs so NO bound ref is silently invisible in prompt body!
    extra_refs: list[str] = []
    for i, r in enumerate(concrete_refs, start=1):
        if i in referenced_indices:
            continue
        role = _classify_ref_role(r, designs_by_id)
        if role == "scene" and scene_mode == "keep_original" and has_clip:
            # Template default scene kit image kept silent when original clip carries the scene
            continue
        lbl = str(r.get("label") or r.get("owner_name") or r.get("role_tag") or "补充参考图").strip()
        extra_refs.append(f"[参考图{i}]（{lbl}）")
        referenced_indices.add(i)
    if extra_refs:
        subj_lines.append(f"- 用户补充参考：结合{'、'.join(extra_refs)}的外观、背景或画风细节融入本镜画面")

    if subj_lines:
        sections.append("【主体与场景绑定】\n" + "\n".join(subj_lines))

    # Run-wide spatial & lighting anchor (staging_bible) so windows, podium, and 180-deg axis stay locked across cuts
    shot_present_slots = spec.get("present_slots") if isinstance(spec.get("present_slots"), list) else None
    staging_txt = _format_staging_bible(
        spec.get("staging_bible") or (state or {}).get("staging_bible"),
        present_slots=shot_present_slots,
    )
    if staging_txt:
        sections.append("【空间锚点】\n" + staging_txt)

    # Explicit per-shot blocking & gaze directions (critical for multi-character spatial clarity)
    blocking_txt = _format_shot_blocking(shot.get("blocking") or spec.get("blocking"))
    if blocking_txt:
        sections.append("【站位与视线】\n" + blocking_txt)

    # Action & Camera block (prefer structured timecoded beats when provided, else preserve visual_action/motion)
    beats_txt = _format_shot_beats(shot.get("beats") or spec.get("beats"))
    action_parts: list[str] = []
    if not beats_txt:
        if spec.get("visual_action_override"):
            action_parts.append(_short_desc(spec["visual_action_override"], 1200))
        else:
            base_motion = _resolve_slot_placeholders(spec.get("motion_and_camera") or "", spec, ref_index_by_slot, state)
            if base_motion:
                action_parts.append(base_motion)

    layer_directives = spec.get("layer_directives") or {}
    layer_kinds = spec.get("layer_kinds") or {}
    for l_slot, mode_map in layer_directives.items():
        if not isinstance(mode_map, dict):
            continue
        lk = layer_kinds.get(l_slot)
        if lk == "background_cast":
            active_m = bd_mode
        elif lk == "reaction_cutaway":
            active_m = crowd_mode
        elif lk == "environment":
            active_m = scene_mode
        elif lk == "foreground_overlay":
            if l_slot in slot_bindings:
                active_m = "replace_cast"
            elif l_slot in removed_fg_slots:
                active_m = "remove_clean"
            else:
                active_m = "stylize_match" if (style_mode != "original_preserve" or scene_mode != "keep_original") else "keep_original"
        elif lk == "rewritable_prop":
            active_m = "rewrite_prop" if spec.get("is_rewrite_prop") else "keep_original"
        else:
            active_m = "replace_cast" if l_slot in slot_bindings else "keep_original"
        d_txt = mode_map.get(active_m)
        if d_txt:
            resolved_d = _resolve_slot_placeholders(d_txt, spec, ref_index_by_slot, state)
            if resolved_d not in " ".join(action_parts):
                action_parts.append(resolved_d)

    if beats_txt:
        extra_layer = ("；".join(p.strip("。；; ") for p in action_parts if p.strip()) + "。") if action_parts else ""
        sections.append("【时间码节拍与运镜】\n" + beats_txt + (f"\n- 层级约束：{extra_layer}" if extra_layer else ""))
    elif action_parts:
        sections.append("【动作与运镜】\n" + "；".join(p.strip("。；; ") for p in action_parts if p.strip()) + "。")

    # Dialogue & Audio block (ONLY when audio_enabled — prefers LLM-authored voice_direction verbatim when provided!)
    if audio_enabled:
        voice_dir = str(shot.get("voice_direction") or "").strip()
        if _no_dialogue(shot):
            dlg_parts = [voice_dir] if voice_dir else []
        elif voice_dir:
            dlg_parts = [voice_dir]
        else:
            dialogue_mode = str(shot.get("dialogue_mode") or spec.get("dialogue_mode") or "spoken").strip().lower()
            dlg_parts = []
            speaker_audio_bindings = [
                f"{a.get('canonical_name') or a.get('pack_id', '角色')}使用[参考音频{idx_a}]音色"
                for idx_a, a in enumerate(auds, start=1)
            ]
            # Compute non-speaking co-stars in the same frame so they react closed-mouth instead of lip-syncing/stealing lines
            present_names: list[str] = []
            for sl, entries in slot_bindings.items():
                if slot_subject_kind(sl, spec, state) != "character":
                    continue
                for e in entries:
                    nm_c = str(e.get("name") or "").strip()
                    if nm_c and nm_c not in present_names:
                        present_names.append(nm_c)
            declared_speakers = [str(x).strip() for x in (shot.get("speakers") or []) if str(x).strip()]
            voiced_names = {
                str(a.get("canonical_name") or "").strip() for a in auds if str(a.get("canonical_name") or "").strip()
            }
            inferred_dlg_speakers: list[str] = []
            if not declared_speakers and shot.get("dialogue_text"):
                for raw_ln in str(shot.get("dialogue_text") or "").splitlines():
                    m_sp = re.match(r"^\s*([^：:\n]{1,18})[：:]\s*\S", raw_ln)
                    if m_sp:
                        cand_sp = re.sub(r"[（(][^）)]*[）)]\s*$", "", m_sp.group(1).strip()).strip()
                        if (
                            cand_sp
                            and len(cand_sp) <= 12
                            and cand_sp not in _NON_SPEAKER_COLON_PREFIXES
                            and not any(ch in cand_sp for ch in "，。！？!?,. ")
                            and cand_sp not in inferred_dlg_speakers
                        ):
                            inferred_dlg_speakers.append(cand_sp)
            effective_native_pool = declared_speakers or inferred_dlg_speakers
            native_voice_speakers = [
                sp
                for sp in effective_native_pool
                if not any(sp == vn or sp in vn or vn in sp for vn in voiced_names)
            ]
            # Only mark co-stars as silent listeners when speakers were EXPLICITLY declared!
            # Never mute voiceless external co-stars (e.g. Claude娘) merely because another co-star has preloaded_audio.
            silent_costars = [
                nm_c
                for nm_c in present_names
                if declared_speakers and not any(nm_c == sp or nm_c in sp or sp in nm_c for sp in declared_speakers)
            ]

            if dialogue_mode == "inner_monologue":
                if speaker_audio_bindings:
                    dlg_parts.append(f"内心独白模式：由{'、'.join(speaker_audio_bindings)}承载内心声音，画面中角色嘴唇全程保持闭合（严禁张嘴对口型），以眼神与微表情外化心理活动")
                else:
                    dlg_parts.append("内心独白模式：画面中角色嘴唇全程保持闭合（严禁张嘴对口型），以眼神与微表情外化心理活动")
            elif dialogue_mode == "voiceover":
                if speaker_audio_bindings:
                    dlg_parts.append(f"画外音旁白模式：由{'、'.join(speaker_audio_bindings)}承载画外人声，画面内所有角色全程保持闭嘴自然表演（严禁任何人张嘴念词）")
                else:
                    dlg_parts.append("画外音旁白模式：画面内所有角色全程保持闭嘴自然表演（严禁任何人张嘴念词）")
            else:
                if speaker_audio_bindings:
                    dlg_parts.append(f"说话人音色绑定：{'；'.join(speaker_audio_bindings)}，开口时口型精准同步、情绪与肢体自然配合，说完后自然收住嘴型")
                if native_voice_speakers:
                    dlg_parts.append(
                        f"原生配音说话人（{'、'.join(native_voice_speakers)}）：无预装干声，由模型按角色设定与情绪原生自然配音开口，口型清晰同步并在说完后自然收住嘴型"
                    )
                if silent_costars:
                    dlg_parts.append(f"同框未开口角色（{'、'.join(silent_costars)}）全程保持闭嘴倾听并给出自然眼神与肢体接戏反应，严禁抢嘴或串音")

            if not shot.get("dialogue_text") and spec.get("dialogue_goal"):
                dlg_parts.append(
                    f"对白情境（按角色口吻说简短自然口语对白，严禁将画面或运镜说明当台词朗读）：{_short_desc(spec['dialogue_goal'], 240)}"
                )
        dialogue = "" if _no_dialogue(shot) else missing_dialogue("\n".join(sections), str(shot.get("dialogue_text") or "").strip(), voice_dir)
        if dialogue:
            dlg_parts.append(f"台词：{dialogue}")
        elif (
            not str(shot.get("dialogue_text") or "").strip()
            and not (shot.get("speakers") or [])
            and not auds
            and not spec.get("dialogue_goal")
            and shot.get("native_bgm") is not True
        ):
            no_speech_guard = "本镜无对白，画面中人物全程保持闭嘴不开口发声，严禁生成人声或含糊喃喃，仅保留极轻自然环境音"
            if not any(kw in voice_dir for kw in ("闭嘴", "不开口", "无对白", "严禁人声")):
                dlg_parts.append(no_speech_guard)
        if dlg_parts:
            sections.append("【台词与声音】\n" + "；".join(dlg_parts))

    # Style & Anti-Leak Guard block
    style_parts: list[str] = []
    if style_mode != "original_preserve":
        sdesc = _short_desc(spec.get("target_style_desc") or world.get("target_style_desc") or spec.get("style_bridge_desc") or "", 240)
        if sdesc:
            style_parts.append(f"整体画风严格统一为：{sdesc}")
    else:
        sb = _short_desc(spec.get("style_bridge_desc") or "", 240)
        if sb:
            style_parts.append(sb)

    has_turnaround_ref = any(is_character_sheet(r) for r in concrete_refs)
    if has_turnaround_ref:
        style_parts.append("仅参考角色图的外观服饰与比例，参考图的纯色背景与多视角排版布局绝不入画")

    guards: list[str] = []
    if scene_mode != "keep_original" or style_mode != "original_preserve":
        guards.extend(_filter_active_scene_leak_guards(spec.get("scene_leak_guards") or [], shot, spec, state))
    if spec.get("has_dancers") and bd_mode == "remove_clean" and "原片伴舞" not in "".join(guards):
        guards.append("原片伴舞")
    if spec.get("kept_forbidden_desc") and scene_mode == "keep_original" and bd_mode == "keep_original":
        # Strip any anchor that has since been explicitly replaced via slot_bindings / replace_slot
        bound_anchors: set[str] = set()
        for val in (spec.get("slot_bindings") or {}).values():
            entries_v = val if isinstance(val, list) else ([val] if isinstance(val, dict) else [])
            for b in entries_v:
                if isinstance(b, dict):
                    anc = str(b.get("anchor") or "").strip()
                    if anc:
                        bound_anchors.add(anc)
        rem_kept = [
            seg.strip()
            for seg in str(spec["kept_forbidden_desc"]).split("；")
            if seg.strip() and seg.strip() not in bound_anchors
        ]
        if rem_kept:
            style_parts.append(f"未替换区域保持原样：{'；'.join(rem_kept)}")

    if guards:
        uniq_g = [g for g in dict.fromkeys(guards) if not any(dup in g for dup in ("字幕", "水印", "血腥", "暴力"))][:4]
        if uniq_g:
            style_parts.append("严禁残留" + "、".join(uniq_g))
    for cs_dir in spec.get("content_safety_directives") or []:
        cs_s = str(cs_dir).strip()
        if cs_s:
            style_parts.append(cs_s)
    style_parts.append("仅呈现本镜要求的画面文字，避免乱码和多余水印")

    if style_parts:
        sections.append("【画风与禁忌】\n" + "；".join(p.strip("。；; ") for p in style_parts if p.strip()) + "。")

    if spec.get("opening_frame_composition"):
        sections.append(f"【起幅构图参考】\n{spec['opening_frame_composition']}")

    if spec.get("custom_instructions"):
        sections.append(f"【补充要求】\n{spec['custom_instructions']}")

    shot["prompt"] = "\n".join(sections)
    return shot

"""Render approved lines once and check the rendered speech at every handoff."""
from __future__ import annotations

import re
from collections.abc import Iterable


_DELIVERY = {"spoken": "说", "inner_monologue": "内心独白", "voiceover": "画外音"}
_QUOTED = re.compile(r'「([^」]+)」|『([^』]+)』|“([^”]+)”|‘([^’]+)’|"([^"]+)"|(?<!\w)\'([^\'\n]+)\'(?!\w)')
_SPEECH = re.compile(
    r"(?<!无)(?:台词|对白|旁白|画外音|内心独白|耳语|低语|开口|喊|问|说|答|补充|补了?一句)"
    r"""(?:道|着|出)?\s*(?:[：:]\s*[^\s，。；、]|[「『“‘"'])"""
)


def render_dialogue_cue(speaker: str, text: str, delivery: str = "spoken") -> str:
    if not speaker or not text or delivery not in _DELIVERY:
        raise ValueError("台词需要有效的说话人、原文和表达方式")
    return f"{speaker}{_DELIVERY[delivery]}「{text}」"


def quoted_texts(text: str) -> list[str]:
    return [match[match.lastindex] for match in _QUOTED.finditer(text)]


def validate_confirmed_dialogue(text: str, cues: list[str], *, allowed_visual_texts: Iterable[str] = ()) -> None:
    """Consume entire cues in order, including nested quotes. Reject extra speech, even for silent shots."""
    remainder = []
    cursor = 0
    for cue in cues:
        start = text.find(cue, cursor)
        if start < 0:
            raise ValueError("台词与已确认剧本不符，请核对说话人、表达方式、原文和顺序")
        remainder.append(text[cursor:start])
        cursor = start + len(cue)
    remainder.append(text[cursor:])
    allowed = list(allowed_visual_texts)
    for fragment in remainder:
        for literal in quoted_texts(fragment):
            if literal not in allowed:
                raise ValueError("发现未确认的台词或引号内容，请使用台词引用或已确认的画面文字")
            allowed.remove(literal)
        if _SPEECH.search(fragment):
            raise ValueError("发现未确认的发声内容，请仅使用已确认的台词引用")


def clear_confirmed_shot(shot: dict) -> None:
    for key in ("confirmed_dialogue", "confirmed_raw_prompt", "confirmed_manual_prompt",
                "confirmed_audio_enabled", "confirmed_style_name"):
        shot.pop(key, None)


def freeze_confirmed_shot(shot: dict, cues: list[str], *, raw: str | None, body: str, style_name: str | None) -> None:
    """Freeze authored content separately from the reference index rebuilt on submission."""
    clear_confirmed_shot(shot)
    shot["confirmed_dialogue"] = list(cues)
    if raw:
        shot["confirmed_raw_prompt"] = raw
    elif shot.get("custom_prompt_override"):
        shot["confirmed_manual_prompt"] = body.strip()
    enabled = (shot.get("shot_spec") or {}).get("audio_enabled")
    if isinstance(enabled, bool):
        shot["confirmed_audio_enabled"] = enabled
    if style_name and style_name != "自然风格":
        shot["confirmed_style_name"] = style_name


def check_submission(shot: dict, original_body: str, result: str, audio_enabled: bool) -> str:
    """Check the final wire body without changing the durable provider identity."""
    if 'confirmed_dialogue' not in shot:
        return result
    from .shot_compiler import _BINDING_HEADER
    cues = shot['confirmed_dialogue']
    approved_raw = shot.get('confirmed_raw_prompt')
    if approved_raw is not None:
        sources = [shot.get('raw_prompt'), (shot.get('shot_spec') or {}).get('raw_prompt')]
        if shot.get('custom_prompt_override') or any(s is not None and s != approved_raw for s in sources) or all(s is None for s in sources):
            raise ValueError('最终提交的分镜动作发生变化，请重新确认剧本')
    if 'confirmed_manual_prompt' in shot and (not shot.get('custom_prompt_override')
            or _BINDING_HEADER.sub('', original_body).strip() != shot['confirmed_manual_prompt']):
        raise ValueError('最终提交的分镜动作发生变化，请重新确认剧本')
    if ('confirmed_audio_enabled' in shot and audio_enabled != shot['confirmed_audio_enabled']) or (cues and not audio_enabled):
        raise ValueError('最终提交的声音设置与已确认剧本不符')
    style = shot.get('confirmed_style_name')
    if style and style not in result:
        result += f'\n画风：{style}。'
    validate_confirmed_dialogue(_BINDING_HEADER.sub('', result), cues,
                               allowed_visual_texts=shot.get('allowed_visual_texts', []))
    return result


def writer_shot(state: dict, sid: str) -> bool:
    for segment in state.get('segments') or []:
        if sid in (segment.get('shot_ids') or []):
            return bool(segment.get('script_lineage'))
    return bool(state.get('script_lineage'))


def writer_lines(shot: dict, text: str) -> list[dict[str, str]]:
    speakers = shot.get('speakers') or []
    lines = []
    for raw in text.splitlines():
        if not raw.strip():
            continue
        parts = re.match(r'^([^：:]+)[：:]\s*(.*)$', raw.strip())
        if parts:
            speaker, line = parts[1].strip(), parts[2].strip()
        elif len(speakers) == 1:
            speaker, line = speakers[0], raw.strip()
        else:
            raise ValueError('请为每句对白标明说话人')
        lines.append(dict(speaker=speaker, text=line, delivery=shot.get('dialogue_mode') or 'spoken'))
    return lines


def writer_cues(shot: dict, text: str) -> list[str]:
    return [render_dialogue_cue(**line) for line in writer_lines(shot, text)]


def submission_shot(shot: dict, state: dict) -> dict:
    """Validate the current plan locally. Only SQL can grant consent or paid authorization."""
    sid = shot.get('shot_id')
    if not writer_shot(state, sid):
        return shot
    from .shot_compiler import _BINDING_HEADER

    doc = state.get('script_doc') or {}
    rows = [row for row in doc.get('shots_outline', []) if row.get('shot_id') == sid]
    dialogue = shot.get('dialogue_text') or ''
    speakers = shot.get('speakers') or []
    if len(rows) != 1 or rows[0].get('dialogue') != dialogue or rows[0].get('speakers') != speakers:
        raise ValueError('分镜对白与剧本卡片不一致，请重新核对剧本')
    lines = writer_lines(shot, dialogue)
    if any(line['speaker'] not in speakers for line in lines):
        raise ValueError('台词与说话人不一致，请核对分镜与声音绑定')
    cues = [render_dialogue_cue(**line) for line in lines]
    spec = shot.get('shot_spec') or {}
    if cues and spec.get('audio_enabled') is False:
        raise ValueError('未启用声音，请先开启声音或删除台词')
    raw = None if shot.get('custom_prompt_override') else spec.get('raw_prompt') or shot.get('raw_prompt')
    compiled = _BINDING_HEADER.sub('', shot.get('prompt') or '').strip()
    for body in dict.fromkeys([raw or compiled, compiled]):
        validate_confirmed_dialogue(body, cues, allowed_visual_texts=shot.get('allowed_visual_texts') or [])
    if 'confirmed_dialogue' in shot:
        if shot['confirmed_dialogue'] != cues:
            raise ValueError('分镜对白与已确认的剧本不一致')
        return shot
    checked = dict(shot)
    freeze_confirmed_shot(checked, cues, raw=raw, body=compiled,
                          style_name=(doc.get('video_specs') or {}).get('style_name'))
    return checked


def rewrite_dialogue(shot: dict, source: str, old: str, new: str, *, before: dict | None = None) -> str:
    """Rewrite exact writer cues, including deletion; ambiguous edits do not commit."""
    previous = shot.get('confirmed_dialogue')
    if previous is None:
        previous = writer_cues(before or shot, old)
    following = writer_cues(shot, new)
    parts, cursor = [], 0
    for index, cue in enumerate(previous):
        pos = source.find(cue, cursor)
        if pos < 0:
            validate_confirmed_dialogue(source, following, allowed_visual_texts=shot.get('allowed_visual_texts', []))
            return source
        parts.append(source[cursor:pos])
        if index < len(following):parts.append(following[index])
        cursor = pos + len(cue)
    parts.append(source[cursor:])
    if len(following) > len(previous):
        parts.append(' ' + ' '.join(following[len(previous):]))
    result = ''.join(parts).strip()
    validate_confirmed_dialogue(result, following, allowed_visual_texts=shot.get('allowed_visual_texts', []))
    return result


def authored_identity(shot: dict) -> tuple:
    """Small immutable comparison, excluding mutable reference-index headers."""
    from .shot_compiler import _BINDING_HEADER
    spec = shot.get('shot_spec') or {}
    return (shot.get('raw_prompt'), spec.get('raw_prompt'),
            _BINDING_HEADER.sub('', shot.get('prompt') or '').strip(),
            shot.get('dialogue_text'), shot.get('dialogue_mode'), shot.get('duration_sec'),
            spec.get('audio_enabled'), shot.get('enable_audio'), shot.get('custom_prompt_override'))

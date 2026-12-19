"""Bounded display summaries adapted from source a2c51887; never generation input."""
import re
from shared.runtime_config import value

MAX_TEXT = 36
MAX_PER_SHOT = 6
MAX_TOTAL = 12
MAX_SCANNED = 64
_TIME = re.compile(r'(?<![\d.+\-−])(\d{1,3}(?:\.\d{1,2})?)\s*[-–—~至]\s*(\d{1,3}(?:\.\d{1,2})?)\s*(?:s|秒)\s*[：:]?')
_TOKEN = re.compile(r'@(?:img|audio|video)\{[^{}]*\}')


def clean(text):
    return ' '.join(str(text or '').split())


def truncate(text, maximum):
    return text if len(text) <= maximum else text[:maximum-1].rstrip() + '…'


def format_beat(beat):
    if not isinstance(beat, dict):
        text = clean(beat)
        return '- | - | ' + truncate(text, MAX_TEXT) if text else ''
    time = truncate(clean(beat.get('t')), 16) or '-'
    camera = truncate(clean(beat.get('shot_size') or beat.get('camera')), 16) or '-'
    action, dialogue = clean(beat.get('action')), clean(beat.get('dialogue'))
    if action and dialogue:
        body = f'{action}「{dialogue}」'
        if len(body) > MAX_TEXT:
            cue = '「' + truncate(dialogue, 10) + '」'
            body = truncate(action, MAX_TEXT-len(cue)) + cue
    elif dialogue:body = f'「{dialogue}」'
    else:body = action or clean(beat.get('gaze') or beat.get('camera')) or '-'
    return f'{time} | {camera} | {truncate(body, MAX_TEXT)}'


def raw_beats(raw):
    if not isinstance(raw, str) or len(raw.encode()) > value('SCRIPT_WRITER_FIELD_BYTES'):
        raise ValueError('分镜原文超出摘要输入边界')
    matches = []
    for match in _TIME.finditer(raw):
        if float(match[1]) < float(match[2]) <= 60:
            matches.append(match)
            if len(matches) > MAX_SCANNED:break
    rows = []
    for index, match in enumerate(matches[:MAX_SCANNED]):
        end = matches[index+1].start() if index+1 < len(matches) else len(raw)
        prose = raw[match.end():end].split('\n\n', 1)[0]
        prose = clean(_TOKEN.sub('', prose)).strip('；;，, ')
        if prose:rows.append(f'{match[1]}-{match[2]}s | {truncate(prose, MAX_TEXT)}')
    return rows, len(matches) > MAX_SCANNED


def build(shots):
    if not isinstance(shots, list) or len(shots) > value('GENERATION_SCOPE_TARGET_LIMIT'):
        raise ValueError('分镜数量超出摘要输入边界')
    rows, overflow = [], []
    for shot in shots:
        beats = shot.get('beats') or []
        if not isinstance(beats, list):raise ValueError('分镜节拍须为列表')
        formatted = [line for beat in beats[:MAX_SCANNED] if (line := format_beat(beat))]
        more = len(beats) > MAX_SCANNED
        if not formatted and shot.get('raw_prompt'):
            formatted, more = raw_beats(shot['raw_prompt'])
        rows.append(formatted)
        overflow.append(more)
    allocated, remaining = [0] * len(shots), MAX_TOTAL
    for _ in range(MAX_PER_SHOT):
        for index, items in enumerate(rows):
            if remaining and allocated[index] < len(items):
                allocated[index] += 1
                remaining -= 1
    result = []
    for items, count, more in zip(rows, allocated, overflow):
        out = items[:count]
        if more:out.append('... (more omitted)')
        elif len(items) > count:out.append(f'... (+{len(items)-count} more)')
        result.append(out)
    return result

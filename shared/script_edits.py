"""Bounded user screenplay patches; never accept production or consent fields."""
import re
import sys

from . import db
from .runtime_config import value


DELIVERIES = {'spoken', 'voiceover', 'inner_monologue'}
FIELDS = {'title', 'concept_direction', 'highlights', 'highlight_edits', 'dialogue_ops', 'dialogue_edits'}


WRITER_VIDEO_SPECS = {
    'type': 'object', 'additionalProperties': False,
    'properties': {
        'duration_sec': {'type': 'number', 'exclusiveMinimum': 0},
        'aspect_ratio': {'type': 'string'}, 'needs_storyboard': {'type': 'boolean'},
        'enable_audio': {'type': 'boolean'}, 'target_style': {'type': 'string'}, 'tone': {'type': 'string'},
    },
}


def validate_video_specs(specs):
    """Validate the patch before loading the original. The merged brief still needs domain validation."""
    fields = WRITER_VIDEO_SPECS['properties']
    if not isinstance(specs, dict) or specs.keys() - fields.keys():
        raise ValueError('to_video 的 video_specs 仅接受 ' + '、'.join(fields))
    for key, item in specs.items():
        kind = fields[key]['type']
        if kind == 'number' and (type(item) not in (float, int) or not 0 < item <= sys.float_info.max):
            raise ValueError('video_specs.duration_sec 必须是正数秒')
        if kind == 'boolean' and type(item) is not bool:
            raise ValueError(f'video_specs.{key} 必须是布尔值')
        if kind == 'string' and (not isinstance(item, str) or not item.strip()):
            raise ValueError(f'video_specs.{key} 必须是非空文本')


def text(item):
    return isinstance(item, str) and bool(item.strip()) and len(item.encode()) <= value('SCRIPT_WRITER_FIELD_BYTES')


def identifier(item):
    return isinstance(item, str) and 1 <= len(item) <= 128 and re.fullmatch(r'[\w.-]+', item) is not None


def validate(edits, *, artifact=None, known_line=None):
    if not isinstance(edits, dict) or not edits or edits.keys() - FIELDS:
        raise ValueError('剧本修改仅支持标题、创作方向、亮点和台词')
    if len(db.encode(edits).encode()) > 49152:
        raise ValueError('本次剧本修改超过卡片字节上限，请分次保存')
    for field in ('title', 'concept_direction'):
        if field in edits and not text(edits[field]):
            raise ValueError('标题或创作方向需要有效文本')
    if 'highlights' in edits:
        rows = edits['highlights']
        if (not isinstance(rows, list) or len(rows) > value('SCRIPT_WRITER_LINE_LIMIT')
                or any(not text(row) for row in rows)):
            raise ValueError('创作亮点需要有界文本列表')
    if 'highlight_edits' in edits:
        rows = edits['highlight_edits']; seen_highlights = set()
        if 'highlights' in edits or not isinstance(rows, list) or not 1 <= len(rows) <= value('SCRIPT_WRITER_LINE_LIMIT'):
            raise ValueError('创作亮点修改列表无效')
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {'index', 'text'} or type(row['index']) is not int
                    or not 0 <= row['index'] < value('SCRIPT_WRITER_LINE_LIMIT') or row['index'] in seen_highlights
                    or not text(row['text']) or artifact is not None and row['index'] >= len(artifact['script_doc'].get('highlights', []))):
                raise ValueError('修改的创作亮点不属于原稿或文本无效')
            seen_highlights.add(row['index'])
    if 'dialogue_ops' in edits and 'dialogue_edits' in edits:
        raise ValueError('不能混用逐句改词与结构编辑')
    legacy = 'dialogue_edits' in edits
    rows = edits.get('dialogue_edits' if legacy else 'dialogue_ops', [])
    if (not isinstance(rows, list) or len(rows) > value('SCRIPT_WRITER_LINE_LIMIT')
            or not rows and ('dialogue_ops' in edits or legacy)):
        raise ValueError('台词修改条数为空或超过上限')
    scenes = {scene['scene_id']: scene for scene in artifact['scenes']} if artifact is not None else None
    lines = {line['line_id'] for scene in artifact['scenes'] for line in scene['dialogue_lines']} if artifact is not None else None
    slots = {row['slot_id'] for row in artifact['characters_bible']} if artifact is not None else None
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or not identifier(row.get('line_id')) or row['line_id'] in seen:
            raise ValueError('台词操作必须绑定唯一有效编号')
        key = row['line_id']; seen.add(key)
        op = 'update' if legacy else row.get('op')
        if not isinstance(op, str):
            raise ValueError('台词操作类型无效')
        allowed = {'line_id', 'text'} if legacy else {
            'update': {'op', 'line_id', 'text', 'slot_id', 'delivery'},
            'delete': {'op', 'line_id'},
            'insert': {'op', 'line_id', 'scene_id', 'text', 'slot_id', 'delivery'},
        }.get(op)
        if allowed is None or row.keys() - allowed:
            raise ValueError('台词操作包含不支持的字段')
        if op == 'update' and not row.keys() & {'text', 'slot_id', 'delivery'}:
            raise ValueError('修改台词需要文字、说话人或表达方式')
        if op == 'insert' and (not {'scene_id', 'text', 'slot_id', 'delivery'} <= row.keys()
                or not identifier(row['scene_id']) or scenes is not None and row['scene_id'] not in scenes):
            raise ValueError('新增台词必须属于原稿场景并填写完整内容')
        if op == 'insert' and (lines is not None and key in lines or known_line and known_line(key)):
            raise ValueError('新增台词编号与原稿重复')
        if op != 'insert' and (lines is not None and key not in lines or known_line and not known_line(key)):
            raise ValueError('修改的台词编号不属于当前原稿')
        if 'text' in row and (not text(row['text']) or '\n' in row['text'] or '\r' in row['text']):
            raise ValueError('每句台词需要有界非空单行文字')
        if 'slot_id' in row and (not text(row['slot_id']) or slots is not None and row['slot_id'] not in slots):
            raise ValueError('说话人必须属于原稿角色')
        if 'delivery' in row and (not isinstance(row['delivery'], str) or row['delivery'] not in DELIVERIES):
            raise ValueError('表达方式仅支持对白、旁白和内心独白')

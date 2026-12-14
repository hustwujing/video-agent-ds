"""Bounded creator-authored script copy; no routes, files or authorization."""
from . import db


MAX_SHOTS = 100
SUMMARY_SCHEMA = {
    'type': 'object', 'minProperties': 1, 'additionalProperties': False,
    'description': '仅创作概要。画幅、时长使用计划参数；实际分镜使用 script_shots。',
    'properties': {
        'title': {'type': 'string', 'maxLength': 160},
        'concept_direction': {'type': 'string', 'maxLength': 1000},
        'tone': {'type': 'string', 'maxLength': 200},
        'highlights': {'type': 'array', 'maxItems': 5,
                       'items': {'type': 'string', 'maxLength': 300}},
        'video_specs': {'type': 'object', 'additionalProperties': False,
                        'description': '仅文字展示说明，不填写分辨率、画幅、时长或确认状态。',
                        'properties': {field: {'type': 'string', 'maxLength': 200}
                                       for field in ('task_type', 'style_name', 'tone')}},
    },
}


def require_current_takes(state):
    """Old paid results remain available, but cannot silently represent new copy."""
    shots = state.get('video_shots') or []
    if not isinstance(shots, list) or len(shots) > MAX_SHOTS:
        raise ValueError('方案镜头数量超过上限')
    if any(shot.get('shot_state') == 'generate' and shot.get('needs_regen') for shot in shots):
        raise ValueError('部分镜头已修改，旧成品仍保留；请先确认重拍或明确选择保留的历史版本，再合片')


def validate_edits(value):
    if not isinstance(value, dict) or not value or set(value) - {
            'title', 'concept_direction', 'highlights', 'tone', 'video_specs', 'shots_outline'}:
        raise ValueError('剧本修改字段无效')
    if len(db.encode(value).encode()) > 49152:
        raise ValueError('剧本修改内容过大')
    for field, limit in (('title', 160), ('concept_direction', 1000), ('tone', 200)):
        if field in value and (not isinstance(value[field], str) or len(value[field]) > limit):
            raise ValueError('剧本文本无效或过长：' + field)
    if 'highlights' in value:
        rows = value['highlights']
        if not isinstance(rows, list) or len(rows) > 5 or any(not isinstance(item, str) or len(item) > 300 for item in rows):
            raise ValueError('highlights 须为字符串数组，最多五条，每条最多三百字')
    if 'video_specs' in value:
        specs = value['video_specs']
        if not isinstance(specs, dict) or set(specs) - {'task_type', 'style_name', 'tone'} or any(
                not isinstance(item, str) or len(item) > 200 for item in specs.values()):
            raise ValueError('video_specs 仅允许 task_type、style_name、tone 字符串，每项最多二百字；画幅、时长由实际方案决定')
    if 'shots_outline' in value:
        rows = value['shots_outline']
        if not isinstance(rows, list) or len(rows) > MAX_SHOTS:
            raise ValueError('剧本镜头修改超过上限')
        seen = set()
        for row in rows:
            if not isinstance(row, dict) or set(row) != {'shot_id', 'dialogue'}:
                raise ValueError('剧本镜头只允许按 shot_id 修改 dialogue')
            if not isinstance(row['shot_id'], str) or not 1 <= len(row['shot_id']) <= 100 or row['shot_id'] in seen:
                raise ValueError('剧本镜头编号无效或重复')
            if not isinstance(row['dialogue'], str) or len(row['dialogue']) > 4000:
                raise ValueError('剧本台词无效或过长')
            seen.add(row['shot_id'])
    return value

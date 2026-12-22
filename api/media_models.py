"""Authenticated planning metadata. Flat query parameters, no prompt or media payload."""
from typing import Literal

from fastapi import APIRouter, Depends, Request, Response

from shared import agent_settings, db, media_capabilities, media_catalog, media_planning
from .agent_settings import errors
from .auth import owner


router = APIRouter(prefix='/api')
Operation = Literal['list_models', 'get_capabilities', 'recommend_models', 'estimate_cost', 'validate']
_INTEGERS = ('count', 'duration_sec', 'reference_images', 'reference_videos', 'reference_audios', 'prompt_length')


def arguments(request):
    if len(request.scope['query_string']) > 2048:
        raise media_planning.invalid('模型查询参数过长')
    values = {}
    for key, raw in request.query_params.multi_items():
        if key in values or len(values) >= 15:
            raise media_planning.invalid('请勿重复提交模型查询字段')
        if key in _INTEGERS:
            if not raw.isascii() or not raw.isdigit() or len(raw) > 15:
                raise media_planning.invalid('数量和时长须为非负整数')
            raw = int(raw)
        if key == 'enable_audio':
            if raw not in ('true', 'false'):
                raise media_planning.invalid('声音选项仅支持 true 或 false')
            raw = raw == 'true'
        values[key] = raw
    if 'requirements' in values:
        raise media_planning.invalid('请逐项提供规格参数')
    spec = {key: values.pop(key) for key in media_capabilities.REQUIREMENT_FIELDS if key in values}
    if spec:
        values['requirements'] = spec
    return values


@router.get('/conversations/{cid}/media-models/{operation}')
def read_models(cid: str, operation: Operation, request: Request, response: Response, uid: str = Depends(owner)):
    response.headers['Cache-Control'] = 'private, no-store'
    with errors():
        name = 'media_' + operation
        args = arguments(request)
        media_planning.check(name, args)
        with db.tx() as cur:
            parent = agent_settings.parent(cur, uid, cid)
            catalog = media_catalog.read(cur, parent, args['role'])
        return media_planning.query(catalog, name, args)

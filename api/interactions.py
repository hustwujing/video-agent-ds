"""Authenticated bounded card reads, responses and frozen media delivery."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from api.auth import conversation, owner
from api.studio import media_response
from shared import db, interactions


router = APIRouter(prefix='/api/conversations')


class Reply(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    request_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    revision: int = Field(ge=1, le=6)
    action: Literal['select', 'confirm', 'decline', 'custom', 'refresh', 'edit']
    selected_ids: list[str] = Field(default_factory=list, max_length=12)
    text: str = Field(default='', max_length=4000)
    asset_ids: list[str] = Field(default_factory=list, max_length=8)
    script_edits: dict = Field(default_factory=dict)


@router.get('/{cid}/interactions')
def cards(cid: str, before: int = 0, limit: int = 20, uid: str = Depends(owner)):
    with db.tx() as cur:
        conversation(cur, cid, uid)
        try:
            return interactions.page(cur, cid, before=before, limit=limit)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None


@router.post('/{cid}/interactions/{gate_id}/responses', status_code=202)
def respond(cid: str, gate_id: str, body: Reply, uid: str = Depends(owner)):
    with db.tx() as cur:
        conversation(cur, cid, uid, lock=True)
        try:
            return interactions.respond(cur, cid, uid, gate_id, body.model_dump())
        except ValueError as error:
            raise HTTPException(409, str(error)) from None


@router.api_route('/{cid}/interactions/{gate_id}/media/{option_id}/{index}', methods=['GET', 'HEAD'])
def preview(cid: str, gate_id: str, option_id: str, index: int, revision: int, request: Request, uid: str = Depends(owner)):
    if not 0 <= index <= 2 or len(option_id) > 128:
        raise HTTPException(404, '预览不存在')
    with db.tx() as cur:
        conversation(cur, cid, uid)
        row = interactions._read(cur, cid, gate_id)
    if not row or row['revision'] != revision:
        raise HTTPException(409, '卡片已刷新，请读取最新预览')
    option = next((item for item in db.decode(row['content'])['options'] if item['id'] == option_id), None)
    media = option.get('media', []) if option else []
    if index >= len(media) or not media[index].get('object_ref'):
        raise HTTPException(404, '预览不存在')
    source = media[index]
    return media_response(request, source['name'], source['media_type'], source['object_ref'])

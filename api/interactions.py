"""Authenticated bounded card reads, responses and frozen media delivery."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from api.auth import conversation, owner
from api.studio import media_response
from shared import db, interactions


router = APIRouter(prefix='/api/conversations')


class Reply(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    request_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    revision: int = Field(ge=1, le=6)
    action: Literal['select', 'confirm', 'decline', 'custom', 'refresh', 'edit', 'skip_review']
    selected_ids: list[str] = Field(default_factory=list, max_length=12)
    text: str = Field(default='', max_length=4000)
    asset_ids: list[str] = Field(default_factory=list, max_length=8)
    refresh_prompt: bool = False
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


@router.get('/{cid}/interactions/{gate_id}/script-pages/{index}')
def script_page(cid: str, gate_id: str, index: int, revision: int, uid: str = Depends(owner)):
    from shared import script_pages
    from shared.admission import Overloaded
    from shared.errors import Failure, OperationError
    with db.tx() as cur:
        conversation(cur, cid, uid)
        row = interactions._read(cur, cid, gate_id)
        if not row or row['revision'] != revision:
            raise HTTPException(409, '卡片已刷新，请读取最新剧本')
        manifest = db.decode(row['content']).get('script_pages')
        try:
            script_pages.range_for(manifest, index)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
    try:
        return JSONResponse(script_pages.read(manifest, index), headers={'Cache-Control': 'private, no-store'})
    except Overloaded:
        raise HTTPException(503, Failure('script_preview_busy','剧本预览繁忙，请稍后再试',
                            'admission','请稍后重新打开原页',True), headers={'Retry-After': '5'}) from None
    except (ValueError, OperationError, OSError) as error:
        import logging
        from shared import telemetry
        from shared.error_diagnostics import exception_details
        failure = script_page_failure(error)
        telemetry.event('script.page_read.failed', level=logging.ERROR,
            error_code=failure.code, error_phase=failure.phase, error_type=type(error).__name__,
            side_effect_state=failure.side_effect_state, conversation_id=cid, gate_id=gate_id, page=index,
            revision=revision, reason='frozen_page_read_failed', status=503, **exception_details(error))
        raise HTTPException(503, failure, headers={'Retry-After': '5'} if failure.retryable else None) from None


def script_page_failure(error):
    from shared.errors import Failure, OperationError
    # Internal storage failures can contain object hashes and process diagnostics.
    source = error.failure if isinstance(error, OperationError) else None
    messages = {'script_writer_storage_timeout':'读取剧本页面超时',
                'script_writer_deadline':'读取剧本页面已超出处理期限',
                'script_writer_storage_process_failed':'剧本页面读取进程异常退出',
                'storage_access_denied':'剧本页面存储访问被拒绝',
                'stored_file_missing':'剧本页面文件缺失',
                'stored_file_corrupt':'剧本页面文件校验失败'}
    if source:
        return Failure(source.code, messages.get(source.code,'剧本页面存储读取失败'), source.phase,
                       '请保留排查编号核对原稿', source.retryable, source.side_effect_state)
    message = ('剧本页面内容或校验信息无效' if isinstance(error, ValueError) else
               '剧本页面读取超时' if isinstance(error, TimeoutError) else '剧本页面文件读取失败')
    return Failure('script_page_unavailable',message,'script_preview','原稿和修改内容已保留',True,'none')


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

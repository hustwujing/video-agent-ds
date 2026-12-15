"""Owner-scoped asynchronous library export API; data stays in shared protocol."""
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field

from .auth import owner
from .studio import media_response
from shared import material_exports as exports
from shared.material_export_delivery import signed_download
from shared.errors import OperationError

router = APIRouter(prefix='/exports')


class ExportRequest(BaseModel):
    request_id: str = Field(pattern=r'^[A-Za-z0-9_-]{8,80}$')
    scope: Literal['all', 'selected']
    item_ids: list[str] = Field(default_factory=list, max_length=exports.SELECT_LIMIT)


def operation(function, *args):
    try:
        return function(*args)
    except exports.ExportError as error:
        return JSONResponse({'detail': str(error), 'error': error.public()}, status_code=error.status,
                            headers={'Retry-After': '15'} if error.status in {429, 503} else None)


@router.post('', status_code=202)
def create_export(body: ExportRequest, uid: str = Depends(owner)):
    return operation(exports.submit, uid, body.request_id, body.scope, body.item_ids)


@router.get('')
def list_exports(cursor: int = Query(default=0, ge=0), page_size: int = Query(default=20, ge=1, le=50), uid: str = Depends(owner)):
    return operation(exports.listing, uid, cursor, page_size)


@router.get('/{key}')
def get_export(key: str, uid: str = Depends(owner)):
    def read():
        return exports.public(exports.get(uid, key))
    return operation(read)


@router.post('/{key}/cancel')
def cancel_export(key: str, uid: str = Depends(owner)):
    return operation(exports.cancel, uid, key)


@router.api_route('/{key}/download', methods=['GET', 'HEAD'])
def download_export(key: str, request: Request, uid: str = Depends(owner)):
    ref = operation(exports.download, uid, key)
    if isinstance(ref, JSONResponse):
        return ref
    if ref.get('storage') == 'bos':
        return redirect(key,ref,request.method)
    try:
        # media_response opens the local stream before returning the response.
        # Existing S3 readers keep their body; if cleanup won the open race,
        # reread authority once and redirect. Never retry unrelated I/O errors.
        return media_response(request, '素材库导出-'+key[:8]+'.zip', 'application/zip', ref, download=True)
    except OperationError as error:
        if error.failure.code != 'stored_file_missing':
            raise
        current=operation(exports.download,uid,key)
        if isinstance(current,JSONResponse):
            return current
        if current.get('storage') != 'bos':
            raise
        return redirect(key,current,request.method)


def redirect(key,ref,method):
    url,_=signed_download(key,ref,method)
    return RedirectResponse(url,status_code=302,headers={'Cache-Control':'private, no-store'})

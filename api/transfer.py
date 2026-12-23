"""BOSS attachment control. Only metadata crosses the API boundary.

One prepare creates a fresh capability. Resume, publish and cancel always use
the same platform id. SQL locks never span storage calls. A failed prepare
can leave an unissued multipart upload for bucket lifecycle cleanup.
"""
import mimetypes
import re
from threading import BoundedSemaphore
from time import time

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from shared import boss_upload as boss, db
from shared.attachment_types import MEDIA_SUFFIXES as _MEDIA_SUFFIXES
from shared.error_diagnostics import exception_details, report
from shared.errors import Failure, OperationError
from shared.runtime_config import value
from .auth import owner, conversation
from .private_upload import run_local, _LIMIT


router = APIRouter(prefix='/api/conversations/{cid}/assets')
_SLOTS = BoundedSemaphore(_LIMIT)


def upload_name(name):
    clean = re.sub(r"[\x00-\x1f/\\]", "_", name).strip().strip(".") or "upload"
    stem, dot, suffix = clean.rpartition('.')
    if len(clean) > 140 and dot and suffix.lower() in _MEDIA_SUFFIXES:
        return stem[:139-len(suffix)] + dot + suffix
    return clean[:140].strip().strip(".") or "upload"


def upload_media_type(name):
    suffix = name.rpartition('.')[2].lower()
    return _MEDIA_SUFFIXES.get(suffix) or mimetypes.guess_type(name)[0] or 'application/octet-stream'


class Prepare(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    name: str = Field(min_length=1, max_length=255)
    size: int = Field(ge=0, le=value('MAX_UPLOAD_BYTES'))


class Upload(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    id: str = Field(pattern='^[a-f0-9]{32}$')


async def _run(response, operation, cid, uid, body):
    response.headers['Cache-Control'] = 'private, no-store'
    if not all(re.fullmatch('[a-f0-9]{32}', key) for key in (cid, uid)):
        raise HTTPException(404, '对话不存在')
    if not _SLOTS.acquire(blocking=False):
        raise HTTPException(503, Failure('api_upload_capacity', '附件上传名额暂满，本次操作尚未受理',
                                         'admission', '请稍后再继续', True),
                            headers={'Retry-After': str(value('QUEUE_RETRY_SECONDS'))})
    try:
        return await run_local(operation, cid, uid, body)
    except (HTTPException, OperationError):
        raise
    except Exception as error:
        report('attachment.control_failed', upload_stage=operation.__name__, **exception_details(error))
        read = operation is _status
        failure = Failure('asset_publication_unknown', '暂时无法核对附件状态', 'publication',
                          '请先核对当前对话文件，按原上传编号继续', read, 'none' if read else 'unknown')
        raise HTTPException(503, failure, headers={'Retry-After': str(value('QUEUE_RETRY_SECONDS'))}) from None
    finally:
        _SLOTS.release()


def _prepare(cid, uid, body):
    with db.tx() as cur:
        conversation(cur, cid, uid, full=False)
    aid = db.ident()
    name = aid + '-' + upload_name(body.name)
    media = upload_media_type(name)
    ticket = boss.begin(db.ident(), body.size, media)
    ttl = value('DOWNLOAD_URL_TTL_SECONDS')
    expires = int(time()) + ttl
    parts = boss.presign_all(ticket, ttl=ttl)
    with db.tx() as cur:
        conversation(cur, cid, uid, lock=True, full=False)
        cur.execute('INSERT INTO asset_uploads(id,conversation_id,name,media_type,object_ref,expires_at) '
                    'VALUES (%s,%s,%s,%s,%s,FROM_UNIXTIME(%s))',
                    (aid, cid, name, media, db.encode(ticket), expires))
    return dict(id=aid, part_size=boss.PART_BYTES, parts=parts, expires_at=expires)


def _read(cur, cid, uid, aid, *, previous=None, cancel=False):
    conversation(cur, cid, uid, lock=True, full=False)
    cur.execute('SELECT name,media_type,object_ref,expires_at,expires_at<=NOW(6) AS expired,is_deleted '
                'FROM asset_uploads WHERE id=%s AND conversation_id=%s FOR UPDATE', (aid, cid))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, '上传记录不存在')
    ticket = db.decode(row['object_ref'])
    row['object_ref'] = ticket
    if (not isinstance(ticket, dict) or 'upload_id' not in ticket or ticket.get('storage') != 'bos'
            or ticket.get('media_type') != row['media_type'] or type(ticket.get('size')) is not int
            or not 0 <= ticket['size'] <= value('MAX_UPLOAD_BYTES')):
        raise HTTPException(410, '上传授权已失效，请重新上传')
    if not cancel and row['expired'] and not row['is_deleted']:
        raise HTTPException(410, '上传已过期，请重新上传')
    if previous and any(row[k] != previous[k] for k in ('name','media_type','object_ref','expires_at')):
        raise HTTPException(409, '上传记录已变化，请核对文件')
    cur.execute('SELECT name,media_type,object_ref,is_deleted FROM assets '
                'WHERE id=%s AND conversation_id=%s FOR UPDATE', (aid, cid))
    saved = cur.fetchone()
    if saved:
        ref = db.decode(saved['object_ref'])
        if (cancel or saved['is_deleted'] or not row['is_deleted'] or not ref.get('etag')
                or any(saved[k] != row[k] for k in ('name','media_type'))
                or any(k not in ticket or ref.get(k) != ticket[k] for k in ('storage','prefix','object_id','size'))):
            raise HTTPException(409, '附件已发布或状态已变更，请核对当前对话文件')
        return row, {k:v for k,v in ref.items() if k != 'image_preview'}
    if not cancel and (row['expired'] or row['is_deleted']):
        raise HTTPException(410, '上传已取消或过期，请重新上传')
    return row, None


def _status(cid, uid, body):
    with db.tx() as cur:
        row, saved = _read(cur, cid, uid, body.id)
    ticket = row['object_ref']
    if not saved:
        received = boss.status(ticket)
        with db.tx() as cur:
            _, saved = _read(cur, cid, uid, body.id, previous=row)
    if saved:
        count = (ticket['size'] + boss.PART_BYTES - 1) // boss.PART_BYTES
        received = list(range(1, count+1))
    return dict(id=body.id, received=received)


def _close(cur, cid, aid):
    cur.execute('UPDATE asset_uploads SET is_deleted=1 WHERE id=%s AND conversation_id=%s AND is_deleted=0',
                (aid, cid))
    if cur.rowcount != 1:
        raise HTTPException(409, '上传状态已变化，请核对当前对话文件')


def _commit(cid, uid, body):
    aid = body.id
    with db.tx() as cur:
        row, saved = _read(cur, cid, uid, aid)
    result = dict(id=aid, name=row['name'])
    if saved:
        return result
    ref = boss.complete(row['object_ref'], row['media_type'])
    with db.tx() as cur:
        _, saved = _read(cur, cid, uid, aid, previous=row)
        if saved:
            if saved != ref:
                raise HTTPException(409, '附件版本不一致，请核对当前对话文件')
            return result
        _close(cur, cid, aid)
        cur.execute('INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES (%s,%s,%s,%s,%s)',
                    (aid, cid, row['name'], row['media_type'], db.encode(ref)))
        db.event(cur, cid, 'asset.ready', dict(**result, media_type=row['media_type']))
    return result


def _abort(cid, uid, body):
    with db.tx() as cur:
        row, _ = _read(cur, cid, uid, body.id, cancel=True)
        if not row['is_deleted']:
            _close(cur, cid, body.id)
    # Even after an ambiguous abort, retries can only target this same multipart session.
    boss.abort(row['object_ref'])
    return dict(id=body.id, cancelled=True)


@router.post('/prepare', status_code=201)
async def prepare(cid: str, body: Prepare, response: Response, uid: str = Depends(owner)):
    return await _run(response, _prepare, cid, uid, body)


@router.post('/status')
async def status(cid: str, body: Upload, response: Response, uid: str = Depends(owner)):
    return await _run(response, _status, cid, uid, body)


@router.post('/commit', status_code=201)
async def commit(cid: str, body: Upload, response: Response, uid: str = Depends(owner)):
    return await _run(response, _commit, cid, uid, body)


@router.post('/abort')
async def abort(cid: str, body: Upload, response: Response, uid: str = Depends(owner)):
    return await _run(response, _abort, cid, uid, body)

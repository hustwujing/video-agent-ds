"""Conversation-scoped backend for the Studio V2 interface."""
import json
import mimetypes
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from api.auth import conversation, owner
from api.pagination import bounds,pack,authorize,encode_cursor,decode_cursor,decode_int_cursor
from shared import db, media, telemetry as obs, turns
from shared.business import run_cli
from shared.objects import ObjectStore, REPOSITORY, WORKSPACE, public
from shared.settings import DATA, ROOT
from shared.runtime_config import value
from shared.errors import Failure,OperationError
from shared.workspace import asset_filename, file_info, workspace_key
from shared.library_paths import current,pinned_conversation,borrow_library_path

router = APIRouter(prefix="/api")
LIBRARY = ROOT / "templates"
INLINE = {"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif", "video/mp4", "video/webm",
          "video/quicktime", "audio/wav", "audio/x-wav", "audio/mpeg", "audio/mp4", "audio/ogg",
          "audio/flac", "application/pdf"}


def names(workspace):
    return sorted({path.split("/")[1] for path in workspace
                   if path.startswith("runs/") and path.count("/") == 2 and path.endswith("/run_state.json")})


def asset_paths(value):
    if isinstance(value, dict):
        return {key: asset_paths(item) for key, item in value.items()}
    if isinstance(value, list):
        return [asset_paths(item) for item in value]
    if isinstance(value, str):
        try:bound=current()
        except RuntimeError:bound=None
        if bound and value.startswith(str(bound)+'/'):
            return 'library:'+value[len(str(bound))+1:]
        if value.startswith(WORKSPACE + "/"):
            return "workspace:" + value[len(WORKSPACE) + 1:]
        if value.startswith(str(LIBRARY) + "/"):
            return "library:" + value[len(str(LIBRARY)) + 1:]
        if value.startswith(REPOSITORY + "/templates/"):
            return "library:" + value[len(REPOSITORY + "/templates/"):]
        if value.startswith(str(ROOT) + "/") or value.startswith(REPOSITORY + "/"):
            return None
    return value


def valid_key(path):
    try:
        return workspace_key(path)
    except ValueError:
        raise HTTPException(404, "文件不存在") from None


@router.get("/studio/catalog")
def catalog(q:str="",kind:str="all",cursor:str|None=None,page_size:int=0,uid: str = Depends(owner)):
    size=bounds(page_size);offset=decode_int_cursor(cursor)[0] if cursor else 0
    if offset<0 or offset>value('LIBRARY_SEARCH_CANDIDATES'):raise HTTPException(422,'目录分页游标无效')
    if len(q)>200 or kind not in {"all","character","blueprint","with_audio"}:raise HTTPException(422,"目录筛选无效")
    from shared.material_search import SearchReceiptError
    from shared.error_diagnostics import exception_details, report as diagnostic_event
    from shared.catalog_gate import gate,Busy
    from shared.catalog_service import search
    try:
        with gate.acquire():result=asset_paths(search(q,[kind] if kind in {'character','blueprint'} else ['character'] if kind=='with_audio' else ['blueprint','character'],
                                                      {'has_audio':True} if kind=='with_audio' else {},size+1,offset,include_previews=True))
    except SearchReceiptError as error:
        diagnostic_event('catalog.search_failed',error_code=error.failure.code,**exception_details(error))
        raise HTTPException(503,error.failure,headers={'Retry-After':'5'}) from error
    except Busy as error:raise HTTPException(503,Failure('material_search_busy',str(error),
        'admission','请稍后重试当前检索',True),headers={'Retry-After':'1'}) from None
    except Exception as error:
        diagnostic_event('catalog.search_failed', **exception_details(error))
        raise HTTPException(503,Failure('material_search_unavailable','素材检索暂不可用，请稍后重试',
            'material_search','请稍后重试当前检索，无需修改关键词',True),headers={'Retry-After':'5'}) from error
    data=pack(result['results'],size,total=result.get('total'))
    data['next_cursor']=encode_cursor(offset+size) if data['has_more'] else None
    return {**data,'results':data['items']}


@router.get("/studio/presets")
def presets(cursor:str|None=None,page_size:int=0,paged:bool=False,uid: str = Depends(owner)):
    size=bounds(page_size);after=decode_int_cursor(cursor)[0] if cursor else 0
    from shared.catalog_service import presets as list_presets
    raw=list_presets(after_id=after,limit=size+1);more=len(raw)>size
    next_cursor=encode_cursor(raw[size-1].get('_material_document_id')) if more else None
    for row in raw:row.pop('_material_document_id',None)
    rows=asset_paths(raw)
    return {**pack(rows,size),'next_cursor':next_cursor} if paged else rows[:size]


def _workspace_page(cur, cid, cursor, size, *, runs=False):
    fields = ("id,path,SUBSTRING_INDEX(SUBSTRING(path,6),'/',1) AS run_id" if runs
              else "id,path,object_ref AS ref")
    index = 'ix_workspace_runs' if runs else 'idx_conversation_workspace_page'
    scope = "conversation_id=%s AND is_deleted=0" + (" AND run_path=1" if runs else "")
    op, order = ('<', ' DESC') if runs else ('>', '')
    args = [cid]
    if cursor:
        path, ident = decode_cursor(cursor, 2)
        try:
            ident = int(ident)
            if not isinstance(path, str) or len(path) > 4096:
                raise ValueError()
        except (TypeError, ValueError):
            raise HTTPException(422, '分页游标无效，请从第一页重新浏览') from None
        args.extend([path,path,ident])
    # Match the original full-path collation even when 512-character
    # prefixes collide. Only exceptional long paths need a bounded filesort.
    for column in ('page_path', 'path'):
        if column == 'page_path' and cursor and len(path) >= 512:
            continue
        where = scope
        if cursor:
            where += f' AND ({column}{op}%s OR ({column}=%s AND id{op}%s))'
        cur.execute(f'SELECT {fields} FROM conversation_workspace_files FORCE INDEX({index}) '
                    f'WHERE {where} ORDER BY {column}{order},id{order} LIMIT %s', (*args,size+1))
        rows = cur.fetchall()
        if column == 'path' or all(len(row['path']) < 512 for row in rows):
            return rows


@router.get("/conversations/{cid}/runs")
def list_runs(cid: str,cursor:str|None=None,page_size:int=0,paged:bool=False,uid: str = Depends(owner)):
    size = bounds(page_size)
    with db.tx() as cur:
        authorize(cur,cid,uid)
        rows = _workspace_page(cur, cid, cursor, size, runs=True)
    result=pack(rows,size);result['next_cursor']=encode_cursor(rows[size-1]['path'],rows[size-1]['id']) if result['has_more'] else None
    for row in result['items']:row.pop('id');row.pop('path')
    return result if paged else result['items']


@router.get("/conversations/{cid}/runs/{rid}/view")
def view(cid: str, rid: str, uid: str = Depends(owner)):
    with db.tx() as cur:
        row = conversation(cur, cid, uid)
    with pinned_conversation(cid):
        return pinned_view(row,cid,rid)


def pinned_view(row,cid,rid):
    manifest = db.decode(row["workspace"]) or {}
    if rid not in names(manifest):
        raise HTTPException(404, "当前对话没有该方案")
    state_file = f"runs/{rid}/run_state.json"
    with tempfile.TemporaryDirectory(dir=DATA / "tmp") as temp:
        workspace = Path(temp) / cid
        workspace.mkdir()
        ObjectStore().hydrate({state_file: manifest[state_file]}, workspace, portable=True)
        index = workspace / ".workspace-index.json"
        index.write_text(json.dumps(list(manifest)))
        model = run_cli(["run-view", "--run-id", rid, "--workspace-index", str(index)], workspace)
        from shared.script_confirmation import decorate
        with db.tx() as cur:
            try:
                model = decorate(cur, cid, model)
            except ValueError as error:
                raise HTTPException(409, str(error)) from None
        return asset_paths(public(model, workspace))


@router.api_route("/studio/library", methods=["GET", "HEAD"])
def library(path: str, download: bool = False, conversation_id:str='', uid: str = Depends(owner)):
    key=valid_key(path)
    if conversation_id:
        with db.tx() as cur:conversation(cur,conversation_id,uid)
    handle,relative=borrow_library_path(key,conversation_id or None)
    try:
        media_path = (handle.root / relative).resolve()
        kind = mimetypes.guess_type(media_path.name)[0]
        if not media_path.is_relative_to(handle.root.resolve()) or not media_path.is_file():
            raise OperationError(Failure('material_preview_file_missing','这份素材中没有所请求的预览文件',
                'material_access','刷新预览；若仍无法打开，请提供排查编号核对素材文件'))
        if download or kind not in INLINE:
            return FileResponse(media_path, media_type="application/octet-stream", filename=Path(path).name,background=BackgroundTask(handle.close))
        return FileResponse(media_path, media_type=kind,background=BackgroundTask(handle.close))
    except BaseException:
        handle.close()
        raise


class _ObjectResponse(StreamingResponse):
    """Close even on failed header send, before the first body iteration."""

    def __init__(self, first, stream, **options):
        self.stream = stream
        super().__init__(self._blocks(first), **options)

    def _blocks(self, first):
        yield first
        yield from self.stream

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.stream.close()


def media_response(request, name, media_type, ref, *, download=False):
    size = ref["size"]
    start, stop, status = 0, size - 1, 200
    wanted = request.headers.get("range")
    if wanted:
        match = re.fullmatch(r"bytes=(\d*)-(\d*)", wanted) if len(wanted) < 80 else None
        if match and any(match.groups()):
            first, last = match.groups()
            if first:
                start = int(first)
                stop = min(int(last), size - 1) if last else stop
            else:
                start = max(0, size - int(last))
        if not match or not any(match.groups()) or not 0 <= start <= stop < size:
            raise HTTPException(416, "无效的文件范围", headers={"Content-Range": f"bytes */{size}"})
        status = 206
    inline = not download and media_type in INLINE
    headers = {"Accept-Ranges": "bytes", "Content-Length": str(stop - start + 1),
               "Cache-Control": "private, no-store",
               "Content-Disposition": ("inline" if inline else "attachment") + "; filename*=UTF-8''" + quote(name, safe="")}
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{stop}/{size}"
    kind = media_type if inline else "application/octet-stream"
    if os.getenv("XIAOBAI_BOS_BUCKET"):
        store = ObjectStore("bos", retry_attempts=0)
        try:
            params = {"Bucket": store.bucket, "Key": store.key(ref)}
            if request.method != "HEAD":
                params.update(ResponseContentDisposition=headers["Content-Disposition"],
                              ResponseContentType=kind, ResponseCacheControl="private, no-store")
            url = store.public_client.generate_presigned_url(
                "head_object" if request.method == "HEAD" else "get_object",
                Params=params, ExpiresIn=value("DOWNLOAD_URL_TTL_SECONDS"))
        finally:
            store.public_client.close()
            store.client.close()
        return RedirectResponse(url, status_code=307, headers={
            "Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"})
    store = ObjectStore()
    if request.method == "HEAD" or not size:
        store.verify_size(ref)
        return Response(status_code=status, headers=headers, media_type=kind)
    stream = store.iter_bytes(ref, start, stop)
    first = next(stream)

    return _ObjectResponse(first, stream, status_code=status, headers=headers, media_type=kind)


@router.api_route("/conversations/{cid}/workspace-media", methods=["GET", "HEAD"])
def workspace_media(cid: str, path: str, request: Request, download: bool = False, uid: str = Depends(owner)):
    with db.tx() as cur:
        row = conversation(cur, cid, uid)
    key = valid_key(path)
    ref = (db.decode(row["workspace"]) or {}).get(key)
    kind = mimetypes.guess_type(key)[0]
    if not ref:
        raise HTTPException(404, "当前对话没有该文件")
    return media_response(request, Path(key).name, kind, ref, download=download)




@router.get("/conversations/{cid}/files")
def list_files(cid: str,asset_cursor:str|None=None,workspace_cursor:str|None=None,assets_done:bool=False,workspace_done:bool=False,
               page_size:int=0,paged:bool=False,uid: str = Depends(owner)):
    size=bounds(page_size);asset_where='conversation_id=%s AND is_deleted=0';asset_args=[cid]
    if asset_cursor:
        name,ident=decode_cursor(asset_cursor,2);asset_where+=' AND (name>%s OR (name=%s AND id>%s))';asset_args.extend([name,name,ident])
    with db.tx() as cur:
        authorize(cur,cid,uid)
        if assets_done:assets=[]
        else:
            cur.execute("SELECT id,name,media_type,object_ref FROM assets FORCE INDEX(ix_asset_conversation_name_page) WHERE "+asset_where+" ORDER BY name,id LIMIT %s",(*asset_args,size+1));assets=cur.fetchall()
        files = [] if workspace_done else _workspace_page(cur,cid,workspace_cursor,size)
    next_assets_done=assets_done or len(assets)<=size;next_workspace_done=workspace_done or len(files)<=size
    more=not (next_assets_done and next_workspace_done)
    result={'workspace':[file_info(row['path'],db.decode(row['ref'])) for row in files[:size]],
            'assets':[{'id':row['id'],'name':asset_filename(row['name']),'media_type':row['media_type'],
                       'size_bytes':db.decode(row['object_ref'])['size']} for row in assets[:size]]}
    if paged:result.update(page_size=size,has_more=more,
                           next_asset_cursor=encode_cursor(assets[size-1]['name'],assets[size-1]['id']) if len(assets)>size else None,
                           next_workspace_cursor=encode_cursor(files[size-1]['path'],files[size-1]['id']) if len(files)>size else None,
                           assets_done=next_assets_done,workspace_done=next_workspace_done)
    return result


class StudioAction(BaseModel):
    request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,80}$")
    action: str
    args: dict


@router.post("/conversations/{cid}/studio-actions", status_code=202)
def action(cid: str, body: StudioAction, uid: str = Depends(owner)):
    if body.action not in {"plan_patch", "revise_approval", "video_read", "post_assemble"}:
        raise HTTPException(400, "无效的操作")
    if len(db.encode(body.args)) > 48000:
        raise HTTPException(413, "参数过大")
    with db.tx() as cur:
        row = conversation(cur, cid, uid, lock=True)
        if not row["active_run"] or body.args.get("run_id") != row["active_run"]:
            raise HTTPException(409, "请打开当前对话的方案")
        data = {"action": body.action, "args": body.args}
        try:
            tid = db.enqueue(cur, cid, "studio:" + body.request_id, "studio", data)
        except ValueError:
            raise HTTPException(409, "操作请求号已使用") from None
    return {"turn_id": tid}


@router.get("/conversations/{cid}/turns/{tid}")
def turn_status(cid: str, tid: str, uid: str = Depends(owner)):
    with db.tx() as cur:
        conversation(cur, cid, uid)
        cur.execute("SELECT status FROM turns WHERE id=%s AND conversation_id=%s AND is_deleted=0", (tid, cid))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "找不到该操作")
        if row["status"] in {"failed", "interrupted", "cancelled"}:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND turn_id=%s AND is_deleted=0 "
                        "AND kind IN ('turn.failed','turn.cancelled') ORDER BY seq DESC LIMIT 1", (cid, tid))
            failure = cur.fetchone()
            if failure:
                payload = db.decode(failure["payload"])
                row["message"] = payload.get("text")
                row["error"] = payload.get("error")
    return row


@router.post("/conversations/{cid}/turns/{tid}/cancel")
def cancel_turn(cid: str, tid: str, uid: str = Depends(owner)):
    with db.tx() as cur:
        conversation(cur, cid, uid, lock=True)
        status = turns.cancel(cur, cid, tid)
        if status is None:
            raise HTTPException(404, "找不到该轮对话")
    obs.event("turn.cancel", conversation_id=cid, turn_id=tid, status=status)
    return {"status": status}


@router.post("/conversations/{cid}/jobs/{jid}/cancel")
def cancel_job(cid: str, jid: str, uid: str = Depends(owner)):
    with db.tx() as cur:
        conversation(cur, cid, uid, lock=True)
        status = media.cancel(cur, cid, jid)
        if status is None:
            raise HTTPException(404, "找不到该媒体任务")
    obs.event("job.cancel", conversation_id=cid, job_id=jid, status=status)
    return {"status": status}


@router.get("/conversations/{cid}/jobs/{jid}")
def job_status(cid: str, jid: str, uid: str = Depends(owner)):
    with db.tx() as cur:
        conversation(cur, cid, uid)
        cur.execute("SELECT status,phase,kind,cancel_requested,result FROM media_jobs "
                    "WHERE id=%s AND conversation_id=%s AND is_deleted=0", (jid, cid))
        job = cur.fetchone()
        if not job:
            raise HTTPException(404, "找不到该媒体任务")
        if job["kind"] == "run_generation":
            from shared.generation_progress import latest
            job["progress"] = latest(cur, cid, jid) if job["status"] == "running" else {"stage": job["status"]}
    from shared.generation_public import result as public_result
    return {**job, "result": public_result(job["kind"], db.decode(job["result"]))}


@router.delete("/conversations/{cid}")
def delete_conversation(cid: str, uid: str = Depends(owner)):
    with db.tx() as cur:
        row = conversation(cur, cid, uid, lock=True)
        cur.execute("SELECT id FROM turns FORCE INDEX(ix_turn_active) WHERE conversation_id=%s AND status IN ('queued','running') AND is_deleted=0 LIMIT 1", (cid,))
        pending = cur.fetchone()
        cur.execute("SELECT id FROM media_jobs WHERE conversation_id=%s AND phase='cleanup' AND is_deleted=0 LIMIT 1", (cid,))
        cleaning = cur.fetchone()
        if row["lease"] or pending or cleaning or media.active_media(cur, cid):
            raise HTTPException(409, "请等当前任务结束后再移除对话")
        from shared.provider import unresolved_for_conversation
        if unresolved_for_conversation(cur, cid):
            raise HTTPException(409, "仍有生成请求的受理或结果待核对，暂时不能移除对话。请保留对话，通过任务排查编号联系管理员核对原请求，确认结束后再删除；不要重复提交。")
        cur.execute("UPDATE conversations SET deletion_state='deleting',is_deleted=1,mtime=NOW(6) WHERE id=%s AND owner_id=%s AND is_deleted=0", (cid, uid))
        from shared.conversation_deletion import enqueue
        enqueue(cur,cid)
    return {"id": cid,"status":"deleting"}

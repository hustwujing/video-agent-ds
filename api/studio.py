"""Conversation-scoped backend for the Studio V2 interface."""
import json
import mimetypes
import re
import tempfile
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from api.auth import conversation, owner
from api.pagination import bounds,pack,authorize
from shared import db, media, telemetry as obs, turns
from shared.business import run_cli
from shared.objects import ObjectStore, REPOSITORY, WORKSPACE, public
from shared.settings import DATA, ROOT
from shared.workspace import asset_filename, file_info, workspace_key
from shared.library_paths import pinned,current,borrow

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
        if value.startswith(str(current())+'/'):
            return 'library:'+value[len(str(current()))+1:]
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
@pinned()
def catalog(q:str="",kind:str="all",page:int=1,page_size:int=0,uid: str = Depends(owner)):
    size,offset=bounds(page,page_size)
    if len(q)>200 or kind not in {"all","character","blueprint","with_audio"}:raise HTTPException(422,"目录筛选无效")
    with tempfile.TemporaryDirectory(dir=DATA / "tmp") as temp:
        workspace = Path(temp) / uid
        workspace.mkdir()
        result=asset_paths(run_cli(["catalog-search","--query",q,"--types",kind if kind in {'character','blueprint'} else 'character' if kind=='with_audio' else 'blueprint,character',
                                    "--filters-json",json.dumps({'has_audio':True} if kind=='with_audio' else {}),
                                    "--top-k",str(size+1),"--offset",str(offset)],workspace))
        data=pack(result['results'],page,size,total=result.get('total'))
        return {**data,'results':data['items']}


@router.get("/studio/presets")
@pinned()
def presets(page:int=1,page_size:int=0,paged:bool=False,uid: str = Depends(owner)):
    size,offset=bounds(page,page_size)
    with tempfile.TemporaryDirectory(dir=DATA / "tmp") as temp:
        workspace = Path(temp) / uid
        workspace.mkdir()
        rows=asset_paths(run_cli(["editing-presets","--offset",str(offset),"--limit",str(size+1)],workspace))
        return pack(rows,page,size) if paged else rows[:size]


@router.get("/conversations/{cid}/runs")
def list_runs(cid: str,page:int=1,page_size:int=0,paged:bool=False,uid: str = Depends(owner)):
    size,offset=bounds(page,page_size)
    with db.tx() as cur:
        authorize(cur,cid,uid)
        cur.execute("SELECT SUBSTRING_INDEX(SUBSTRING(k.path,6),'/',1) AS run_id FROM conversations c "
                    "JOIN JSON_TABLE(COALESCE(JSON_KEYS(c.workspace),JSON_ARRAY()), '$[*]' COLUMNS(path VARCHAR(4096) PATH '$')) k "
                    "WHERE c.id=%s AND k.path REGEXP '^runs/[^/]+/run_state[.]json$' "
                    "ORDER BY run_id COLLATE utf8mb4_bin DESC LIMIT %s OFFSET %s",(cid,size+1,offset))
        rows=cur.fetchall()
    return pack(rows,page,size) if paged else rows[:size]


@router.get("/conversations/{cid}/runs/{rid}/view")
def view(cid: str, rid: str, uid: str = Depends(owner)):
    with db.tx() as cur:
        row = conversation(cur, cid, uid)
    with pinned(row.get('library_revision')):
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
        return asset_paths(public(model, workspace))


@router.api_route("/studio/library", methods=["GET", "HEAD"])
def library(path: str, download: bool = False, conversation_id:str='', uid: str = Depends(owner)):
    key=valid_key(path)
    version=None
    if conversation_id:
        with db.tx() as cur:version=conversation(cur,conversation_id,uid).get('library_revision')
    handle=borrow(version)
    media_path = (handle.root / key).resolve()
    kind = mimetypes.guess_type(media_path.name)[0]
    if not media_path.is_relative_to(handle.root.resolve()) or not media_path.is_file():
        handle.close()
        raise HTTPException(404, "素材不存在")
    if download or kind not in INLINE:
        return FileResponse(media_path, media_type="application/octet-stream", filename=Path(path).name,background=BackgroundTask(handle.close))
    return FileResponse(media_path, media_type=kind,background=BackgroundTask(handle.close))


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
    store = ObjectStore()
    kind = media_type if inline else "application/octet-stream"
    if ref.get("storage") == "bos" and request.method != "HEAD":
        url = ObjectStore("bos").download_url(ref, headers["Content-Disposition"], kind)
        return RedirectResponse(url, headers={"Cache-Control": "private, no-store"})
    if request.method == "HEAD" or not size:
        store.verify_size(ref)
        return Response(status_code=status, headers=headers, media_type=kind)
    stream = store.iter_bytes(ref, start, stop)
    first = next(stream)

    def content():
        try:
            yield first
            yield from stream
        finally:
            stream.close()

    return StreamingResponse(content(), status_code=status, headers=headers, media_type=kind,
                             background=BackgroundTask(stream.close))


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
def list_files(cid: str,page:int=1,page_size:int=0,paged:bool=False,uid: str = Depends(owner)):
    size,offset=bounds(page,page_size)
    with db.tx() as cur:
        authorize(cur,cid,uid)
        cur.execute("SELECT id,name,media_type,object_ref FROM assets WHERE conversation_id=%s ORDER BY name,id LIMIT %s OFFSET %s",(cid,size+1,offset))
        assets=cur.fetchall()
        cur.execute("SELECT k.path,JSON_EXTRACT(c.workspace,CONCAT('$.',JSON_QUOTE(k.path))) AS ref FROM conversations c "
                    "JOIN JSON_TABLE(COALESCE(JSON_KEYS(c.workspace),JSON_ARRAY()),'$[*]' COLUMNS(path VARCHAR(4096) PATH '$')) k "
                    "WHERE c.id=%s ORDER BY k.path COLLATE utf8mb4_bin LIMIT %s OFFSET %s",(cid,size+1,offset))
        files=cur.fetchall()
    more=len(assets)>size or len(files)>size
    result={'workspace':[file_info(row['path'],db.decode(row['ref'])) for row in files[:size]],
            'assets':[{'id':row['id'],'name':asset_filename(row['name']),'media_type':row['media_type'],
                       'size_bytes':db.decode(row['object_ref'])['size']} for row in assets[:size]]}
    if paged:result.update(page=page,page_size=size,has_more=more,next_page=page+1 if more else None)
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
        cur.execute("SELECT status FROM turns WHERE id=%s AND conversation_id=%s", (tid, cid))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "找不到该操作")
        if row["status"] in {"failed", "interrupted", "cancelled"}:
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND turn_id=%s "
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
                    "WHERE id=%s AND conversation_id=%s", (jid, cid))
        job = cur.fetchone()
        if not job:
            raise HTTPException(404, "找不到该媒体任务")
    return {**job, "result": db.decode(job["result"])}


@router.delete("/conversations/{cid}")
def delete_conversation(cid: str, uid: str = Depends(owner)):
    with db.tx() as cur:
        row = conversation(cur, cid, uid, lock=True)
        cur.execute("SELECT id FROM turns WHERE conversation_id=%s AND status IN ('queued','running') LIMIT 1", (cid,))
        pending = cur.fetchone()
        cur.execute("SELECT id FROM media_jobs WHERE conversation_id=%s AND phase='cleanup' LIMIT 1", (cid,))
        cleaning = cur.fetchone()
        if row["lease"] or pending or cleaning or media.active_media(cur, cid):
            raise HTTPException(409, "请等当前任务结束后再移除对话")
        cur.execute("DELETE receipts FROM tool_receipts receipts JOIN turns t ON t.id=receipts.turn_id "
                    "WHERE t.conversation_id=%s", (cid,))
        cur.execute("DELETE attempts FROM provider_attempts attempts JOIN media_jobs j ON j.id=attempts.job_id "
                    "WHERE j.conversation_id=%s", (cid,))
        for table in ("sandbox_agent_updates", "sandbox_agent_jobs"):
            cur.execute(f"DELETE a FROM {table} a JOIN media_jobs m ON m.id=a.job_id WHERE m.conversation_id=%s", (cid,))
        for table in ("conversation_events", "approvals", "media_jobs", "asset_uploads", "assets", "turns"):
            cur.execute(f"DELETE FROM {table} WHERE conversation_id=%s", (cid,))
        cur.execute("DELETE FROM conversations WHERE id=%s AND owner_id=%s", (cid, uid))
    return {"id": cid}

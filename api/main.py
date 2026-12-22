from shared.error_diagnostics import exception_details
import asyncio
import base64
from datetime import datetime
import time
from contextlib import closing
import json
import mimetypes
import os
import re
import secrets
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from api.auth import COOKIE, conversation, owner, live_owner
from api.state_errors import unavailable as state_unavailable
from api.interactions import router as interactions_router
from api.agent_settings import router as agent_settings_router
from api.media_models import router as media_models_router
from api.credits import router as credits_router
from api.conversation_reads import LATEST_MEDIA_SEQUENCE_SQL
from api.pagination import bounds,pack,authorize
from shared import live_state
from redis.exceptions import RedisError
from shared.sse_limit import Limiter as SSELimiter, Rejected as SSERejected
from api.observability import TraceMiddleware
from api.resource_limit import ResourceLimit
from api.studio import asset_filename, media_response, router as studio_router, valid_key
from shared import accounts, db, sandbox_agents, transfers, workflow, telemetry as obs
from shared.admission import Overloaded
from shared.event_wakeup import broker
from shared.documents import parse
from shared.errors import Failure
from shared.objects import ObjectStore, UPLOAD_URL_TTL, boss_public_origin
from shared.runtime_config import validate, value as configured, allocation
from shared.api_gate import Gate
from shared.settings import DATA, MAX_INPUT_FILES, ROOT
from shared.sql_budget import control_request
from shared.storage_budget import require_space
from shared.web_policy import content_security_policy

validate()
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(interactions_router)
app.include_router(agent_settings_router)
app.include_router(media_models_router)
app.include_router(credits_router)
WEB = ROOT / "frontend"
MAX_UPLOAD = configured("MAX_UPLOAD_BYTES")
request_gate = Gate()
sse_limiter = SSELimiter()
ADMISSION_FAILURES = {
    'upload_capacity': Failure('api_upload_capacity', '素材上传名额暂满，本次文件尚未接收',
                              'admission', '请稍后再次上传，无需修改素材包', True),
    'rate': Failure('api_rate_limited', '此类操作的请求速率已达上限，本次请求尚未受理',
                    'admission', '请按等待提示稍后重试', True),
    'rate_disabled': Failure('api_operation_unavailable', '当前未开放此类操作的处理额度，本次请求尚未受理',
                             'admission', '请联系管理员检查该操作的服务配置'),
    'control_reserve': Failure('api_control_capacity_reserved', '普通请求名额暂满，查询和取消通道仍保留',
                               'admission', '本次请求尚未受理，请稍后重试', True),
    'request_capacity': Failure('api_request_capacity', '服务正在处理的请求已达上限，本次请求尚未受理',
                                'admission', '请稍后重试', True),
    'ordinary_capacity': Failure('api_ordinary_capacity', '普通请求名额暂满，本次请求尚未受理',
                                 'admission', '请稍后重试，已受理任务继续处理', True),
}


RATE_FAILURES = {
    category: Failure(f'api_{category}_rate_limited', f'{label}请求速率已达上限，本次请求尚未受理',
                      'admission', '请按等待提示稍后重试', True)
    for category, label in (('submit', '提交'), ('register', '注册'), ('login', '登录'),
                            ('read', '读取'), ('resource', '资源访问'), ('write', '写入'),
                            ('control', '控制操作'), ('sse', '实时连接'))
}


def sse_failure(rejection):
    database = rejection.reason == 'database'
    code = 'sse_registration_unavailable' if database else f'sse_{rejection.reason}_capacity'
    return Failure(code, rejection.message, 'infrastructure' if database else 'admission',
                   '保留原对话，等待重新连接', True)


class SSEStream(StreamingResponse):
    def __init__(self, content, lease, cid, wake, lost):
        super().__init__(content, media_type='text/event-stream',
                         headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})
        self.lease,self.cid,self.wake,self.lost=lease,cid,wake,lost

    async def __call__(self, scope, receive, send):
        try:
            maximum=min(configured('EVENT_RECONNECT_SECONDS')+configured('EVENT_HEARTBEAT_SECONDS'),max(0,self.lease.deadline-time.monotonic()))
            async with asyncio.timeout(maximum):
                await super().__call__(scope,receive,send)
        except TimeoutError:
            pass
        finally:
            broker.unsubscribe(self.cid,self.wake)
            await asyncio.shield(asyncio.to_thread(self.lease.close))


def capacity_rejection(request, rejection, retry):
    request.scope.pop('xiaobai_admitted', None)
    request.scope['xiaobai_rejection'] = rejection
    failure = ADMISSION_FAILURES.get(rejection.get('reason'),
        Failure('api_capacity', '请求名额暂时不足，本次请求尚未受理', 'admission', '请稍后重试', True))
    if rejection.get('reason') == 'rate':
        failure = RATE_FAILURES.get(rejection.get('category'), failure)
    return JSONResponse({"detail": failure.message, "error": failure.public(), "waiting": True}, status_code=503,
                        headers={"Retry-After": str(retry)})


@app.middleware("http")
async def request_capacity(request, call_next):
    path = request.url.path
    # Frontend files must remain available while API requests are overloaded.
    # /healthz performs SQL and therefore retains the ordinary request budget.
    if not path.startswith('/api/') and path != '/healthz':
        return await call_next(request)
    rejection = {}
    accepted, retry = request_gate.acquire(request.method, path, rejection=rejection)
    if not accepted:
        return capacity_rejection(request, rejection, retry)
    request.scope["xiaobai_admitted"] = True
    token = control_request.set(request_gate.control(request.method, path))
    priority_token = None
    try:
        if request.method == 'POST':
            message_path = re.match(r'/api/conversations/([a-f0-9]{32})/(?:messages|approvals/|interactions/|studio-actions)', path)
            if message_path:
                from shared.priority_cache import candidate, request_hint
                request.scope['message_priority_hint'] = await asyncio.to_thread(
                    candidate, request.cookies.get(COOKIE), message_path[1])
                priority_token = request_hint.set((message_path[1],request.scope['message_priority_hint']))
        if request_gate.category(request.method,path)=='sse' and not sse_limiter.available():
            request.scope['xiaobai_sse_rejection'] = 'local'
            return await http_failure(request, HTTPException(503, sse_failure(SSERejected('local')),
                                      headers={'Retry-After':str(configured('SSE_RETRY_SECONDS'))}))
        # Raw media uploads stream separately; every other write has a bounded body,
        # including missing or misleading Content-Type/Content-Length headers.
        raw_upload = request.method == 'POST' and (path == '/api/library/uploads' or
                     re.fullmatch(r'/api/conversations/[^/]+/assets', path))
        if request.method in {'POST','PUT','PATCH','DELETE'} and not raw_upload:
            limit = configured('API_JSON_MAX_BYTES')
            try:
                if int(request.headers.get('content-length','0')) > limit:
                    return await http_failure(request, HTTPException(413,'请求内容过大，请缩短内容或分开发送'))
            except ValueError:
                return await http_failure(request, HTTPException(400,'请求长度格式无效'))
            body = bytearray()
            try:
                async with asyncio.timeout(configured('API_BODY_READ_SECONDS')):
                    async for chunk in request.stream():
                        if len(body) + len(chunk) > limit:
                            return await http_failure(request, HTTPException(413,'请求内容过大，请缩短内容或分开发送'))
                        body.extend(chunk)
            except TimeoutError:
                return await http_failure(request, HTTPException(408,'接收内容超时，请检查网络后重试'))
            request._body = bytes(body)
        return await call_next(request)
    finally:
        if priority_token is not None:
            from shared.priority_cache import request_hint
            request_hint.reset(priority_token)
        control_request.reset(token)
        request_gate.release(request.method, path)


class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class Conversation(BaseModel):
    request_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,80}$")
    title: str = Field(default="新对话", min_length=1, max_length=100)
    copy_from: str | None = Field(default=None, max_length=32)


class CopyRateLimited(Exception):
    def __init__(self, reason, retry):
        self.reason, self.retry = reason, retry


@app.exception_handler(CopyRateLimited)
async def copy_rate_limited(request, error):
    return capacity_rejection(request, {'category':'submit','reason':error.reason}, error.retry)


async def conversation_body(body: Conversation):
    # Reuse the exact parsed model consumed by create. This dependency runs
    # before owner lookup, after the bounded body and ordinary write gate.
    if body.copy_from:
        reason, retry = request_gate.copy_submission()
        if reason:
            raise CopyRateLimited(reason, retry)
    return body


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=configured("MAX_MESSAGE_CHARS"))
    sandbox_harness: str | None = Field(default=None, max_length=20)
    request_id: str = Field(pattern=r"^[A-Za-z0-9_-]{8,80}$")
    asset_ids: list[str] = Field(default_factory=list, max_length=MAX_INPUT_FILES)


class RemoteFile(BaseModel):
    url: str = Field(min_length=1, max_length=8192)


class RemoteImport(RemoteFile):
    name: str = Field(default="", max_length=140)


class DirectUpload(BaseModel):
    name: str = Field(min_length=1, max_length=140)
    size: int = Field(ge=0, le=MAX_UPLOAD)


@app.middleware("http")
async def headers(request, call_next):
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        if request.headers.get("sec-fetch-site") == "cross-site":
            return await http_failure(request, HTTPException(403, "禁止从其他站点提交请求"))
        origin = request.headers.get("origin")
        base = os.getenv("XIAOBAI_WEB_ORIGIN", str(request.base_url).rstrip("/"))
        if origin and origin != base:
            return await http_failure(request, HTTPException(403, "请求来源与服务域名不一致"))
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    boss = boss_public_origin()
    response.headers["Content-Security-Policy"] = content_security_policy(boss)
    return response


app.add_middleware(ResourceLimit)
app.add_middleware(TraceMiddleware)


@app.exception_handler(Overloaded)
async def overloaded(request, error):
    failure = Failure('queue_owner_full' if error.status == 429 else 'queue_busy', error.message,
                      'admission', '本次请求尚未受理，请保留原请求编号并等待空位', True)
    if request is not None:
        request.scope['xiaobai_http_failure'] = failure
    return JSONResponse({"detail": error.message, "waiting": True, "error":failure.public()}, status_code=error.status,
                        headers={"Retry-After": str(configured("QUEUE_RETRY_SECONDS")), "Cache-Control": "no-store"})


@app.exception_handler(StarletteHTTPException)
async def http_failure(request, error):
    unavailable = error.status_code >= 500 or error.status_code == 429
    if isinstance(error.detail, Failure) and not (unavailable and error.detail.phase == 'input_validation'):
        if unavailable:
            request.scope['xiaobai_http_failure'] = error.detail
        return JSONResponse({'detail':error.detail.message, 'error':error.detail.public()},
                            status_code=error.status_code, headers=error.headers)
    status_names = {400: "invalid_input", 401: "not_authenticated", 403: "permission_denied",
                    404: "not_found", 409: "state_conflict", 413: "payload_too_large",
                    408: "request_timeout", 405: "method_not_allowed", 416: "invalid_range", 422: "invalid_input",
                    429: "too_many_requests", 503: "service_unavailable"}
    detail = error.detail if isinstance(error.detail, str) else "请求失败"
    guidance = {401: "登录后重试", 403: "从当前 Studio 页面重新操作", 404: "检查文件或对话是否仍存在",
                409: "刷新页面后确认当前状态", 413: "缩小文件或请求大小后重试", 416: "重新打开文件或从头下载",
                429: "按 Retry-After 稍后重试", 503: "按 Retry-After 稍后重试"}
    if unavailable:
        # A status alone cannot authorize replay of a write or prove non-acceptance.
        read = request.method in ('GET','HEAD')
        failure = Failure(status_names.get(error.status_code, "request_failed"), detail,
                          'admission' if error.status_code == 429 else 'infrastructure',
                          guidance.get(error.status_code, '请稍后刷新') if read else '先核对原请求状态，避免重复提交',
                          read and error.status_code in {429,503}, 'none' if read else 'unknown')
        request.scope['xiaobai_http_failure'] = failure
        return JSONResponse({'detail':detail,'error':failure.public()},status_code=error.status_code,headers=error.headers)
    failure = Failure(status_names.get(error.status_code, "request_failed"), detail,
                      {401:"authorization",403:"authorization",404:"lookup",408:"request_receive",
                       409:"state_conflict"}.get(error.status_code, "input_validation"),
                      guidance.get(error.status_code, "检查当前操作和请求参数"))
    return JSONResponse({"detail": detail, "error": failure.public()}, status_code=error.status_code,
                        headers=error.headers)


@app.exception_handler(RequestValidationError)
async def invalid_request(request, error):
    if any(item["loc"] == ("body", "asset_ids") and item["type"] == "too_long" for item in error.errors()):
        failure = Failure("too_many_attachments", f"每条消息最多附带 {MAX_INPUT_FILES} 个文件",
                          "input_validation", "移除部分附件或分开发送")
        return JSONResponse({"detail": failure.message, "error": failure.public()}, status_code=422)
    fields = list(dict.fromkeys(str(item["loc"][1]) for item in error.errors()
                                if len(item["loc"]) > 1 and re.fullmatch(r"[a-zA-Z_]\w{0,47}", str(item["loc"][1]))))[:6]
    failure = Failure("invalid_input", "请求字段无效（" + "、".join(fields) + "）" if fields else "请求格式无效",
                      "input_validation", "检查必填字段和格式")
    return JSONResponse({"detail": failure.message, "error": failure.public()}, status_code=422)


@app.get("/healthz")
def health():
    sync=getattr(app.state,'material_sync',None)
    if configured('LIBRARY_SYNC_ENABLED') and (not sync or not sync.ready.is_set()):
        failure = Failure('material_sync_warming', '素材检索正在建立基准', 'startup', '请等待素材检索就绪', True)
        return JSONResponse({'status':'warming','detail':failure.message,'error':failure.public()}, status_code=503,
                            headers={'Retry-After':str(configured('QUEUE_RETRY_SECONDS'))})
    with db.tx() as cur:
        cur.execute("SELECT 1")
    return {"status": "ok"}


@app.get("/api/limits")
def limits():
    fixed_model=os.getenv('XIAOBAI_DSH_MODEL','').strip()
    return {"pagination":{"default_page_size":configured("LIST_PAGE_SIZE"),"max_page_size":configured("LIST_MAX_PAGE_SIZE")}, "max_input_files": MAX_INPUT_FILES, "direct_upload": bool(os.getenv("XIAOBAI_BOS_BUCKET")), "sandbox_harnesses": sandbox_agents.choices(),
            "director_model":fixed_model,
            "capacity": {"api_instances": configured("API_INSTANCE_COUNT"),
                         "local_api_request_limit": request_gate.capacity,
                         "local_api_ordinary_limit": request_gate.ordinary_limit,
                         "local_control_reserved": request_gate.control_reserved,
                         "local_read_rps": request_gate.rates['read'],
                         "local_resource_rps": request_gate.rates['resource'],
                         "local_control_rps": request_gate.rates['control'],
                         "local_library_uploads": request_gate.upload_limit,
                         "local_api_db_limit": allocation('CLUSTER_API_DB_CONNECTION_LIMIT','API_INSTANCE_COUNT'),
                         "local_submit_rps": request_gate.rates['submit'],
                         "local_submit_rate_burst": request_gate.submit_burst,
                         "local_write_rps": request_gate.rates['write'],
                         "local_write_rate_burst": request_gate.write_burst,
                         "local_api_rate_burst": request_gate.burst,
                         "cluster_dialogue_limit": configured("QUEUE_DIALOGUE_LIMIT"),
                         "local_dialogue_target": allocation("QUEUE_DIALOGUE_LIMIT", "API_INSTANCE_COUNT")},
            "browser": {key: configured("BROWSER_" + key.upper())
                        for key in ("request_timeout_ms", "action_timeout_ms", "action_poll_ms", "activity_poll_ms", "queue_poll_ms", "idle_poll_ms", "sse_retry_ms", "sse_retry_max_ms", "sse_reconnect_ms", "history_max_items", "history_catchup_pages", "run_cache_limit", "tab_cache_limit", "waiting_message_limit", "bootstrap_retry_ms", "bootstrap_retry_max_ms")}}


@app.get("/api/admission")
def admission_status(response: Response):
    # Compatibility for older waiting clients; hint only, never query MySQL.
    response.headers["Cache-Control"] = "public, max-age=5"
    return {"available": request_gate.available(), "retry_after": configured("QUEUE_RETRY_SECONDS")}


def set_session_cookie(response, token):
    response.set_cookie(COOKIE, token, max_age=configured("LOGIN_SESSION_SECONDS"), httponly=True, samesite="strict",
                        path=os.getenv("XIAOBAI_COOKIE_PATH", "/"),
                        secure=os.getenv("XIAOBAI_SECURE_COOKIE", "0") == "1")


@app.post("/api/register", status_code=201)
def register(body: Credentials, response: Response):
    username = body.username.strip()
    token = secrets.token_urlsafe(32)
    try:
        uid=accounts.create(username, body.password, session_token=token)
    except accounts.UsernameTaken as error:
        raise HTTPException(409, str(error)) from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    try:
        live_state.cache_session(accounts.token_hash(token), uid, configured('LOGIN_SESSION_SECONDS'))
    except RedisError:
        pass
    set_session_cookie(response, token)
    return {"username": username}


@app.post("/api/login")
def login(body: Credentials, response: Response):
    uid = accounts.verify(body.username, body.password)
    if not uid:
        raise HTTPException(401, "账号或密码有误")
    token = secrets.token_urlsafe(32)
    with db.tx() as cur:
        accounts.create_session(cur, uid, token)
    try:
        live_state.cache_session(accounts.token_hash(token), uid, configured('LOGIN_SESSION_SECONDS'))
    except RedisError:
        pass
    set_session_cookie(response, token)
    return {"username": body.username}


@app.post("/api/logout")
def logout(request: Request, response: Response, uid: str = Depends(owner)):
    try:
        live_state.revoke(accounts.token_hash(request.cookies[COOKIE]))
    except RedisError as error:
        obs.event('auth.logout.revoke_failed', error_type=type(error).__name__, **exception_details(error))
        raise HTTPException(503, Failure('logout_unconfirmed','退出登录暂未完成，请稍后重试',
                            'authorization','请确认当前登录状态',False,'unknown'),
                            headers={'Retry-After': str(configured('QUEUE_RETRY_SECONDS'))}) from None
    with db.tx() as cur:
        cur.execute("DELETE FROM login_sessions WHERE token_hash=%s AND owner_id=%s",
                    (accounts.token_hash(request.cookies[COOKIE]), uid))
    response.delete_cookie(COOKIE, path=os.getenv("XIAOBAI_COOKIE_PATH", "/"))
    return {"ok": True}


@app.get("/api/conversations")
def conversations(page_size:int=0,paged:bool=False,cursor:str|None=None,uid: str = Depends(owner)):
    size=bounds(page_size)
    condition='c.owner_id=%s AND c.is_deleted=0';args=[uid]
    if cursor:
        try:
            if len(cursor)>512:raise ValueError()
            timestamp,ident=json.loads(base64.urlsafe_b64decode(cursor+'='*(-len(cursor)%4)))
            timestamp=datetime.fromisoformat(timestamp)
            if timestamp.tzinfo or not re.fullmatch(r'[a-f0-9]{32}',ident):raise ValueError()
        except Exception:raise HTTPException(422,'会话分页游标无效') from None
        condition+=' AND (c.created_at<%s OR (c.created_at=%s AND c.id<%s))';args.extend([timestamp,timestamp,ident])
    with db.tx() as cur:
        cur.execute(
            "SELECT c.id,c.title,c.created_at,c.active_run AS active_run_id,"
            +LATEST_MEDIA_SEQUENCE_SQL+" AS media_seq FROM conversations c WHERE "+condition
            +" ORDER BY c.created_at DESC,c.id DESC LIMIT %s",
            (*args,size+1),
        )
        rows=cur.fetchall()
    if not paged:return rows[:size]
    result=pack(rows,size)
    if result['has_more']:
        last=rows[size-1]
        result['next_cursor']=base64.urlsafe_b64encode(json.dumps([last['created_at'].isoformat(),last['id']]).encode()).decode().rstrip('=')
    else:result['next_cursor']=None
    return result


@app.get('/api/conversations/{cid}')
def conversation_info(cid:str,uid:str=Depends(owner)):
    with db.tx() as cur:
        cur.execute('SELECT id,title,created_at,active_run AS active_run_id,latest_media_seq AS media_seq FROM conversations WHERE id=%s AND owner_id=%s AND is_deleted=0',(cid,uid))
        row=cur.fetchone()
    if not row:raise HTTPException(404,'对话不存在')
    return row


@app.post("/api/conversations", status_code=201)
def create(body: Conversation = Depends(conversation_body), uid: str = Depends(owner)):
    cid = db.ident()
    with db.tx() as cur:
        if body.request_id:
            digest = db.fingerprint([body.title, body.copy_from])
            cur.execute('INSERT INTO conversation_create_receipts(owner_id,request_id,request_hash,conversation_id) '
                        'VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE id=id', (uid,body.request_id,digest,cid))
            if not cur.rowcount:
                cur.execute('SELECT conversation_id,request_hash FROM conversation_create_receipts '
                            'WHERE owner_id=%s AND request_id=%s', (uid,body.request_id))
                prior = cur.fetchone()
                if prior['request_hash'] != digest:
                    raise HTTPException(409, '同一创建请求不能更改标题或复制来源，请重新发起')
                return {'id':prior['conversation_id'], 'title':body.title}
        previous = conversation(cur, body.copy_from, uid, lock=True) if body.copy_from else {}
        cur.execute(
            "INSERT INTO conversations(id,owner_id,title,session_id,workspace,active_run,library_revision) VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (cid, uid, body.title, f"session-{cid}", previous.get("workspace"), previous.get("active_run"),previous.get('library_revision')),
        )
        if previous:
            from shared.workspace_projection import replace as replace_workspace_projection
            replace_workspace_projection(cur,cid,db.decode(previous.get('workspace')) or {})
            from shared.materials import copy_conversation_refs
            copy_conversation_refs(cur,body.copy_from,cid)
            cur.execute('SELECT id FROM assets WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT %s',(body.copy_from,configured('CONVERSATION_COPY_MAX_ASSETS')+1))
            if len(cur.fetchall())>configured('CONVERSATION_COPY_MAX_ASSETS'):
                raise HTTPException(422,'当前对话附件数量超过复制上限，请分批整理后复制')
            after=''
            while True:
                cur.execute('SELECT id,name,media_type,object_ref FROM assets WHERE conversation_id=%s AND is_deleted=0 AND id>%s ORDER BY id LIMIT 200',(body.copy_from,after))
                assets=cur.fetchall()
                if not assets:break
                cur.executemany('INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,%s,%s,%s)',
                                [(db.ident(),cid,row['name'],row['media_type'],row['object_ref']) for row in assets])
                after=assets[-1]['id']
            db.enqueue(cur, cid, "copy:" + cid, "copy", {"run_id": previous["active_run"]})
    return {"id": cid, "title": body.title}


@app.post("/api/conversations/{cid}/messages", status_code=202)
def message(cid: str, body: Message, uid: str = Depends(owner), request: Request = None):
    from shared.priority_cache import resolve
    queue_class, priority_reason = resolve(request.scope.get("message_priority_hint") if request else None, uid)
    try:
        with db.tx() as cur:
            conversation(cur, cid, uid, lock=True)
            payload = {"text": body.text}
            if body.sandbox_harness:
                if body.sandbox_harness not in {option["id"] for option in sandbox_agents.choices()}:
                    raise HTTPException(422, "该后台 Harness 暂不可用")
                payload["sandbox_harness"] = body.sandbox_harness
            if body.asset_ids:
                asset_ids=list(dict.fromkeys(body.asset_ids));marks=','.join(['%s']*len(asset_ids))
                cur.execute(f"SELECT id,name,media_type FROM assets WHERE conversation_id=%s AND is_deleted=0 AND id IN ({marks})",(cid,*asset_ids))
                found={row['id']:row for row in cur.fetchall()}
                if len(found)!=len(asset_ids):raise HTTPException(404,"当前对话没有该附件")
                attachments=[found[asset_id] for asset_id in asset_ids]
                payload["attachments"] = attachments
            turn = db.enqueue(cur, cid, "user:" + body.request_id, "user", payload,
                              queue_class=queue_class, priority_reason=priority_reason)
    except ValueError:
        raise HTTPException(409, "消息请求号已使用") from None
    return {"turn_id": turn}


def event_page(cid, uid, after):
    from api.event_reads import EventPage, page
    with db.tx() as cur:
        conversation(cur, cid, uid, full=False)
        size = configured('EVENT_BATCH_SIZE')
        rows = page(cur, cid,
            'FROM conversation_events e FORCE INDEX(ix_event_live) WHERE e.conversation_id=%s AND e.is_deleted=0 AND e.seq>%s ORDER BY e.seq LIMIT %s',
            (cid, after, size+1), size)
    from shared.generation_public import event as public_event
    return EventPage(({**row, 'payload': public_event(row['kind'], db.decode(row['payload']))}
                      for row in rows), more=rows.more)


def activity_snapshot(cid, uid, min_cursor=0):
    def load():
        with db.tx() as cur:
            # Cursor and activity counts must describe the same committed view.
            # READ COMMITTED could otherwise combine an old cursor with idle
            # counts from a newer completion and make the browser miss events.
            cur.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
            row = conversation(cur, cid, uid, lock=False, full=False)
            cur.execute('SELECT queued_turns,running_turns,queued_media,running_media FROM conversation_activity_state WHERE conversation_id=%s AND is_deleted=0',(cid,))
            state = cur.fetchone() or {'queued_turns':0,'running_turns':0,'queued_media':0,'running_media':0}
            return {'owner_id': uid, 'cursor': row['next_seq'] - 1,
                    'running': bool(state['running_turns'] or state['running_media']),
                    'queued': bool(state['queued_turns'] or state['queued_media'])}
    try:
        result = live_state.activity(cid, uid, load, min_cursor)
        return {k: v for k, v in result.items() if k != 'owner_id'}
    except PermissionError:
        raise HTTPException(404, '对话不存在') from None
    except RedisError as error:
        if isinstance(error, live_state.ActivityRefreshPending) and error.reason == 'lock_busy':
            obs.event('activity.snapshot.refresh_pending', conversation_id=cid, reason=error.reason)
            raise
        raise state_unavailable(error, conversation_id=cid,
                                reason=error.reason if isinstance(error, live_state.ActivityRefreshPending) else None) from None


@app.get('/api/conversations/{cid}/activity')
def activity(cid: str, uid: str = Depends(live_owner)):
    try:
        return activity_snapshot(cid, uid)
    except live_state.ActivityRefreshPending:
        return JSONResponse(activity_refresh_wait(), status_code=202, headers={'Cache-Control': 'no-store'})


def activity_refresh_wait():
    # Coordination only: no cursor, owner or invented idle/running state.
    return {'state': 'refreshing', 'retry_after_ms': configured('BROWSER_STATE_REFRESH_RETRY_MS'),
            'retry_limit': configured('BROWSER_STATE_REFRESH_RETRIES'),
            'retry_fallback_ms': configured('QUEUE_RETRY_SECONDS') * 1000}


@app.get('/api/conversations/{cid}/history')
def history_page(cid: str, after: int = 0,before:int=0,tail:bool=False,window:bool=False, uid: str = Depends(owner)):
    if tail or before or window:
        from api.history import window as history_window
        return history_window(cid,uid,after=after,before=before,tail=tail)
    if after < 0:
        raise HTTPException(400, '事件游标无效')
    rows = event_page(cid, uid, after)
    return {'events': rows, 'more': rows.more}


@app.get("/api/conversations/{cid}/events")
async def events(cid: str, request: Request, after: int = 0, uid: str = Depends(owner)):
    try:
        last = max(after, 0, int(request.headers.get("last-event-id", "0")))
    except ValueError:
        raise HTTPException(400, "事件游标无效") from None
    # Verify ownership before applying a conversation quota, so a foreign account
    # cannot occupy its slots or infer whether another user's stream is open.
    try:
        await asyncio.to_thread(activity_snapshot,cid,uid)
    except live_state.ActivityRefreshPending:
        # One finite control frame, before allocating any persistent SSE lease.
        # No history or conversation state is exposed before ownership succeeds.
        return Response('retry: '+str(configured('BROWSER_SSE_RETRY_MS'))+'\n'
                        'event: refresh_pending\ndata: '+json.dumps(activity_refresh_wait())+'\n\n',
                        media_type='text/event-stream',
                        headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})
    try:
        lease=await asyncio.to_thread(sse_limiter.acquire,uid,cid)
    except SSERejected as error:
        request.scope['xiaobai_sse_rejection'] = error.reason
        raise HTTPException(error.status,sse_failure(error),headers={'Retry-After':str(configured('SSE_RETRY_SECONDS'))}) from None
    wake = broker.subscribe(cid)
    lost = asyncio.Event()
    try:
        initial = await asyncio.to_thread(event_page, cid, uid, last)
    except BaseException:
        broker.unsubscribe(cid, wake)
        await asyncio.shield(asyncio.to_thread(lease.close))
        raise

    async def stream():
        nonlocal initial
        cursor = last
        expires = time.monotonic() + configured("EVENT_RECONNECT_SECONDS")
        next_heartbeat = 0
        recovery = 0
        first, initial = initial, None
        # Reconnect periodically so an expired or revoked login cannot keep a stream open indefinitely.
        try:
            # Also protect older pages that rely on native EventSource retry.
            yield 'retry: '+str(configured('BROWSER_SSE_RETRY_MS'))+'\n\n'
            while time.monotonic() < expires:
                if not lease.valid():
                    yield 'event: retry_later\ndata: '+json.dumps({'retry_after':configured('SSE_RETRY_SECONDS')})+'\n\n'
                    return
                if await request.is_disconnected():
                    return
                now = time.monotonic()
                if wake.is_set() or now >= recovery:
                    wake.clear()
                    if first is not None:
                        rows, first = first, None
                    else:
                        rows = await asyncio.to_thread(event_page, cid, uid, cursor)
                    recovery = time.monotonic() + configured("EVENT_POLL_SECONDS")
                    for row in rows:
                        cursor = row["seq"]
                        yield f"id: {cursor}\ndata: {json.dumps(row, ensure_ascii=False)}\n\n"
                    more = rows.more
                    rows.clear()
                    row = None
                    if more:
                        recovery = 0
                        continue
                    try:
                        state = await asyncio.to_thread(activity_snapshot, cid, uid, cursor)
                        if state['cursor'] > cursor:
                            recovery = 0
                            continue
                        if not state['running']:
                            yield 'event: heartbeat\ndata: {}\n\n'
                        yield 'event: activity\ndata: ' + json.dumps(state) + '\n\n'
                        if not state['running']:
                            return
                    except live_state.ActivityRefreshPending:
                        pass  # Keep the admitted stream and its durable cursor.
                    except HTTPException as error:
                        if error.status_code != 503:
                            raise
                        if isinstance(error.detail, Failure):
                            yield 'event: state_unavailable\ndata: '+json.dumps({
                                'error':error.detail.public(),
                                'retry_after':configured('QUEUE_RETRY_SECONDS')})+'\n\n'
                            return
                if now >= next_heartbeat:
                    next_heartbeat = now + configured("EVENT_HEARTBEAT_SECONDS")
                    yield "event: heartbeat\ndata: {}\n\n"
                try:
                    await asyncio.wait_for(wake.wait(), timeout=max(.05, min(recovery, next_heartbeat, expires) - time.monotonic()))
                except asyncio.TimeoutError:
                    pass
            yield 'event: reconnect\ndata: '+json.dumps({'retry_after_ms':configured('BROWSER_SSE_RECONNECT_MS')})+'\n\n'
        finally:
            broker.unsubscribe(cid, wake)

    return SSEStream(stream(),lease,cid,wake,lost)


@app.post("/api/conversations/{cid}/approvals/{approval_id}/{decision}")
def decide(cid: str, approval_id: str, decision: str, uid: str = Depends(owner)):
    if decision not in {"approved", "declined"}:
        raise HTTPException(400, "确认选项无效")
    with db.tx() as cur:
        conversation(cur, cid, uid, lock=True)
        cur.execute("SELECT status,run_id,scope FROM approvals WHERE id=%s AND conversation_id=%s AND is_deleted=0 FOR UPDATE", (approval_id, cid))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "确认单不存在")
        if row["status"] == decision or (decision == 'approved' and row['status'] == 'consumed'):
            return {"status": decision}
        if row["status"] != "pending":
            raise HTTPException(409, "确认单已处理")
        if decision=='approved':
            from shared.generation_scope import require_current
            scope = db.decode(row['scope'])
            if isinstance(scope, dict) and 'direct_batch' in scope:
                from shared.direct_admission import require_open
                from shared.errors import OperationError
                try:
                    require_open(cur, scope)
                except OperationError as exc:
                    raise HTTPException(409, '报价已过期，请重新获取报价并确认') from exc
            try:
                require_current(cur,cid,row['run_id'],scope)
            except ValueError:
                raise HTTPException(409, '方案已变化，请确认最新生成范围') from None
        cur.execute("UPDATE approvals SET status=%s WHERE id=%s AND is_deleted=0", (decision, approval_id))
        context=workflow.approval_context(cur,cid,approval_id)
        db.event(cur,cid,"approval.decided",{"id":approval_id,"status":decision,**context})
        db.enqueue(cur, cid, "approval:" + approval_id, "approval",
                   {"id": approval_id, "status": decision})
        if decision=='declined':
            from shared.materials import release
            release(cur,'approval',approval_id)
    obs.event("approval.decided",conversation_id=cid,approval_id=approval_id,status=decision,**context)
    return {"status": decision}


@app.post("/api/conversations/{cid}/assets", status_code=201)
async def upload(cid: str, request: Request, name: str = "upload", uid: str = Depends(owner)):
    await asyncio.to_thread(check_owner, cid, uid)
    if os.getenv("XIAOBAI_BOS_BUCKET"):
        raise HTTPException(409, "此环境使用 BOSS 直传，请刷新页面后上传")
    name = upload_name(name)
    asset_id = db.ident()
    # User filenames are metadata. The UUID is the on-disk identity.
    filename = asset_id + "-" + name
    await asyncio.to_thread(require_space, DATA / "tmp", MAX_UPLOAD)
    with tempfile.TemporaryDirectory(dir=DATA / "tmp") as folder:
        path = Path(folder) / "body"
        size = 0
        with path.open("wb") as target:
            try:
                async with asyncio.timeout(configured("API_UPLOAD_SECONDS")):
                    async for chunk in request.stream():
                        size += len(chunk)
                        if size > MAX_UPLOAD:
                            raise HTTPException(413, "素材过大")
                        await asyncio.to_thread(target.write, chunk)
            except TimeoutError:
                raise HTTPException(408,"接收素材超时，请检查网络后重试") from None
        await asyncio.to_thread(save_upload, cid, uid, asset_id, filename, path)
    return {"id": asset_id, "name": filename}


def upload_name(name):
    return re.sub(r"[\x00-\x1f/\\]", "_", name)[:140].strip().strip(".") or "upload"


@app.post("/api/conversations/{cid}/assets/uploads", status_code=201)
def create_asset_upload(cid: str, body: DirectUpload, uid: str = Depends(owner)):
    aid = db.ident()
    name = upload_name(body.name)
    media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
    with db.tx() as cur:
        conversation(cur, cid, uid, lock=True)
        ref, url, signed_headers = ObjectStore("bos").upload_intent(aid, body.size, media_type)
        cur.execute("INSERT INTO asset_uploads(id,conversation_id,name,media_type,object_ref,expires_at) VALUES (%s,%s,%s,%s,%s,NOW(6)+INTERVAL %s SECOND)",
                    (aid, cid, aid + "-" + name, media_type, db.encode(ref), UPLOAD_URL_TTL))
    return {"id": aid, "url": url, "headers": signed_headers}


@app.post("/api/conversations/{cid}/assets/uploads/{aid}/complete")
def complete_asset_upload(cid: str, aid: str, uid: str = Depends(owner)):
    # Remote HEAD may block; do it before acquiring conversation/ticket locks.
    with db.tx() as cur:
        conversation(cur, cid, uid)
        cur.execute("SELECT name,media_type FROM assets WHERE id=%s AND conversation_id=%s AND is_deleted=0", (aid, cid))
        asset = cur.fetchone()
        if asset:
            return {"id": aid, **asset}
        cur.execute("SELECT * FROM asset_uploads WHERE id=%s AND conversation_id=%s AND expires_at>NOW(6) AND is_deleted=0",
                    (aid, cid))
        ticket = cur.fetchone()
        if not ticket:
            raise HTTPException(404, "上传链接无效或已过期")
    ref = ObjectStore("bos").verify_upload(db.decode(ticket["object_ref"]), ticket["media_type"])
    with db.tx() as cur:
        conversation(cur,cid,uid,lock=True)
        cur.execute('SELECT name,media_type FROM assets WHERE id=%s AND conversation_id=%s AND is_deleted=0',(aid,cid))
        existing=cur.fetchone()
        if existing:return {'id':aid,**existing}
        cur.execute('SELECT * FROM asset_uploads WHERE id=%s AND conversation_id=%s AND expires_at>NOW(6) AND is_deleted=0 FOR UPDATE',(aid,cid))
        current=cur.fetchone()
        if not current:raise HTTPException(404,'上传链接无效或已过期')
        if any(current[k]!=ticket[k] for k in ('name','media_type','object_ref','expires_at')):
            raise HTTPException(409,'上传记录已变化，请重新确认')
        cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES (%s,%s,%s,%s,%s)",
                    (aid, cid, ticket["name"], ticket["media_type"], db.encode(ref)))
        cur.execute("DELETE FROM asset_uploads WHERE id=%s", (aid,))
        db.event(cur, cid, "asset.ready", {"id": aid, "name": ticket["name"], "media_type": ticket["media_type"]})
    return {"id": aid, "name": ticket["name"], "media_type": ticket["media_type"]}


@app.post("/api/conversations/{cid}/assets/import", status_code=201)
def import_asset(cid: str, body: RemoteImport, uid: str = Depends(owner)):
    check_owner(cid, uid)
    try:
        name = body.name or unquote(Path(urlsplit(body.url).path).name)
    except ValueError:
        raise HTTPException(400, "文件传输链接格式无效") from None
    asset_id = db.ident()
    filename = asset_id + "-" + upload_name(name)
    with tempfile.TemporaryDirectory(dir=DATA / "tmp") as folder:
        path = Path(folder) / "body"
        require_space(DATA / "tmp",MAX_UPLOAD)
        transfers.download(body.url, path, MAX_UPLOAD)
        save_upload(cid, uid, asset_id, filename, path)
    return {"id": asset_id, "name": filename}


@app.post("/api/conversations/{cid}/assets/{asset_id}/export")
def export_asset(cid: str, asset_id: str, body: RemoteFile, uid: str = Depends(owner)):
    with db.tx() as cur:
        conversation(cur, cid, uid)
        cur.execute("SELECT object_ref,media_type FROM assets WHERE id=%s AND conversation_id=%s AND is_deleted=0", (asset_id, cid))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, "素材不存在")
    return {"size_bytes": transfers.upload(body.url, ObjectStore(), db.decode(row["object_ref"]), row["media_type"])}


@app.post("/api/conversations/{cid}/workspace-export")
def export_workspace_file(cid: str, path: str, body: RemoteFile, uid: str = Depends(owner)):
    key = valid_key(path)
    with db.tx() as cur:
        row = conversation(cur, cid, uid)
    ref = (db.decode(row["workspace"]) or {}).get(key)
    if not ref:
        raise HTTPException(404, "当前对话没有该文件")
    media_type = mimetypes.guess_type(key)[0] or "application/octet-stream"
    return {"size_bytes": transfers.upload(body.url, ObjectStore(), ref, media_type)}


def check_owner(cid, uid):
    with db.tx() as cur:
        conversation(cur, cid, uid)


def save_upload(cid, uid, asset_id, name, path):
    ref = ObjectStore.attachments().put(path)
    media = mimetypes.guess_type(name)[0] or "application/octet-stream"
    with db.tx() as cur:
        conversation(cur, cid, uid, lock=True)
        cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES (%s,%s,%s,%s,%s)", (asset_id, cid, name, media, db.encode(ref)))
        db.event(cur, cid, "asset.ready", {"id": asset_id, "name": name, "media_type": media})


@app.api_route("/api/conversations/{cid}/assets/{asset_id}", methods=["GET", "HEAD"])
def download(cid: str, asset_id: str, request: Request, download: bool = False, preview: bool = False,
             uid: str = Depends(owner)):
    with db.tx() as cur:
        conversation(cur, cid, uid)
        cur.execute("SELECT name,media_type,object_ref FROM assets WHERE id=%s AND conversation_id=%s AND is_deleted=0", (asset_id, cid))
        row = cur.fetchone()
    if not row:
        raise HTTPException(404, "素材不存在")
    name = asset_filename(row["name"])
    media_type = row["media_type"]
    ref = db.decode(row["object_ref"])
    if preview and not download and media_type.startswith("image/"):
        ref, media_type = image_preview(cid, asset_id, uid, ref)
    return media_response(request, name, media_type, ref, download=download)


def image_preview(cid, asset_id, uid, ref):
    cached = ref.get("image_preview")
    if cached:
        return cached["object_ref"], cached["media_type"]
    if not ref["size"]:
        raise HTTPException(422, "图片为空")
    store = ObjectStore()
    with closing(store.iter_bytes(ref, 0, min(ref["size"], 64) - 1)) as blocks:
        header = b"".join(blocks)
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ref, "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return ref, "image/jpeg"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return ref, "image/gif"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return ref, "image/webp"
    if header[4:8] == b"ftyp" and header[8:12] in (b"avif", b"avis"):
        return ref, "image/avif"
    if ref["size"] > 64 * 1024 * 1024:
        raise HTTPException(413, "图片超过预览转换上限，可下载原图")
    with tempfile.TemporaryDirectory(dir=DATA / "tmp") as folder:
        source = Path(folder) / "source.img"
        store.get(ref, source)
        preview = ObjectStore.attachments().put(parse(source, "image"))
    with db.tx() as cur:
        conversation(cur, cid, uid, lock=True)
        cur.execute("UPDATE assets SET object_ref=JSON_SET(object_ref, '$.image_preview', CAST(%s AS JSON)) "
                    "WHERE id=%s AND conversation_id=%s AND is_deleted=0",
                    (db.encode({"object_ref": preview, "media_type": "image/jpeg"}), asset_id, cid))
        if not cur.rowcount:
            cur.execute('SELECT id FROM assets WHERE id=%s AND conversation_id=%s AND is_deleted=0',
                        (asset_id, cid))
            if not cur.fetchone():
                raise HTTPException(404, "素材不存在")
    return preview, "image/jpeg"

from api.materials import router as material_router
from shared.material_sync import Synchronizer


@app.on_event('startup')
def start_material_sync():
    from shared import direct_channel, direct_runtime
    direct_channel.configure(direct_runtime.load_catalog())
    from shared.priority_schema import require_ready
    from shared.storage_budget import require_shared_object_store
    require_shared_object_store()
    require_ready()
    from shared.material_exports import require_ready as require_exports_ready
    require_exports_ready()
    app.state.material_sync=Synchronizer().start()
    from shared.priority_cache import Refresher
    app.state.priority_refresher=Refresher().start()


@app.on_event('shutdown')
def stop_material_sync():
    app.state.material_sync.close()
    app.state.priority_refresher.close()


app.include_router(material_router)
app.include_router(studio_router)
app.mount("/", StaticFiles(directory=WEB, html=True), name="web")

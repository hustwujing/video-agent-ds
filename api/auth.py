from fastapi import HTTPException, Request

from shared import accounts, db
from shared.errors import Failure
from shared import live_state
from redis.exceptions import RedisError
from .state_errors import unavailable as state_unavailable
import time

COOKIE = "xiaobai_session"


AUTH_REASONS = {
    "session_missing": "未携带登录凭证，请先登录",
    "session_invalid": "登录凭证格式异常，请重新登录",
    "session_expired": "登录已过期，请重新登录",
    "session_revoked": "登录凭证已撤销，请重新登录",
    "session_not_found": "登录凭证已失效，请重新登录",
}
AUTH_DIAGNOSTICS = frozenset(AUTH_REASONS) | {
    "session_database_read_failed", "session_state_auth_failed", "session_state_timeout",
    "session_state_unavailable", "session_state_read_failed",
}


def reject(request: Request, code: str):
    request.scope["xiaobai_auth_failure"] = code
    return HTTPException(401, Failure(code, AUTH_REASONS[code], "authorization",
                                     "登录后再继续操作", False),
                         headers={"Cache-Control": "no-store", "X-Auth-Reason": code})


def credential(request: Request):
    token = request.cookies.get(COOKIE)
    if not token:
        raise reject(request, "session_missing")
    if len(token) >= 100:
        raise reject(request, "session_invalid")
    return token


def owner(request: Request):
    token = credential(request)
    digest = accounts.token_hash(token)
    try:
        with db.tx() as cur:
            cur.execute("SELECT owner_id,UNIX_TIMESTAMP(expires) AS expires_at,expires<=NOW(6) AS expired,is_deleted "
                        "FROM login_sessions WHERE token_hash=%s", (digest,))
            row = cur.fetchone()
    except Exception:
        request.scope["xiaobai_auth_failure"] = "session_database_read_failed"
        raise
    if not row:
        raise reject(request, "session_not_found")
    if row["is_deleted"]:
        raise reject(request, "session_revoked")
    if row["expired"]:
        raise reject(request, "session_expired")
    try:
        live_state.cache_session(digest, row['owner_id'], int(float(row['expires_at']) - time.time()))
    except RedisError:
        pass
    return row["owner_id"]


def live_owner(request: Request):
    token = credential(request)
    try:
        uid = live_state.session(accounts.token_hash(token))
        return uid or owner(request)
    except RedisError as error:
        failure = state_unavailable(error, session=True)
        request.scope["xiaobai_auth_failure"] = failure.detail.code
        raise failure from None


def conversation(cur, cid, uid, *, lock=False, full=True):
    """Check ownership, retaining the same row lock for metadata-only callers."""
    columns = "*" if full else "id,next_seq"
    query = f"SELECT {columns} FROM conversations WHERE id=%s AND owner_id=%s AND is_deleted=0"
    cur.execute(query + (" FOR UPDATE" if lock else ""), (cid, uid))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, "对话不存在")
    return row

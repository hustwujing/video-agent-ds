from fastapi import HTTPException, Request

from shared import accounts, db
from shared import live_state
from redis.exceptions import RedisError
from .state_errors import unavailable as state_unavailable
import time

COOKIE = "xiaobai_session"


def owner(request: Request):
    token = request.cookies.get(COOKIE)
    if token and len(token) < 100:
        with db.tx() as cur:
            cur.execute("SELECT owner_id,UNIX_TIMESTAMP(expires) AS expires_at FROM login_sessions WHERE token_hash=%s AND expires>NOW(6) AND is_deleted=0",
                        (accounts.token_hash(token),))
            row = cur.fetchone()
        if row:
            try:
                live_state.cache_session(accounts.token_hash(token), row['owner_id'], int(float(row['expires_at']) - time.time()))
            except RedisError:
                pass
            return row["owner_id"]
    raise HTTPException(401, "请先登录")


def live_owner(request: Request):
    token = request.cookies.get(COOKIE)
    if not token or len(token) >= 100:
        raise HTTPException(401, '请先登录')
    try:
        uid = live_state.session(accounts.token_hash(token))
        return uid or owner(request)
    except RedisError as error:
        raise state_unavailable(error, session=True) from None


def conversation(cur, cid, uid, *, lock=False, full=True):
    """Check ownership, retaining the same row lock for metadata-only callers."""
    columns = "*" if full else "id,next_seq"
    query = f"SELECT {columns} FROM conversations WHERE id=%s AND owner_id=%s AND is_deleted=0"
    cur.execute(query + (" FOR UPDATE" if lock else ""), (cid, uid))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, "对话不存在")
    return row

from fastapi import HTTPException, Request

from shared import accounts, db

COOKIE = "xiaobai_session"


def owner(request: Request):
    token = request.cookies.get(COOKIE)
    if token and len(token) < 100:
        with db.tx() as cur:
            cur.execute("SELECT owner_id FROM login_sessions WHERE token_hash=%s AND expires>NOW(6)",
                        (accounts.token_hash(token),))
            row = cur.fetchone()
        if row:
            return row["owner_id"]
    raise HTTPException(401, "请先登录")


def conversation(cur, cid, uid, *, lock=False):
    query = "SELECT * FROM conversations WHERE id=%s AND owner_id=%s"
    cur.execute(query + (" FOR UPDATE" if lock else ""), (cid, uid))
    row = cur.fetchone()
    if not row:
        raise HTTPException(404, "对话不存在")
    return row

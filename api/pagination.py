"""Shared response bounds for every browsable API collection."""
import base64
from datetime import datetime
import json
from fastapi import HTTPException
from shared.runtime_config import value


def bounds(page_size=0):
    size=page_size or value('LIST_PAGE_SIZE')
    if not 1<=size<=value('LIST_MAX_PAGE_SIZE'):
        raise HTTPException(422,'分页参数无效，请减少每页条数或重新开始浏览')
    return size


def pack(rows,size,*,total=None):
    more=len(rows)>size
    return {'items':rows[:size],'page_size':size,'has_more':more,**({'total':total} if total is not None else {})}


def encode_cursor(*values):
    values=[value.isoformat() if isinstance(value,datetime) else value for value in values]
    return base64.urlsafe_b64encode(json.dumps(values,separators=(',',':')).encode()).decode().rstrip('=')


def decode_cursor(token,count):
    try:
        if not token or len(token)>1024:raise ValueError()
        values=json.loads(base64.urlsafe_b64decode(token+'='*(-len(token)%4)))
        if not isinstance(values,list) or len(values)!=count:raise ValueError()
        return values
    except Exception:raise HTTPException(422,'分页游标无效，请从第一页重新浏览') from None


def decode_int_cursor(token,count=1):
    try:
        values=tuple(int(value) for value in decode_cursor(token,count))
        if any(value<0 for value in values):raise ValueError()
        return values
    except HTTPException:raise
    except Exception:raise HTTPException(422,'分页游标无效，请从第一页重新浏览') from None


def decode_time_cursor(token):
    try:
        stamp,row_id=decode_cursor(token,2);stamp=datetime.fromisoformat(stamp);row_id=int(row_id)
        if stamp.tzinfo is not None or row_id<0:raise ValueError()
        return stamp,row_id
    except HTTPException:raise
    except Exception:raise HTTPException(422,'分页游标无效，请从第一页重新浏览') from None


def authorize(cur,cid,uid):
    # Avoid retrieving a potentially large workspace merely to list its keys.
    cur.execute('SELECT id FROM conversations WHERE id=%s AND owner_id=%s AND is_deleted=0',(cid,uid))
    if not cur.fetchone():raise HTTPException(404,'对话不存在')

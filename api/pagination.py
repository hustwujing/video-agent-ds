"""Shared response bounds for every browsable API collection."""
from fastapi import HTTPException
from shared.runtime_config import value


def bounds(page=1,page_size=0):
    size=page_size or value('LIST_PAGE_SIZE')
    if not 1<=page<=value('LIST_MAX_PAGE') or not 1<=size<=value('LIST_MAX_PAGE_SIZE'):
        raise HTTPException(422,'分页参数无效，请减少每页条数或重新从第一页浏览')
    return size,(page-1)*size


def pack(rows,page,size,*,total=None):
    more=len(rows)>size if total is None else page*size<total
    return {'items':rows[:size],'page':page,'page_size':size,'has_more':more,
            'next_page':page+1 if more else None,**({'total':total} if total is not None else {})}


def authorize(cur,cid,uid):
    # Avoid retrieving a potentially large workspace merely to list its keys.
    cur.execute('SELECT id FROM conversations WHERE id=%s AND owner_id=%s AND is_deleted=0',(cid,uid))
    if not cur.fetchone():raise HTTPException(404,'对话不存在')

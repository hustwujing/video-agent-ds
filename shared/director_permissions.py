"""Small SQL receipt observations, never an authorization decision."""
from . import db
from .generation_scope import SCOPE_VERSION


def snapshot(cur,cid,run_id):
    target_ids="JSON_EXTRACT(scope,'$.shot_ids[0 to 7]')"
    fields=('id,status,phase,consumed_job_id,JSON_EXTRACT(scope,\'$.version\') AS scope_version,'
            "LEFT(JSON_UNQUOTE(JSON_EXTRACT(scope,'$.domain')),16) AS domain,"
            "JSON_LENGTH(scope,'$.shot_ids') AS target_count,CASE WHEN OCTET_LENGTH("+target_ids+')<=4096 THEN '
            +target_ids+' END AS target_ids')
    branches=[];args=[]
    for status,limit in [('approved',5),('pending',5),('invalidated',1),('consumed',1)]:
        branches.append('(SELECT '+fields+' FROM approvals FORCE INDEX(ix_approval_run_status) '
            'WHERE conversation_id=%s AND run_id=%s AND is_deleted=0 AND status=%s ORDER BY pk_id DESC LIMIT %s)')
        args.extend((cid,run_id,status,limit))
    cur.execute(' UNION ALL '.join(branches),args)
    rows=list(cur.fetchall())
    for row in rows:
        row['scope_version']=db.decode(row['scope_version'])
        ids=db.decode(row['target_ids'])
        # A malformed legacy receipt is not made authoritative by its status.
        row['scope_valid']=(row['scope_version']==SCOPE_VERSION and row['domain'] in {'image','video','post'}
            and isinstance(ids,list) and 0<len(ids)<=8 and all(isinstance(item,str) and 1<=len(item)<=100 for item in ids)
            and type(row['target_count']) is int and row['target_count']>=len(ids))
        row['target_ids']=ids if row['scope_valid'] else []
    return rows

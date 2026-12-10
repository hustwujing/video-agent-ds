"""Small, durable workflow links and timing metadata; never authorizes work."""
import time
from . import db


def approval_context(cur,cid,aid):
    cur.execute("SELECT turn_id,JSON_EXTRACT(payload,'$.at') AS requested_at,UNIX_TIMESTAMP(NOW(6))*1000 AS decided_at "
                "FROM conversation_events WHERE conversation_id=%s AND kind='approval.required' AND is_deleted=0 AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.id'))=%s ORDER BY seq DESC LIMIT 1",(cid,aid))
    row=cur.fetchone()
    if not row:return {}
    requested=db.decode(row['requested_at']) if row.get('requested_at') is not None else None
    return {**link(cur,cid,row['turn_id']),'origin_turn_id':row['turn_id'],
            'confirmation_wait_ms':max(0,int(row['decided_at'])-int(requested)) if requested is not None else None}


def origin(cur,cid,source,payload):
    if source=='media':return payload.get('origin_turn_id')
    if source=='approval' and payload.get('id'):
        cur.execute("SELECT turn_id FROM conversation_events WHERE conversation_id=%s AND kind='approval.required' AND is_deleted=0 "
                    "AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.id'))=%s ORDER BY seq DESC LIMIT 1",(cid,payload['id']))
        row=cur.fetchone();return row['turn_id'] if row else None
    return None


def link(cur,cid,tid):
    initial=tid;seen=set()
    while tid and tid not in seen:
        seen.add(tid)
        cur.execute("SELECT JSON_UNQUOTE(JSON_EXTRACT(payload,'$.root_turn_id')) AS root_turn_id,"
                    "JSON_EXTRACT(payload,'$.root_queued_at') AS root_queued_at FROM conversation_events "
                    "WHERE conversation_id=%s AND turn_id=%s AND kind='turn.queued' AND is_deleted=0 ORDER BY seq LIMIT 1",(cid,tid))
        metadata=cur.fetchone()
        if metadata and metadata.get('root_turn_id') not in (None,'null',''):
            queued=db.decode(metadata['root_queued_at']) if metadata.get('root_queued_at') is not None else None
            return {'root_turn_id':metadata['root_turn_id'],'root_queued_at':queued}
        cur.execute('SELECT source,payload,UNIX_TIMESTAMP(created_at)*1000 AS queued_at FROM turns WHERE id=%s AND conversation_id=%s AND is_deleted=0',(tid,cid));row=cur.fetchone()
        if not row:break
        payload=db.decode(row['payload']);parent=origin(cur,cid,row['source'],payload if isinstance(payload,dict) else {})
        if not parent:return {'root_turn_id':tid,'root_queued_at':int(row['queued_at']) if row.get('queued_at') is not None else None}
        tid=parent
    return {'root_turn_id':initial,'root_queued_at':None}


def stored(cur,cid,tid,row):
    if row.get('root_turn_id') and row.get('root_queued_at') is not None:
        return {'root_turn_id':row['root_turn_id'],'root_queued_at':int(row['root_queued_at'])}
    return link(cur,cid,tid)


def timing(cur,table,ident):
    if table not in {'turns','media_jobs'}:raise ValueError('Invalid timed resource')
    start='NOW(6)' if table=='turns' else 'started_at'
    cur.execute('SELECT UNIX_TIMESTAMP(created_at)*1000 AS queued_at,UNIX_TIMESTAMP('+start+')*1000 AS processing_started_at,'
                'TIMESTAMPDIFF(MICROSECOND,created_at,'+start+')/1000 AS queue_wait_ms,'
                'UNIX_TIMESTAMP(NOW(6))*1000 AS observed_at FROM '+table+' WHERE id=%s AND is_deleted=0',(ident,))
    row=cur.fetchone() or {'queued_at':None,'processing_started_at':None,'queue_wait_ms':None,'observed_at':int(time.time()*1000)}
    return {name:max(0,int(number)) if number is not None else None for name,number in row.items()}


def processing_elapsed(timing,ended_at):
    start=timing.get('processing_started_at')
    return max(0,int(ended_at-start)) if start is not None else None


def media_phase(stage):
    if stage=='provider_capacity_wait':return 'waiting_capacity'
    if stage.startswith('provider_'):return 'generating'
    return {'workspace_preparing':'preparing','processing_inputs':'preparing','artifact_downloading':'collecting',
            'publishing':'publishing','sandbox_output_transfer':'collecting','sandbox_collecting':'collecting',
            'agent_running':'executing','sandbox_running':'executing'}.get(stage,stage)

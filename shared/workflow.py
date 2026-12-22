"""Small, durable workflow links and timing metadata; never authorizes work."""
import time
from . import db


def approval_context(cur,cid,aid):
    cur.execute("SELECT turn_id,JSON_EXTRACT(payload,'$.at') AS requested_at,UNIX_TIMESTAMP(NOW(6))*1000 AS decided_at "
                "FROM conversation_events WHERE conversation_id=%s AND ref_type='approval' AND ref_id=%s AND kind='approval.required' AND is_deleted=0 ORDER BY seq DESC LIMIT 1",(cid,aid))
    row=cur.fetchone()
    if not row:return {}
    requested=db.decode(row['requested_at']) if row.get('requested_at') is not None else None
    return {**link(cur,cid,row['turn_id']),'origin_turn_id':row['turn_id'],
            'confirmation_wait_ms':max(0,int(row['decided_at'])-int(requested)) if requested is not None else None}


def origin(cur,cid,source,payload):
    if source in {'media','interaction'}:return payload.get('origin_turn_id')
    if source=='approval' and payload.get('id'):
        cur.execute("SELECT turn_id FROM conversation_events WHERE conversation_id=%s AND ref_type='approval' AND ref_id=%s "
                    "AND kind='approval.required' AND is_deleted=0 ORDER BY seq DESC LIMIT 1",(cid,payload['id']))
        row=cur.fetchone();return row['turn_id'] if row else None
    return None


def link(cur,cid,tid):
    cur.execute('SELECT COALESCE(root_turn_id,id) AS root_turn_id,COALESCE(root_queued_at,UNIX_TIMESTAMP(created_at)*1000) AS root_queued_at '
                'FROM turns WHERE id=%s AND conversation_id=%s AND is_deleted=0',(tid,cid));row=cur.fetchone()
    return {'root_turn_id':row['root_turn_id'] if row else tid,'root_queued_at':int(row['root_queued_at']) if row and row.get('root_queued_at') is not None else None}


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
            'artifact_pending':'collecting','artifact_verifying':'collecting',
            'reference_searching':'researching','reference_collecting':'researching','reference_analyzing':'analyzing',
            'publishing':'publishing','sandbox_output_transfer':'collecting','sandbox_collecting':'collecting',
            'agent_running':'executing','sandbox_running':'executing'}.get(stage,stage)


def generation_publish_ready(pending, failure_code=None):
    """Publishing is user-visible only after every provider attempt is terminal."""
    return not failure_code and not any(
        pending.get(state) for state in ("accepted", "unknown", "submitting")
    )

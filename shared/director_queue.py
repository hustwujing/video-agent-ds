"""Durable two-level director scheduler projection, maintained with turns."""

from .runtime_config import value
from datetime import datetime,timedelta,timezone

EXTERNAL={'user','studio','copy','approval'}
MAX_ORPHAN_REPAIRS_PER_CLAIM=8


def deadline(cur,turn):
    if turn['source'] not in EXTERNAL:return None
    created=turn.get('created_at')
    if created is None and turn.get('queued_at') is not None:
        created=datetime.fromtimestamp(float(turn['queued_at'])/1000,timezone.utc).replace(tzinfo=None)
    if created is None:
        cur.execute('SELECT created_at FROM turns WHERE id=%s AND is_deleted=0',(turn['id'],))
        created=cur.fetchone()['created_at']
    return created+timedelta(seconds=value('QUEUE_MAX_WAIT_SECONDS'))


def owner(cur,owner_id,*,lock=False,skip_locked=False):
    if not skip_locked:cur.execute('INSERT IGNORE INTO director_owner_queue(owner_id) VALUES(%s)',(owner_id,))
    suffix=' FOR UPDATE'+(' SKIP LOCKED' if skip_locked else '') if lock else ''
    cur.execute('SELECT * FROM director_owner_queue WHERE owner_id=%s AND is_deleted=0'+suffix,(owner_id,))
    return cur.fetchone()


def enqueue(cur,cid,owner_id,turn):
    owner(cur,owner_id,lock=True)
    until_at=deadline(cur,turn)
    cur.execute('SELECT id,is_deleted FROM director_conversation_queue WHERE conversation_id=%s FOR UPDATE',(cid,));existing=cur.fetchone()
    if existing and not existing['is_deleted']:return False
    if existing:
        cur.execute("UPDATE director_conversation_queue SET owner_id=%s,head_turn_id=%s,head_sequence_id=%s,state='ready',deadline=%s,"
                    "lease_token=NULL,lease_until=NULL,is_deleted=0,mtime=NOW(6) WHERE id=%s",
                    (owner_id,turn['id'],turn['sequence_id'],until_at,existing['id']))
    else:
        cur.execute('INSERT INTO director_conversation_queue(conversation_id,owner_id,head_turn_id,head_sequence_id,deadline) '
                    'VALUES(%s,%s,%s,%s,%s)',(cid,owner_id,turn['id'],turn['sequence_id'],until_at))
    cur.execute('UPDATE director_owner_queue SET ready_count=ready_count+1,eligible=(running_count<%s),mtime=NOW() WHERE owner_id=%s',
                (value('DIRECTOR_OWNER_CONCURRENCY'),owner_id))
    return True


def select_ready(cur):
    cur.execute("SELECT id,owner_id FROM director_conversation_queue FORCE INDEX(idx_director_ready_deadline) WHERE state='ready' AND is_deleted=0 "
                "AND deadline IS NOT NULL AND deadline<=NOW(6) ORDER BY deadline,id LIMIT 1")
    expired=cur.fetchone()
    if expired:
        account=owner(cur,expired['owner_id'],lock=True,skip_locked=True)
        if not account:return None,None
        cur.execute("SELECT * FROM director_conversation_queue WHERE id=%s AND state='ready' AND is_deleted=0 AND deadline<=NOW(6) FOR UPDATE",(expired['id'],))
        locked=cur.fetchone()
        if locked:return account,locked
    cur.execute('SELECT * FROM director_owner_queue FORCE INDEX(idx_director_owner_ready) WHERE eligible=1 AND ready_count>0 '
                'AND running_count<%s AND is_deleted=0 ORDER BY last_started,id LIMIT 1 FOR UPDATE SKIP LOCKED',
                (value('DIRECTOR_OWNER_CONCURRENCY'),))
    account=cur.fetchone()
    if not account:return None,None
    cur.execute("SELECT * FROM director_conversation_queue FORCE INDEX(idx_director_owner_head) WHERE owner_id=%s AND state='ready' "
                "AND is_deleted=0 ORDER BY head_sequence_id,id LIMIT 1 FOR UPDATE SKIP LOCKED",(account['owner_id'],))
    queue=cur.fetchone()
    if not queue:
        cur.execute('UPDATE director_owner_queue SET ready_count=0,eligible=0,mtime=NOW() WHERE id=%s',(account['id'],))
        return None,None
    return account,queue


def discard_ready(cur,account,queue):
    """Retire one locked ready projection whose authority is gone."""
    if queue['state']!='ready' or queue['owner_id']!=account['owner_id']:
        raise RuntimeError('Invalid director orphan projection')
    cur.execute("UPDATE director_conversation_queue SET is_deleted=1,lease_token=NULL,lease_until=NULL,mtime=NOW(6) "
                "WHERE id=%s AND state='ready' AND is_deleted=0",(queue['id'],))
    if not cur.rowcount:return False
    if not cur.execute('UPDATE director_owner_queue SET ready_count=ready_count-1,'
                       'eligible=(running_count<%s AND ready_count>0),mtime=NOW(6) '
                       'WHERE id=%s AND ready_count>=1',
                       (value('DIRECTOR_OWNER_CONCURRENCY'),account['id'])):
        raise RuntimeError('Director orphan projection underflow')
    return True


def retire_deleted(cur,cid):
    """Remove an idle scheduler projection while finalizing soft deletion."""
    cur.execute('SELECT owner_id,is_deleted FROM conversations WHERE id=%s',(cid,));authority=cur.fetchone()
    if not authority or not authority['is_deleted']:return False
    account=owner(cur,authority['owner_id'],lock=True)
    if not account:raise RuntimeError('Deleted conversation owner projection missing')
    cur.execute('SELECT * FROM director_conversation_queue WHERE conversation_id=%s AND is_deleted=0 FOR UPDATE',(cid,));queue=cur.fetchone()
    if not queue:return False
    if queue['state']!='ready':raise RuntimeError('Deleted conversation still has a running director projection')
    return discard_ready(cur,account,queue)


def recover_expired(cur):
    """Return one expired running projection to ready without scanning turns."""
    cur.execute("SELECT id,owner_id FROM director_conversation_queue FORCE INDEX(idx_director_running_lease) WHERE state='running' AND is_deleted=0 "
                "AND lease_until<=NOW(6) ORDER BY lease_until,id LIMIT 1")
    queue=cur.fetchone()
    if not queue:return False
    account=owner(cur,queue['owner_id'],lock=True,skip_locked=True)
    if not account:return False
    cur.execute("SELECT id FROM director_conversation_queue WHERE id=%s AND state='running' AND is_deleted=0 AND lease_until<=NOW(6) FOR UPDATE",(queue['id'],))
    if not cur.fetchone():return False
    cur.execute("UPDATE director_conversation_queue SET state='ready',lease_token=NULL,lease_until=NULL,mtime=NOW(6) WHERE id=%s AND state='running'",(queue['id'],))
    if not cur.rowcount:return False
    if not cur.execute('UPDATE director_owner_queue SET running_count=running_count-1,ready_count=ready_count+1,'
                'eligible=(running_count<%s AND ready_count>0),mtime=NOW(6) WHERE id=%s AND running_count>=1',
                (value('DIRECTOR_OWNER_CONCURRENCY'),account['id'])):raise RuntimeError('Director owner projection underflow')
    if not cur.execute("UPDATE director_queue_usage SET running_count=running_count-1,mtime=NOW(6) WHERE scope_key='global' AND is_deleted=0 AND running_count>=1"):
        raise RuntimeError('Director global projection underflow')
    return True


def start(cur,account,queue,lease,lease_until):
    cur.execute("SELECT * FROM director_queue_usage WHERE scope_key='global' AND is_deleted=0 FOR UPDATE");usage=cur.fetchone()
    if usage['running_count']>=value('CLUSTER_DIRECTOR_CONCURRENCY'):return False
    cur.execute("UPDATE director_conversation_queue SET state='running',lease_token=%s,lease_until=%s,mtime=NOW(6) WHERE id=%s AND state='ready'",(lease,lease_until,queue['id']))
    if not cur.rowcount:return False
    # MySQL evaluates single-table SET assignments from left to right: eligible
    # must use the already-updated counters, without applying their deltas again.
    if not cur.execute('UPDATE director_owner_queue SET ready_count=ready_count-1,running_count=running_count+1,'
                'eligible=(running_count<%s AND ready_count>0),last_started=NOW(),mtime=NOW() WHERE id=%s AND ready_count>=1',
                (value('DIRECTOR_OWNER_CONCURRENCY'),account['id'])):raise RuntimeError('Director ready projection underflow')
    cur.execute("UPDATE director_queue_usage SET running_count=running_count+1,mtime=NOW(6) WHERE id=%s",(usage['id'],))
    return True


def advance(cur,cid,owner_id,finished_turn):
    account=owner(cur,owner_id,lock=True)
    cur.execute('SELECT * FROM director_conversation_queue WHERE conversation_id=%s AND is_deleted=0 FOR UPDATE',(cid,));queue=cur.fetchone()
    if not queue:return
    cur.execute("SELECT id,sequence_id,source,created_at FROM turns WHERE conversation_id=%s AND status='queued' AND is_deleted=0 ORDER BY sequence_id LIMIT 1 FOR UPDATE",(cid,));next_turn=cur.fetchone()
    was_running=queue['state']=='running';was_ready=queue['state']=='ready';ready_delta=(1 if next_turn else 0)-int(was_ready)
    if next_turn:
        cur.execute("UPDATE director_conversation_queue SET head_turn_id=%s,head_sequence_id=%s,state='ready',lease_token=NULL,lease_until=NULL,deadline=%s,mtime=NOW(6) WHERE id=%s",
                    (next_turn['id'],next_turn['sequence_id'],deadline(cur,next_turn),queue['id']))
    else:cur.execute('UPDATE director_conversation_queue SET is_deleted=1,lease_token=NULL,lease_until=NULL,mtime=NOW(6) WHERE id=%s',(queue['id'],))
    if not cur.execute('UPDATE director_owner_queue SET running_count=running_count-%s,ready_count=ready_count+%s,'
                'eligible=(running_count<%s AND ready_count>0),mtime=NOW(6) WHERE id=%s AND running_count>=%s AND ready_count+%s>=0',
                (int(was_running),ready_delta,value('DIRECTOR_OWNER_CONCURRENCY'),account['id'],int(was_running),ready_delta)):
        raise RuntimeError('Director owner projection underflow')
    if was_running and not cur.execute("UPDATE director_queue_usage SET running_count=running_count-1,mtime=NOW(6) WHERE scope_key='global' AND is_deleted=0 AND running_count>=1"):
        raise RuntimeError('Director global projection underflow')


def queued_cancel(cur,cid,owner_id,tid):
    owner(cur,owner_id,lock=True)
    cur.execute("SELECT head_turn_id FROM director_conversation_queue WHERE conversation_id=%s AND state='ready' AND is_deleted=0 FOR UPDATE",(cid,));row=cur.fetchone()
    if row and row['head_turn_id']==tid:advance(cur,cid,owner_id,tid)

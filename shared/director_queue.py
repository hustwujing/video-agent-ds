"""Durable account-fair, per-conversation FIFO director scheduler projections."""
from datetime import datetime, timedelta, timezone

from .runtime_config import value

EXTERNAL = {'user', 'studio', 'copy', 'approval', 'interaction'}
MAX_ORPHAN_REPAIRS_PER_CLAIM = 8


def deadline(cur, turn):
    if turn['source'] not in EXTERNAL:
        return None
    created = turn.get('created_at')
    if created is None and turn.get('queued_at') is not None:
        created = datetime.fromtimestamp(float(turn['queued_at']) / 1000, timezone.utc).replace(tzinfo=None)
    if created is None:
        cur.execute('SELECT created_at FROM turns WHERE id=%s AND is_deleted=0', (turn['id'],))
        created = cur.fetchone()['created_at']
    return created + timedelta(seconds=value('QUEUE_MAX_WAIT_SECONDS'))


def owner(cur, owner_id, *, lock=False, skip_locked=False):
    if not skip_locked:
        cur.execute('INSERT IGNORE INTO director_owner_queue(owner_id) VALUES(%s)', (owner_id,))
    suffix = ' FOR UPDATE' + (' SKIP LOCKED' if skip_locked else '') if lock else ''
    cur.execute('SELECT * FROM director_owner_queue WHERE owner_id=%s AND is_deleted=0' + suffix, (owner_id,))
    return cur.fetchone()


def _owner_delta(cur, account_id, *, ready=0, running=0, priority=0, started=False):
    # Single-table SET is evaluated left-to-right: flags use updated counters.
    statement = ('UPDATE director_owner_queue SET ready_count=ready_count+%s,'
                 'priority_ready_count=priority_ready_count+%s,running_count=running_count+%s,'
                 'eligible=(running_count<%s AND ready_count>0),'
                 'priority_eligible=(running_count<%s AND priority_ready_count>0),'
                 'normal_eligible=(running_count<%s AND ready_count>priority_ready_count),'
                 'mtime=NOW(6)' + (',last_started=NOW(6)' if started else '') +
                 ' WHERE id=%s AND running_count+%s>=0 AND ready_count+%s>=0 '
                 'AND priority_ready_count+%s>=0 AND priority_ready_count+%s<=ready_count+%s')
    maximum = value('DIRECTOR_OWNER_CONCURRENCY')
    cur.execute(statement, (ready, priority, running, maximum, maximum, maximum,
                            account_id, running, ready, priority, priority, ready))
    if not cur.rowcount:
        raise RuntimeError('Director owner projection underflow or class drift')


def _priority(cur, cid):
    cur.execute("SELECT id FROM turns FORCE INDEX(ix_turn_priority) WHERE conversation_id=%s "
                "AND is_deleted=0 AND queue_class=1 AND status IN ('queued','running') LIMIT 1", (cid,))
    return cur.fetchone() is not None


def enqueue(cur, cid, owner_id, turn):
    account = owner(cur, owner_id, lock=True)
    cur.execute('SELECT id,is_deleted,state,is_priority FROM director_conversation_queue '
                'WHERE conversation_id=%s FOR UPDATE', (cid,))
    existing = cur.fetchone()
    high = int(turn.get('queue_class', 0) == 1)
    if existing and not existing['is_deleted']:
        if high and not existing['is_priority']:
            cur.execute('UPDATE director_conversation_queue SET is_priority=1,mtime=NOW(6) WHERE id=%s', (existing['id'],))
            if existing['state'] == 'ready':
                _owner_delta(cur, account['id'], priority=1)
        return False
    until_at = deadline(cur, turn)
    if existing:
        cur.execute("UPDATE director_conversation_queue SET owner_id=%s,head_turn_id=%s,head_sequence_id=%s,"
                    "state='ready',is_priority=%s,deadline=%s,lease_token=NULL,lease_until=NULL,is_deleted=0,mtime=NOW(6) WHERE id=%s",
                    (owner_id, turn['id'], turn['sequence_id'], high, until_at, existing['id']))
    else:
        cur.execute('INSERT INTO director_conversation_queue(conversation_id,owner_id,head_turn_id,head_sequence_id,is_priority,deadline) '
                    'VALUES(%s,%s,%s,%s,%s,%s)', (cid, owner_id, turn['id'], turn['sequence_id'], high, until_at))
    _owner_delta(cur, account['id'], ready=1, priority=high)
    return True


def poll(cur):
    # Project a non-covering column so tiny visible sets with retained MVCC
    # history use index ranges rather than a covering full-index scan.
    # Advisory only: every hit is re-read by the original locking paths.
    # Deadlines must wake even when all owner execution slots are occupied.
    cur.execute("(SELECT 'lease' AS reason,owner_id FROM director_conversation_queue FORCE INDEX(idx_director_running_lease) "
                "WHERE state='running' AND is_deleted=0 AND lease_until<=NOW(6) ORDER BY lease_until,id LIMIT 1) UNION ALL "
                "(SELECT 'deadline' AS reason,owner_id FROM director_conversation_queue FORCE INDEX(idx_director_ready_deadline) "
                "WHERE state='ready' AND is_deleted=0 AND deadline<=NOW(6) ORDER BY deadline,id LIMIT 1) UNION ALL "
                "(SELECT 'ready' AS reason,owner_id FROM director_owner_queue FORCE INDEX(idx_director_normal_owner) "
                "WHERE normal_eligible=1 AND is_deleted=0 ORDER BY last_started,id LIMIT 1) UNION ALL "
                "(SELECT 'ready' AS reason,owner_id FROM director_owner_queue FORCE INDEX(idx_director_priority_owner) "
                "WHERE priority_eligible=1 AND is_deleted=0 ORDER BY last_started,id LIMIT 1)")
    return {row['reason'] for row in cur.fetchall()}


def select_ready(cur, *, priority_first=False):
    # Expiration/cleanup must advance even when the preferred lane is busy.
    cur.execute("SELECT id,owner_id FROM director_conversation_queue FORCE INDEX(idx_director_ready_deadline) "
                "WHERE state='ready' AND is_deleted=0 AND deadline IS NOT NULL AND deadline<=NOW(6) ORDER BY deadline,id LIMIT 1")
    expired = cur.fetchone()
    if expired:
        account = owner(cur, expired['owner_id'], lock=True, skip_locked=True)
        if account:
            cur.execute("SELECT * FROM director_conversation_queue WHERE id=%s AND state='ready' "
                        "AND is_deleted=0 AND deadline<=NOW(6) FOR UPDATE", (expired['id'],))
            locked = cur.fetchone()
            if locked:
                return account, locked
    for high in (bool(priority_first), not bool(priority_first)):
        flag, index = (('priority_eligible', 'idx_director_priority_owner') if high else
                       ('normal_eligible', 'idx_director_normal_owner'))
        cur.execute('SELECT * FROM director_owner_queue FORCE INDEX(' + index + ') WHERE ' + flag + '=1 '
                    'AND running_count<%s AND is_deleted=0 ORDER BY last_started,id LIMIT 1 FOR UPDATE SKIP LOCKED',
                    (value('DIRECTOR_OWNER_CONCURRENCY'),))
        account = cur.fetchone()
        if not account:
            continue
        cur.execute("SELECT * FROM director_conversation_queue FORCE INDEX(idx_director_priority_head) "
                    "WHERE owner_id=%s AND state='ready' AND is_deleted=0 AND is_priority=%s "
                    "ORDER BY head_sequence_id,id LIMIT 1 FOR UPDATE SKIP LOCKED", (account['owner_id'], int(high)))
        queue = cur.fetchone()
        if queue:
            return account, queue
        # SKIP LOCKED is contention, not evidence that a projection is deleted.
        # Never reset counts because another transaction owns the queue row.
    return None, None


def discard_ready(cur, account, queue):
    if queue['state'] != 'ready' or queue['owner_id'] != account['owner_id']:
        raise RuntimeError('Invalid director orphan projection')
    cur.execute("UPDATE director_conversation_queue SET is_deleted=1,lease_token=NULL,lease_until=NULL,mtime=NOW(6) "
                "WHERE id=%s AND state='ready' AND is_deleted=0", (queue['id'],))
    if not cur.rowcount:
        return False
    _owner_delta(cur, account['id'], ready=-1, priority=-int(queue['is_priority']))
    return True


def retire_deleted(cur, cid):
    cur.execute('SELECT owner_id,is_deleted FROM conversations WHERE id=%s', (cid,))
    authority = cur.fetchone()
    if not authority or not authority['is_deleted']:
        return False
    account = owner(cur, authority['owner_id'], lock=True)
    cur.execute('SELECT * FROM director_conversation_queue WHERE conversation_id=%s AND is_deleted=0 FOR UPDATE', (cid,))
    queue = cur.fetchone()
    if not queue:
        return False
    if queue['state'] != 'ready':
        raise RuntimeError('Deleted conversation still has a running director projection')
    return discard_ready(cur, account, queue)


def recover_expired(cur):
    cur.execute("SELECT id,owner_id FROM director_conversation_queue FORCE INDEX(idx_director_running_lease) "
                "WHERE state='running' AND is_deleted=0 AND lease_until<=NOW(6) ORDER BY lease_until,id LIMIT 1")
    queue = cur.fetchone()
    if not queue:
        return False
    account = owner(cur, queue['owner_id'], lock=True, skip_locked=True)
    if not account:
        return False
    cur.execute("SELECT * FROM director_conversation_queue WHERE id=%s AND state='running' "
                "AND is_deleted=0 AND lease_until<=NOW(6) FOR UPDATE", (queue['id'],))
    current = cur.fetchone()
    if not current:
        return False
    cur.execute("UPDATE director_conversation_queue SET state='ready',lease_token=NULL,lease_until=NULL,mtime=NOW(6) WHERE id=%s", (queue['id'],))
    _owner_delta(cur, account['id'], ready=1, running=-1, priority=int(current['is_priority']))
    if not cur.execute("UPDATE director_queue_usage SET running_count=running_count-1,mtime=NOW(6) "
                       "WHERE scope_key=%s AND is_deleted=0 AND running_count>=1", (current['run_bucket'],)):
        raise RuntimeError('Director global projection underflow')
    return True


def start(cur, account, queue, lease, lease_until):
    from .quota_buckets import choose
    bucket = choose(cur, None, queue['owner_id'], value('CLUSTER_DIRECTOR_CONCURRENCY'))
    if bucket is None:
        return False
    cur.execute("UPDATE director_conversation_queue SET state='running',run_bucket=%s,lease_token=%s,lease_until=%s,mtime=NOW(6) "
                "WHERE id=%s AND state='ready'", (bucket, lease, lease_until, queue['id']))
    if not cur.rowcount:
        return False
    _owner_delta(cur, account['id'], ready=-1, running=1, priority=-int(queue['is_priority']), started=True)
    cur.execute('UPDATE director_queue_usage SET running_count=running_count+1,mtime=NOW(6) WHERE scope_key=%s AND is_deleted=0', (bucket,))
    return True


def advance(cur, cid, owner_id, finished_turn):
    account = owner(cur, owner_id, lock=True)
    cur.execute('SELECT * FROM director_conversation_queue WHERE conversation_id=%s AND is_deleted=0 FOR UPDATE', (cid,))
    queue = cur.fetchone()
    if not queue:
        return
    cur.execute("SELECT id,sequence_id,source,created_at FROM turns FORCE INDEX(ix_turn_active) WHERE conversation_id=%s "
                "AND status='queued' AND is_deleted=0 ORDER BY sequence_id LIMIT 1 FOR UPDATE", (cid,))
    next_turn = cur.fetchone()
    was_running, was_ready = queue['state'] == 'running', queue['state'] == 'ready'
    high = _priority(cur, cid) if next_turn else False
    if next_turn:
        cur.execute("UPDATE director_conversation_queue SET head_turn_id=%s,head_sequence_id=%s,state='ready',is_priority=%s,"
                    "lease_token=NULL,lease_until=NULL,deadline=%s,mtime=NOW(6) WHERE id=%s",
                    (next_turn['id'], next_turn['sequence_id'], int(high), deadline(cur, next_turn), queue['id']))
    else:
        cur.execute('UPDATE director_conversation_queue SET is_deleted=1,lease_token=NULL,lease_until=NULL,mtime=NOW(6) WHERE id=%s', (queue['id'],))
    _owner_delta(cur, account['id'], ready=int(bool(next_turn))-int(was_ready), running=-int(was_running),
                 priority=int(bool(next_turn) and high)-int(was_ready and queue['is_priority']))
    if was_running and not cur.execute("UPDATE director_queue_usage SET running_count=running_count-1,mtime=NOW(6) "
                                      "WHERE scope_key=%s AND is_deleted=0 AND running_count>=1", (queue['run_bucket'],)):
        raise RuntimeError('Director global projection underflow')


def queued_cancel(cur, cid, owner_id, tid):
    queued_cancel_many(cur, cid, owner_id, {tid})


def queued_cancel_many(cur, cid, owner_id, ids):
    account = owner(cur, owner_id, lock=True)
    cur.execute('SELECT * FROM director_conversation_queue WHERE conversation_id=%s AND is_deleted=0 FOR UPDATE', (cid,))
    row = cur.fetchone()
    if not row:
        return
    if row['state'] == 'ready' and row['head_turn_id'] in ids:
        advance(cur, cid, owner_id, row['head_turn_id'])
    else:
        high = _priority(cur, cid)
        if high != bool(row['is_priority']):
            cur.execute('UPDATE director_conversation_queue SET is_priority=%s,mtime=NOW(6) WHERE id=%s', (int(high), row['id']))
            if row['state'] == 'ready':
                _owner_delta(cur, account['id'], priority=int(high)-int(row['is_priority']))

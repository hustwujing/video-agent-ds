"""Durable, lease-fenced reservations for the owning native session's inbox."""
from . import db, turns, workflow
from .errors import Failure
from .runtime_config import value


def pending(tid):
    return 'pending:' + tid


def reserve(conversation, parent):
    cid, lease = conversation['id'], conversation['lease']
    with db.tx() as cur:
        turns.assert_running(cur, cid, parent['id'], lease)
        control = turns.control_state(cur, cid, parent['id'])
        if not control or control['cancel_requested']:
            return None
        cur.execute("SELECT id,source,payload,trace_id,sequence_id,root_turn_id,root_queued_at,origin_turn_id,"
                    "created_at<NOW(6)-INTERVAL %s SECOND AS expired,"
                    "UNIX_TIMESTAMP(created_at)*1000 AS queued_at,UNIX_TIMESTAMP(NOW(6))*1000 AS processing_started_at,"
                    "TIMESTAMPDIFF(MICROSECOND,created_at,NOW(6))/1000 AS queue_wait_ms "
                    "FROM turns FORCE INDEX(ix_turn_active) WHERE conversation_id=%s AND status='queued' AND is_deleted=0 "
                    "AND (source='user' OR (source='interaction' AND JSON_CONTAINS_PATH(payload,'one','$.question_group') "
                    "AND payload->>'$.action' IN ('select','custom','decline','confirm'))) ORDER BY sequence_id LIMIT 1 FOR UPDATE",
                    (value('QUEUE_MAX_WAIT_SECONDS'), cid))
        child = cur.fetchone()
        if child is None:
            return None
        child.update({key: max(0, int(child[key])) for key in
                      ('queued_at', 'processing_started_at', 'queue_wait_ms')})
        if child['expired']:
            from . import director_queue, materials
            cur.execute("UPDATE turns SET status='failed' WHERE id=%s AND status='queued' AND is_deleted=0", (child['id'],))
            materials.release(cur, 'turn', child['id'])
            failure = Failure('queue_wait_timeout', '任务排队超时，尚未开始处理', 'admission', '需要时重新提交', True)
            db.event(cur, cid, 'turn.failed', {'text': failure.message, 'error': failure.public(child['id']),
                     'queue_wait_ms': child['queue_wait_ms'], 'processing_started_at': None, 'processing_elapsed_ms': 0,
                     **workflow.stored(cur, cid, child['id'], child)}, child['id'])
            director_queue.queued_cancel(cur, cid, conversation['owner_id'], child['id'])
            return child
        cur.execute("UPDATE turns SET status='running',native_message_id=%s,origin_turn_id=%s "
                    "WHERE id=%s AND status='queued' AND is_deleted=0",
                    (pending(child['id']), parent['id'], child['id']))
        child['previous_origin'] = child['origin_turn_id']
        child['origin_turn_id'] = parent['id']
        return child


def acknowledge(conversation, parent, child):
    with db.tx() as cur:
        turns.assert_running(cur, conversation['id'], parent['id'], conversation['lease'])
        cur.execute("UPDATE turns SET native_message_id=%s WHERE id=%s AND conversation_id=%s "
                    "AND origin_turn_id=%s AND native_message_id=%s AND status='running' AND is_deleted=0",
                    (child['id'], child['id'], conversation['id'], parent['id'], pending(child['id'])))
        if cur.rowcount:
            db.event(cur, conversation['id'], 'turn.started', {
                'source': child['source'], 'delivery': 'append', 'origin_turn_id': parent['id'],
                **{key: child.get(key) for key in ('queued_at', 'processing_started_at', 'queue_wait_ms',
                                                  'root_turn_id', 'root_queued_at')},
                'at': child['processing_started_at'],
            }, child['id'])


def reject_closed(conversation, parent, child):
    """Only a definite native rejection before acceptance can release this claim."""
    with db.tx() as cur:
        turns.assert_running(cur, conversation['id'], parent['id'], conversation['lease'])
        cur.execute("UPDATE turns SET status='queued',native_message_id=NULL,origin_turn_id=%s "
                    "WHERE id=%s AND conversation_id=%s AND origin_turn_id=%s AND native_message_id=%s "
                    "AND status='running' AND cancel_requested IS NULL AND is_deleted=0",
                    (child.get('previous_origin'), child['id'], conversation['id'], parent['id'], pending(child['id'])))


def finish_attached(cur, cid, parent_id, status, failure=None):
    """Caller holds the parent conversation fence and commits its whole lifecycle."""
    limit = value('QUEUE_OWNER_LIMIT')
    cur.execute("SELECT id,native_message_id,origin_turn_id,root_turn_id,root_queued_at,cancel_requested,"
                "UNIX_TIMESTAMP(NOW(6))*1000 AS ended_at "
                "FROM turns FORCE INDEX(ix_turn_active) WHERE conversation_id=%s AND source IN ('user','interaction') "
                "AND status='running' AND is_deleted=0 ORDER BY sequence_id LIMIT %s FOR UPDATE", (cid, limit + 1))
    rows = cur.fetchall()
    if len(rows) > limit + int(any(row['id'] == parent_id for row in rows)):
        raise RuntimeError('Director inbox exceeds admitted input bound')
    rows = [row for row in rows if row['id'] != parent_id]
    if not rows:
        return
    ids = [row['id'] for row in rows]
    cur.execute("SELECT turn_id,payload FROM conversation_events FORCE INDEX(ix_event_turn_kind) "
                "WHERE conversation_id=%s AND turn_id IN (" + ','.join(['%s'] * len(ids)) + ") "
                "AND is_deleted=0 AND kind='turn.started' LIMIT %s", (cid, *ids, limit + 1))
    starts = cur.fetchall()
    timing = {row['turn_id']: db.decode(row['payload']) for row in starts}
    if len(starts) != len(timing):
        raise RuntimeError('Director input has duplicate start receipts')
    unknown = Failure('director_append_unknown', '追加消息的处理结果尚未确认', 'recovery',
                      '请先核对当前任务结果，不要重复提交付费任务', False, 'unknown')
    from .materials import release_turns
    updates = {}
    events = []
    for row in rows:
        if row['origin_turn_id'] != parent_id or not row['native_message_id']:
            raise RuntimeError('Running input is not attached to the current director lease')
        child_status = 'cancelled' if status == 'cancelled' or row['cancel_requested'] else status
        child_failure = failure
        if child_status == 'completed' and row['native_message_id'] != row['id']:
            child_status = 'interrupted'
            child_failure = {'text': unknown.message, 'error': unknown.public(row['id'])}
        updates.setdefault(child_status, []).append(row['id'])
        payload = turns.stopped() if child_status == 'cancelled' else child_failure or {}
        clock = timing.get(row['id'], {})
        metrics = {key: clock.get(key) for key in ('queue_wait_ms', 'processing_started_at')}
        metrics['processing_elapsed_ms'] = workflow.processing_elapsed(clock, int(row['ended_at']))
        events.append(('turn.failed' if child_status == 'interrupted' else 'turn.' + child_status,
                 {**payload, **metrics, 'delivery': 'append', 'origin_turn_id': parent_id,
                  **workflow.stored(cur, cid, row['id'], row)}, row['id']))
    for target, batch in updates.items():
        cur.execute("UPDATE turns SET status=%s WHERE conversation_id=%s AND status='running' "
                    "AND is_deleted=0 AND id IN ("+','.join(['%s']*len(batch))+")", (target,cid,*batch))
        if cur.rowcount != len(batch):
            raise db.LeaseLost()
    release_turns(cur,cid,ids)
    turns.terminal_events(cur,cid,turns.terminal_owner(cur,cid),events)


def renew_activity(cur, cid, parent_id, owner_id, version):
    """One indexed batch per successful parent heartbeat; no read-time refresh."""
    from .priority_cache import stage_activity
    limit = value('QUEUE_OWNER_LIMIT')
    cur.execute("SELECT id,origin_turn_id,native_message_id FROM turns FORCE INDEX(ix_turn_active) "
                "WHERE conversation_id=%s AND source IN ('user','interaction') AND status='running' AND is_deleted=0 "
                "ORDER BY sequence_id LIMIT %s", (cid, limit + 1))
    rows = cur.fetchall()
    if len(rows) > limit:
        raise RuntimeError('Director inbox exceeds admitted input bound')
    for row in rows:
        if row['id'] != parent_id and row['origin_turn_id'] != parent_id:
            raise RuntimeError('Running input is not attached to the current director lease')
        if row['id'] != parent_id and row['native_message_id'] == row['id']:
            stage_activity(cur, cid, owner_id, version, True, 'director:' + row['id'])

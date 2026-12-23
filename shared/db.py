from contextlib import contextmanager
import hashlib
import json
import os
import time
import uuid
from threading import Lock

import pymysql

from .runtime_config import value
from .error_diagnostics import best_effort, infrastructure_warning

from .settings import setting
from . import telemetry as obs, turn_ready, media_ready, admission, event_wakeup


def ident():
    return uuid.uuid4().hex


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def decode(value):
    return json.loads(value) if isinstance(value, (bytes, str)) else value


def fingerprint(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


_api_budget = None


class BudgetConnection(pymysql.connections.Connection):
    def close(self):
        try:
            super().close()
        finally:
            self._release_budget()


def connect(*, autocommit=False):
    global _api_budget
    release = lambda: None
    if os.getenv('XIAOBAI_SERVICE') == 'api':
        from .sql_budget import Budget
        # Initialization is serialized; connection callers may run on several threads.
        with _budget_lock:
            if _api_budget is None: _api_budget = Budget()
        release = _api_budget.acquire()
    from .maintenance import connection_guard
    try:unlock = connection_guard()
    except BaseException:
        release();raise
    released = False
    def release_all():
        nonlocal released
        if not released:
            released = True
            try:unlock()
            finally:release()
    try:
        connection = BudgetConnection.__new__(BudgetConnection)
        connection._release_budget = release_all
        BudgetConnection.__init__(connection,
            host=os.getenv("XIAOBAI_DB_HOST", "127.0.0.1"),
            port=int(os.getenv("XIAOBAI_DB_PORT", "13307")),
            user=setting("XIAOBAI_DB_USER"), password=setting("XIAOBAI_DB_PASSWORD"),
            database=os.getenv("XIAOBAI_DB_NAME", "xiaobai_ds"),
            charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor,
            autocommit=autocommit, connect_timeout=value("DB_CONNECT_TIMEOUT"),
            read_timeout=value("DB_READ_TIMEOUT"), write_timeout=value("DB_WRITE_TIMEOUT"),
            init_command="SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED",
        )
        from .maintenance import reject_if_blocked
        try:
            reject_if_blocked(connection)
            if not autocommit:connection.rollback()  # End the guard read before callers choose isolation.
        except BaseException:
            best_effort('guard_connection_close',connection.close)
            raise
        return connection
    except BaseException:
        release_all()
        raise


_budget_lock = Lock()


@contextmanager
def tx():
    ready_turns = set()
    ready_media = set()
    changed_conversations = set()
    priority_users = {}
    priority_activity = {}
    committed = False
    primary = None
    try:
        with connect() as connection:
            try:
                with connection.cursor() as cursor:
                    cursor.ready_turns = ready_turns
                    cursor.ready_media = ready_media
                    cursor.changed_conversations = changed_conversations
                    cursor.priority_users = priority_users
                    cursor.priority_activity = priority_activity
                    cursor.priority_cleanup = set()
                    try:
                        yield cursor
                    except BaseException as error:
                        primary = error
                        raise
                connection.commit()
                committed = True
            except BaseException as error:
                if primary is None:
                    primary = error
                elif primary is not error:
                    infrastructure_warning('sql_cursor_close',error)
                best_effort('sql_rollback',connection.rollback)
                raise primary
    except Exception as error:
        if committed:
            infrastructure_warning('sql_close_after_commit',error)
        elif primary is not None and primary is not error:
            infrastructure_warning('sql_connection_close',error)
        else:
            raise
    if not committed:
        # Raise outside the cleanup handler to retain the original cause.
        if primary is not None:
            raise primary
        raise RuntimeError('Transaction ended without commit')
    from .priority_cache import publish as publish_priority
    best_effort('priority_publish',publish_priority,priority_users,priority_activity)
    best_effort('turn_publish',turn_ready.publish,ready_turns)
    best_effort('media_publish',media_ready.publish,ready_media)
    best_effort('event_publish',event_wakeup.publish,changed_conversations)


def wake_after_commit(cur, turn_id):
    cur.ready_turns.add(turn_id)


def wake_media_after_commit(cur, job_id):
    cur.ready_media.add(job_id)


def event(cur, conversation, kind, payload, turn_id=None, *, turn_source=None):
    if kind in ('job.progress', 'job.completed', 'job.failed', 'job.cancelled', 'turn.queued'):
        from .generation_public import event as public_event
        payload = public_event(kind, payload)
    # turn_source is trusted server metadata, not a field from the event payload.
    # The director supplies its already fenced turn; other callers resolve it.
    media_result = kind in {'job.completed','job.failed','job.cancelled'}
    if kind=='assistant.message' and turn_id:
        if turn_source is None:
            cur.execute('SELECT source FROM turns WHERE id=%s AND conversation_id=%s AND is_deleted=0',(turn_id,conversation))
            origin=cur.fetchone();turn_source=origin['source'] if origin else None
        media_result = turn_source=='media'
    cur.changed_conversations.add(conversation)
    cur.execute("SELECT next_seq,owner_id,UNIX_TIMESTAMP(NOW(6))*1000 AS event_at FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE", (conversation,))
    row=cur.fetchone();seq=row['next_seq']
    payload={"at":int(row.get('event_at') or time.time()*1000),**{key:obs.context.get()[key] for key in ("root_turn_id","root_queued_at") if obs.context.get().get(key) is not None},**payload}
    if media_result:
        cur.execute('UPDATE conversations SET next_seq=next_seq+1,latest_media_seq=%s WHERE id=%s AND is_deleted=0',(seq,conversation))
    else:
        cur.execute("UPDATE conversations SET next_seq=next_seq+1 WHERE id=%s AND is_deleted=0", (conversation,))
    ref_type=ref_id=None
    if kind.startswith('job.') and isinstance(payload.get('job_id'),str):ref_type,ref_id='job',payload['job_id']
    elif kind.startswith('approval.') and isinstance(payload.get('id'),str):ref_type,ref_id='approval',payload['id']
    elif kind.startswith('interaction.') and isinstance(payload.get('id'),str):ref_type,ref_id='interaction',payload['id']
    cur.execute(
        "INSERT INTO conversation_events(conversation_id,seq,turn_id,kind,ref_type,ref_id,payload) VALUES (%s,%s,%s,%s,%s,%s,%s)",
        (conversation, seq, turn_id, kind, ref_type, ref_id, encode(payload)),
    )
    if kind in {'turn.started','turn.completed','turn.failed','turn.cancelled',
                'job.started','job.completed','job.failed','job.cancelled','job.cleanup.completed'} and row.get('owner_id'):
        from .priority_cache import stage_event
        stage_event(cur, conversation, row['owner_id'], seq, kind, turn_id, payload)
    return seq


def approval_invalidated_events(cur, conversation, approval_ids):
    """Append one bounded invalidation batch under the caller's conversation lock.

    Retain an event per approval, but reserve the contiguous sequence range once.
    These events neither advance media activity nor change priority projections.
    """
    if not isinstance(approval_ids, (list, tuple)) or len(approval_ids) > value('APPROVAL_ACTIVE_LIMIT'):
        raise ValueError('Approval invalidation event batch exceeds configured bound')
    if any(not isinstance(ident, str) or len(ident) != 32 or
           any(character not in '0123456789abcdef' for character in ident) for ident in approval_ids):
        raise ValueError('Approval invalidation events require exact approval identities')
    if len(set(approval_ids)) != len(approval_ids):
        raise ValueError('Approval invalidation event batch contains duplicate identities')
    if not approval_ids:
        return []
    return _append_card_events(cur, conversation, 'approval', None, [
        ('approval.invalidated', {'id': identifier, 'status': 'invalidated'}) for identifier in approval_ids])


def _append_card_events(cur, conversation, ref_type, turn_id, events):
    """Only for bounded card batches that don't update priority or media projections."""
    cur.execute('SELECT next_seq,UNIX_TIMESTAMP(NOW(6))*1000 AS event_at FROM conversations '
                'WHERE id=%s AND is_deleted=0 FOR UPDATE', (conversation,))
    row = cur.fetchone()
    if row is None:
        raise LeaseLost()
    start = row['next_seq']
    context = obs.context.get()
    common = {'at': int(row['event_at']), **{key: context[key] for key in
              ('root_turn_id', 'root_queued_at') if context.get(key) is not None}}
    rows = [(conversation, start + offset, turn_id, kind, ref_type, payload['id'], encode({**common, **payload}))
            for offset, (kind, payload) in enumerate(events)]
    cur.execute('UPDATE conversations SET next_seq=next_seq+%s WHERE id=%s AND is_deleted=0',
                (len(rows), conversation))
    cur.executemany('INSERT INTO conversation_events(conversation_id,seq,turn_id,kind,ref_type,ref_id,payload) '
                    'VALUES (%s,%s,%s,%s,%s,%s,%s)', rows)
    cur.changed_conversations.add(conversation)
    return list(range(start, start + len(rows)))


def enqueue(cur, conversation_id, dedupe_key, source, payload, trace_id=None, *, queue_class=None, priority_reason="normal"):
    if queue_class is not None and queue_class not in (0,1):
        raise ValueError("Invalid server queue class")
    external = source in {"user", "studio", "copy", "approval", "interaction"}
    if external:
        cur.execute("SELECT id,source,payload FROM turns WHERE conversation_id=%s AND dedupe_key=%s AND is_deleted=0",
                    (conversation_id, dedupe_key))
        existing = cur.fetchone()
        if existing:
            if (existing["source"], decode(existing["payload"])) != (source, payload):
                raise ValueError("Input idempotency key already used")
            return existing["id"]
    # All turn creation eventually appends an event. Lock the conversation at
    # the boundary so no caller can accidentally establish child ->
    # conversation order against cancellation/result paths.
    cur.execute("SELECT owner_id,active_run FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE", (conversation_id,))
    conversation = cur.fetchone()
    if not conversation:
        raise ValueError("对话不存在")
    owner_id = conversation["owner_id"]
    if queue_class is None:
        from .priority_cache import queued_class
        queue_class, priority_reason = queued_class(conversation_id, owner_id)
    bucket = admission.check(cur, "dialogue", owner_id) if external else "#00"
    turn_id = ident()
    from . import workflow
    parent=workflow.origin(cur,conversation_id,source,payload)
    context=workflow.link(cur,conversation_id,parent) if parent else {'root_turn_id':turn_id,'root_queued_at':None}
    changed = cur.execute(
        "INSERT INTO turns (admission_bucket,id,conversation_id,owner_id,dedupe_key,source,payload,trace_id,origin_turn_id,root_turn_id,root_queued_at,queue_class,priority_reason) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
        "ON DUPLICATE KEY UPDATE id=id",
        (bucket, turn_id, conversation_id, owner_id, dedupe_key, source, encode(payload), trace_id or obs.trace_id() or ident(),parent,context['root_turn_id'],context.get('root_queued_at'),queue_class,priority_reason),
    )
    cur.execute("SELECT id,source,payload,sequence_id,queue_class,UNIX_TIMESTAMP(created_at)*1000 AS queued_at FROM turns WHERE conversation_id=%s AND dedupe_key=%s AND is_deleted=0",(conversation_id,dedupe_key))
    turn=cur.fetchone()
    if (turn['source'],decode(turn['payload']))!=(source,payload):raise ValueError('Input idempotency key already used')
    if changed:
        if source=='user':
            from .design_reviews import user_input
            user_input(cur,conversation_id,conversation['active_run'],turn_id,payload.get('text'))
        from .materials import inherit
        if source=='media' and payload.get('job_id'):inherit(cur,'media',payload['job_id'],'turn',turn_id,conversation_id)
        if source=='approval' and payload.get('id'):inherit(cur,'approval',payload['id'],'turn',turn_id,conversation_id)
        if source=='interaction' and payload.get('id'):inherit(cur,'interaction',payload['id'],'turn',turn_id,conversation_id)
        queued_at=int(turn['queued_at']) if turn.get('queued_at') is not None else int(time.time()*1000)
        if context.get('root_queued_at') is None:
            context['root_queued_at']=queued_at
            cur.execute('UPDATE turns SET root_queued_at=%s WHERE id=%s AND is_deleted=0',(queued_at,turn_id))
        public_payload = {key: item for key, item in payload.items()
                          if source != 'media' or key != 'script_diagnostic'}
        queued={'source':source,**public_payload,'queued_at':queued_at,**context,'queue_class':queue_class}
        if parent:queued['origin_turn_id']=parent
        client_message_id=None
        if source in {'user','studio'} and dedupe_key.startswith(source+':'):
            client_message_id=dedupe_key.split(':',1)[1];queued['request_id']=client_message_id
        event(cur,conversation_id,'turn.queued',queued,turn_id)
        from . import director_queue
        director_queue.enqueue(cur,conversation_id,owner_id,turn)
        wake_after_commit(cur,turn_id)
        obs.event('turn.enqueued',conversation_id=conversation_id,turn_id=turn_id,source=source,queued_at=queued_at,
                  origin_turn_id=parent,client_message_id=client_message_id,queue_class=queue_class,priority_reason=priority_reason,**context)
    return turn['id']


class LeaseLost(RuntimeError):
    pass


def fence(cur, conversation, lease):
    cur.execute(
        "SELECT * FROM conversations WHERE id=%s AND lease=%s AND lease_until>NOW(6) AND is_deleted=0 FOR UPDATE",
        (conversation, lease),
    )
    row = cur.fetchone()
    if not row:
        raise LeaseLost()
    return row

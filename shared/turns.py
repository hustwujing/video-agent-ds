from .runtime_config import value
from .db import decode, enqueue, event, fence, ident, tx, wake_after_commit
from .errors import Cancelled, Failure
from . import workflow, telemetry as obs


def stopped():
    return {"text": "回复已停止", "code": "turn_cancelled"}


def cancel(cur, cid, tid):
    cur.execute("SELECT status,cancel_requested FROM turns WHERE id=%s AND conversation_id=%s FOR UPDATE",
                (tid, cid))
    row = cur.fetchone()
    if row is None or row["status"] not in {"queued", "running"}:
        return row["status"] if row else None
    if row["cancel_requested"]:
        return "cancelling"
    if row["status"] == "queued":
        cur.execute("UPDATE turns SET cancel_requested=NOW(6),status='cancelled' WHERE id=%s", (tid,))
        metadata=workflow.timing(cur,'turns',tid);context=workflow.link(cur,cid,tid)
        event(cur,cid,'turn.cancelled',{**stopped(),**context,'queue_wait_ms':metadata.get('queue_wait_ms'),'processing_started_at':None,'processing_elapsed_ms':0},tid)
        obs.event('turn.cancelled',conversation_id=cid,turn_id=tid,queue_wait_ms=metadata.get('queue_wait_ms'),processing_elapsed_ms=0,**context)
        return "cancelled"
    cur.execute("UPDATE turns SET cancel_requested=NOW(6) WHERE id=%s", (tid,))
    cur.execute('UPDATE conversations SET director_cancel_requested=NOW(6) WHERE id=%s AND director_turn_id=%s',(cid,tid))
    context=workflow.link(cur,cid,tid)
    event(cur,cid,'turn.cancel_requested',context,tid)
    obs.event('turn.cancel.requested',conversation_id=cid,turn_id=tid,**context)
    return "cancelling"


def assert_running(cur, cid, tid, lease, *, with_source=False):
    fence(cur, cid, lease)
    fields='cancel_requested,source' if with_source else 'cancel_requested'
    cur.execute('SELECT '+fields+' FROM turns WHERE id=%s AND conversation_id=%s', (tid, cid))
    row = cur.fetchone()
    if row is not None and row["cancel_requested"]:
        raise Cancelled()
    if with_source:return row


def root_turn_id(cur, cid, turn_id):
    seen = set()
    while turn_id and turn_id not in seen:
        seen.add(turn_id)
        cur.execute("SELECT source,payload FROM turns WHERE id=%s AND conversation_id=%s", (turn_id, cid))
        row = cur.fetchone()
        if not row or row["source"] != "media":
            return turn_id
        parent = (decode(row["payload"]) or {}).get("origin_turn_id")
        if not parent:
            return turn_id
        turn_id = parent
    return turn_id


def retire_script_receipts(cur, cid, root):
    cur.execute("SELECT id,payload FROM turns WHERE conversation_id=%s AND source='media' AND status='queued'",
                (cid,))
    for row in cur.fetchall():
        payload = decode(row["payload"]) or {}
        if payload.get("kind") != "edit_script" or payload.get("continue_after"):
            continue
        if root_turn_id(cur, cid, payload.get("origin_turn_id")) != root:
            continue
        cur.execute("UPDATE turns SET status='completed' WHERE id=%s AND status='queued'", (row["id"],))
        if cur.rowcount:
            event(cur, cid, "turn.completed", {}, row["id"])


def wake_next(cur, cid):
    cur.execute("SELECT id FROM turns WHERE conversation_id=%s AND status='queued' ORDER BY sequence_id LIMIT 1", (cid,))
    pending = cur.fetchone()
    if pending:
        wake_after_commit(cur, pending["id"])


def control_state(cur,cid,tid):
    cur.execute('SELECT director_cancel_requested AS cancel_requested,lease,lease_until>NOW(6) AS active '
                'FROM conversations WHERE id=%s AND director_turn_id=%s',(cid,tid))
    return cur.fetchone()


def claim():
    from .runtime_config import allocation
    if allocation("CLUSTER_DIRECTOR_CONCURRENCY", "DSH_WORKER_COUNT") == 0:
        return None
    expired_sql = "(t.status='queued' AND t.source IN ('user','studio','copy','approval') AND t.created_at<NOW(6)-INTERVAL %s SECOND)"
    with tx() as cur:
        cur.execute(
            # GROUP BY prevents derived-table merging. Drive the join from this
            # complete active set, not historical conversations. No early LIMIT:
            # every eligible owner must participate in the fairness ordering.
            "SELECT c.* FROM (SELECT conversation_id,MIN(sequence_id) AS sequence_id "
            "FROM turns FORCE INDEX (ix_turn_queue) WHERE status IN ('queued','running') "
            "GROUP BY conversation_id) pending "
            "STRAIGHT_JOIN turns t ON t.sequence_id=pending.sequence_id "
            "STRAIGHT_JOIN conversations c ON c.id=pending.conversation_id "
            "LEFT JOIN owner_dispatch fair ON fair.owner_id=c.owner_id "
            "WHERE (c.lease_until IS NULL OR c.lease_until<=NOW(6)) AND t.status IN ('queued','running') "
            # The correlated owner value otherwise encourages scanning all of
            # that owner's history. Bound this read by globally live leases.
            "AND ((SELECT COUNT(*) FROM conversations busy FORCE INDEX (ix_conversation_lease_owner) WHERE busy.owner_id=c.owner_id "
            "AND busy.id<>c.id AND busy.lease_until>NOW(6))<%s OR " + expired_sql + ") "
            "ORDER BY " + expired_sql + " DESC,COALESCE(fair.last_started,'1970-01-01'),t.sequence_id LIMIT 1 FOR UPDATE OF c SKIP LOCKED"
            ,(value('DIRECTOR_OWNER_CONCURRENCY'),value('QUEUE_MAX_WAIT_SECONDS'),value('QUEUE_MAX_WAIT_SECONDS'))
        )
        row = cur.fetchone()
        if not row:
            return None
        cid = row["id"]
        cur.execute("SELECT id FROM accounts WHERE id=%s FOR UPDATE", (row["owner_id"],))
        cur.execute("SELECT COUNT(*) AS n FROM conversations FORCE INDEX (ix_conversation_lease_owner) WHERE owner_id=%s AND id<>%s AND lease_until>NOW(6)",
                    (row["owner_id"], cid))
        owner_busy = cur.fetchone()['n']>=value('DIRECTOR_OWNER_CONCURRENCY')
        cur.execute("SELECT * FROM turns WHERE conversation_id=%s AND status IN ('queued','running') "
                    "ORDER BY sequence_id LIMIT 1 FOR UPDATE", (cid,))
        turn = cur.fetchone()
        # Cancellation can remove the last active task after the candidate set
        # was read. Recheck under the existing conversation/account locks.
        if not turn:
            return None
        cur.execute("SELECT created_at < NOW(6)-INTERVAL %s SECOND AS expired FROM turns WHERE id=%s",
                    (value("QUEUE_MAX_WAIT_SECONDS"), turn["id"]))
        expired = cur.fetchone()["expired"]
        if turn["status"] == "queued" and turn["source"] in {"user", "studio", "copy", "approval"} and expired:
            cur.execute("UPDATE turns SET status='failed' WHERE id=%s", (turn["id"],))
            failure=Failure('queue_wait_timeout','任务排队超时，尚未开始处理','admission','需要时重新提交',True)
            metadata=workflow.timing(cur,'turns',turn['id']);context=workflow.link(cur,cid,turn['id'])
            event(cur,cid,'turn.failed',{'text':failure.message,'error':failure.public(turn['id']),'queue_wait_ms':metadata.get('queue_wait_ms'),'processing_started_at':None,'processing_elapsed_ms':0,**context},turn['id'])
            obs.event('turn.queue.expired',conversation_id=cid,turn_id=turn['id'],queue_wait_ms=metadata.get('queue_wait_ms'),**context)
            wake_next(cur, cid)
            return None
        if owner_busy:
            return None
        if turn["status"] == "running":
            state = "cancelled" if turn["cancel_requested"] else "interrupted"
            cur.execute("UPDATE turns SET status=%s WHERE id=%s", (state, turn["id"]))
            interrupted = Failure("turn_interrupted", "处理进程中断", "recovery",
                                  "请重新发送需要处理的消息", False, "unknown")
            event(cur, cid, "turn.cancelled" if state == "cancelled" else "turn.failed",
                  stopped() if state == "cancelled" else {"text": interrupted.message,
                                                          "error": interrupted.public(turn["id"])}, turn["id"])
            cur.execute("UPDATE conversations SET lease=NULL,lease_until=NULL,director_turn_id=NULL,director_cancel_requested=NULL WHERE id=%s", (cid,))
            wake_next(cur, cid)
            return None
        row["lease"] = ident()
        cur.execute("INSERT INTO media_admission(resource) VALUES ('director-running') ON DUPLICATE KEY UPDATE resource=resource")
        cur.execute("SELECT resource FROM media_admission WHERE resource='director-running' FOR UPDATE")
        cur.execute("SELECT COUNT(*) AS n FROM conversations FORCE INDEX (ix_conversation_lease_owner) WHERE lease_until>NOW(6)")
        if cur.fetchone()["n"] >= value("CLUSTER_DIRECTOR_CONCURRENCY"):
            return None
        cur.execute("INSERT INTO owner_dispatch(owner_id,last_started) VALUES (%s,NOW(6)) "
                    "ON DUPLICATE KEY UPDATE last_started=NOW(6)", (row["owner_id"],))
        cur.execute("UPDATE conversations SET lease=%s,lease_until=NOW(6)+INTERVAL %s SECOND,director_turn_id=%s,director_cancel_requested=NULL WHERE id=%s",
                    (row["lease"], value("DSH_LEASE_SECONDS"),turn['id'], cid))
        cur.execute("UPDATE turns SET status='running' WHERE id=%s", (turn["id"],))
        turn.update(workflow.timing(cur,'turns',turn['id']));turn.update(workflow.link(cur,cid,turn['id']))
        event(cur,cid,'turn.started',{'source':turn['source'],**{key:turn.get(key) for key in ('queued_at','processing_started_at','queue_wait_ms','root_turn_id','root_queued_at')},'at':turn['processing_started_at']},turn['id'])
        return row, turn


def finish(conversation, turn, *, checkpoint=None, failure=None):
    cid, lease = conversation["id"], conversation["lease"]
    with tx() as cur:
        fence(cur, cid, lease)
        cur.execute("SELECT cancel_requested,UNIX_TIMESTAMP(NOW(6))*1000 AS ended_at FROM turns WHERE id=%s AND conversation_id=%s FOR UPDATE",
                    (turn["id"], cid))
        ending=cur.fetchone();cancelled=bool(ending["cancel_requested"])
        if checkpoint is not None and not cancelled:
            from .db import encode
            cur.execute("UPDATE conversations SET checkpoint=%s WHERE id=%s", (encode(checkpoint), cid))
        status = "cancelled" if cancelled else "failed" if failure else "completed"
        cur.execute("UPDATE turns SET status=%s WHERE id=%s", (status, turn["id"]))
        cur.execute("UPDATE conversations SET lease=NULL,lease_until=NULL,director_turn_id=NULL,director_cancel_requested=NULL WHERE id=%s", (cid,))
        metrics={key:turn.get(key) for key in ('root_turn_id','root_queued_at','queue_wait_ms','processing_started_at')}
        ended_at=int(ending.get('ended_at') or 0);metrics.update(processing_elapsed_ms=workflow.processing_elapsed(turn,ended_at) if ended_at else None)
        event(cur,cid,'turn.'+status,{**(stopped() if cancelled else failure or {}),**metrics},turn['id'])
        wake_next(cur, cid)
        return status


def input_text(turn, active_task=None):
    value = decode(turn["payload"])
    if turn["source"] == "user":
        text = value["text"]
        if value.get("attachments"):
            from .db import encode
            text += "\n本条消息附带的当前对话素材（使用 asset_id 按需读取）\n" + encode(value["attachments"])
        if active_task:
            text += "\n当前沙箱任务 ID " + active_task + "。只有明确修改此任务时调用 update_sandbox_task。"
        return text
    from .db import encode
    labels = {
        "approval": "用户已在确认卡片中做出选择，请按工具返回的确认状态继续。",
        "media": "后台剪辑或生成任务已结束。根据结果给用户更新，必要时继续工作。",
        "copy": "这是一个由现有对话复制进度而来的新对话，可用 run_get 查看已复制计划。",
    }
    if turn["source"] == "media" and value.get("status") == "cancelled":
        return "用户已取消此媒体任务。说明取消结果和已有产物，等待用户下一次指令。\n" + encode(value)
    return labels[turn["source"]] + "\n" + encode(value)

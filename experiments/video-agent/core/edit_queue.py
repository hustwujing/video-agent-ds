"""MySQL ownership, lifecycle transitions, and replay for editing jobs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from contextlib import contextmanager
from typing import Any

LEASE_SECONDS = 25
ACTIVE = ('staging', 'allocating', 'executing', 'publishing', 'cleanup')
IDENTITY = re.compile(r"[A-Za-z0-9_-]{1,80}")
ROW_FIELDS = (
    "job_id, conversation_id, run_id, phase, outcome, cancelled, lease, lease_until, "
    "allocation_until, execution_until, sandbox_id, payload, result, "
    "CAST(UNIX_TIMESTAMP(ctime)*1000 AS UNSIGNED) AS started_at"
)
PHASE_TEXT = {
    "queued": "等待可用沙箱", "staging": "准备剪辑素材", "allocating": "分配阿里云沙箱",
    "executing": "阿里云沙箱执行剪辑", "publishing": "校验并登记产物", "cleanup": "清理阿里云沙箱",
}
OUTCOME_TEXT = {"completed": "剪辑完成", "failed": "剪辑失败", "cancelled": "已取消"}


class LeaseLost(RuntimeError):
    pass


class Cancelled(RuntimeError):
    pass


def enabled() -> bool:
    return bool(os.environ.get("VIDEO_AGENT_EDIT_DB_NAME"))


@contextmanager
def transaction():
    import pymysql

    conn = pymysql.connect(
        host=os.environ.get("VIDEO_AGENT_EDIT_DB_HOST", "127.0.0.1"),
        port=int(os.environ.get("VIDEO_AGENT_EDIT_DB_PORT", "3306")),
        user=os.environ["VIDEO_AGENT_EDIT_DB_USER"],
        password=os.environ["VIDEO_AGENT_EDIT_DB_PASSWORD"],
        database=os.environ["VIDEO_AGENT_EDIT_DB_NAME"],
        charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor,
        connect_timeout=4, read_timeout=7, write_timeout=7,
        init_command="SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED",
    )
    try:
        with conn.cursor() as cursor:
            yield cursor
        conn.commit()
    finally:
        conn.close()


def _event(cursor, row: dict, phase: str) -> None:
    cursor.execute(
        "INSERT INTO edit_job_events (conversation_id, job_id, phase) VALUES (%s,%s,%s)",
        (row["conversation_id"], row["job_id"], phase),
    )


def _get(cursor, job_id: str, lock: bool = False) -> dict | None:
    suffix = " FOR UPDATE" if lock else ""
    cursor.execute(f"SELECT {ROW_FIELDS} FROM edit_jobs WHERE job_id=%s{suffix}", (job_id,))
    return cursor.fetchone()


def _public(row: dict, detail: bool = False) -> dict:
    result = json.loads(row["result"])
    status = row["outcome"] if row["phase"] == "done" else (
        "cancelling" if row["cancelled"] else ("queued" if row["phase"] == "queued" else "running")
    )
    message = OUTCOME_TEXT.get(status, PHASE_TEXT.get(row["phase"], "正在取消"))
    if status == "failed" and result.get("error"):
        message = result["error"]
    entry = {
        "job_id": row["job_id"], "run_id": row["run_id"], "status": status, "phase": row["phase"],
        "latest_message": message, "title": json.loads(row["payload"]).get("title"),
        "started_at": row["started_at"], "kind": "edit",
    }
    if detail or status == "completed":
        entry["result"] = {k: result[k] for k in (
            "error", "stderr_tail", "timed_out", "exit_code", "output_path",
            "media_kind", "contact_sheet", "duration_sec", "registration",
        ) if k in result and (detail or k != "stderr_tail")}
    return entry


def submit(conversation: str, token: str, payload: dict) -> dict:
    if not IDENTITY.fullmatch(conversation) or not token or len(token) > 256:
        raise ValueError("Missing conversation or edit submission identity")
    job_id = "edit_" + hashlib.sha256(f"{conversation}\0{token}".encode()).hexdigest()[:32]
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    with transaction() as cursor:
        inserted = cursor.execute(
            "INSERT INTO edit_jobs (job_id,conversation_id,run_id,payload,result) "
            "VALUES (%s,%s,%s,%s,JSON_OBJECT()) ON DUPLICATE KEY UPDATE job_id=job_id",
            (job_id, conversation, payload["request"].get("run_id") or "", raw),
        )
        row = _get(cursor, job_id)
        if inserted == 1:
            _event(cursor, row, "queued")
        return _public(row)


def snapshot(conversation: str) -> dict:
    with transaction() as cursor:
        cursor.execute("SELECT COALESCE(MAX(id),0) AS seq FROM edit_job_events WHERE conversation_id=%s", (conversation,))
        seq = int(cursor.fetchone()["seq"])
        cursor.execute(
            f"SELECT {ROW_FIELDS} FROM edit_jobs WHERE conversation_id=%s ORDER BY id DESC LIMIT 50",
            (conversation,),
        )
        return {"seq": seq, "jobs": [_public(row) for row in cursor.fetchall()]}


def view(conversation: str, job_id: str, cancel: bool = False) -> dict:
    with transaction() as cursor:
        row = _get(cursor, job_id, lock=cancel)
        if row is None or row["conversation_id"] != conversation:
            raise ValueError("Edit job not found in this conversation")
        if cancel and row["phase"] not in ("publishing", "cleanup", "done") and not row["cancelled"]:
            phase = "done" if row["phase"] == "queued" else row["phase"]
            outcome = "cancelled" if phase == "done" else row["outcome"]
            cursor.execute(
                "UPDATE edit_jobs SET cancelled=1, phase=%s, outcome=%s, next_at=0 WHERE job_id=%s",
                (phase, outcome, job_id),
            )
            _event(cursor, row, phase)
            row.update(cancelled=1, phase=phase, outcome=outcome)
        return _public(row, detail=True)


def take_wakeup(conversation: str) -> dict | None:
    with transaction() as cursor:
        cursor.execute(
            "SELECT job_id FROM edit_job_wakeups WHERE conversation_id=%s AND delivered=0 "
            "AND eligible_at<=UNIX_TIMESTAMP() ORDER BY eligible_at,id LIMIT 1 FOR UPDATE SKIP LOCKED",
            (conversation,),
        )
        event = cursor.fetchone()
        if event is None:
            return None
        job = _get(cursor, event["job_id"])
        cursor.execute(
            "UPDATE edit_job_wakeups SET eligible_at=UNIX_TIMESTAMP()+45 WHERE job_id=%s",
            (event["job_id"],),
        )
        notice = _public(job, detail=True)
        if "stderr_tail" in notice["result"]:
            notice["result"]["stderr_tail"] = notice["result"]["stderr_tail"][-1200:]
        return notice


def acknowledge_wakeup(conversation: str, job_id: str) -> None:
    with transaction() as cursor:
        cursor.execute(
            "UPDATE edit_job_wakeups SET delivered=1 WHERE conversation_id=%s AND job_id=%s AND delivered=0",
            (conversation, job_id),
        )


def defer_wakeup(conversation: str, job_id: str) -> None:
    with transaction() as cursor:
        cursor.execute(
            "UPDATE edit_job_wakeups SET eligible_at=UNIX_TIMESTAMP()+2 "
            "WHERE conversation_id=%s AND job_id=%s AND delivered=0",
            (conversation, job_id),
        )


def claim(limit: int) -> dict | None:
    # The advisory lock only serializes quota decisions. No RPC occurs under a database lock.
    with transaction() as cursor:
        cursor.execute("SELECT GET_LOCK(CONCAT(DATABASE(), ':edit_admission'), 1) AS acquired")
        if not cursor.fetchone()["acquired"]:
            return None
        cursor.execute(
            f"SELECT {ROW_FIELDS} FROM edit_jobs WHERE phase IN %s AND lease_until<=UNIX_TIMESTAMP() "
            "AND next_at<=UNIX_TIMESTAMP() ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED", (ACTIVE,),
        )
        row = cursor.fetchone()
        if row is None:
            cursor.execute("SELECT conversation_id FROM edit_jobs WHERE phase IN %s", (ACTIVE,))
            in_flight = [item["conversation_id"] for item in cursor.fetchall()]
            if len(in_flight) >= limit:
                return None
            query = f"SELECT {ROW_FIELDS} FROM edit_jobs WHERE phase='queued' AND next_at<=UNIX_TIMESTAMP()"
            params: tuple = ()
            if in_flight:
                query += " AND conversation_id NOT IN %s"
                params = (tuple(in_flight),)
            cursor.execute(query + " ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED", params)
            row = cursor.fetchone()
            if row is None:
                return None
            row["phase"] = "staging"
            _event(cursor, row, "staging")
        row["lease"] = uuid.uuid4().hex
        cursor.execute(
            "UPDATE edit_jobs SET lease=%s, lease_until=UNIX_TIMESTAMP()+%s, phase=%s WHERE job_id=%s",
            (row["lease"], LEASE_SECONDS, row["phase"], row["job_id"]),
        )
        return row


def owned(job: dict, *, cancellable: bool = False) -> dict:
    with transaction() as cursor:
        cursor.execute(
            f"SELECT {ROW_FIELDS} FROM edit_jobs WHERE job_id=%s AND lease=%s AND lease_until>UNIX_TIMESTAMP()",
            (job["job_id"], job["lease"]),
        )
        row = cursor.fetchone()
    if row is None:
        raise LeaseLost()
    if cancellable and row["cancelled"]:
        raise Cancelled()
    return row


def renew(job: dict) -> None:
    with transaction() as cursor:
        cursor.execute(
            "UPDATE edit_jobs SET lease_until=UNIX_TIMESTAMP()+%s "
            "WHERE job_id=%s AND lease=%s AND lease_until>UNIX_TIMESTAMP()",
            (LEASE_SECONDS, job["job_id"], job["lease"]),
        )


def change(job: dict, phase: str, *, release: int | None = None, cancellable=False, **fields: Any) -> dict:
    columns = {"outcome", "sandbox_id", "allocation_until", "execution_until", "payload", "result"}
    if fields.keys() - columns:
        raise ValueError("Unsupported edit transition field")
    with transaction() as cursor:
        row = _get(cursor, job["job_id"], lock=True)
        cursor.execute("SELECT UNIX_TIMESTAMP() AS seconds_now")
        now = cursor.fetchone()["seconds_now"]
        if row is None or row["lease"] != job["lease"] or row["lease_until"] <= now:
            raise LeaseLost()
        if cancellable and row["cancelled"]:
            raise Cancelled()
        values = {"phase": phase, **fields}
        if release is not None:
            values.update(lease="", lease_until=0, next_at=now + release)
        cursor.execute(
            "UPDATE edit_jobs SET " + ", ".join(f"{key}=%s" for key in values) + " WHERE job_id=%s",
            (*values.values(), row["job_id"]),
        )
        if row["phase"] != phase:
            _event(cursor, row, phase)
            if phase == "done" and values.get("outcome", row["outcome"]) in ("completed", "failed"):
                cursor.execute(
                    "INSERT INTO edit_job_wakeups (conversation_id,job_id) VALUES (%s,%s)",
                    (row["conversation_id"], row["job_id"]),
                )
        row.update(values)
        return row

"""Durable allocation, launch and result collection for the Aliyun editing sandbox."""
import json
import os
import time
from contextlib import contextmanager

from e2b import Sandbox
from e2b.exceptions import SandboxNotFoundException
from e2b.sandbox.sandbox_api import SandboxQuery

from core.remote_edit import SANDBOX_USER, WORK_DIR, _configuration, _download
from shared import db, edit_runtime, media, media_queue, telemetry as obs
from shared.errors import Cancelled, Failure, OperationError, record
from shared.lease import heartbeat
from shared.runtime_config import value as configured

APP = "updream-video-agent-ds"

SANDBOX_STEPS = {
    "configuration": ("剪辑沙箱配置不完整", "使用排查编号检查沙箱模板和服务配置", False),
    "allocation": ("剪辑沙箱分配失败", "使用排查编号检查沙箱服务及实例创建状态", True),
    "connection": ("无法连接剪辑沙箱", "使用排查编号检查原沙箱连接和有效期", True),
    "input_transfer": ("向剪辑沙箱传输素材失败", "检查输入素材大小和沙箱连接", True),
    "launch": ("无法在剪辑沙箱启动脚本", "使用排查编号检查运行环境", True),
    "receipt": ("无法读取剪辑沙箱的执行结果", "使用排查编号检查原沙箱执行记录", True),
    "collection": ("剪辑沙箱输出回收或校验失败", "使用排查编号检查原沙箱输出", True),
    "capabilities": ("无法验证远端剪辑环境的依赖", "使用排查编号检查 FFmpeg、字体和 Python 环境", True),
}


@contextmanager
def sandbox_step(step):
    try:
        yield
    except (Cancelled, db.LeaseLost, OperationError):
        raise
    except Exception as error:
        message, guidance, retryable = SANDBOX_STEPS[step]
        failure = Failure(f"sandbox_{step}_failed", message, f"sandbox_{step}", guidance, retryable)
        obs.event("sandbox.step.failed", error_code=failure.code, error_type=type(error).__name__)
        raise OperationError(failure) from error


def owned(jid, lease, updates=None, *, allow_cancelled=False, expected_attempt=None):
    with db.tx() as cur:
        cur.execute("SELECT * FROM media_jobs WHERE id=%s AND lease=%s AND lease_until>NOW(6) AND is_deleted=0 FOR UPDATE", (jid, lease))
        row = cur.fetchone()
        if row is None:
            raise db.LeaseLost()
        if row["cancel_requested"] and not allow_cancelled:
            raise Cancelled()
        if expected_attempt is not None and row['sandbox_retries']!=expected_attempt:raise db.LeaseLost()
        if updates:
            if set(updates) - {"phase", "sandbox_id", "allocation_deadline", "execution_deadline"}:
                raise ValueError("Unsupported sandbox state")
            if 'sandbox_id' in updates or updates.get('phase')=='executing':
                if preparation_expired(row):raise db.LeaseLost()
                cur.execute('SELECT state FROM sandbox_allocation_attempts WHERE job_id=%s AND attempt_no=%s AND is_deleted=0 FOR UPDATE',(jid,row['sandbox_retries']))
                allocation=cur.fetchone()
                if not allocation or allocation['state']!='active':raise db.LeaseLost()
            assignments = ",".join(field + "=%s" for field in updates)
            cur.execute("UPDATE media_jobs SET " + assignments + " WHERE id=%s AND is_deleted=0", (*updates.values(), jid))
            row.update(updates)
            if row['kind']=='agent_edit' and {'sandbox_id','execution_deadline'} & set(updates):
                from shared.sandbox_authority import revoke
                if row['status']!='running' or row['cancel_requested'] or not row['sandbox_id']:
                    revoke(cur,jid)
                else:
                    cur.execute('UPDATE sandbox_agent_jobs SET auth_expires_at=%s WHERE job_id=%s AND capability_hash IS NOT NULL AND is_deleted=0',(row['execution_deadline'],jid))
        return row


def preparation_expired(job):
    return (job.get("phase") == "allocating" and job.get("allocation_deadline") is not None
            and job["allocation_deadline"] <= time.time())


def preparation_timeout():
    return OperationError(Failure(
        "sandbox_preparation_timeout", "处理环境准备超时", "sandbox_preparation",
        "系统已停止原环境；达到自动重试上限后可重新发起任务", True,
    ))


PREPARATION_RETRY_PHASES = {
    "sandbox_allocation", "sandbox_connection", "sandbox_capabilities",
    "sandbox_input_transfer", "sandbox_preparation",
}


def _preparation_retry_allowed(cur, row, failure):
    if row["cancel_requested"] or row["sandbox_retries"] >= configured("SANDBOX_PREPARATION_RETRIES"):
        return False
    if failure is None:
        if not preparation_expired(row):
            return False
    elif (not failure.retryable or failure.side_effect_state != "none"
          or failure.phase not in PREPARATION_RETRY_PHASES
          or row["phase"] not in {"allocating", "executing"}):
        return False
    if row["kind"] == "agent_edit":
        cur.execute("SELECT execution_id FROM sandbox_agent_jobs WHERE job_id=%s AND is_deleted=0 FOR UPDATE", (row["id"],))
        state = cur.fetchone()
        if state is None or state["execution_id"] is not None:
            return False
    else:
        return False
    return True


def _recover_preparation(job, failure=None):
    """Retire one pre-execution sandbox and atomically queue a bounded fresh attempt."""
    if job["kind"] != "agent_edit":
        return False
    try:
        with db.tx() as cur:
            cur.execute("SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE",
                        (job['conversation_id'],))
            if not cur.fetchone():return False
            row = media.owned(cur, job, lock=True)
            if not _preparation_retry_allowed(cur, row, failure):
                return False
            sandbox_id, retry_number = row["sandbox_id"], row["sandbox_retries"]
    except db.LeaseLost:
        return False
    try:
        if not retire(row):
            return False
    except Exception as error:
        obs.event("sandbox.preparation_cleanup_failed", error_type=type(error).__name__)
        return False
    try:
        with db.tx() as cur:
            cur.execute("SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE",
                        (job['conversation_id'],))
            if not cur.fetchone():return False
            row = media.owned(cur, job, lock=True)
            if (row["sandbox_id"] != sandbox_id or row["sandbox_retries"] != retry_number
                    or not _preparation_retry_allowed(cur, row, failure)):
                return False
            if row["kind"] == "agent_edit":
                from shared.sandbox_authority import revoke
                revoke(cur, row["id"])
            attempt = row["sandbox_retries"] + 1
            db.event(cur, row["conversation_id"], "job.progress", {
                "job_id": row["id"], "stage": "sandbox_retrying", "attempt": attempt,
                "max_attempts": configured("SANDBOX_PREPARATION_RETRIES"),
                "message": "处理环境检查未通过，正在重新准备" if failure else "处理环境准备时间较长，正在重新准备",
            }, row["turn_id"])
            cur.execute(
                "UPDATE media_jobs SET phase='queued',sandbox_id=NULL,allocation_deadline=NULL,"
                "execution_deadline=NULL,sandbox_retries=sandbox_retries+1,lease=NULL,lease_until=NULL,"
                "next_at=NOW(6)+INTERVAL %s SECOND WHERE id=%s AND is_deleted=0",
                (configured("MEDIA_RETRY_SECONDS"), row["id"]),
            )
            cur.execute("SELECT next_at FROM media_jobs WHERE id=%s AND is_deleted=0", (row["id"],))
            if not media_queue.pause(cur, row, cur.fetchone()["next_at"], "queued"):
                raise db.LeaseLost()
            db.wake_media_after_commit(cur, row["id"])
    except db.LeaseLost:
        return False
    obs.event("sandbox.preparation_retried", sandbox_id=sandbox_id, attempt=attempt,
              error_code=failure.code if failure else "sandbox_preparation_timeout")
    return True


def recover_expired_preparation(job):
    return _recover_preparation(job)


def recover_failed_preparation(job, failure):
    return _recover_preparation(job, failure)


def allocation(job):
    with db.tx() as cur:
        cur.execute('SELECT * FROM sandbox_allocation_attempts WHERE job_id=%s AND attempt_no=%s AND is_deleted=0',(job['id'],job['sandbox_retries']))
        row=cur.fetchone()
    if not row:raise RuntimeError('Missing persisted sandbox allocation attempt')
    return row


def create_sandbox(job, **kwargs):
    """Persist a unique provider identity before create; record late receipts too."""
    with db.tx() as cur:
        current=media.owned(cur,job,lock=True)
        if current['sandbox_retries']!=job['sandbox_retries'] or current['phase']!='allocating':raise db.LeaseLost()
        cur.execute('INSERT INTO sandbox_allocation_attempts(job_id,attempt_no,allocation_token,expires_at) VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE id=id',
                    (job['id'],job['sandbox_retries'],db.ident(),int(time.time())+kwargs['timeout']))
        cur.execute('SELECT * FROM sandbox_allocation_attempts WHERE job_id=%s AND attempt_no=%s AND is_deleted=0 FOR UPDATE',(job['id'],job['sandbox_retries']))
        attempt=cur.fetchone()
        if attempt['state']!='active':raise db.LeaseLost()
    kwargs['metadata']={'app':APP,'job_id':job['id'],'allocation_token':attempt['allocation_token']}
    sandbox=Sandbox.create(**kwargs)
    # This receipt belongs to the original attempt even if the job has moved on.
    with db.tx() as cur:
        cur.execute('UPDATE sandbox_allocation_attempts SET sandbox_id=COALESCE(sandbox_id,%s),expires_at=GREATEST(expires_at,%s),next_cleanup_at=NOW(6) WHERE allocation_token=%s',
                    (sandbox.sandbox_id,int(time.time())+kwargs['timeout'],attempt['allocation_token']))
    try:
        current=owned(job['id'],job['lease'],{'sandbox_id':sandbox.sandbox_id},allow_cancelled=True,expected_attempt=job['sandbox_retries'])
    except (db.LeaseLost,Cancelled):
        with db.tx() as cur:cur.execute("UPDATE sandbox_allocation_attempts SET state='retiring',next_cleanup_at=NOW(6) WHERE allocation_token=%s",(attempt['allocation_token'],))
        raise
    return sandbox,current


def inventory(job, opts):
    attempt=allocation(job)
    pager = Sandbox.list(query=SandboxQuery(metadata={"app": APP, "job_id": job['id'],"allocation_token":attempt['allocation_token']}), **opts)
    ids = []
    while pager.has_next:
        ids.extend(item.sandbox_id for item in pager.next_items())
    return ids


def stage_runner(sandbox, template):
    files, version = edit_runtime.bundle()
    folder = WORK_DIR / "runner"
    sandbox.files.make_dir(str(folder), user=SANDBOX_USER)
    for name, data in files.items():
        sandbox.files.write(str(folder / name), data, user=SANDBOX_USER)
    probe = sandbox.commands.run("python3 /workspace/edit/runner/remote_worker.py --capabilities",
                                 user=SANDBOX_USER, timeout=25)
    capabilities = json.loads(probe.stdout)
    capabilities.update(source="aliyun", verified=True, template=template, runner=version)
    with db.tx() as cur:
        cur.execute("INSERT INTO edit_runtime_profiles(template,runner,capabilities) VALUES(%s,%s,%s) "
                    "ON DUPLICATE KEY UPDATE capabilities=%s,checked_at=NOW(6),is_deleted=0",
                    (template, version, db.encode(capabilities), db.encode(capabilities)))
    obs.event("sandbox.capabilities", runner=version, template=template)
    return capabilities


def collect(sandbox, output, receipt):
    if receipt.get("artifact_error"):
        reason = record(receipt["artifact_error"]).get("code")
        message = {
            "too_many": "交付文件超过 32 个",
            "too_large": "交付文件总大小超过 512 MiB",
            "invalid_file": "有交付文件为空、过大或不是普通文件",
            "invalid_name": "有交付文件的名称无效",
            "invalid_report": "结构化执行报告格式无效或超过 8 KiB",
        }.get(reason, "远端交付清单无效")
        raise OperationError(Failure("edit_artifact_invalid", message, "sandbox_collection",
                                     "检查 edit_kit.artifact_path() 交付文件和 edit_kit.finish_task() 回执"))
    children = receipt.get("artifacts", [])
    main = record(receipt.get("output"))
    if not isinstance(children, list) or len(children) > 32:
        raise ValueError("Invalid artifact manifest")
    seen = set()
    total = main.get("size", 0)
    for item in children:
        name, size = record(item).get("name"), record(item).get("size")
        if (not isinstance(name, str) or not 0 < len(name) <= 120 or name.startswith(".")
                or name != name.strip() or any(ord(char) < 32 or char in "/\\" for char in name)
                or name.casefold() in seen or type(size) is not int or size <= 0):
            raise ValueError("Invalid declared artifact")
        seen.add(name.casefold())
        total += size
    if total > 512 * 1024**2:
        raise ValueError("Declared output exceeds size limit")
    if main and output.suffix:
        _download(sandbox, str(WORK_DIR / ("output" + output.suffix)), output, main)
    deliveries = []
    if children:
        dest = output.parent / (output.stem + "_files")
        dest.mkdir(parents=True, exist_ok=True)
        for item in children:
            name = item["name"]
            _download(sandbox, str(WORK_DIR / "deliverables" / name), dest / name, item)
            deliveries.append({**item, "path": str(dest / name)})
    result = {"artifacts": deliveries}
    if isinstance(receipt.get("report"), dict):
        result["execution_report"] = obs.scrub(receipt["report"])
    return result

def retire(job):
    _, opts = _configuration()
    known = job["sandbox_id"]
    if not known and not job["allocation_deadline"]:
        return True
    attempt=allocation(job)
    with db.tx() as cur:cur.execute("UPDATE sandbox_allocation_attempts SET state='retiring',next_cleanup_at=NOW(6)+INTERVAL %s SECOND WHERE allocation_token=%s",(configured('SANDBOX_CLEANUP_RETRY_SECONDS'),attempt['allocation_token']))
    ids = list(dict.fromkeys(([known] if known else [])+([attempt['sandbox_id']] if attempt['sandbox_id'] else [])+inventory(job, opts)))
    # An unknown creation may still be accepted remotely. Preserve its slot
    # until it is found and killed, or its maximum reserved lifetime has passed.
    if not known and not ids and time.time()<attempt['expires_at']:
        return False
    for sandbox_id in ids:
        try:
            obs.event("sandbox.delete.start", job_id=job["id"], sandbox_id=sandbox_id)
            Sandbox.kill(sandbox_id, **{**opts, "request_timeout": 15})
        except SandboxNotFoundException:
            pass
        obs.event("sandbox.delete.end", job_id=job["id"], sandbox_id=sandbox_id)
    with db.tx() as cur:cur.execute("UPDATE sandbox_allocation_attempts SET state='retired' WHERE allocation_token=%s",(attempt['allocation_token'],))
    return True


def cleanup_attempts():
    """Continue observing retired identities so unknown/late creates are reclaimed."""
    with db.tx() as cur:
        cur.execute("SELECT * FROM sandbox_allocation_attempts WHERE state='retiring' AND is_deleted=0 AND next_cleanup_at<=NOW(6) ORDER BY next_cleanup_at,id LIMIT 1 FOR UPDATE SKIP LOCKED")
        attempt=cur.fetchone()
        if not attempt:return
        cur.execute('UPDATE sandbox_allocation_attempts SET next_cleanup_at=NOW(6)+INTERVAL %s SECOND WHERE id=%s',(configured('SANDBOX_CLEANUP_RETRY_SECONDS'),attempt['id']))
    job={'id':attempt['job_id'],'sandbox_retries':attempt['attempt_no'],'sandbox_id':attempt['sandbox_id'],'allocation_deadline':attempt['expires_at']}
    try:
        retire(job)
    except Exception as error:obs.event('sandbox.attempt_cleanup_retry',error_type=type(error).__name__)


def cleanup():
    cleanup_attempts()
    with db.tx() as cur:
        cur.execute("SELECT id,conversation_id,sandbox_id,allocation_deadline,sandbox_retries FROM media_jobs "
                    "WHERE phase='cleanup' AND is_deleted=0 AND next_at<=NOW(6) AND (lease_until IS NULL OR lease_until<=NOW(6)) "
                    "ORDER BY next_at LIMIT 1 FOR UPDATE SKIP LOCKED")
        job = cur.fetchone()
        if not job:
            return
        job["lease"] = db.ident()
        cur.execute("UPDATE media_jobs SET lease=%s,lease_until=NOW(6)+INTERVAL %s SECOND "
                    "WHERE id=%s AND is_deleted=0", (job["lease"], configured("MEDIA_LEASE_SECONDS"), job["id"]))
    # Every fenced cleanup continuation renews its own marker immediately,
    # including attempts which fail before the first heartbeat interval.
    media.started(job)
    with heartbeat("media_jobs", job["id"], job["lease"]) as check:
        try:
            retired = retire(job)
        except Exception as error:
            obs.event("sandbox.cleanup_retry", job_id=job["id"], error_type=type(error).__name__)
            retired = False
        check()
        with db.tx() as cur:
            cur.execute('SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE',(job['conversation_id'],))
            row = media.owned(cur, job, lock=True)
            if row["phase"] == "cleanup":
                cur.execute("UPDATE media_jobs SET phase=%s,lease=NULL,lease_until=NULL,"
                            "next_at=NOW(6)+INTERVAL %s SECOND WHERE id=%s AND is_deleted=0",
                            ("done" if retired else "cleanup", 0 if retired else configured("SANDBOX_CLEANUP_RETRY_SECONDS"), job["id"]))
                if retired:
                    media_queue.cleanup_done(cur,row)
                    db.event(cur,row['conversation_id'],'job.cleanup.completed',{'job_id':row['id']},row['turn_id'])

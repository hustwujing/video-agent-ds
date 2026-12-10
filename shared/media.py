import os
import time

from . import db, telemetry as obs, turns, workflow
from .business import checked_id
from .edit_runtime import script_output
from .runtime_config import value as configured
from .errors import Failure, OperationError
from .settings import MAX_INPUT_FILES
from .workspace import require_file


class AwaitRemote(Exception):
    def __init__(self, phase, delay, *, workspace=None, collection_retry=False, event_stage=None):
        super().__init__(phase)
        self.phase = phase
        self.delay = delay
        self.workspace = workspace
        self.collection_retry = collection_retry
        self.event_stage = event_stage


def cancel(cur, cid, jid):
    cur.execute("SELECT * FROM media_jobs WHERE id=%s AND conversation_id=%s AND is_deleted=0 FOR UPDATE", (jid, cid))
    job = cur.fetchone()
    if not job or job["status"] not in {"queued", "running"}:
        return job["status"] if job else None
    if job['kind']=='agent_edit':
        from .sandbox_authority import revoke
        revoke(cur,jid)
    if job["cancel_requested"]:
        return "cancelling"
    if job["status"] == "queued":
        cur.execute("UPDATE media_jobs SET cancel_requested=NOW(6),status='cancelled',phase='done',finished_at=NOW(6) WHERE id=%s AND is_deleted=0",
                    (jid,))
        publish(cur, job, "cancelled", {"message": "任务已取消"}, [])
        from .materials import release
        release(cur,'media',jid)
        db.wake_media_after_commit(cur,jid)
        return "cancelled"
    cur.execute("UPDATE media_jobs SET cancel_requested=NOW(6),next_at=NOW(6) WHERE id=%s AND is_deleted=0", (jid,))
    db.wake_media_after_commit(cur,jid)
    db.event(cur, cid, "job.cancel_requested", {"job_id": jid, "kind": job["kind"]}, job["turn_id"])
    return "cancelling"


def owned(cur, job, *, lock=False):
    cur.execute("SELECT * FROM media_jobs WHERE id=%s AND lease=%s AND lease_until>NOW(6) AND is_deleted=0" +
                (" FOR UPDATE" if lock else ""), (job["id"], job["lease"]))
    row = cur.fetchone()
    if row is None:
        raise db.LeaseLost()
    return row


def pause(job, delay, phase=None, workspace=None, *, collection_retry=False, event_stage=None):
    with db.tx() as cur:
        if event_stage:
            cur.execute("SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE", (job["conversation_id"],))
        row = owned(cur, job, lock=True)
        if event_stage and not row["cancel_requested"]:
            db.event(cur, row["conversation_id"], "job.progress",
                     {"job_id": row["id"], "stage": event_stage}, row["turn_id"])
        cur.execute("UPDATE media_jobs SET lease=NULL,lease_until=NULL,next_at=NOW(6)+INTERVAL %s SECOND,"
                    "phase=%s,draft_workspace=COALESCE(%s,draft_workspace),collection_retries=collection_retries+%s "
                    "WHERE id=%s AND is_deleted=0", (delay, phase or row["phase"], db.encode(workspace) if workspace is not None else None,
                                    int(collection_retry), job["id"]))


def active_media(cur, cid):
    cur.execute("SELECT id FROM media_jobs WHERE conversation_id=%s AND status IN ('queued','running') AND is_deleted=0 LIMIT 1",
                (cid,))
    return cur.fetchone()


def completed_review_followup(cur, cid, turn, run_id, args):
    cur.execute("SELECT source,payload FROM turns WHERE conversation_id=%s AND id=%s AND is_deleted=0", (cid, turn))
    current = cur.fetchone()
    if not current or current["source"] != "media":
        return None
    parent = db.decode(current["payload"])
    if parent.get("kind") != "video_read" or parent.get("status") != "completed":
        return None
    cur.execute("SELECT id,status,payload,result FROM media_jobs WHERE conversation_id=%s AND id=%s AND is_deleted=0 "
                "AND run_id=%s AND kind='video_read' AND status='completed'",
                (cid, parent.get("job_id"), run_id or ""))
    job = cur.fetchone()
    if not job:
        return None
    previous = db.decode(job["payload"])
    if any(previous.get(field) != args.get(field) for field in ("source", "asset_id", "path")):
        return None
    if (previous.get("mode") or "qc_audit") != (args.get("mode") or "qc_audit"):
        return None
    return {"job_id": job["id"], "status": job["status"], "result": db.decode(job["result"])}


def artifact_names(names):
    if (not isinstance(names, list) or len(names) > 32
            or any(not isinstance(name, str) or not 1 <= len(name) <= 120
                   or name.startswith(".") or name != name.strip()
                   or any(ord(char) < 32 or char in "/\\" for char in name) for name in names)
            or len({name.casefold() for name in names}) != len(names)):
        raise ValueError("交付清单须为不重复的文件名")


def submit(cid, lease, turn, kind, selected, args):
    for key in ("shot_ids", "upload_ids"):
        for value in args.get(key, []):
            checked_id(value)
    if args.get("target_shot_id"):
        checked_id(args["target_shot_id"])
    if kind not in {"agent_edit", "edit_script", "video_read"} and not selected:
        raise ValueError("请先编译计划")
    if kind == "post_assemble" and args.get("editing_preset"):
        checked_id(args["editing_preset"])
    if kind == "agent_edit":
        from .task_contract import normalize_request
        args = normalize_request(args)
        from .sandbox_agents import model_for, selected as select_harness
        if not args["instruction"].strip() or len(args["instruction"]) > 24000:
            raise ValueError("请提供 24000 字以内的任务说明")
        choice = select_harness(args.get("harness"))
        args = {**args, "harness": choice, "model": model_for(choice),
                "sandbox_template": os.environ.get("XIAOBAI_MEDIA_TEMPLATE_" + choice.upper(), "").strip()}
        if not args["model"]:
            raise ValueError("后台模型尚未配置")
    if kind == "edit_script" and (len(set(args.get("upload_ids", [])))
            + len(set(args.get("workspace_paths", []))) > MAX_INPUT_FILES):
        raise ValueError(f"每次任务最多选择 {MAX_INPUT_FILES} 个文件")
    if kind == "edit_script":
        target, extension = script_output(args.get("output_target"), args.get("output_ext"))
        args = {**args, "output_target": target, "output_ext": extension}
        if target == "report" and args.get("expected_artifacts"):
            raise ValueError("仅报告模式不能声明交付文件")
        if len(set(args.get("upload_ids", []))) + len(set(args.get("workspace_paths", []))) > MAX_INPUT_FILES:
            raise ValueError(f"每次脚本任务最多选择 {MAX_INPUT_FILES} 个文件")
    if kind in {"agent_edit", "edit_script"}:
        artifact_names(args.get("expected_artifacts", []))
    if kind == "video_read" and sum(bool(args.get(field)) for field in ("asset_id", "path", "source")) != 1:
        raise ValueError("请指定一个视频素材 ID、工作区路径或镜头")
    key = db.fingerprint([turn, kind, selected, args])
    with db.tx() as cur:
        turns.assert_running(cur, cid, turn, lease)
        row = db.fence(cur, cid, lease)
        if kind == "video_read":
            review = completed_review_followup(cur, cid, turn, selected, args)
            if review:
                return review
        manifest = db.decode(row["workspace"]) or {}
        if kind == "agent_edit":
            from .task_inputs import resolve
            resolve(args, cid, manifest)
        for path in args.get("workspace_paths", []):
            require_file(manifest, path)
        if args.get("path"):
            require_file(manifest, args["path"])
        if kind == "video_read" and args.get("asset_id"):
            cur.execute("SELECT media_type FROM assets WHERE conversation_id=%s AND id=%s AND is_deleted=0",
                        (cid, args["asset_id"]))
            asset = cur.fetchone()
            if asset and not asset["media_type"].startswith("video/"):
                raise OperationError(Failure("video_input_type_unsupported", "该附件是图片、音频或文档，视频验收只接受视频",
                                             "input_validation", "验收请选择视频；图片可直接选为方案参考素材"))
        cur.execute("SELECT id,status FROM media_jobs WHERE conversation_id=%s AND dedupe_key=%s AND is_deleted=0", (cid, key))
        existing = cur.fetchone()
        if existing:
            return {"job_id": existing["id"], "status": existing["status"]}
        if active_media(cur, cid):
            raise ValueError("当前对话已有媒体任务在运行")
        if kind == "run_generation":
            cur.execute("SELECT id,scope,status FROM approvals WHERE id=%s AND conversation_id=%s AND run_id=%s AND phase=%s AND is_deleted=0 "
                        "FOR UPDATE", (args.get("approval_id"), cid, selected, args["phase"]))
            approval = cur.fetchone()
            scope = {"workspace": db.fingerprint(db.decode(row["workspace"])),
                     "shot_ids": sorted(set(args.get("shot_ids", [])))}
            if not approval or approval["status"] != "approved" or db.decode(approval["scope"]) != scope:
                raise ValueError("生成需要用户确认当前版本和镜头范围")
            cur.execute("UPDATE approvals SET status='consumed' WHERE id=%s AND is_deleted=0", (approval["id"],))
            from .materials import release
            release(cur,'approval',approval['id'])
        from .admission import check
        check(cur, "generation" if kind == "run_generation" else "editing", row["owner_id"])
        jid = db.ident();context=workflow.link(cur,cid,turn)
        cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,draft_workspace,trace_id,root_turn_id,root_queued_at,created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW(6))",
                    (jid, cid, row["owner_id"], turn, selected or "", kind, key, db.encode(args), row["workspace"],
                     obs.trace_id() or db.ident(),context['root_turn_id'],context['root_queued_at']))
        if kind == "agent_edit":
            cur.execute("INSERT INTO sandbox_agent_jobs(job_id,conversation_id,requests_left,tokens_left) VALUES (%s,%s,%s,%s)",
                        (jid,cid, configured("SANDBOX_REQUEST_BUDGET"), configured("SANDBOX_TOKEN_BUDGET")))
        from .materials import inherit
        inherit(cur,'turn',turn,'media',jid,cid)
        db.wake_media_after_commit(cur,jid)
        metadata=workflow.timing(cur,"media_jobs",jid)
        obs.event("job.enqueued",conversation_id=cid,turn_id=turn,job_id=jid,kind=kind,queued_at=metadata.get("queued_at"),**context)
        db.event(cur, cid, "job.queued", {**context,"job_id": jid, "kind": kind, "run_id": selected, "title": args.get("title"),
                                        "queued_at": metadata.get("queued_at"), "harness": args.get("harness")}, turn)
        return {"job_id": jid, "status": "queued"}


def claim(role=None, *, admission=None):
    if role not in {None, "generation", "editing"}:
        raise ValueError("Invalid media worker role")
    owner_limit = configured("MEDIA_OWNER_CONCURRENCY")
    sandbox_limit = configured("SANDBOX_CAPACITY")
    role_filter = {"generation": "AND j.kind='run_generation' ",
                   "editing": "AND j.kind<>'run_generation' "}.get(role, "")
    phase_filter = {True: "AND j.phase='queued' ", False: "AND j.phase<>'queued' "}.get(admission, "")
    expired=("(j.status='queued' AND TIMESTAMPDIFF(SECOND,j.created_at,NOW(6)) >= CASE WHEN j.kind='run_generation' THEN "
             +str(configured('QUEUE_GENERATION_MAX_WAIT_SECONDS'))+' ELSE '+str(configured('QUEUE_EDITING_MAX_WAIT_SECONDS'))+' END)')
    with db.tx() as cur:
        cur.execute("SELECT j.* FROM media_jobs j "
                    "WHERE j.is_deleted=0 AND j.status IN ('queued','running') AND (j.next_at<=NOW(6) OR "+expired+") " + role_filter + phase_filter +
                    "AND (j.lease_until IS NULL OR j.lease_until<=NOW(6)) "
                    "AND ("+expired+" OR j.status='running' OR (SELECT COUNT(*) FROM media_jobs live "
                    "FORCE INDEX (ix_media_owner_status) WHERE live.owner_id=j.owner_id AND live.status='running' AND live.is_deleted=0)<%s) "
                    "AND ("+expired+" OR j.status='running' OR j.kind NOT IN ('agent_edit','edit_script') OR "
                    "(SELECT COUNT(*) FROM media_jobs occupied WHERE occupied.kind IN ('agent_edit','edit_script') "
                    "AND occupied.is_deleted=0 AND (occupied.status='running' OR occupied.phase='cleanup'))<%s) "
                    "ORDER BY "+expired+" DESC,j.next_at,j.id LIMIT 1 FOR UPDATE OF j SKIP LOCKED", (owner_limit, sandbox_limit))
        job = cur.fetchone()
        if not job:
            return None
        cur.changed_conversations.add(job['conversation_id'])
        cur.execute("SELECT created_at < NOW(6)-INTERVAL %s SECOND AS expired FROM media_jobs WHERE id=%s AND is_deleted=0",
                    (configured("QUEUE_GENERATION_MAX_WAIT_SECONDS" if job["kind"] == "run_generation" else
                                "QUEUE_EDITING_MAX_WAIT_SECONDS"), job["id"]))
        if job["status"] == "queued" and cur.fetchone()["expired"]:
            failure=Failure('queue_wait_timeout','任务排队超时，尚未开始处理','admission','需要时重新提交',True)
            result = {"message": failure.message,"error":failure.public(job['id'])}
            cur.execute("UPDATE media_jobs SET status='failed',phase='done',finished_at=NOW(6),result=%s WHERE id=%s AND is_deleted=0",
                        (db.encode(result), job["id"]))
            publish(cur, job, "failed", result, [])
            from .materials import release
            release(cur,'media',job['id'])
            return None
        if job["status"] == "queued":
            cur.execute("SELECT id FROM accounts WHERE id=%s AND is_deleted=0 FOR UPDATE", (job["owner_id"],))
            cur.execute("SELECT COUNT(*) AS n FROM media_jobs FORCE INDEX (ix_media_owner_status) "
                        "WHERE owner_id=%s AND status='running' AND is_deleted=0", (job["owner_id"],))
            if cur.fetchone()["n"] >= owner_limit:
                return None
            if job["kind"] in {"agent_edit", "edit_script"}:
                cur.execute("SELECT resource FROM media_admission WHERE resource='sandbox' AND is_deleted=0 FOR UPDATE")
                if cur.fetchone() is None:
                    raise RuntimeError("Missing sandbox admission row")
                cur.execute("SELECT COUNT(*) AS n FROM media_jobs WHERE kind IN ('agent_edit','edit_script') AND is_deleted=0 "
                            "AND (status='running' OR phase='cleanup')")
                occupied=cur.fetchone()['n']
                # A late receipt can outlive its terminal job. Retiring attempts
                # conservatively keep a slot until their original identity is
                # confirmed dead; duplicate accounting only reduces admission.
                cur.execute("SELECT id FROM sandbox_allocation_attempts WHERE state='retiring' AND is_deleted=0 LIMIT %s",(sandbox_limit,))
                if occupied+len(cur.fetchall()) >= sandbox_limit:
                    return None
        first_start=job["status"]=="queued"
        job["recovering"] = job["status"] == "running" and job["lease"] is not None
        job["lease"] = db.ident()
        cur.execute("UPDATE media_jobs SET status='running',lease=%s,lease_until=NOW(6)+INTERVAL %s SECOND,"
                    "started_at=COALESCE(started_at,NOW(6)) WHERE id=%s AND is_deleted=0", (job["lease"], configured("MEDIA_LEASE_SECONDS"), job["id"]))
        job.update(workflow.timing(cur,'media_jobs',job['id']));job.update(workflow.stored(cur,job['conversation_id'],job['turn_id'],job))
        job['first_start']=first_start
        return job


def started(job):
    if not (job.get('first_start') or job.get('recovering')):return
    with db.tx() as cur:
        cur.execute('SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE',(job['conversation_id'],))
        owned(cur,job,lock=True)
        cur.execute("SELECT seq FROM conversation_events WHERE conversation_id=%s AND kind='job.started' AND is_deleted=0 AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.job_id'))=%s LIMIT 1",(job['conversation_id'],job['id']))
        if cur.fetchone():return
        db.event(cur,job['conversation_id'],'job.started',{'job_id':job['id'],'kind':job['kind'],**{key:job.get(key) for key in ('root_turn_id','root_queued_at','queued_at','processing_started_at','queue_wait_ms')}},job['turn_id'])


def phase(job, value):
    with db.tx() as cur:
        row = owned(cur, job, lock=True)
        if row["phase"] != value:
            cur.execute("UPDATE media_jobs SET phase=%s WHERE id=%s AND is_deleted=0", (value, job["id"]))


def progress(job, stage, *, item_id=None, percent=None, message=None):
    cid = job.get("conversation_id")
    if not cid:
        cid = lookup_conversation(job)
    with db.tx() as cur:
        cur.execute("SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE", (cid,))
        row = owned(cur, job, lock=True)
        if row["status"] == "running" and not row["cancel_requested"]:
            counts={}
            if row['kind']=='run_generation' and (stage.startswith('provider_') or stage=='artifact_downloading'):
                cur.execute("SELECT media_kind,item_id,MAX(state='completed') AS done, "
                            "MAX(state IN ('accepted','submitting','unknown')) AS pending FROM provider_attempts "
                            "WHERE job_id=%s AND is_deleted=0 GROUP BY media_kind,item_id",(job['id'],))
                for item in cur.fetchall():
                    summary=counts.setdefault(item['media_kind'],{'completed':0,'pending':0})
                    summary['completed']+=int(item['done'])
                    summary['pending']+=int(item['pending'] and not item['done'])
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.progress' AND is_deleted=0 AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.job_id'))=%s ORDER BY seq DESC LIMIT 1",(cid,job['id']))
            latest=cur.fetchone();previous=db.decode(latest['payload']) if latest else {}
            metadata=workflow.timing(cur,'media_jobs',job['id']);context=workflow.stored(cur,cid,row['turn_id'],row)
            display=workflow.media_phase(stage)
            if previous.get('display_phase') in {'generating','waiting_capacity'} and stage in {'workspace_preparing','processing_inputs'}:
                obs.event('job.attempt.phase',conversation_id=cid,job_id=job['id'],turn_id=row['turn_id'],stage=stage,**context)
                return
            since=previous.get('phase_started_at') if previous.get('display_phase')==display else None
            since=since or metadata['observed_at']
            payload={'job_id':job['id'],'stage':stage,'display_phase':display,'phase_started_at':since,
                     'phase_elapsed_ms':max(0,metadata['observed_at']-since),'item_id':item_id,
                     'percent':percent,'generation_counts':counts,'message':message,**metadata,**context}
            if previous.get('display_phase')!=display:
                obs.event('job.phase',conversation_id=cid,turn_id=row['turn_id'],kind=row['kind'],previous_phase=previous.get('display_phase'),
                          previous_phase_ms=max(0,metadata['observed_at']-(previous.get('phase_started_at') or previous.get('at') or metadata['observed_at'])),**payload)
            db.event(cur,cid,'job.progress',payload,row['turn_id'])


def lookup_conversation(job):
    with db.tx() as cur:
        return owned(cur, job)["conversation_id"]


def inputs(cid, ids):
    if not ids:
        return []
    with db.tx() as cur:
        return inputs_for_cursor(cur, cid, ids)


def inputs_for_cursor(cur, cid, ids):
    if not ids:
        return []
    placeholders = ",".join(["%s"] * len(ids))
    cur.execute(f"SELECT id,name,media_type,object_ref FROM assets "
                f"WHERE conversation_id=%s AND is_deleted=0 AND id IN ({placeholders})", (cid, *ids))
    rows = {row["id"]: row for row in cur.fetchall()}
    if len(rows) != len(set(ids)):
        raise ValueError("当前对话不存在所选附件")
    return [rows[asset_id] for asset_id in ids]


def execution_summary(cur, job, outputs):
    cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND kind='job.progress' AND is_deleted=0 "
                "AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.job_id'))=%s ORDER BY seq DESC LIMIT 400",
                (job["conversation_id"], job["id"]))
    stages = []
    for row in reversed(cur.fetchall()):
        progress = db.decode(row["payload"])
        if type(progress.get("at")) is int and (not stages or stages[-1]["stage"] != progress["stage"]):
            stages.append({"stage": progress["stage"], "at": progress["at"]})
    end = int(time.time() * 1000)
    for index, stage in enumerate(stages):
        until = stages[index + 1]["at"] if index + 1 < len(stages) else end
        stage["elapsed_ms"] = max(0, until - stage["at"])
    return {"elapsed_ms": sum(step["elapsed_ms"] for step in stages), "steps": stages[-32:],
            "verified_files": [{"name": name.split("-", 2)[-1], "size": ref["size"], "sha256": ref["sha256"]}
                               for name, _, ref in outputs]}


def publish(cur, job, outcome, result, assets):
    cid, jid = job["conversation_id"], job["id"]
    metrics=workflow.timing(cur,'media_jobs',jid);context=workflow.stored(cur,cid,job['turn_id'],job)
    finished=metrics['observed_at']
    if metrics.get('processing_started_at') is None and metrics.get('queued_at') is not None:metrics['queue_wait_ms']=max(0,finished-metrics['queued_at'])
    payload={"job_id":jid,"kind":job['kind'],"status":outcome,"run_id":job['run_id'],"result":result,"assets":assets,
             **metrics,**context,'processing_elapsed_ms':workflow.processing_elapsed(metrics,finished),
             'workflow_elapsed_ms':max(0,finished-context['root_queued_at']) if context.get('root_queued_at') is not None else None}
    obs.event('job.result.prepared',conversation_id=cid,turn_id=job['turn_id'],job_id=jid,status=outcome,kind=job['kind'],
              queue_wait_ms=metrics.get('queue_wait_ms'),processing_elapsed_ms=payload['processing_elapsed_ms'],workflow_elapsed_ms=payload['workflow_elapsed_ms'],**context)
    job.update(queue_wait_ms=metrics.get('queue_wait_ms'),processing_elapsed_ms=payload['processing_elapsed_ms'],workflow_elapsed_ms=payload['workflow_elapsed_ms'],root_turn_id=context.get('root_turn_id'))
    for asset in assets:
        obs.event('artifact.prepared',conversation_id=cid,job_id=jid,turn_id=job['turn_id'],asset_id=asset.get('id'),media_type=asset.get('media_type'),**context)
    db.event(cur, cid, "job." + outcome, payload, job["turn_id"])
    db.wake_media_after_commit(cur,jid)
    if job["kind"] in {"agent_edit", "edit_script"}:
        args = db.decode(job["payload"]) or {}
        continuation = bool(args.get("continue_after"))
        if outcome == "completed" and not continuation:
            root = turns.root_turn_id(cur, cid, job["turn_id"])
            turns.retire_script_receipts(cur, cid, root)
            return
        if continuation:
            payload["continue_after"] = True
        if args.get("harness"):
            payload["sandbox_harness"] = args["harness"]
    db.enqueue(cur, cid, "media:" + jid, "media", {**payload, "origin_turn_id": job["turn_id"]},
               trace_id=job.get("trace_id") or jid)


def finish(job, *, result, manifest=None, outputs=(), failed=False, clean=False, revision=None):
    cid, jid = job["conversation_id"], job["id"]
    outcome = "failed" if failed else "completed"
    with db.tx() as cur:
        cur.execute("SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE", (cid,))
        current = owned(cur, job, lock=True)
        if current["kind"] == "agent_edit" and revision is not None and not current["cancel_requested"]:
            cur.execute("SELECT revision FROM sandbox_agent_jobs WHERE job_id=%s AND is_deleted=0 FOR UPDATE", (jid,))
            if revision != cur.fetchone()["revision"]:
                return "revision_pending"
        uncertain = (result.get("error") or {}).get("side_effect_state") == "unknown"
        if current["cancel_requested"] and not uncertain:
            if current["kind"] in {"agent_edit", "edit_script"} and current["allocation_deadline"] and not clean:
                cur.execute("UPDATE media_jobs SET lease=NULL,lease_until=NULL,phase='cancel_cleanup',next_at=NOW(6) WHERE id=%s AND is_deleted=0",
                            (jid,))
                return "cancelling"
            outcome = "cancelled"
            result = {**result, "message": (
                "已停止续拍，已提交的上游任务已核对，已获得的产物已保留"
                if current["kind"] == "run_generation" and outputs else "任务已取消"
            )}
        if current["kind"] in {"agent_edit", "edit_script"}:
            result = {**result, "execution": execution_summary(cur, job, outputs)}
        if not cur.execute("UPDATE media_jobs SET status=%s,phase=%s,result=%s,lease=NULL,lease_until=NULL,finished_at=NOW(6), "
                           "next_at=NOW(6) WHERE id=%s AND lease=%s AND lease_until>NOW(6) AND is_deleted=0",
                           (outcome, "done" if clean or not current["allocation_deadline"] else "cleanup",
                            db.encode(result), jid, job["lease"])):
            raise db.LeaseLost()
        if current["kind"] == "agent_edit":
            from .sandbox_authority import revoke
            revoke(cur,jid)
        if manifest is not None:
            cur.execute("UPDATE conversations SET workspace=%s WHERE id=%s AND is_deleted=0", (db.encode(manifest), cid))
        assets = []
        for name, media_type, ref in outputs:
            asset_id = db.ident()
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES (%s,%s,%s,%s,%s)", (asset_id, cid, name, media_type, db.encode(ref)))
            assets.append({"id": asset_id, "name": name, "media_type": media_type,
                           "url": f"./api/conversations/{cid}/assets/{asset_id}"})
        publish(cur, job, outcome, result, assets)
        from .materials import release
        release(cur,'media',jid)
        return outcome


def retry_remote(job, stage=None):
    with db.tx() as cur:
        if stage:
            cur.execute("SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE", (job["conversation_id"],))
        row = owned(cur, job, lock=True)
        deadline = row["execution_deadline"] or row["allocation_deadline"]
        if not deadline or deadline <= time.time():
            return False
        if stage and not row["cancel_requested"]:
            db.event(cur, job["conversation_id"], "job.progress", {"job_id":job["id"],"stage":stage}, row["turn_id"])
        cur.execute("UPDATE media_jobs SET lease=NULL,lease_until=NULL,next_at=NOW(6)+INTERVAL %s SECOND "
                    "WHERE id=%s AND is_deleted=0", (configured("MEDIA_RETRY_SECONDS"), job["id"]))
        return True

import os
import re
import time

from . import db, telemetry as obs, turns, workflow,media_queue,media_workspace
from .business import MEDIA, checked_id
from .runtime_config import value as configured
from .errors import Failure, OperationError
from .workspace import require_file


class AwaitRemote(Exception):
    def __init__(self, phase, delay, *, workspace=None, collection_retry=False, event_stage=None):
        super().__init__(phase)
        self.phase = phase
        self.delay = delay
        self.workspace = workspace
        self.collection_retry = collection_retry
        self.event_stage = event_stage


def is_direct(job):
    if not job or job.get('kind') != 'run_generation':
        return False
    args = db.decode(job.get('payload')) or {}
    return any(k in args for k in ('_direct_order', '_direct_snapshot', 'quote_digest'))


def _close_queue(cur, job, reason, *, result=None):
    def close():
        # Match submit: the status trigger locks admission before owner
        # scheduling, and both precede credit account writes.
        if reason == 'cancelled_before_send':
            cur.execute("""UPDATE media_jobs SET cancel_requested=NOW(6),status='cancelled',
                           phase='done',finished_at=NOW(6) WHERE id=%s AND status='queued' AND is_deleted=0""",
                        (job['id'],))
        else:
            cur.execute("""UPDATE media_jobs SET status='failed',phase='done',finished_at=NOW(6),result=%s
                           WHERE id=%s AND status='queued' AND is_deleted=0""", (db.encode(result), job['id']))
        if cur.rowcount != 1:
            raise db.LeaseLost()
        media_queue.cancel_queued(cur, job)

    if job['kind'] != 'run_generation':
        close()
        return
    from . import credit_ledger
    args = db.decode(job['payload'])
    if not isinstance(args, dict):
        raise credit_ledger.LedgerError()
    if not any(k in args for k in ('_direct_order', '_direct_snapshot', 'quote_digest')):
        close()
        return
    approval = args.get('approval_id')
    if not isinstance(approval, str) or args.get('_direct_order') != 'direct.' + approval:
        raise credit_ledger.LedgerError()
    credit_ledger.release_unstarted(cur, job['owner_id'], order_key=args['_direct_order'],
                                   job_id=job['id'], approval_id=approval,
                                   quote_digest=args.get('quote_digest'), reason=reason, close_queue=close)


def cancel(cur, cid, jid):
    cur.execute("SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE",(cid,))
    if not cur.fetchone():return None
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
        _close_queue(cur, job, "cancelled_before_send")
        if job['kind']=='reference_analyze':
            original_reference=(db.decode(job['payload']) or {}).get('ref_id')
            if original_reference:
                cur.execute("UPDATE reference_candidates SET state='available',analysis_job_id=NULL,mtime=NOW(6) WHERE conversation_id=%s AND ref_id=%s AND analysis_job_id=%s AND is_deleted=0",(cid,original_reference,jid))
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


def _event_progress(cur, row, stage):
    cur.execute(
        "SELECT payload FROM conversation_events WHERE conversation_id=%s AND ref_type='job' AND ref_id=%s "
        "AND kind='job.progress' AND is_deleted=0 ORDER BY seq DESC LIMIT 1",
        (row["conversation_id"], row["id"]),
    )
    latest = cur.fetchone()
    previous = db.decode(latest["payload"]) if latest else {}
    if previous.get("stage") == stage:
        obs.event("job.progress.unchanged", conversation_id=row["conversation_id"], job_id=row["id"],
                  turn_id=row["turn_id"], stage=stage)
        return False
    db.event(cur, row["conversation_id"], "job.progress", {"job_id": row["id"], "stage": stage}, row["turn_id"])
    return True


def pause(job, delay, phase=None, workspace=None, *, collection_retry=False, event_stage=None):
    with db.tx() as cur:
        if event_stage:
            cur.execute("SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE", (job["conversation_id"],))
        row = owned(cur, job, lock=True)
        pause_owned(cur, row, delay, phase, workspace, collection_retry=collection_retry, event_stage=event_stage)


def pause_owned(cur, row, delay, phase=None, workspace=None, *, collection_retry=False, event_stage=None):
    """Caller holds the original media lease; events also require its parent lock."""
    if event_stage and not row['cancel_requested']:
        _event_progress(cur, row, event_stage)
    cur.execute("UPDATE media_jobs SET lease=NULL,lease_until=NULL,next_at=NOW(6)+INTERVAL %s SECOND,"
                "phase=%s,draft_workspace=COALESCE(%s,draft_workspace),collection_retries=collection_retries+%s "
                "WHERE id=%s AND is_deleted=0", (delay, phase or row['phase'],
                db.encode(workspace) if workspace is not None else None, int(collection_retry), row['id']))
    cur.execute('SELECT next_at FROM media_jobs WHERE id=%s AND is_deleted=0', (row['id'],))
    media_queue.pause(cur, row, cur.fetchone()['next_at'], phase or row['phase'])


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


def submit(cid, lease, turn, kind, selected, args, *, analysis_operation=None, direct=None):
    if (not isinstance(args, dict) or 'quote_digest' in args
            or any(not isinstance(key,str) or key.startswith('_') for key in args)):
        raise ValueError('媒体参数不能覆盖宿主协议字段')
    args = dict(args)
    if kind == 'run_generation' and direct is None:
        raise ValueError('生成须使用当前供应商的直连报价，请重新确认')
    if direct is not None:
        from .direct_admission import Sale
        if type(direct) is not Sale or kind != 'run_generation':
            raise ValueError('直连报价只允许用于对应生成任务')
    if analysis_operation is not None and kind != 'reference_analyze':
        raise ValueError('解析操作不能提交到其他媒体类别')
    if kind == 'reference_analyze':
        from . import video_analysis
        analysis_operation = analysis_operation or {'action':'create', **args}
        video_analysis.validate(analysis_operation)
    if kind not in MEDIA | {"agent_edit"}:
        raise ValueError("该任务入口已移除；自定义处理请用 run_sandbox_task 交给沙箱 Agent")
    if kind in media_queue.DISCOVERY_KINDS:
        from .discovery_contract import validate_options
        args = validate_options(args, images=kind == 'image_search')
    for key in ("shot_ids", "upload_ids"):
        for value in args.get(key, []):
            checked_id(value)
    if args.get("target_shot_id"):
        checked_id(args["target_shot_id"])
    if kind not in {"agent_edit", "video_read", "reference_discover", "reference_analyze", "image_search"} and not selected:
        raise ValueError("请先编译计划")
    if kind == "post_assemble" and args.get("editing_preset"):
        checked_id(args["editing_preset"])
    if kind == "agent_edit":
        from .task_contract import normalize_request
        args = normalize_request({k: v for k, v in args.items() if k != 'user_request'})
        from .sandbox_agents import model_for, selected as select_harness
        if not args["instruction"].strip() or len(args["instruction"]) > 24000:
            raise ValueError("请提供 24000 字以内的任务说明")
        choice = select_harness(args.get("harness"))
        args = {**args, "harness": choice, "model": model_for(choice),
                "sandbox_template": os.environ.get("XIAOBAI_MEDIA_TEMPLATE_" + choice.upper(), "").strip()}
        if not args["model"]:
            raise ValueError("后台模型尚未配置")
    if kind == "agent_edit":
        artifact_names(args.get("expected_artifacts", []))
    if kind == "video_read" and sum(bool(args.get(field)) for field in ("asset_id", "path", "source")) != 1:
        raise ValueError("请指定一个视频素材 ID、工作区路径或镜头")
    if kind=='reference_analyze' and analysis_operation['action']=='create' and not args.get('user_confirmed'):
        raise ValueError('只有用户在后续消息或参考选择卡片中明确确认后才能解析参考视频')
    key = direct.key(cid, selected, args) if direct else db.fingerprint([turn, kind, selected, args])
    if analysis_operation and analysis_operation['action'] != 'create':
        key = db.fingerprint([turn, kind, selected, args, analysis_operation])
    with db.tx() as cur:
        row = turns.assert_running(cur, cid, turn, lease)
        if direct and row['owner_id'] != direct.batch.owner_id:
            raise ValueError('生成报价不属于当前用户')
        cur.execute("SELECT id,status,JSON_UNQUOTE(JSON_EXTRACT(payload,'$._analysis.task_id')) AS analysis_task_id,"
                    "JSON_EXTRACT(payload,'$._analysis.revision') AS analysis_revision "
                    "FROM media_jobs WHERE conversation_id=%s AND dedupe_key=%s AND is_deleted=0", (cid, key))
        existing = cur.fetchone()
        if existing:
            return {"job_id": existing["id"], "status": existing["status"],
                    **({'task_id':existing['analysis_task_id'], 'revision':int(existing['analysis_revision'])}
                       if existing['analysis_task_id'] else {})}
        if kind == "video_read":
            review = completed_review_followup(cur, cid, turn, selected, args)
            if review:
                return review
        candidate=None
        analysis_prepared = None
        analysis_source = None
        if kind == 'reference_analyze':
            analysis_prepared = video_analysis.prepare(cur,row,analysis_operation,args)
            args = analysis_prepared['args']
        if kind=='reference_analyze' and analysis_prepared['action']=='create':
            ref_id=str(args.get('ref_id') or '')
            asset_id=args.get('asset_id')
            if bool(ref_id)==bool(asset_id):raise ValueError('请选择一个联网参考候选或当前对话视频附件')
            if asset_id:
                cur.execute('SELECT media_type,name,object_ref FROM assets WHERE id=%s AND conversation_id=%s AND is_deleted=0',(asset_id,cid));asset=cur.fetchone()
                if not asset or not asset['media_type'].startswith('video/'):raise ValueError('参考分析附件必须是当前对话的视频')
            elif not re.fullmatch(r'[A-Za-z0-9:_-]{1,100}',ref_id):raise ValueError('参考候选编号无效')
            cur.execute('SELECT source,origin_turn_id,created_at,dedupe_key,payload FROM turns WHERE id=%s AND conversation_id=%s AND is_deleted=0',(turn,cid));source_turn=cur.fetchone()
            from .interactions import selection_allows_reference
            selected_reference = selection_allows_reference(cur, cid, turn, source_turn, ref_id=ref_id, asset_id=asset_id)
            if asset_id:
                if not selected_reference and (not source_turn or source_turn['source']!='user'):
                    raise ValueError('只有用户消息或参考选择卡片可以授权分析上传的视频')
            else:
                cur.execute('SELECT pk_id,ctime,state,direct_confirmed,discovery_turn_id,discovery_job_id FROM reference_candidates WHERE conversation_id=%s AND ref_id=%s AND is_deleted=0 FOR UPDATE',(cid,ref_id));candidate=cur.fetchone()
                if not candidate:raise ValueError('当前对话没有可分析的参考候选，探测结果须先通过原组卡片确认')
                later_user=bool(source_turn and source_turn['source']=='user' and source_turn['created_at']>candidate['ctime'])
                direct_followup=bool(source_turn and source_turn['source']=='media' and candidate['direct_confirmed'] and source_turn['origin_turn_id']==candidate['discovery_turn_id'])
                from .reference_dispatch import allows
                persistent_selection = allows(cur,cid,ref_id)
                if not (later_user or direct_followup or selected_reference or persistent_selection):
                    raise ValueError('请先把候选展示给用户，获得后续消息或参考选择卡片的明确确认再分析')
                if candidate['state']=='analyzing':raise ValueError('这个参考候选已经在分析中')
        manifest = db.decode(row["workspace"]) or {}
        if analysis_prepared and analysis_prepared['action']=='create':
            analysis_source = video_analysis.source_record(args,manifest,asset if args.get('asset_id') else None)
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
        media_workspace.admit(cur, cid, kind)
        if kind in {'image_search','reference_discover'}:
            from .research_selection import available_budget
            available_budget(cur,cid)
        generation_domain='video'
        jid=db.ident()
        if kind in media_workspace.KINDS:
            args['_workspace'] = media_workspace.capture(jid, cid, manifest)
        if analysis_prepared:
            args['_analysis'] = video_analysis.bind(cur,row,jid,analysis_prepared,analysis_operation,analysis_source)
        if kind in {"run_generation","post_assemble"}:
            approval_phase=args["phase"] if kind=="run_generation" else "post"
            cur.execute("SELECT id,scope,status FROM approvals WHERE id=%s AND conversation_id=%s AND run_id=%s AND phase=%s AND is_deleted=0 "
                        "FOR UPDATE", (args.get("approval_id"), cid, selected, approval_phase))
            approval=cur.fetchone()
            if not approval or approval['status']!='approved':
                raise ValueError('当前步骤需要用户确认最新方案和范围')
            scope=db.decode(approval['scope'])
            if ('direct_batch' in scope) != (direct is not None):
                raise ValueError('生成执行方式与已确认报价不一致，请重新确认')
            if direct:
                args['_direct_snapshot'] = db.decode(direct.snapshot)
                args['quote_digest'] = direct.batch.quote_digest
                args['_direct_order'] = 'direct.' + approval['id']
            from .generation_scope import require_current
            require_current(cur,cid,selected,scope)
            if kind=='run_generation':
                generation_domain=scope['domain']
                if generation_domain not in {'image','video'} or sorted(set(args.get('shot_ids',[])))!=scope['shot_ids']:
                    raise ValueError('生成对象与本次明确确认范围不一致')
                from .generation_settings import validate_role
                args['_generation_settings'] = validate_role(generation_domain, scope.get('generation_settings'))
            elif scope['domain']!='post':raise ValueError('后期合片需要独立确认')
            if scope['domain']!='image':
                from .script_confirmation import require_confirmed
                require_confirmed(cur,cid,selected)
            if scope['domain']=='video':
                from .design_reviews import require_reviewed
                require_reviewed(cur,cid,selected)
            cur.execute("UPDATE approvals SET status='consumed',consumed_job_id=%s WHERE id=%s AND is_deleted=0",(jid,approval['id']))
            from .materials import release
            release(cur,'approval',approval['id'])
        from .admission import check
        bucket = check(cur, media_queue.category(kind,generation_domain), row["owner_id"])
        context=workflow.link(cur,cid,turn)
        if kind == 'agent_edit':
            from .task_sources import capture
            args['user_request'] = capture(cur, cid, context['root_turn_id'])
        wait_seconds=configured('QUEUE_' + media_queue.category(kind,generation_domain).upper() + '_MAX_WAIT_SECONDS')
        if direct:
            wait_seconds = min(wait_seconds, direct.batch.items[0].ttl_seconds)
            if len(db.encode(args).encode()) > configured('GENERATION_INPUT_MAX_BYTES'):
                raise ValueError('生成输入过大，请减少本批目标数')
        cur.execute("INSERT INTO media_jobs(admission_bucket,id,conversation_id,owner_id,turn_id,run_id,kind,generation_domain,dedupe_key,payload,draft_workspace,trace_id,root_turn_id,root_queued_at,queue_deadline,created_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,NOW(6)+INTERVAL %s SECOND,NOW(6))",
                    (bucket, jid, cid, row["owner_id"], turn, selected or "", kind, generation_domain, key, db.encode(args), row["workspace"],
                     obs.trace_id() or db.ident(),context['root_turn_id'],context['root_queued_at'],wait_seconds))
        cur.execute('SELECT id,owner_id,kind,generation_domain,status,next_at,queue_deadline FROM media_jobs WHERE id=%s AND is_deleted=0',(jid,));media_queue.enqueue(cur,cur.fetchone())
        if candidate:
            from .research_selection import authorize_video_analysis
            from .reference_dispatch import accepted
            if not persistent_selection:
                authorize_video_analysis(cur,cid,ref_id,candidate['discovery_job_id'])
            cur.execute("UPDATE reference_candidates SET state='analyzing',analysis_job_id=%s,mtime=NOW(6) WHERE pk_id=%s",(jid,candidate['pk_id']))
            accepted(cur,cid,ref_id,jid)
        if kind == "agent_edit":
            cur.execute("INSERT INTO sandbox_agent_jobs(job_id,conversation_id,requests_left,tokens_left) VALUES (%s,%s,%s,%s)",
                        (jid,cid, configured("SANDBOX_REQUEST_BUDGET"), configured("SANDBOX_TOKEN_BUDGET")))
        from .materials import inherit
        inherit(cur,'turn',turn,'media',jid,cid)
        if kind in {'image_search', 'reference_discover'}:
            from .interactions import bind_refresh_job
            bind_refresh_job(cur, cid, turn, jid)
        if direct:
            direct.freeze(cur, row, approval['id'], scope, jid)
        db.wake_media_after_commit(cur,jid)
        metadata=workflow.timing(cur,"media_jobs",jid)
        obs.event("job.enqueued",conversation_id=cid,turn_id=turn,job_id=jid,kind=kind,queued_at=metadata.get("queued_at"),**context)
        db.event(cur, cid, "job.queued", {**context,"job_id": jid, "kind": kind, "run_id": selected, "title": args.get("title"),
                                        "queued_at": metadata.get("queued_at"), "harness": args.get("harness")}, turn)
        return {"job_id": jid, "status": "queued", **({'task_id':analysis_prepared['task_id'],
                'revision':analysis_prepared['revision']} if analysis_prepared else {})}


def expire_queued(cur, job, *, hold_expired=False):
    """Conversation and original queued job locked. Release and terminal state commit together."""
    if job['status'] != 'queued':
        raise db.LeaseLost()
    failure=Failure('queue_wait_timeout','任务排队超时，尚未开始处理','admission','需要时重新提交',True)
    if hold_expired:
        failure = Failure('credit_hold_expired','任务排队期间积分冻结已到期，已解冻','admission','请重新报价并确认')
    result = {"message": failure.message,"error":failure.public(job['id'])}
    _close_queue(cur, job, 'expired', result=result)
    publish(cur, job, "failed", result, [])
    from .materials import release
    release(cur,'media',job['id'])
    db.wake_media_after_commit(cur,job['id'])


def claim(role=None, *, admission=None):
    if role is not None and role not in media_queue.CATEGORIES:
        raise ValueError("Invalid media worker role")
    with db.tx() as cur:
        pending=media_queue.poll(cur,role,admission)
        if not pending:return None
        if 'lease' in pending:media_queue.recover_expired(cur)
        expired_ids=media_queue.expired(cur,role) if 'deadline' in pending else []
        candidates=expired_ids+media_queue.candidate(cur,role,admission)
    # A rejected candidate must release its locks before trying another owner.
    for job_id in dict.fromkeys(candidates):
        with db.tx() as cur:
            cur.execute("SELECT *,queue_deadline<=NOW(6) AS queue_expired FROM media_jobs WHERE id=%s AND is_deleted=0 AND status IN ('queued','running') "
                        "AND (lease_until IS NULL OR lease_until<=NOW(6)) FOR UPDATE SKIP LOCKED",(job_id,))
            job = cur.fetchone()
            if not job:continue
            # The candidate list is advisory. A different worker can start and
            # pause a job between discovery and the current locked read.
            expired = job['id'] in expired_ids or (job['status']=='queued' and job.get('queue_expired'))
            if expired and job['status'] != 'queued':
                continue
            if not expired and admission is not None and admission != (job['status'] == 'queued'):
                continue
            cur.changed_conversations.add(job['conversation_id'])
            if expired:
                # Cancel/status endpoints lock conversation -> media job. This
                # path discovered the job through the scheduler first, so it
                # must never wait in the reverse order. Skip and retry the
                # expiry on the next claim cycle if the conversation is busy.
                cur.execute("SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE SKIP LOCKED",
                            (job['conversation_id'],))
                if not cur.fetchone():return None
                expire_queued(cur, job)
                return None
            first_start=job["status"]=="queued"
            job["recovering"] = job["status"] == "running" and job["lease"] is not None
            job["lease"] = db.ident()
            cur.execute('SELECT NOW(6)+INTERVAL %s SECOND AS lease_until',(configured('MEDIA_LEASE_SECONDS'),));lease_until=cur.fetchone()['lease_until']
            if not media_queue.start(cur,job,job['lease'],lease_until):continue
            cur.execute("UPDATE media_jobs SET status='running',execution_bucket=%s,sandbox_bucket=%s,lease=%s,lease_until=NOW(6)+INTERVAL %s SECOND,"
                        "started_at=COALESCE(started_at,NOW(6)) WHERE id=%s AND is_deleted=0", (job["execution_bucket"], job["sandbox_bucket"], job["lease"], configured("MEDIA_LEASE_SECONDS"), job["id"]))
            job.update(workflow.timing(cur,'media_jobs',job['id']));job.update(workflow.stored(cur,job['conversation_id'],job['turn_id'],job))
            job['first_start']=first_start
            return job
    return None


def started(job):
    with db.tx() as cur:
        cur.execute('SELECT owner_id,next_seq FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE',(job['conversation_id'],))
        conversation=cur.fetchone()
        owned(cur,job,lock=True)
        from .priority_cache import stage_activity
        stage_activity(cur,job['conversation_id'],conversation['owner_id'],conversation['next_seq']-1,True,'media:'+job['id'])
        if not (job.get('first_start') or job.get('recovering')):return
        cur.execute("SELECT seq FROM conversation_events WHERE conversation_id=%s AND ref_type='job' AND ref_id=%s AND kind='job.started' AND is_deleted=0 LIMIT 1",(job['conversation_id'],job['id']))
        if cur.fetchone():return
        db.event(cur,job['conversation_id'],'job.started',{'job_id':job['id'],'kind':job['kind'],**{key:job.get(key) for key in ('root_turn_id','root_queued_at','queued_at','processing_started_at','queue_wait_ms')}},job['turn_id'])


def phase(job, value):
    with db.tx() as cur:
        row = owned(cur, job, lock=True)
        if row["phase"] != value:
            cur.execute("UPDATE media_jobs SET phase=%s WHERE id=%s AND is_deleted=0", (value, job["id"]))


def progress(job, stage, *, item_id=None, percent=None, message=None, transaction=None,
             cancel_notice=False, delivery_receipt=False):
    cid = job.get("conversation_id")
    if not cid:
        cid = lookup_conversation(job)
    with (transaction or db.tx)() as cur:
        cur.execute("SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE", (cid,))
        row = owned(cur, job, lock=True)
        # A committed cancellation suppresses normal progress. Only the
        # original pending-task notice or an atomic direct delivery can pass.
        if row["cancel_requested"]:
            pending = cancel_notice and stage == 'provider_waiting'
            delivered = delivery_receipt and stage == 'publishing' and transaction is not None
            if not (item_id and (pending or delivered) and is_direct(row)):
                return
        if row["status"] == "running":
            counts={}
            if row['kind']=='run_generation' and (stage.startswith('provider_') or stage=='artifact_downloading'):
                from .generation_progress import counts as generation_counts
                counts=generation_counts(cur,job['id'])
            cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND ref_type='job' AND ref_id=%s "
                        "AND kind='job.progress' AND is_deleted=0 ORDER BY seq DESC LIMIT 1",(cid,job['id']))
            latest=cur.fetchone();previous=db.decode(latest['payload']) if latest else {}
            comparable=previous
            if item_id and previous.get('item_id')!=item_id:
                cur.execute("SELECT payload FROM conversation_events FORCE INDEX(ix_event_progress_item) WHERE conversation_id=%s AND ref_type='job' AND ref_id=%s "
                            "AND kind='job.progress' AND is_deleted=0 AND progress_item_hash=UNHEX(SHA2(%s,256)) "
                            "AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.item_id'))=%s ORDER BY seq DESC LIMIT 1",(cid,job['id'],item_id,item_id))
                latest_item=cur.fetchone();comparable=db.decode(latest_item['payload']) if latest_item else {}
            metadata=workflow.timing(cur,'media_jobs',job['id']);context=workflow.stored(cur,cid,row['turn_id'],row)
            display=workflow.media_phase(stage)
            if (stage in {'workspace_preparing', 'processing_inputs'}
                    and (previous.get('display_phase') in {'generating', 'waiting_capacity'}
                         or row['kind'] == 'run_generation' and previous.get('display_phase') == 'collecting')):
                obs.event('job.attempt.phase',conversation_id=cid,job_id=job['id'],turn_id=row['turn_id'],stage=stage,**context)
                return
            since=previous.get('phase_started_at') if previous.get('display_phase')==display else None
            since=since or metadata['observed_at']
            payload={'job_id':job['id'],'stage':stage,'display_phase':display,'phase_started_at':since,
                     'phase_elapsed_ms':max(0,metadata['observed_at']-since),'item_id':item_id,
                     'percent':percent,'generation_counts':counts,'message':message,**metadata,**context}
            if row['kind'] == 'run_generation':
                if cancel_notice and row['cancel_requested'] and stage == 'provider_waiting':
                    payload['cancel_notice'] = True
                # Keep per-item timing across interleaved polls and worker takeovers.
                start = None
                if comparable.get('stage') == stage and comparable.get('item_id') == item_id:
                    start = comparable.get('stage_started_at') or comparable.get('observed_at') or comparable.get('at')
                now = metadata['observed_at']
                payload['stage_started_at'] = start if type(start) is int and 0 < start <= now else now
            if all(comparable.get(key)==payload.get(key) for key in ('stage','display_phase','item_id','percent','generation_counts','message','cancel_notice')):
                obs.event('job.progress.unchanged',conversation_id=cid,job_id=job['id'],turn_id=row['turn_id'],stage=stage,**context)
                return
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
    cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND ref_type='job' AND ref_id=%s AND kind='job.progress' AND is_deleted=0 ORDER BY seq DESC LIMIT 400",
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


def _error_label(value, fallback):
    return value if isinstance(value, str) and re.fullmatch('[a-z][a-z0-9_]{0,63}', value) else fallback


def _publication_diagnostic(failure, original):
    diagnostic = dict(error_code=failure.code, error_phase=failure.phase, reason=failure.code,
                      side_effect_state=failure.side_effect_state, result_count=0)
    if isinstance(original, dict):
        effect = original.get('side_effect_state')
        diagnostic['side_effect_state'] = effect if effect in ('none','unknown','completed','accepted') else 'unknown'
        code = _error_label(original.get('code'), None)
        if code:
            diagnostic['original_error_code'] = code
    return diagnostic


def publish(cur, job, outcome, result, assets, *, script_diagnostic=None, diagnostic=None, provider_diagnostic=None):
    cid, jid = job["conversation_id"], job["id"]
    metrics=workflow.timing(cur,'media_jobs',jid);context=workflow.stored(cur,cid,job['turn_id'],job)
    finished=metrics['observed_at']
    if metrics.get('processing_started_at') is None and metrics.get('queued_at') is not None:metrics['queue_wait_ms']=max(0,finished-metrics['queued_at'])
    payload={"job_id":jid,"kind":job['kind'],"status":outcome,"run_id":job['run_id'],"result":result,"assets":assets,
             **metrics,**context,'processing_elapsed_ms':workflow.processing_elapsed(metrics,finished),
             'workflow_elapsed_ms':max(0,finished-context['root_queued_at']) if context.get('root_queued_at') is not None else None}
    if outcome == 'failed' and diagnostic is None:
        error = result.get('error') if isinstance(result, dict) else None
        if not isinstance(error, dict):
            error = {}
        phase = 'video_analysis' if job['kind']=='reference_analyze' else 'media'
        code = _error_label(error.get('code'), 'media_job_failed')
        diagnostic = _publication_diagnostic(Failure(code, '', _error_label(error.get('phase'), phase)), error)
        diagnostic.pop('original_error_code', None)
    obs.event('job.result.prepared',conversation_id=cid,turn_id=job['turn_id'],job_id=jid,status=outcome,kind=job['kind'],**(diagnostic or {}),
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
    continuation = {**payload, "origin_turn_id": job["turn_id"]}
    if provider_diagnostic is not None:
        continuation['untrusted_diagnostic'] = db.decode(db.encode(provider_diagnostic))
    if job['kind'] == 'edit_script' and outcome == 'failed' and script_diagnostic:
        continuation['script_diagnostic'] = script_diagnostic
    from .interactions import refresh_result, transfer_refresh
    refresh = refresh_result(cur, cid, jid, outcome)
    if refresh:
        continuation['interaction_refresh'] = refresh
    tid = db.enqueue(cur, cid, "media:" + jid, "media", continuation,
                     trace_id=job.get("trace_id") or jid)
    transfer_refresh(cur, cid, jid, tid, refresh)


def finish(job, *, result, manifest=None, outputs=(), failed=False, clean=False, revision=None,
           script_diagnostic=None, plan_metadata=None, analysis_result=None, storage_error=None):
    cid, jid = job["conversation_id"], job["id"]
    outcome = "failed" if failed else "completed"
    if script_diagnostic:
        from .edit_diagnostics import continuation
        script_diagnostic = continuation(script_diagnostic)
    with db.tx() as cur:
        cur.execute("SELECT id,workspace,owner_id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE", (cid,))
        parent=cur.fetchone()
        parent_exists=parent is not None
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
                cur.execute('SELECT next_at FROM media_jobs WHERE id=%s AND is_deleted=0',(jid,));media_queue.pause(cur,current,cur.fetchone()['next_at'],'cancel_cleanup')
                return "cancelling"
            outcome = "cancelled"
            result = {**result, "message": (
                "已停止续拍，已提交的上游任务已核对，已获得的产物已保留"
                if current["kind"] == "run_generation" and outputs else "任务已取消"
            )}
        if current["kind"] in {"agent_edit", "edit_script"}:
            result = {**result, "execution": execution_summary(cur, job, outputs)}
        diagnostic = None
        workspace_changes = None
        retained_manifest = None
        if current['kind']=='reference_analyze':
            from . import video_analysis
            if analysis_result is not None:
                video_analysis.validate_result(current,analysis_result)
            elif outcome=='completed':
                error = video_analysis.failure('video_analysis_result_missing',
                    '解析归档尚未完成，原模型请求不会重发',effect='completed').failure
                diagnostic = _publication_diagnostic(error, None)
                result = {**result,'error':error.public(),'message':error.message}
                outcome = 'failed'
        if current['kind'] in media_workspace.KINDS:
            if not parent_exists:outputs = ()
            if manifest is not None:
                try:
                    if parent_exists:
                        base = media_workspace.original((db.decode(current['payload']) or {}).get('_workspace'), jid, cid)
                        manifest, workspace_changes = media_workspace.merge(base, manifest, db.decode(parent['workspace']) or {})
                    else:
                        media_workspace.bounded(manifest)
                        retained_manifest, manifest = manifest, None
                except media_workspace.Conflict as error:
                    retained_manifest, manifest = manifest, None
                    try:media_workspace.bounded(retained_manifest)
                    except media_workspace.Conflict:retained_manifest=None
                    failure = Failure(error.code, '工作区发生冲突或超出发布边界，未覆盖现有文件；原请求记录保留',
                                      'workspace_publish', '请查看原任务结果；不会重新请求模型', False, 'completed')
                    # A local publishing error never erases an original unknown
                    # request fact or changes the billing status of that call.
                    diagnostic = _publication_diagnostic(failure, result.get('error'))
                    result = {**result, 'publication_error': failure.public()}
                    if not result.get('error'):
                        result.update(message=failure.message, error=failure.public())
                    if outcome != 'cancelled':outcome = 'failed'
        if parent_exists and current['kind'] in {'image_search','reference_discover'} and outcome=='completed':
            from .research_selection import record_completion
            result=record_completion(cur,current,result)
        if parent_exists and current['kind']=='reference_discover' and outcome=='completed' and not result.get('probe'):
            candidates=list(result.get('video_candidates') or [])[:5]
            if result.get('ref_id'):candidates.append({'ref_id':result['ref_id']})
            candidate_rows = []
            direct = int(bool((db.decode(current['payload']) or {}).get('direct_analyze')))
            for item in candidates:
                ref_id=str(item.get('ref_id') or '')
                if re.fullmatch(r'[A-Za-z0-9:_-]{1,100}',ref_id):
                    candidate_rows.append((cid,ref_id,jid,current['turn_id'],direct))
            if candidate_rows:
                cur.executemany("INSERT INTO reference_candidates(conversation_id,ref_id,discovery_job_id,discovery_turn_id,direct_confirmed,state) VALUES(%s,%s,%s,%s,%s,'available') "
                                "ON DUPLICATE KEY UPDATE discovery_job_id=IF(state IN ('analyzing','analyzed') OR direct_confirmed=1,discovery_job_id,VALUES(discovery_job_id)),"
                                "discovery_turn_id=IF(state IN ('analyzing','analyzed') OR direct_confirmed=1,discovery_turn_id,VALUES(discovery_turn_id)),"
                                "direct_confirmed=IF(state IN ('analyzing','analyzed') OR direct_confirmed=1,direct_confirmed,VALUES(direct_confirmed)),"
                                "analysis_job_id=IF(state IN ('analyzing','analyzed') OR direct_confirmed=1,analysis_job_id,NULL),"
                                "state=IF(state IN ('analyzing','analyzed') OR direct_confirmed=1,state,'available'),is_deleted=0,mtime=NOW(6)",
                                candidate_rows)
        if current['kind']=='reference_analyze':
            if parent_exists and analysis_result is not None:
                video_analysis.publish(cur,current,analysis_result,advance=outcome=='completed')
            original_reference=(db.decode(current['payload']) or {}).get('ref_id')
            if parent_exists and original_reference:
                # Submit binds one exact original reference. Attachment-only
                # analysis has no candidate; late completion cannot settle a
                # candidate that has since been bound to another job.
                cur.execute("UPDATE reference_candidates SET state=%s,mtime=NOW(6) WHERE conversation_id=%s AND ref_id=%s AND analysis_job_id=%s AND is_deleted=0",
                            ('analyzed' if outcome=='completed' else 'available',cid,original_reference,jid))
        final_phase="done" if clean or not current["allocation_deadline"] else "cleanup"
        if final_phase == 'cleanup':
            cur.priority_cleanup.add(jid)
        if not cur.execute("UPDATE media_jobs SET status=%s,phase=%s,result=%s,lease=NULL,lease_until=NULL,finished_at=NOW(6), "
                           "next_at=NOW(6),draft_workspace=COALESCE(%s,draft_workspace) WHERE id=%s AND lease=%s AND lease_until>NOW(6) AND is_deleted=0",
                           (outcome, final_phase,
                            db.encode(result), db.encode(retained_manifest) if retained_manifest is not None else None,
                            jid, job["lease"])):
            raise db.LeaseLost()
        media_queue.finish(cur,current,cleanup=final_phase=='cleanup')
        if current["kind"] == "agent_edit":
            from .sandbox_authority import revoke
            revoke(cur,jid)
        if manifest is not None:
            cur.execute("UPDATE conversations SET workspace=%s WHERE id=%s AND is_deleted=0", (db.encode(manifest), cid))
            from . import workspace_projection
            if workspace_changes is not None:workspace_projection.apply_changes(cur, cid, workspace_changes)
            else:workspace_projection.replace(cur, cid, manifest)
            if plan_metadata is not None:
                from . import script_confirmation, generation_scope
                creative,generation=plan_metadata
                if creative:script_confirmation.sync(cur,cid,creative)
                review_targets=[]
                if current['kind']=='run_generation' and current['generation_domain']=='image':
                    completed_designs=result.get('design_results') or []
                    if not isinstance(completed_designs,list) or len(completed_designs)>100:
                        raise ValueError('设计图发布结果超过协议边界')
                    review_targets=[item['design_id'] for item in completed_designs
                                    if isinstance(item,dict) and item.get('status')=='completed' and item.get('design_id')]
                generation_scope.sync(cur,cid,generation,source_job_id=jid,source_targets=review_targets)
        assets = []
        asset_rows = []
        for name, media_type, ref in outputs:
            asset_id = db.ident()
            asset_rows.append((asset_id,cid,name,media_type,db.encode(ref)))
            assets.append({"id": asset_id, "name": name, "media_type": media_type,
                           "url": f"./api/conversations/{cid}/assets/{asset_id}"})
        if asset_rows:
            cur.executemany("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) "
                            "VALUES (%s,%s,%s,%s,%s)", asset_rows)
        # A deleted discovery parent retains its original result and releases
        # the original slot, but cannot publish events or schedule a new turn.
        if parent_exists or current['kind'] not in media_workspace.KINDS:
            private = None
            if outcome == 'failed' and storage_error is not None:
                from .storage_failures import authorized
                private = authorized(storage_error, job, current, parent, result)
            publish(cur, job, outcome, result, assets, script_diagnostic=script_diagnostic,
                    diagnostic=diagnostic, provider_diagnostic=private)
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
            _event_progress(cur, row, stage)
        cur.execute("UPDATE media_jobs SET lease=NULL,lease_until=NULL,next_at=NOW(6)+INTERVAL %s SECOND "
                    "WHERE id=%s AND is_deleted=0", (configured("MEDIA_RETRY_SECONDS"), job["id"]))
        cur.execute('SELECT next_at FROM media_jobs WHERE id=%s AND is_deleted=0',(job['id'],));media_queue.pause(cur,row,cur.fetchone()['next_at'],row['phase'])
        return True

"""Durable submission receipts for UpDream generation."""
from contextlib import ExitStack
import hashlib
import os
import re
import subprocess
from time import monotonic

from . import db, media, telemetry as obs, video_policy
from .errors import record,Failure,OperationError,safe_reason,exception_site
from .runtime_config import OPTIONS, value

# UpDream CLI error contracts, not a generic rule for arbitrary providers or HTTP 4xx.
# Unknown/new codes must not silently authorize another paid submission.
REJECTIONS = {"AUTH_INVALID", "PERMISSION_DENIED", "INVALID_ARGUMENT", "INSUFFICIENT_CREDIT",
              "CONTENT_POLICY", "FACE_AUDIT_REJECTED", "REFERENCE_MISMATCH", "RATE_LIMITED", "UPGRADE_REQUIRED"}
QUERY_UNKNOWN = {"NETWORK_ERROR", "TASK_TIMEOUT", "UPSTREAM_ERROR", "SERVICE_UNAVAILABLE", "INTERRUPTED"}
ACTIVE = {"pending", "processing", "running", "queued", "creating"}
SUCCESS = {"completed", "succeeded", "success", "done"}
TERMINAL_ERROR = {"failed", "error", "cancelled", "canceled"}


def response(code, task_id=None):
    return {"ok": False, "error": {"code": code, "data": {"task_id": task_id} if task_id else {}}}


def task_data(reply):
    data = record(reply.get("data"))
    task = record(data.get("task"))
    return data, data.get("task_id") or task.get("task_id") or task.get("id")


def matches_task(data, expected):
    # The CLI accepts flat and nested receipts. Check every explicit identity,
    # including nested fields when the flat task number looks correct.
    task = record(data.get('task'))
    return all(value is None or type(value) in (str, int) and str(value) == str(expected)
               for value in (data.get('task_id'), task.get('task_id'), task.get('id')))


def reply_matches_task(reply, expected):
    error = record(reply.get('error'))
    return all(matches_task(part, expected) for part in (
        record(reply.get('data')), error, record(error.get('data'))))


def submission_task(reply):
    """A conflicting or malformed identity cannot prove acceptance or refusal."""
    error = record(reply.get('error'))
    for part in (record(reply.get('data')), record(error.get('data')), error):
        task = record(part.get('task'))
        for value in (part.get('task_id'), task.get('task_id'), task.get('id')):
            if value is None:
                continue
            if (type(value) not in (str, int) or not str(value).strip() or len(str(value)) > 128
                    or not reply_matches_task(reply, value)):
                return {}, None, True
            return part, str(value), False
    return record(error.get('data')), None, False


def error_code(error):
    code = record(error).get("code")
    return code if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{1,47}", code) else None


class LocalStartFailure(dict):
    """Only local exec failures carry this type. JSON from upstream cannot assert it."""

    def __init__(self):
        super().__init__(ok=False, error={'code': 'CLI_START_FAILED', 'message': '生成工具未能启动'})


def submission_error(reply):
    """Normalize an unaccepted UpDream submission using structured evidence only.

    Call only after checking for an original task ID. A task receipt wins over
    rejection metadata. Text, missing IDs and an HTTP status alone prove nothing.
    """
    if isinstance(reply, LocalStartFailure):
        return 'CLI_START_FAILED', {}
    error=record(reply.get('error'));code=error_code(error)
    status=error.get('http_status')
    backend=error_code({'code':record(error.get('details')).get('backend_code')})
    evidence={}
    if type(status) is int and 100<=status<=599:evidence['http_status']=status
    if backend:evidence['backend_code']=backend
    if evidence and code:evidence['cli_code']=code
    for data in (record(reply.get('data')),record(error.get('data'))):
        task=record(data.get('task')) or data
        if str(task.get('status') or '').lower() in SUCCESS | TERMINAL_ERROR | ACTIVE:
            return None,evidence
    if reply.get('ok') is not False:return None,evidence
    # The provider rejects this request before dispatch and exposes no task ID.
    # The installed CLI deliberately maps 429 to UPSTREAM_ERROR, retaining this code.
    if code=='UPSTREAM_ERROR' and backend=='VIDEO_QUEUE_FULL' and status==429:
        return 'PROVIDER_QUEUE_FULL',evidence
    if code in REJECTIONS and (status is None or type(status) is int and (status==0 or 400<=status<500)):
        return code,evidence
    return None,evidence


def request_key(job_id,kind,item_id,tier):
    return hashlib.sha256(f"xiaobai:{job_id}:{kind}:{item_id}:{tier}".encode()).hexdigest()


def receipt_fields(data):
    task = record(data.get("task"))
    receipt = {}
    for values in (data, task, record(data.get("billing")), record(task.get("billing"))):
        for key in ("node_id", "credit_cost", "credits_charged", "consumed_credits", "cost_credits",
                    "refund_credits", "charge_status", "billing_status"):
            value = values.get(key)
            if value is not None and type(value) in (int, float, str) and len(str(value)) < 100:
                receipt[key] = value
    return receipt


def response_reason(reply):
    """Read fixed error fields only; never serialize commands or response bodies."""
    error=record(reply.get('error'))
    data=record(reply.get('data'))
    details=record(error.get('data'))
    task=record(data.get('task')) or record(details.get('task')) or data or details
    reasons=[]
    # Task queries also expose a string error, unlike submission error objects.
    # This is diagnostic text only and must never decide rejection or replay.
    for source in ({'message':task.get('error')} if isinstance(task.get('error'),str) else record(task.get('error')),error,details,task):
        for name in ('message','reason','detail'):
            text=source.get(name)
            if isinstance(text,str):
                text=re.split(r'''(?i)\b(?:prompt|messages|input|output|stdout|stderr)["']?\s*[:=]''',text[:8192],maxsplit=1)[0]
            reason=safe_reason(text)
            if reason and reason not in reasons:reasons.append(reason)
    from .media_errors import safe_reason_excerpt
    return safe_reason_excerpt(' | '.join(reasons)[:280])


def private_failure(reply, original_code, task=None):
    """Bounded evidence only. Never use it to decide state or replay."""
    info = {}
    if original_code:
        info['original_code'] = original_code
    detail = response_reason(reply)
    if detail:
        info['reason'] = detail
        info['excerpt'] = True
    sources = (record(task), record(record(task).get('error')), record(reply.get('error')))
    for source in sources:
        for part in (source, record(source.get('details')), record(source.get('data'))):
            value = part.get('provider_error_code', part.get('ErrCode'))
            if type(value) is int and 0 < value < 10**10:
                info.setdefault('provider_code', str(value))
            elif isinstance(value, str) and re.fullmatch('[A-Z0-9_]{1,64}', value):
                info.setdefault('provider_code', value)
            value = part.get('provider_error_type') or part.get('reason_code') or record(part.get('Error')).get('Type')
            if isinstance(value, str) and re.fullmatch('[A-Z][A-Z0-9_]{1,63}', value):
                info.setdefault('provider_type', value)
    return info


def invoke(runner,command,phase,**fields):
    started=monotonic()
    try:
        reply=runner(command)
    except Exception as error:
        # Subprocess exception strings include argv/stdout/stderr. Record only
        # bounded types/sites and numeric diagnostics; preserve the exception.
        details={}
        if isinstance(error,subprocess.TimeoutExpired):details['timeout_seconds']=error.timeout
        if isinstance(error,subprocess.CalledProcessError):details['exit_code']=error.returncode
        if isinstance(error,OSError):details['errno']=error.errno
        obs.event('provider.'+phase+'.end',status='unknown' if phase=='submit' else 'accepted',
                  outcome='exception',error_code='PROVIDER_CALL_FAILED',error_type=type(error).__name__[:120],
                  frames=exception_site(error),duration_ms=round((monotonic()-started)*1000),**fields,**details)
        raise
    if not isinstance(reply,dict):
        obs.event('provider.response.invalid',phase=phase,error_code='PROVIDER_INVALID_RESPONSE',
                  error_type=type(reply).__name__[:120],**fields)
    return record(reply)


def persist_receipt(job,key,*,project_id=None,provider_task_id=None,**fields):
    try:
        return remember(job,key,**fields)
    except Exception as error:
        obs.event('provider.receipt.failed',provider_project_id=project_id,phase='receipt_persistence',error_type=type(error).__name__[:120],
                  provider_job_id=provider_task_id or fields.get('task_id'),
                  frames=exception_site(error),status=fields.get('state'))
        raise


def recorded_project(job):
    with db.tx() as cur:
        media.owned(cur, job)
        cur.execute("SELECT project_id FROM provider_attempts WHERE job_id=%s AND project_id IS NOT NULL AND is_deleted=0 LIMIT 1",
                    (job["id"],))
        row = cur.fetchone()
    return row["project_id"] if row else None


def unresolved_for_conversation(cur, conversation_id):
    # UI deletion does not settle an external request. Include legacy archived
    # attempts, and use a covering conversation/state index rather than scan
    # the conversation's terminal history. Terminal states never reopen here.
    probe = ("(SELECT pk_id FROM provider_attempts FORCE INDEX (ix_provider_conversation_state) "
             "WHERE conversation_id=%s AND state=%s LIMIT 1)")
    cur.execute(' UNION ALL '.join([probe]*3) + ' LIMIT 1',
                (conversation_id,'submitting',conversation_id,'accepted',conversation_id,'unknown'))
    return cur.fetchone() is not None


def remember(job, key, *, task_id=None, state, error=None, receipt=None):
    with db.tx() as cur:
        if state=='rejected':
            # A late definitive refusal settles the original external request;
            # it cannot advance the parent or require its now-expired lease.
            cur.execute('SELECT task_id,state,receipt FROM provider_attempts WHERE job_id=%s AND request_key=%s FOR UPDATE',
                        (job['id'],key))
            original=cur.fetchone()
            if not original:raise db.LeaseLost()
            if original['task_id'] is not None or original['state']=='accepted':
                raise OperationError(Failure('provider_receipt_conflict','生成回执与原请求记录不一致','reconciliation',
                    '核对原请求和上游任务，不能覆盖原任务或重新提交',False,'unknown'))
            if original['state'] in {'closed_unknown','expired_unknown'}:
                previous=record(db.decode(original['receipt']))
                evidence={k:v for k,v in (receipt or {}).items() if k not in previous}
                if 'late_submission_rejection' not in previous:
                    evidence['late_submission_rejection']={'code':error}
                cur.execute('UPDATE provider_attempts SET receipt=JSON_MERGE_PATCH(COALESCE(receipt,JSON_OBJECT()),%s) '
                            'WHERE job_id=%s AND request_key=%s',(db.encode(evidence),job['id'],key))
                return
            if original['state'] not in {'submitting','unknown'}:return
            cur.execute('UPDATE provider_attempts SET state=%s,error_code=%s,'
                        'receipt=JSON_MERGE_PATCH(COALESCE(receipt,JSON_OBJECT()),%s),'
                        'reconcile_token=NULL,reconcile_at=NULL WHERE job_id=%s AND request_key=%s',
                        ('rejected',error,db.encode(receipt or {}),job['id'],key))
            return
        if state=='accepted' and task_id:
            # Acceptance is a receipt for the original durable request, not
            # authorization for the expired worker to advance the current job.
            # Keep it even after takeover, so recovery can query the same task.
            # Archiving a settled conversation must not discard a late receipt
            # for its immutable request identity or reopen its business rows.
            cur.execute('SELECT task_id,state,receipt FROM provider_attempts WHERE job_id=%s AND request_key=%s FOR UPDATE',(job['id'],key))
            attempt=cur.fetchone()
            if not attempt:raise db.LeaseLost()
            if ((attempt['task_id'] is not None and str(attempt['task_id'])!=str(task_id)) or attempt['state']=='rejected'):
                raise OperationError(Failure('provider_receipt_conflict','生成回执与原请求记录不一致','reconciliation',
                    '核对原请求和上游任务，不能覆盖原任务或重新提交',False,'unknown'))
            terminal=attempt['state'] in {'completed','failed','closed_unknown','expired_unknown'}
            previous=record(db.decode(attempt['receipt']))
            patch={k:v for k,v in (receipt or {}).items() if not terminal or k not in previous}
            next_state='accepted' if attempt['state'] in {'submitting','unknown'} else attempt['state']
            cur.execute('UPDATE provider_attempts SET task_id=COALESCE(task_id,%s),state=%s,'
                        'receipt=JSON_MERGE_PATCH(COALESCE(receipt,JSON_OBJECT()),%s) WHERE job_id=%s AND request_key=%s',
                        (str(task_id),next_state,db.encode(patch),job['id'],key))
            return
        media.owned(cur, job, lock=True)
        cur.execute('SELECT state,receipt FROM provider_attempts WHERE job_id=%s AND request_key=%s FOR UPDATE',
                    (job['id'],key))
        original=cur.fetchone()
        if original and original['state'] in {'completed','failed','closed_unknown','expired_unknown'}:
            prior=record(db.decode(original['receipt']))
            patch={k:v for k,v in (receipt or {}).items() if k not in prior}
            if patch:
                cur.execute('UPDATE provider_attempts SET receipt=JSON_MERGE_PATCH(COALESCE(receipt,JSON_OBJECT()),%s) '
                            'WHERE job_id=%s AND request_key=%s',(db.encode(patch),job['id'],key))
            return
        cur.execute("UPDATE provider_attempts SET task_id=COALESCE(%s,task_id),state=%s,error_code=%s,"
                    "receipt=JSON_MERGE_PATCH(COALESCE(receipt,JSON_OBJECT()),%s) "
                    "WHERE job_id=%s AND request_key=%s AND is_deleted=0", (task_id, state, error, db.encode(receipt or {}), job["id"], key))


def attempts(job):
    maximum = 3 * OPTIONS['GENERATION_SCOPE_TARGET_LIMIT'][2]
    with db.tx() as cur:
        media.owned(cur, job)
        cur.execute("SELECT request_key,item_id,media_kind,task_id,state,error_code,receipt FROM provider_attempts "
                    "WHERE job_id=%s AND is_deleted=0 ORDER BY request_key LIMIT %s", (job["id"], maximum + 1))
        rows = cur.fetchall()
        if len(rows) > maximum:
            raise ValueError('原生成请求数量超过回收边界，保留原任务供核查')
        return [{**row, "receipt": db.decode(row["receipt"]) or {}}
                for row in sorted(rows, key=lambda row: (row['item_id'], row['request_key']))]


def remember_partial(job,key,receipt,*,submission_diagnostic=None):
    """After lease loss, enrich the original receipt without advancing any state."""
    receipt=receipt_fields(receipt)
    if submission_diagnostic:
        receipt['submission_diagnostic'] = submission_diagnostic
    if not receipt:return
    with db.tx() as cur:
        cur.execute('SELECT receipt FROM provider_attempts WHERE job_id=%s AND request_key=%s FOR UPDATE',
                    (job['id'],key))
        row=cur.fetchone()
        if not row:raise db.LeaseLost()
        previous=record(db.decode(row['receipt']))
        if (previous.get('node_id') is not None and receipt.get('node_id') is not None
                and str(previous['node_id'])!=str(receipt['node_id'])):
            raise OperationError(Failure('provider_receipt_conflict','生成回执与原请求记录不一致','reconciliation',
                '核对原请求和上游节点，不能覆盖原记录或重新提交',False,'unknown'))
        patch={key:val for key,val in receipt.items() if key not in previous}
        if patch:
            cur.execute('UPDATE provider_attempts SET receipt=JSON_MERGE_PATCH(COALESCE(receipt,JSON_OBJECT()),%s) '
                        'WHERE job_id=%s AND request_key=%s',(db.encode(patch),job['id'],key))


def pending_attempts(job):
    with db.tx() as cur:
        media.owned(cur, job)
        cur.execute("SELECT state,COUNT(*) AS n FROM provider_attempts WHERE job_id=%s AND is_deleted=0 "
                    "AND state IN ('submitting','unknown','accepted') GROUP BY state", (job["id"],))
        return {row["state"]: row["n"] for row in cur.fetchall()}


def _request_intent(job, key, kind, item_id, cmd, project, continuation, existing_only, input_ref=None, *, video_input=None, unchanged=False, duplicate=False):
    """Short original-lock transaction; object I/O happens between two checks."""
    capacity = None
    with db.tx() as cur:
        row = media.owned(cur, job, lock=True)
        cur.execute("SELECT task_id,state,error_code,project_id,receipt,TIMESTAMPDIFF(MICROSECOND,created_at,NOW(6))/1000 AS attempt_age_ms FROM provider_attempts WHERE job_id=%s AND request_key=%s AND is_deleted=0",
                    (job["id"], key))
        recorded = cur.fetchone()
        if recorded is not None:
            return recorded, None
        if unchanged:
            return None, response(video_policy.UNCHANGED)
        if duplicate and kind == 'video':
            return None, {'ok':False, 'duplicate_video_route':True}
        if existing_only:
            obs.event('provider.original_missing', level=40, media_kind=kind, item_id=item_id,
                      error_code='provider_submission_unknown', error_phase='reconciliation',
                      side_effect_state='unknown',
                      reason='Original request ledger is missing; recovery cannot create a new request',
                      expected_rows=1, actual_rows=0)
            return None, response('SUBMISSION_UNKNOWN')
        if row["cancel_requested"] or os.getenv("XIAOBAI_MEDIA_RECOVERY_ONLY"):
            return None, response("GENERATION_NOT_SUBMITTED")
        from .generation_scope import require_provider_target
        from .generation_settings import provider_model
        from .provider_capacity import blocked
        require_provider_target(cur, row, kind, item_id)
        provider_model(cur, row, kind, cmd)
        if input_ref is not None:
            from .external_reconciliation import lookup_identity, release_seconds
            identity = lookup_identity(kind, key, cmd)
            identity['generation_input_ref'] = input_ref
            if kind == 'video' and video_input:
                identity['video_input'] = video_input
            if continuation is not None:
                from .video_continuation import receipt_binding
                identity['continuation'] = receipt_binding(continuation, job['id'])
            encoded = db.encode(identity)
            duration = release_seconds(kind)
        capacity = blocked(cur, kind)
        if not capacity and input_ref is not None:
            cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,project_id,conversation_id,"
                        "receipt,reconcile_at,unconfirmed_until) VALUES (%s,%s,%s,%s,%s,%s,%s,"
                        "NOW(6)+INTERVAL 30 SECOND,NOW(6)+INTERVAL %s SECOND)",
                        (job['id'],key,kind,item_id,project,row['conversation_id'],encoded,duration))
    if capacity:
        reason, current, limit = capacity
        obs.event('provider.capacity_wait',media_kind=kind,item_id=item_id,reason=reason,current=current,limit=limit)
        media.progress(job,'provider_capacity_wait',item_id=item_id,message='正在等待生成名额')
        return None, response('PROVIDER_CAPACITY')
    return None, None


def submit_and_wait(cmd, item_id, tier, runner, *, continuation=None, existing_only=False, take_input=None, unchanged=False, duplicate=False):
    job = {"id": os.environ["XIAOBAI_MEDIA_JOB_ID"], "lease": os.environ["XIAOBAI_MEDIA_JOB_LEASE"]}
    kind = cmd[cmd.index("generate") + 1]
    project = cmd[cmd.index("--project") + 1] if "--project" in cmd else None
    key = request_key(job['id'],kind,item_id,tier)
    with obs.bind(trace_id=os.getenv("XIAOBAI_TRACE_ID"), job_id=job["id"],request_key=key,
                  tier=str(tier)[:100],provider_project_id=project), ExitStack() as resources:
        recorded, refusal = _request_intent(job,key,kind,item_id,cmd,project,continuation,existing_only,unchanged=unchanged,duplicate=duplicate)
        if refusal is not None:
            return refusal
        input_ref = None
        video_input = {}
        if recorded is None:
            from .generation_inputs import prepared
            try:
                input_ref, cmd = resources.enter_context(prepared(cmd,job['id'],key,kind,item_id,tier,
                                                                  take_input=take_input,video_input=video_input))
            except (ValueError, OSError) as error:
                raise OperationError(Failure('generation_input_invalid', '生成输入未能冻结，尚未提交生成',
                                            'generation_input', '检查输入格式、大小及原参数文件后重试',
                                            False, 'none')) from error
            # Stage describes preparation only. The following transaction
            # still has to authorize the send and commit the original intent.
            media.progress(job, 'provider_submitting', item_id=item_id)
            recorded, refusal = _request_intent(job,key,kind,item_id,cmd,project,continuation,existing_only,
                                                input_ref,video_input=video_input)
            if refusal is not None:
                return refusal
        if recorded and recorded['state'] in {'submitting', 'unknown', 'closed_unknown', 'expired_unknown'}:
            # A successor has no proof that the original request arrived.
            media.progress(job, 'provider_unconfirmed', item_id=item_id)
        reply = _submit_or_collect(job,key,kind,item_id,cmd,project,runner,recorded,input_ref,video_input)
        if kind == 'video' and not reply.get('ok'):
            code = error_code(reply.get('error'))
            if code in ('CONTENT_POLICY',video_policy.TERMINAL):
                if recorded:
                    receipt = record(db.decode(recorded['receipt']))
                    video_input = video_policy.original(receipt,job['id'],key,item_id,tier)
                    if recorded['task_id']:
                        reply = response(video_policy.TERMINAL, recorded['task_id'])
                reply = {**reply, 'video_input':video_input}
            elif not existing_only and code not in QUERY_UNKNOWN | {'SUBMISSION_UNKNOWN', 'PROVIDER_PENDING', 'COLLECTION_FAILED'}:
                if recorded:
                    receipt = record(db.decode(recorded['receipt']))
                    video_input = record(receipt.get('video_input'))
                    digest = video_input.get('wire_digest')
                    if not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest):
                        video_input = {}
                    if not video_input and receipt.get('generation_input_ref'):
                        from .generation_inputs import restore
                        body = restore(receipt['generation_input_ref'],job['id'],key,kind,item_id,tier)
                        video_input = video_policy.identity(body)
                reply = {**reply, 'failed_wire_digest':video_input.get('wire_digest')}
        return reply


def terminal_generation_code(code):
    # Only after the original task has a matching terminal failure.
    if code == 'SERVICE_UNAVAILABLE':
        return 'TASK_SERVICE_UNAVAILABLE'
    if not code or code in QUERY_UNKNOWN or code == video_policy.UNCHANGED:
        return 'TASK_FAILED'
    return code


def failed_video_code(task, error, video_input, code):
    result = video_policy.terminal_failure(task, error, record(video_input).get('model'), code)
    return terminal_generation_code(result)


def terminal_task_code(kind, status, task, error, video_input, code):
    if status in {'cancelled', 'canceled'}:
        return 'TASK_CANCELLED'
    if kind == 'video':
        return failed_video_code(task, error, video_input, code)
    return terminal_generation_code(code)


def _submit_or_collect(job, key, kind, item_id, cmd, project, runner, recorded, input_ref, video_input):
    if recorded:
        if recorded['state'] in {'closed_unknown','expired_unknown'}:
            return response('SUBMISSION_UNKNOWN')
        if not recorded["task_id"]:
            return response(recorded["error_code"] or "SUBMISSION_UNKNOWN")
        if recorded["state"] == "failed":
            return response(recorded["error_code"] or "TASK_FAILED", recorded["task_id"])
        task_id = recorded["task_id"]
        project = recorded["project_id"]
        acceptance = db.decode(recorded["receipt"]) or {}
        input_ref = acceptance.get("generation_input_ref")
    else:
        submission = list(cmd)
        submission.remove("--wait")
        if "--wait-timeout" in submission:
            offset = submission.index("--wait-timeout")
            del submission[offset:offset+2]
        submission[submission.index("--idempotency-key") + 1] = key
        submission_started=monotonic()
        obs.event("provider.submit.start",provider="updream",media_kind=kind,item_id=item_id)
        reply = invoke(runner,submission,'submit',media_kind=kind,item_id=item_id)
        acceptance, task_id, conflict = submission_task(reply)
        if not task_id:
            upstream_code = error_code(reply.get("error"))
            code,evidence = (None, {}) if conflict else submission_error(reply)
            # A response carrying no definitive rejection cannot authorize another submit.
            unknown = code is None
            submission_receipt={} if conflict else {**receipt_fields(record(reply.get('data'))),
                                **receipt_fields(acceptance)}
            if evidence:submission_receipt['submission_error']=evidence
            diagnostic = {} if conflict else private_failure(reply, upstream_code)
            if diagnostic:
                submission_receipt['submission_diagnostic'] = diagnostic
            obs.event("provider.submit.end", media_kind=kind, item_id=item_id,
                      status="unknown" if unknown else "rejected",error_code=code or upstream_code,
                      upstream_error_code=upstream_code,backend_code=evidence.get('backend_code'),
                      provider_code=diagnostic.get('provider_code'),provider_type=diagnostic.get('provider_type'),
                      http_status=evidence.get('http_status'),
                      request_key=key,provider_node_id=submission_receipt.get('node_id'),
                      reason=('conflicting provider identities' if conflict else diagnostic.get('reason')
                              or 'provider returned no submission detail'),
                      duration_ms=round((monotonic()-submission_started)*1000))
            try:
                persist_receipt(job, key, project_id=project,state="unknown" if unknown else "rejected",
                         error="SUBMISSION_UNKNOWN" if unknown else code,receipt=submission_receipt)
            except db.LeaseLost:
                remember_partial(job,key,submission_receipt,submission_diagnostic=diagnostic)
                raise
            try:
                media.progress(job, 'provider_unconfirmed' if unknown else 'provider_rejected', item_id=item_id)
            except db.LeaseLost:
                # The original refusal remains settled after takeover, but
                # a stale worker must not publish progress for its successor.
                pass
            if unknown:
                return response("SUBMISSION_UNKNOWN")
            return {**reply,'error':{**record(reply.get('error')),'code':code}}
        obs.event("provider.submit.end", media_kind=kind, item_id=item_id,
                  status="accepted",provider_job_id=task_id,provider_node_id=receipt_fields(acceptance).get('node_id'),
                  duration_ms=round((monotonic()-submission_started)*1000))
        persist_receipt(job, key, project_id=project,task_id=str(task_id), state="accepted", receipt=receipt_fields(acceptance))
        media.progress(job, "provider_accepted", item_id=item_id)
    # Accepted work is polled even after cancellation because UpDream has no cancel endpoint.
    poll = ["updream", *([] if not project else ["--project", project])]
    poll_started=monotonic();attempt_age_ms=int(recorded.get('attempt_age_ms') or 0) if recorded else round((monotonic()-submission_started)*1000)
    obs.event('provider.wait.start',provider_project_id=project,provider_job_id=task_id,media_kind=kind,item_id=item_id,attempt_age_ms=attempt_age_ms)
    collected = bool(recorded and recorded["state"] == "completed")
    reply = invoke(runner,[*poll, "task", "get", str(task_id)],'wait',provider_project_id=project,
                   provider_job_id=task_id,media_kind=kind,item_id=item_id,attempt_age_ms=attempt_age_ms)
    data, _ = task_data(reply)
    outer_error = record(reply.get("error"))
    details = record(outer_error.get("data"))
    if not reply_matches_task(reply, task_id):
        obs.event('provider.wait.end', provider_job_id=task_id, status='accepted',
                  reason='task_identity_mismatch', media_kind=kind, item_id=item_id)
        media.progress(job, 'provider_status_unavailable', item_id=item_id)
        return response('COLLECTION_FAILED' if collected else 'PROVIDER_PENDING', str(task_id))
    task = record(data.get("task")) or record(details.get("task")) or data or details
    status = str(task.get("status") or "").lower()
    outer_code = error_code(outer_error)
    code = error_code(task.get("error")) or error_code({"code": task.get("error_code")}) or outer_code
    upstream_code=code
    if status in TERMINAL_ERROR or outer_code in {"TASK_FAILED", "TASK_CANCELLED", "TASK_CANCELED"}:
        source = record(acceptance.get('video_input')) if recorded else video_input
        terminal_status = 'cancelled' if outer_code in {'TASK_CANCELLED', 'TASK_CANCELED'} else status
        code = terminal_task_code(kind, terminal_status, task, outer_error, source, code)
        diagnostic = private_failure(reply, upstream_code, task)
        elapsed = round((monotonic() - poll_started) * 1000)
        obs.event("provider.wait.end", provider_project_id=project, provider_job_id=task_id, status="failed",
                  error_code=code, upstream_error_code=upstream_code, reason=diagnostic.get('reason') or code,
                  provider_code=diagnostic.get('provider_code'), provider_type=diagnostic.get('provider_type'),
                  media_kind=kind, item_id=item_id, duration_ms=elapsed, attempt_age_ms=attempt_age_ms + elapsed)
        receipt = receipt_fields(data or details)
        if diagnostic:
            receipt['terminal_diagnostic'] = diagnostic
        persist_receipt(job, key, project_id=project,provider_task_id=task_id,state="failed", error=code, receipt=receipt)
        return response(code, str(task_id))
    if reply.get("ok") is not True or status not in SUCCESS:
        obs.event("provider.wait.end", provider_project_id=project,provider_job_id=task_id, status="accepted",reason=response_reason(reply) if code or reply.get('ok') is not True else '',
                  error_code=code or ("PROVIDER_INVALID_STATUS" if status not in ACTIVE else None),media_kind=kind,item_id=item_id,duration_ms=round((monotonic()-poll_started)*1000),attempt_age_ms=attempt_age_ms+round((monotonic()-poll_started)*1000))
        percent = task.get("progress")
        unavailable = status not in ACTIVE or (reply.get("ok") is not True and code != "TASK_TIMEOUT")
        media.progress(job, "provider_status_unavailable" if unavailable else "provider_waiting", item_id=item_id,
                       percent=percent if type(percent) in (int, float) and 0 <= percent <= 100 else None)
        return response("COLLECTION_FAILED" if collected else "PROVIDER_PENDING", str(task_id))
    obs.event("provider.wait.end",provider_project_id=project,provider_job_id=task_id,status="completed",media_kind=kind,item_id=item_id,duration_ms=round((monotonic()-poll_started)*1000),attempt_age_ms=attempt_age_ms+round((monotonic()-poll_started)*1000))
    persist_receipt(job, key, project_id=project,provider_task_id=task_id,state="completed", receipt=receipt_fields(data))
    media.progress(job, "artifact_downloading", item_id=item_id)
    return {**reply, "data": {**acceptance, **data, "task_id": str(task_id),
                              "generation_input_ref": input_ref}}


def poll_accepted_siblings(item_id, kind, runner):
    """A committed Take needs no download. Drain only its other accepted attempts."""
    job = {'id':os.environ['XIAOBAI_MEDIA_JOB_ID'], 'lease':os.environ['XIAOBAI_MEDIA_JOB_LEASE']}
    tiers = {request_key(job['id'], kind, item_id, tier): tier
             for tier in ('primary', 'fallback_1', 'fallback_2')}
    with db.tx() as cur:
        media.owned(cur, job)
        cur.execute("SELECT request_key FROM provider_attempts FORCE INDEX(uk_provider_request) "
                    "WHERE job_id=%s AND request_key IN %s AND state='accepted' AND is_deleted=0 LIMIT 3",
                    (job['id'], tuple(tiers)))
        pending = {row['request_key'] for row in cur.fetchall()}
    for key, tier in tiers.items():
        if key in pending:
            submit_and_wait(['updream','generate',kind,'--idempotency-key',key,'--wait'],
                            item_id, tier, runner, existing_only=True)


def poll_existing(item_id,tier,kind,runner):
    """Poll one durable attempt if it exists; never creates a new submission."""
    job={"id":os.environ["XIAOBAI_MEDIA_JOB_ID"],"lease":os.environ["XIAOBAI_MEDIA_JOB_LEASE"]}
    key=request_key(job['id'],kind,item_id,tier)
    with db.tx() as cur:
        media.owned(cur,job)
        cur.execute('SELECT 1 FROM provider_attempts WHERE job_id=%s AND request_key=%s AND is_deleted=0',(job['id'],key))
        if not cur.fetchone():return None
    return submit_and_wait(['updream','generate',kind,'--idempotency-key',key,'--wait'],item_id,tier,runner,existing_only=True)

"""Durable inputs to a sandbox agent and the cursor for its public output."""

import os
import re

from . import db, media, sandbox_issues, task_sources, workflow, telemetry as obs
from .errors import Failure, OperationError
from .task_activity import snapshot as activity_snapshot, IDENTITY
from .runtime_config import value

LABELS = {"deepseek": "DeepSeek", "claude": "Claude Code", "codex": "Codex"}
STAGES = {"agent_reading", "agent_writing", "agent_running", "agent_checking", "agent_applying_update"}


def choices():
    names = os.getenv("XIAOBAI_SANDBOX_HARNESSES", "").split(",")
    return [{"id": name, "label": LABELS[name]} for name in dict.fromkeys(names) if name in LABELS]


def selected(choice):
    available = [item["id"] for item in choices()]
    if not available or (choice and choice not in available):
        raise OperationError(Failure("sandbox_harness_unavailable", "选中的沙箱 Harness 暂不可用",
                                     "input_validation", "在设置中选择已启用的后台 Harness"))
    return choice or available[0]


def model_for(choice):
    return os.getenv("XIAOBAI_SANDBOX_MODEL_" + choice.upper(), "").strip()


def update(cur, cid, turn, job_id, instruction, attachments, artifacts=None, *, extra=None):
    cur.execute("SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE",(cid,))
    if not cur.fetchone():return {"status":"closed","job_id":job_id}
    cur.execute("SELECT m.status,m.cancel_requested,m.payload,m.draft_workspace FROM media_jobs m WHERE m.id=%s AND m.conversation_id=%s AND m.is_deleted=0 "
                "AND m.kind='agent_edit' FOR UPDATE", (job_id, cid))
    job = cur.fetchone()
    if not job or job["status"] not in ("queued", "running") or job["cancel_requested"]:
        return {"status": "closed", "job_id": job_id}
    media.inputs_for_cursor(cur, cid, attachments)
    payload = {"instruction": instruction, "upload_ids": attachments,
               **{k: v for k, v in (extra or {}).items() if k != 'user_request'}}
    if artifacts is not None:
        media.artifact_names(artifacts)
        payload["expected_artifacts"] = artifacts
    base = db.decode(job['payload']) or {}
    cur.execute("SELECT revision,payload FROM sandbox_agent_updates WHERE job_id=%s AND turn_id=%s AND is_deleted=0", (job_id, turn))
    previous = cur.fetchone()
    limit=value('SANDBOX_MAX_UPDATES')
    cur.execute('SELECT revision FROM sandbox_agent_jobs WHERE job_id=%s AND is_deleted=0 FOR UPDATE',(job_id,));revision_state=cur.fetchone()
    if not revision_state or (revision_state['revision']>=limit and not previous):
        raise OperationError(Failure('sandbox_update_limit','当前后台任务已追加较多修改','input_validation','请等待当前任务结束后新建任务'))
    if previous:
        frozen = db.decode(previous['payload'])
        if 'user_request' in frozen:
            payload['user_request'] = frozen['user_request']
    else:
        source = workflow.link(cur, cid, turn)
        payload['user_request'] = task_sources.capture(cur, cid, source['root_turn_id'])
    cur.execute('SELECT payload FROM sandbox_agent_updates WHERE job_id=%s AND is_deleted=0 ORDER BY revision LIMIT %s', (job_id,limit+1))
    previous_rows=cur.fetchall()
    if len(previous_rows)>limit:raise RuntimeError('Sandbox update history exceeds configured bound')
    previous_updates = [db.decode(row['payload']) for row in previous_rows]
    task_sources.history([base, *previous_updates, payload])
    if not previous and any(item.get('user_request', {}).get('turn_id') == payload['user_request']['turn_id']
                            for item in [base, *previous_updates]):
        # Repeated callbacks may share one root; store its text only once.
        payload.pop('user_request')
    if base.get('protocol_version', 1) >= 2:
        from .task_contract import normalize_request, input_refs
        from .task_inputs import resolve
        selected_refs = input_refs(base)
        for previous_update in previous_updates:
            selected_refs.extend(input_refs(previous_update))
            base.update(previous_update)
        selected_refs.extend(input_refs(payload))
        candidate = {**base, **payload, 'input_refs': selected_refs, 'upload_ids': [], 'workspace_paths': []}
        candidate['input_mode'] = 'selected' if selected_refs else 'none'
        effective = normalize_request(candidate)
        media.artifact_names(effective['expected_artifacts'])
        resolve(effective, cid, db.decode(job['draft_workspace']) or {})
        # Updates add inputs; older selected inputs remain available in the same sandbox.
        payload['input_mode'] = 'selected' if input_refs(effective) else 'none'
    payload = db.encode(payload)
    if previous:
        if db.decode(previous["payload"]) != db.decode(payload):
            raise ValueError("本轮已更新过这个任务")
        return {"status": "accepted", "job_id": job_id, "revision": previous["revision"]}
    cur.execute("UPDATE sandbox_agent_jobs SET revision=revision+1 WHERE job_id=%s AND is_deleted=0", (job_id,))
    cur.execute("SELECT revision FROM sandbox_agent_jobs WHERE job_id=%s AND is_deleted=0", (job_id,))
    revision = cur.fetchone()["revision"]
    cur.execute("INSERT INTO sandbox_agent_updates(job_id,revision,turn_id,payload,conversation_id) VALUES (%s,%s,%s,%s,%s)", (job_id, revision, turn, payload,cid))
    db.event(cur,cid,"job.update_queued",{"job_id":job_id,"revision":revision},turn)
    obs.event("job.update.accepted",conversation_id=cid,turn_id=turn,job_id=job_id,revision=revision)
    return {"status": "accepted", "job_id": job_id, "revision": revision}


TOOL_OPERATIONS = frozenset({'execute_python','execute_bash','Bash','Read','Write','Edit','Glob','Grep',
                             'command_execution','file_change','mcp_tool_call'})
TOOL_IDENTITY = re.compile(r'[A-Za-z0-9_.:-]{1,160}')
TOOL_SUMMARY_COUNTS = ('submit_count','result_count','failed_attempt','used','total','requested','expected_count')


def _tool_event(event, execution_id):
    if not execution_id or event.get('execution_id') != execution_id:
        raise ValueError('Invalid sandbox tool execution identity')
    kind = event['kind']
    if kind == 'sandbox.tool_summary':
        if event.get('outcome') not in {'completed','unknown'} or any(
                type(event.get(key)) is not int or not 0 <= event[key] <= 2**31-1 for key in TOOL_SUMMARY_COUNTS):
            raise ValueError('Invalid sandbox tool summary')
        return {'outcome':event['outcome'], **{key:event[key] for key in TOOL_SUMMARY_COUNTS}}
    if (not isinstance(event.get('call_id'),str) or not TOOL_IDENTITY.fullmatch(event['call_id']) or not event['call_id'].startswith(execution_id + ':')
            or event.get('operation') not in TOOL_OPERATIONS
            or event.get('outcome') not in ({'started'} if kind == 'tool.start' else {'completed','failed','unknown','cancelled'})):
        raise ValueError('Invalid sandbox tool event')
    result = {key:event[key] for key in ('call_id','operation','outcome')}
    if kind == 'tool.end':
        result['result_category'] = 'sandbox_tool_result'
    if 'exit_code' in event:
        if type(event['exit_code']) is not int or not -2**31 <= event['exit_code'] < 2**31:
            raise ValueError('Invalid sandbox tool exit code')
        result['exit_code'] = event['exit_code']
    if event['outcome'] in {'failed','unknown','cancelled'}:
        result['reason'] = ('actual_tool_result_failed' if event['outcome'] == 'failed'
                            else 'tool_result_not_confirmed' if event['outcome'] == 'unknown' else 'tool_cancelled')
    if event['outcome'] == 'failed':
        result.update(error_code='sandbox_tool_failed',error_phase='execution',side_effect_state='unknown')
        detail = sandbox_issues.safe_failure(event.get('script_failure'))
        if detail and kind == 'tool.end':
            result['script_failure'] = detail
    native = event.get('native_call_id')
    if isinstance(native,str) and IDENTITY.fullmatch(native):result['native_call_id'] = native
    return result


def commit_events(job, events):
    if not events:
        return
    tool_events = []
    with db.tx() as cur:
        cur.execute("SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE", (job["conversation_id"],))
        row = media.owned(cur, job, lock=True)
        if row["cancel_requested"]:
            return
        publish_text=(db.decode(row["payload"]) or {}).get("result_mode")=="text"
        cur.execute("SELECT event_cursor,last_issue,execution_revision,execution_id FROM sandbox_agent_jobs WHERE job_id=%s AND is_deleted=0 FOR UPDATE", (job["id"],))
        state = cur.fetchone(); cursor = state["event_cursor"]
        issue_state = db.decode(state['last_issue'])
        issue_changed = False
        text = ""
        pending_activity=None;pending_revision=None
        def flush_activity():
            nonlocal pending_activity
            if pending_activity is not None:
                db.event(cur,job['conversation_id'],'job.progress',{'job_id':job['id'],'revision':pending_revision,
                    'stage':'agent_activity','activity':pending_activity},job['turn_id'])
                pending_activity=None
        for event in events:
            if event["sequence"] <= cursor:
                continue
            if event["sequence"] != cursor + 1:
                raise ValueError("Invalid sandbox event sequence")
            if type(event.get('revision')) is not int or event['revision']!=state['execution_revision']:
                raise ValueError("Invalid sandbox event revision")
            cursor += 1
            kind = event["kind"]
            if kind in {'tool.start','tool.end','sandbox.tool_summary'}:
                cleaned = _tool_event(event, state['execution_id'])
                if len(tool_events) >= 4097:
                    raise ValueError('Sandbox tool event batch exceeds record limit')
                tool_events.append((kind, {'conversation_id':row['conversation_id'], 'turn_id':row['turn_id'],
                    'job_id':row['id'], 'execution_id':state['execution_id'],
                    'execution_revision':state['execution_revision'], 'revision':state['execution_revision'],
                    'sequence':cursor, 'phase':'execution', **cleaned}))
                continue
            if kind=='activity':
                cleaned=activity_snapshot(event.get('activity'))
                if cleaned is not None:pending_activity=cleaned;pending_revision=event['revision']
                continue
            flush_activity()
            body = {"job_id": job["id"], "revision": event["revision"]}
            if kind == "text":
                text += event["text"][:8192]
                continue
            if text:
                if publish_text:db.event(cur, job["conversation_id"], "job.text", {**body, "text": text}, job["turn_id"])
                text = ""
            if kind == "issue" and isinstance(event.get("issue"), dict):
                diagnostic=sandbox_issues.diagnostic(obs.scrub(event["issue"]))
                if diagnostic:
                    issue_state = sandbox_issues.retain(issue_state, diagnostic, cursor, event['revision'])
                    issue_changed = True
                issue = sandbox_issues.public(event["issue"])
                if issue:
                    db.event(cur, job["conversation_id"], "job.issue", {**body, **issue}, job["turn_id"])
            if kind == "retry" and type(event.get("attempt")) is int and type(event.get("max_attempts")) is int:
                db.event(cur,job["conversation_id"],"job.progress",{**body,"stage":"agent_retrying",
                    "attempt":event["attempt"],"max_attempts":event["max_attempts"],
                    "message":f"执行方式需要调整，正在自动重试（{event['attempt']}/{event['max_attempts']}）"},job["turn_id"])
            if kind == "stage" and event.get("stage") in STAGES:
                db.event(cur, job["conversation_id"], "job.progress", {**body, "stage": event["stage"]}, job["turn_id"])
        flush_activity()
        if text:
            if publish_text:db.event(cur, job["conversation_id"], "job.text",
                {"job_id": job["id"], "revision": events[-1]["revision"], "text": text}, job["turn_id"])
        if issue_changed:
            cur.execute("UPDATE sandbox_agent_jobs SET last_issue=%s WHERE job_id=%s AND is_deleted=0",
                        (db.encode(issue_state),job["id"]))
        cur.execute("UPDATE sandbox_agent_jobs SET event_cursor=%s WHERE job_id=%s AND is_deleted=0", (cursor, job["id"]))
    # Cursor, lease and revision have committed. This diagnostic projection does
    # not add per-call SQL or publish a partial/rolled-back batch as successful.
    for kind, fields in tool_events:
        obs.event(kind, **fields)

"""V6 storyboard authority. Caller owns the DSH turn; no separate queue or polling."""
import logging

from . import agent_policy, agent_settings, db, telemetry as obs
from .errors import Cancelled, Failure, OperationError, safe_reason
from .runtime_config import value


def reference_inputs(cur, parent, args):
    """At most four explicit images; batch attachment lookup, reuse parent workspace."""
    from .workspace import workspace_key, file_info
    entries = args.get('reference_images', [])
    if not isinstance(entries, list) or len(entries) > 4:
        raise ValueError('分镜参考图最多 4 张')
    for index, entry in enumerate(entries):
        if (not isinstance(entry, dict) or len(entry) != 1
                or not set(entry) <= {'asset_id', 'path'}
                or any(not isinstance(v, str) or not v for v in entry.values())):
            raise ValueError(f'分镜参考图 reference_images[{index}] 只填一个非空字符串字段，'
                             '用 {"asset_id":"附件ID"} 或 {"path":"工作区相对路径"}。'
                             '请从 asset_list 取 id 或从 workspace_list 取 path，去掉其他字段')
    ids = list(dict.fromkeys(e['asset_id'] for e in entries if 'asset_id' in e))
    rows = {}
    if ids:
        from .business import checked_id
        ids = [checked_id(ident) for ident in ids]
        cur.execute('SELECT id,name,media_type,object_ref FROM assets WHERE id IN ('
                    + ','.join(['%s'] * len(ids)) + ') AND conversation_id=%s AND is_deleted=0',
                    [*ids, parent['id']])
        rows = {r['id']: r for r in cur.fetchall()}
    manifest = db.decode(parent['workspace']) or {}
    result = []
    for entry in entries:
        if 'asset_id' in entry:
            row = rows.get(entry['asset_id'])
            if not row:
                raise ValueError('当前对话没有所选分镜参考图')
            ref, media_type, name = db.decode(row['object_ref']), row['media_type'], row['name']
        else:
            name = workspace_key(entry['path'])
            ref = manifest.get(name)
            if not ref:
                raise ValueError('当前工作区没有所选分镜参考图')
            media_type = file_info(name, ref)['media_type']
        if not media_type.startswith('image/') or not 0 < ref['size'] <= 8 * 1024**2:
            raise ValueError('分镜参考须为非空图片，每张不超过 8 MiB')
        result.append({'name': name, 'ref': ref})
    return result


def failed(code, message, *, side_effect="none", phase="storyboard"):
    return OperationError(Failure(code, message, phase,
        "保留原分镜任务和排查编号；按具体缺口补充，未知请求不要重复创建", False, side_effect))


def failure_record(code, message, *, side_effect, phase="storyboard"):
    """Only normalized messages, never raw exceptions or model response bodies."""
    failure = failed(code, safe_reason(message), side_effect=side_effect, phase=phase).failure
    return {key: val for key, val in failure.public().items() if key != 'reference'}


def original_failure(operation):
    if operation is None:
        return failed('storyboard_operation_missing', '原分镜操作记录缺失，已停止自动重试，请核查原任务',
                      side_effect='unknown', phase='recovery')
    record = db.decode(operation['failure'])
    if record:
        return OperationError(Failure(**record))
    side_effect = operation['side_effect_state']
    message = ('结果尚未确认，已暂停自动重试；请保留原任务供人工核查'
               if side_effect == 'unknown' else '原分镜操作尚无可复用方案，请核对原操作')
    return failed(operation.get('error_code') or 'storyboard_outcome_unknown', message,
                  side_effect=side_effect)


def fence(cur, cid, input_id, lease):
    """One parent read reused for owner/session; then the exact consumed input."""
    parent = db.fence(cur, cid, lease)
    cur.execute("SELECT status,cancel_requested,origin_turn_id FROM turns "
                "WHERE id=%s AND conversation_id=%s AND is_deleted=0", (input_id, cid))
    turn = cur.fetchone()
    if (not turn or turn["status"] != "running"
            or parent["director_turn_id"] not in {input_id, turn["origin_turn_id"]}):
        raise db.LeaseLost()
    if parent["director_cancel_requested"] or turn["cancel_requested"]:
        raise Cancelled()
    return parent


def read(cur, cid, task_id, *, lock=False):
    cur.execute("SELECT task_id,status,revision,artifact_version,session_ref,request_count,"
                "reserved_tokens,reserved_seconds,effective_settings FROM storyboard_tasks "
                "WHERE task_id=%s AND conversation_id=%s AND is_deleted=0" + (" FOR UPDATE" if lock else ""),
                (task_id, cid))
    row = cur.fetchone()
    if not row:
        raise failed("storyboard_not_found", "当前对话没有该分镜任务")
    row['effective_settings'] = db.decode(row['effective_settings'])
    return row


def require_model_allowed(policy, settings):
    if not settings:
        raise failed('storyboard_settings_missing', '原分镜模型快照缺失，保留原任务供迁移核查')
    _, registered = agent_policy.registered_models('storyboard')
    if settings['model'] not in policy['allowed_models'] or settings['model'] not in registered:
        raise failed('storyboard_model_removed', '原分镜模型已停止接受新请求；原任务仍可读取和恢复')


def prepare(cid, input_id, lease, args):
    """Read the last exact result before object I/O; reserve rechecks revision."""
    key = db.fingerprint(args)
    with db.tx() as cur:
        parent = fence(cur, cid, input_id, lease)
        if args["action"] != "get":
            cur.execute("SELECT task_id,revision,state,side_effect_state,result_ref,error_code,failure FROM storyboard_operations "
                        "WHERE input_id=%s AND call_key=%s AND conversation_id=%s AND is_deleted=0",
                        (input_id, key, cid))
            prior = cur.fetchone()
            if prior:
                return {"prior": prior, "call_key": key, "session_id": parent["session_id"]}
        task = read(cur, cid, args["task_id"]) if args.get("task_id") else None
        writer_task = None
        if args['action'] == 'create' and args.get('script_task_id'):
            from .scriptwriters import read as read_writer
            writer_task = read_writer(cur, cid, args['script_task_id'])
            if writer_task['status'] != 'completed' or writer_task['artifact_version'] != args['script_version']:
                raise ValueError('请读取当前已完成的准确编剧稿件版本')
        completed = None
        if task and args['action'] == 'get' and task['status'] in {'working', 'unknown', 'failed'}:
            cur.execute('SELECT state,side_effect_state,result_ref,response_ref,input_ref,error_code,failure,lease_token,model_request_id FROM storyboard_operations '
                        'WHERE task_id=%s AND revision=%s AND is_deleted=0', (task['task_id'], task['revision']))
            completed = cur.fetchone()
            if (completed and completed['lease_token'] != lease
                    and completed['state'] in {'reserved', 'started'}):
                # The old worker cannot pass started/publish fences. A reserved
                # operation has never sent; started has an uncertain upstream result.
                state = 'failed' if completed['state'] == 'reserved' else 'unknown'
                code = 'storyboard_interrupted_before_send' if state == 'failed' else 'storyboard_outcome_unknown'
                side_effect = 'none' if state == 'failed' else 'unknown'
                reason = '原执行租约已变化；步骤未发送' if state == 'failed' else \
                         '原执行租约已变化，模型结果尚未确认，已暂停自动重试；请人工核查原请求'
                if completed['response_ref']:
                    state, side_effect = 'failed', 'completed'
                    code = 'storyboard_original_result_pending'
                    reason = '原模型可见响应已保存，本地方案处理尚未完成；只回收原响应，不重新请求模型'
                elif completed['state'] == 'started' and completed['model_request_id']:
                    cur.execute('SELECT state,error_code FROM director_model_requests WHERE request_id=%s',
                                (completed['model_request_id'],))
                    model = cur.fetchone()
                    if model and model['state'] in {'completed', 'rejected'}:
                        state = 'failed'
                        side_effect = 'completed' if model['state'] == 'completed' else 'none'
                        code = 'storyboard_original_response_missing' if side_effect == 'completed' else \
                               model['error_code'] or 'storyboard_model_rejected'
                        reason = ('原模型请求已完成，但本地步骤结果未保存，不能自动重新请求模型' if side_effect == 'completed'
                                  else '原模型请求已明确拒绝，未取得分镜结果，请核查原错误')
                detail = failure_record(code, reason,
                                        side_effect=side_effect, phase='recovery')
                cur.execute('UPDATE storyboard_operations SET state=%s,side_effect_state=%s,error_code=%s,failure=%s '
                            'WHERE task_id=%s AND revision=%s AND state=%s AND is_deleted=0',
                            (state, side_effect, code, db.encode(detail), task['task_id'], task['revision'], completed['state']))
                if cur.rowcount:
                    cur.execute("UPDATE storyboard_tasks SET status=%s WHERE task_id=%s AND revision=%s "
                                "AND status='working' AND is_deleted=0", (state, task['task_id'], task['revision']))
                    task['status'] = state
                    completed.update(state=state, side_effect_state=side_effect, error_code=code, failure=detail)
                    obs.event('storyboard.interrupted', level=logging.ERROR, task_id=task['task_id'],
                              revision=task['revision'], error_code=code, status=state,
                              error_phase='recovery', model_completed=side_effect == 'completed',
                              reason=reason, side_effect_state=side_effect,
                              model_request_id=completed['model_request_id'], result_ref_present=False)
                else:
                    # An original receipt arrived concurrently; let a fresh read
                    # reconcile it, never label that completed operation failed.
                    raise failed('storyboard_version_conflict', '原分镜回执刚刚更新，请重新读取原任务')
            if completed and completed['state'] in {'failed', 'unknown'} and task['status'] == 'working':
                # A cancelled/lost old parent could save evidence but could not
                # publish its task status. The current fenced read adopts only
                # that original failure; it never schedules another model step.
                cur.execute("UPDATE storyboard_tasks SET status=%s WHERE task_id=%s AND revision=%s "
                            "AND status='working' AND is_deleted=0",
                            (completed['state'], task['task_id'], task['revision']))
                if cur.rowcount:
                    task['status'] = completed['state']
        if task and args["action"] != "get":
            if task["revision"] != args.get("expected_revision"):
                raise failed("storyboard_version_conflict", f"分镜版本已变化：当前 {task['revision']}，提交 {args.get('expected_revision')}")
            if task["status"] in {"working", "unknown"}:
                raise failed("storyboard_outcome_unknown", "原分镜步骤尚未取得可复用结果", side_effect="unknown")
        settings = task['effective_settings'] if task else agent_settings.resolve(cur, parent, 'storyboard')
        if task and args['action'] != 'get':
            require_model_allowed(agent_settings.read_policy(cur, 'storyboard'), settings)
        analysis = None
        generation = None
        if args['action']=='create':
            from .generation_settings import validate_role
            generation = validate_role('video', agent_settings.resolve(cur, parent, 'video'))
            context = args.get('context') or {}
            if context.get('research_ref_id') or context.get('research_revision') is not None:
                from . import video_analysis
                analysis = video_analysis.snapshot(cur,parent,context.get('research_ref_id'),context.get('research_revision'))
        return {"task": task, "call_key": key, "session_id": parent["session_id"],
                "images": reference_inputs(cur, parent, args) if args['action'] == 'create' else [],
                "original_operation": completed, 'writer_task': writer_task, 'effective_settings': settings,
                'analysis_snapshot':analysis, 'generation_settings':generation}


def reserve(cid, input_id, lease, args, prepared, input_ref, token_budget):
    duration = value("STORYBOARD_STEP_SECONDS")
    with db.tx() as cur:
        parent = fence(cur, cid, input_id, lease)
        cur.execute("SELECT task_id,revision,state,side_effect_state,result_ref,error_code,failure FROM storyboard_operations "
                    "WHERE input_id=%s AND call_key=%s AND conversation_id=%s AND is_deleted=0",
                    (input_id, prepared["call_key"], cid))
        prior = cur.fetchone()
        if prior:
            return {"prior": prior}
        if prepared.get('script_snapshot'):
            from .script_confirmation import validate_handoff
            snapshot = prepared['script_snapshot']
            if snapshot.get('run_source'):
                from .script_confirmation import recheck_source
                recheck_source(cur,parent,snapshot['run_source'])
                if not validate_handoff(cur,cid,snapshot,require_confirmation=True):
                    raise ValueError('原作品改稿需先确认当前编剧稿件再转分镜')
            else:
                validate_handoff(cur,cid,snapshot)
        if prepared.get('analysis_snapshot'):
            from . import video_analysis
            original = prepared['analysis_snapshot']
            if video_analysis.snapshot(cur,parent,original['task_id'],original['revision']) != original:
                raise failed('storyboard_analysis_changed','准备期间原解析引用变化，未请求新模型')
        if prepared['call_key'] != db.fingerprint(args):
            raise ValueError('分镜预检与提交参数不一致')
        settings = prepared['effective_settings']
        if args["action"] == "create":
            # Validate the frozen model and resolve the selection against one policy read.
            resolved = agent_settings.resolve(cur, parent, 'storyboard',
                                              check_policy=lambda policy: require_model_allowed(policy, settings))
            if resolved != settings:
                raise failed('storyboard_settings_changed', '分镜设置在准备期间变化，请重新读取')
            if agent_settings.resolve(cur, parent, 'video') != prepared['generation_settings']:
                raise failed('storyboard_settings_changed', '视频模型在分镜准备期间变化，请重新读取')
            limit = value("STORYBOARD_TASK_LIMIT")
            cur.execute("SELECT id FROM storyboard_tasks FORCE INDEX(idx_storyboard_conversation) "
                        "WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT %s", (cid, limit))
            if len(cur.fetchall()) >= limit:
                raise failed("storyboard_task_limit", f"本对话分镜任务已达到 {limit} 个，请修改已有任务")
            task = {"task_id": db.ident(), "revision": 0, "request_count": 0,
                    "reserved_tokens": 0, "reserved_seconds": 0}
            cur.execute("INSERT INTO storyboard_tasks(task_id,conversation_id,status,effective_settings) VALUES(%s,%s,'working',%s)",
                        (task["task_id"], cid, db.encode(settings)))
        else:
            require_model_allowed(agent_settings.read_policy(cur, 'storyboard'), settings)
            task = read(cur, cid, args["task_id"], lock=True)
            if task['effective_settings'] != settings:
                raise failed('storyboard_settings_changed', '原分镜模型快照在准备期间变化')
            if task["revision"] != prepared["task"]["revision"] or task["status"] in {"working", "unknown"}:
                raise failed("storyboard_version_conflict", f"分镜步骤已变化，当前修订 {task['revision']}；请读取最新任务")
        budgets = (("request_count", 1, "STORYBOARD_REQUEST_LIMIT"),
                   ("reserved_tokens", token_budget, "STORYBOARD_TOKEN_BUDGET"),
                   ("reserved_seconds", duration, "STORYBOARD_EXECUTION_SECONDS"))
        for field, increment, config in budgets:
            if task[field] + increment > value(config):
                obs.event("storyboard.budget_rejected", task_id=task["task_id"], budget=config,
                          error_code='storyboard_budget_exhausted', error_phase='storyboard',
                          reason='storyboard_budget_exceeded', side_effect_state='none',
                          used=task[field], requested=increment, limit=value(config))
                raise failed("storyboard_budget_exhausted",
                             f"分镜预算不足：{config} 已用 {task[field]}，本次需要 {increment}，上限 {value(config)}")
        revision = task["revision"] + 1
        cur.execute("UPDATE storyboard_tasks SET revision=%s,status='working',request_count=request_count+1,"
                    "reserved_tokens=reserved_tokens+%s,reserved_seconds=reserved_seconds+%s WHERE task_id=%s",
                    (revision, token_budget, duration, task["task_id"]))
        cur.execute("INSERT INTO storyboard_operations(task_id,revision,conversation_id,input_id,lease_token,call_key,"
                    "action,state,input_ref) VALUES(%s,%s,%s,%s,%s,%s,%s,'reserved',%s)",
                    (task["task_id"], revision, cid, input_id, lease, prepared["call_key"], args["action"], db.encode(input_ref)))
        db.event(cur, cid, "turn.progress", {"status": "working", "message": "分镜师正在设计分镜"}, input_id)
    return {"task_id": task["task_id"], "revision": revision, "input_id": input_id,
            "conversation_id": cid, "lease": lease}


def started(operation, request_id):
    with db.tx() as cur:
        fence(cur, operation["conversation_id"], operation["input_id"], operation["lease"])
        cur.execute("UPDATE storyboard_operations SET state='started',side_effect_state='unknown',model_request_id=%s "
                    "WHERE task_id=%s AND revision=%s AND state='reserved' AND lease_token=%s AND is_deleted=0",
                    (request_id, operation["task_id"], operation["revision"], operation["lease"]))
        if cur.rowcount != 1:
            raise db.LeaseLost()


def receipt(operation, *, result_ref=None, error_code=None, unknown=False, failure=None):
    """Only original evidence: late receipts never publish to current task or turn."""
    state = "completed" if result_ref else "unknown" if unknown else "failed"
    side_effect = 'completed' if result_ref else failure['side_effect_state'] if failure else 'unknown' if unknown else 'none'
    with db.tx() as cur:
        allowed = "state IN ('reserved','started','unknown')" if result_ref or side_effect == 'completed' else "state IN ('reserved','started')"
        if result_ref:
            allowed += " OR (state='failed' AND side_effect_state='completed')"
        cur.execute("UPDATE storyboard_operations SET state=%s,side_effect_state=%s,result_ref=%s,error_code=%s,failure=%s "
                    "WHERE task_id=%s AND revision=%s AND lease_token=%s AND (" + allowed + ')',
                    (state, side_effect, db.encode(result_ref) if result_ref else None, error_code,
                     db.encode(failure) if failure else None,
                     operation["task_id"], operation["revision"], operation["lease"]))
        return cur.rowcount == 1


def response_receipt(operation, request_id, ref):
    """Attach immutable original content; never publish or advance a cancelled parent."""
    with db.tx() as cur:
        cur.execute('SELECT model_request_id,response_ref FROM storyboard_operations '
                    'WHERE task_id=%s AND revision=%s AND lease_token=%s FOR UPDATE',
                    (operation['task_id'], operation['revision'], operation['lease']))
        original = cur.fetchone()
        if not original or original['model_request_id'] != request_id:
            raise failed('storyboard_response_identity_mismatch', '原响应的模型请求或分镜版本不一致，拒绝写入',
                         side_effect='completed', phase='response_storage')
        previous = db.decode(original['response_ref'])
        if previous:
            if previous != ref:
                raise failed('storyboard_response_conflict', '同一原模型请求已保存不同响应，拒绝覆盖',
                             side_effect='completed', phase='response_storage')
            return
        cur.execute("UPDATE storyboard_operations SET response_ref=%s,side_effect_state='completed' "
                    'WHERE task_id=%s AND revision=%s AND lease_token=%s',
                    (db.encode(ref), operation['task_id'], operation['revision'], operation['lease']))


def _check_run_revision(cur, parent, session):
    snapshot = session.get('_script_snapshot') or {}
    if snapshot.get('run_source'):
        from .script_confirmation import recheck_source, validate_handoff
        recheck_source(cur,parent,snapshot['run_source'])
        if not validate_handoff(cur,parent['id'],snapshot,require_confirmation=True):
            raise ValueError('改稿确认已失效，不能发布旧分镜')


def recover_result(cid, input_id, lease, task, session, ref):
    """An explicit get may adopt a verified original result, never send another model request."""
    with db.tx() as cur:
        parent = fence(cur, cid, input_id, lease)
        _check_run_revision(cur,parent,session)
        latest = read(cur, cid, task['task_id'], lock=True)
        if latest['revision'] != task['revision'] or latest['status'] not in {'working', 'unknown', 'failed'}:
            raise failed('storyboard_version_conflict', '分镜状态在回收原结果期间已变化，请重新读取')
        cur.execute('SELECT state,result_ref FROM storyboard_operations WHERE task_id=%s AND revision=%s '
                    'AND is_deleted=0', (task['task_id'], task['revision']))
        original = cur.fetchone()
        if not original or original['state'] != 'completed' or db.decode(original['result_ref']) != ref:
            raise failed('storyboard_receipt_mismatch', '分镜原操作回执与所读取的结果不一致')
        if session['task_id'] != task['task_id'] or session['revision'] != task['revision']:
            raise failed('storyboard_context_mismatch', '分镜结果对象与原任务修订不一致')
        cur.execute('UPDATE storyboard_tasks SET status=%s,session_ref=%s,artifact_version=%s '
                    'WHERE task_id=%s AND revision=%s AND is_deleted=0',
                    (session['status'], db.encode(ref), session.get('artifact_version', 0), task['task_id'], task['revision']))
        db.event(cur, cid, 'turn.progress', {'status': 'working', 'message': '主导演已取回分镜师的原步骤结果'}, input_id)


def publish(operation, session, ref):
    with db.tx() as cur:
        parent = fence(cur, operation["conversation_id"], operation["input_id"], operation["lease"])
        _check_run_revision(cur,parent,session)
        task = read(cur, operation["conversation_id"], operation["task_id"], lock=True)
        if task["revision"] != operation["revision"] or task["status"] != "working":
            raise db.LeaseLost()
        cur.execute("UPDATE storyboard_operations SET state='completed',side_effect_state='completed',result_ref=%s,error_code=NULL,failure=NULL "
                    "WHERE task_id=%s AND revision=%s AND lease_token=%s AND state='started' AND is_deleted=0",
                    (db.encode(ref), operation['task_id'], operation['revision'], operation['lease']))
        if cur.rowcount != 1:
            raise db.LeaseLost()
        cur.execute("UPDATE storyboard_tasks SET status=%s,session_ref=%s,artifact_version=%s "
                    "WHERE task_id=%s AND revision=%s AND is_deleted=0",
                    (session["status"], db.encode(ref), session.get("artifact_version", 0),
                     operation["task_id"], operation["revision"]))
        db.event(cur, operation["conversation_id"], "turn.progress", {"status": "working",
            "message": "分镜师已完成方案，主导演正在整理" if session["status"] == "completed" else "分镜师已提出待确认信息，主导演正在核对"}, operation["input_id"])


def fail(operation, code, *, unknown=False, failure=None):
    if not receipt(operation, error_code=code, unknown=unknown, failure=failure):
        return
    try:
        with db.tx() as cur:
            fence(cur, operation["conversation_id"], operation["input_id"], operation["lease"])
            cur.execute("UPDATE storyboard_tasks SET status=%s WHERE task_id=%s AND revision=%s "
                        "AND status='working' AND is_deleted=0",
                        ("unknown" if unknown else "failed", operation["task_id"], operation["revision"]))
    except (db.LeaseLost, Cancelled):
        # The old attempt remains inspectable but cannot change the newer conversation.
        pass

"""Host writer authority under the original DSH turn, with immutable per-operation receipts."""
import re
from . import agent_policy, agent_settings, db
from .errors import Cancelled, Failure, OperationError, safe_reason
from .runtime_config import value
from .storyboards import fence


MODEL_ACTIONS = frozenset(('create', 'reply', 'revise'))
LOCAL_ACTIONS = frozenset(('edit', 'to_video'))
FIELDS = ('task_id,status,revision,artifact_version,content_hash,session_ref,effective_settings,request_count,'
          'reserved_tokens,reserved_seconds,confirmed_artifact_version,confirmed_hash,confirmation_gate_id')
OP_FIELDS = ('task_id,revision,action,state,side_effect_state,input_ref,response_ref,result_ref,'
             'lease_token,model_request_id,error_code,failure,artifact_version')


def failed(code, message, *, side_effect='none', phase='script_writer'):
    return OperationError(Failure(code, message, phase,
        '保留原编剧任务与修订；未知请求不要重复创建，已完成响应只恢复原结果', False, side_effect))


def failure_record(code, message, *, side_effect, phase='script_writer'):
    detail = failed(code, safe_reason(message), side_effect=side_effect, phase=phase).failure.public()
    return {key: val for key, val in detail.items() if key != 'reference'}


def original_failure(operation):
    if not operation:
        return failed('scriptwriter_operation_missing', '原编剧操作记录缺失，请核查原任务', side_effect='unknown')
    detail = db.decode(operation.get('failure'))
    if detail:
        return OperationError(Failure(**detail))
    return failed(operation.get('error_code') or 'scriptwriter_original_pending',
        '原编剧步骤尚无可复用结果；请按原任务读取，不要重新生成',
        side_effect=operation['side_effect_state'])


def validate_args(args):
    if not isinstance(args, dict) or args.get('action') not in MODEL_ACTIONS | LOCAL_ACTIONS | {'get'}:
        raise failed('scriptwriter_action_invalid', '编剧操作无效')
    if len(db.encode(args).encode()) > value('SCRIPT_WRITER_INPUT_BYTES'):
        raise failed('scriptwriter_input_limit', '编剧操作超过输入字节上限')
    fields = {'action', 'task_id', 'expected_revision'} | {
        'create': {'brief'}, 'reply': {'message', 'answers', 'video_specs'},
        'revise': {'feedback', 'editable_line_ids', 'video_specs', 'brief'}, 'edit': {'dialogue_edits', 'script_edits'},
        'to_video': {'video_specs'}, 'get': {'artifact_version'}}[args['action']]
    if args.keys() - fields or (args['action'] == 'get' and 'expected_revision' in args):
        raise failed('scriptwriter_fields_invalid', '编剧操作包含不支持的字段，不能覆盖宿主配置或权限')
    if args['action'] in {'reply', 'revise'} and 'video_specs' in args:
        from .script_edits import validate_video_specs
        specs = args['video_specs']
        if not isinstance(specs, dict) or set(specs) != {'duration_sec'} or 'editable_line_ids' in args:
            raise failed('scriptwriter_fields_invalid', '整稿改时长仅支持 video_specs.duration_sec，不能与局部润色混用')
        validate_video_specs(specs)
    if args['action'] == 'to_video':
        from .script_edits import validate_video_specs
        validate_video_specs(args.get('video_specs'))
    if args['action'] == 'edit':
        if ('script_edits' in args) == ('dialogue_edits' in args):
            raise failed('scriptwriter_fields_invalid', '改稿须提供一种编辑补丁，不能混用')
        if 'script_edits' in args:
            from .script_edits import validate
            validate(args['script_edits'])
    if args['action'] == 'create':
        if args.get('task_id') is not None or args.get('expected_revision') is not None:
            raise failed('scriptwriter_identity_invalid', '创建新剧本不能覆盖已有任务身份')
        if not isinstance(args.get('brief'), dict) or not args['brief']:
            raise failed('scriptwriter_brief_invalid', '创建编剧任务需要非空创作要求对象')
    else:
        agent_policy.identifier(args.get('task_id'))
        if args['action'] != 'get' and (type(args.get('expected_revision')) is not int
                or not 1 <= args['expected_revision'] <= 256):
            raise failed('scriptwriter_revision_invalid', '请提供准确的原编剧修订')
    if args['action'] in {'reply', 'revise'} and not any(args.get(key) for key in ('message', 'answers', 'feedback')):
        raise failed('scriptwriter_input_missing', '请提供补充回答或修改意见')
    for key in ('message', 'feedback'):
        if key in args and (not isinstance(args[key], str) or not args[key].strip()
                or len(args[key].encode()) > value('SCRIPT_WRITER_FIELD_BYTES')):
            raise failed('scriptwriter_text_invalid', '编剧补充说明必须是有界非空文本')
    if 'answers' in args and not isinstance(args['answers'], dict):
        raise failed('scriptwriter_answers_invalid', '编剧补充回答需要对象')
    if args.get('artifact_version') is not None and (args['action'] != 'get'
            or type(args['artifact_version']) is not int or not 1 <= args['artifact_version'] <= 256):
        raise failed('scriptwriter_version_invalid', '稿件版本仅用于读取准确原稿')


def read(cur, cid, task_id, *, lock=False):
    cur.execute('SELECT ' + FIELDS + ' FROM scriptwriter_tasks '
        'WHERE task_id=%s AND conversation_id=%s AND is_deleted=0' + (' FOR UPDATE' if lock else ''),
        (task_id, cid))
    row = cur.fetchone()
    if not row:
        raise failed('scriptwriter_not_found', '当前对话没有该编剧任务')
    row['effective_settings'] = db.decode(row['effective_settings'])
    return row


def _prior(cur, cid, input_id, key):
    cur.execute('SELECT ' + OP_FIELDS + ' FROM scriptwriter_operations '
        'WHERE input_id=%s AND call_key=%s AND conversation_id=%s AND is_deleted=0', (input_id, key, cid))
    return cur.fetchone()


def _settings(cur, parent):
    roles = agent_settings.writer_settings(cur, parent)
    settings = roles.pop('script_writer')
    settings['generation'] = roles
    settings['settings_hash'] = db.fingerprint({key: val for key, val in settings.items() if key != 'settings_hash'})
    return settings


def prompt_selection(cur, parent):
    current = agent_settings.resolve(cur,parent,'script_writer')
    return {key:current[key] for key in ('profile','profile_name','prompt_ref')}


def _revision_prompt(cur, parent, input_id, args, task):
    if args['action'] != 'revise':
        return None
    cur.execute("SELECT payload FROM turns WHERE id=%s AND conversation_id=%s AND source='interaction' "
                "AND is_deleted=0 LIMIT 1", (input_id,parent['id']))
    row = cur.fetchone()
    payload = db.decode(row['payload']) if row else {}
    if not payload.get('prompt_selection_hash'):
        return None
    if (payload.get('gate_type')!='script_confirm' or payload.get('action')!='custom'
            or payload.get('script_task_id')!=task['task_id'] or payload.get('script_revision')!=task['revision']
            or payload.get('script_version')!=task['artifact_version'] or 'editable_line_ids' in args):
        raise failed('scriptwriter_version_conflict','更新提示词须对原确认卡片的准确稿件进行整稿修改')
    selected = prompt_selection(cur,parent)
    if db.fingerprint(selected)!=payload['prompt_selection_hash']:
        raise failed('scriptwriter_settings_changed','提交修改要求后提示词选择已变化，请重新确认修改要求')
    return selected


def _model_allowed(cur, settings):
    policy = agent_settings.read_policy(cur, 'script_writer')
    _, registered = agent_policy.registered_models('script_writer')
    if settings['model'] not in policy['allowed_models'] or settings['model'] not in registered:
        raise failed('scriptwriter_model_removed', '原编剧模型已停止接受新请求；原任务仍可读取和恢复')


def _original(cur, task, lease):
    cur.execute('SELECT ' + OP_FIELDS + ' FROM scriptwriter_operations '
        'WHERE task_id=%s AND revision=%s AND is_deleted=0 FOR UPDATE', (task['task_id'], task['revision']))
    operation = cur.fetchone()
    if not operation:
        raise original_failure(None)
    if operation['lease_token'] != lease and operation['state'] in {'reserved', 'started'}:
        state = 'unknown' if operation['state'] == 'started' else 'failed'
        effect = 'unknown' if state == 'unknown' else 'none'
        code = 'scriptwriter_outcome_unknown' if state == 'unknown' else 'scriptwriter_interrupted_before_send'
        if operation['response_ref']:
            state, effect, code = 'failed', 'completed', 'scriptwriter_original_result_pending'
        elif operation['model_request_id']:
            cur.execute('SELECT state,error_code FROM director_model_requests WHERE request_id=%s',
                        (operation['model_request_id'],))
            model = cur.fetchone()
            if model and model['state'] in {'completed', 'rejected'}:
                state = 'failed'
                effect = 'completed' if model['state'] == 'completed' else 'none'
                code = 'scriptwriter_original_response_missing' if effect == 'completed' else 'scriptwriter_model_rejected'
        message = {'none': '原步骤没有发送成功；请读取原操作原因',
                   'completed': '原模型已完成；仅回收原响应或结果，不能自动重发',
                   'unknown': '原模型结果尚未确认，已暂停自动重试'}[effect]
        detail = failure_record(code, message, side_effect=effect, phase='recovery')
        cur.execute('UPDATE scriptwriter_operations SET state=%s,side_effect_state=%s,error_code=%s,failure=%s '
            'WHERE task_id=%s AND revision=%s AND lease_token=%s AND state=%s AND is_deleted=0',
            (state, effect, code, db.encode(detail), task['task_id'], task['revision'],
             operation['lease_token'], operation['state']))
        operation.update(state=state, side_effect_state=effect, error_code=code, failure=detail)
    if operation['state'] in {'failed', 'unknown'} and task['status'] == 'working':
        cur.execute("UPDATE scriptwriter_tasks SET status=%s WHERE task_id=%s AND revision=%s AND status='working'",
                    (operation['state'], task['task_id'], task['revision']))
        task['status'] = operation['state']
    return operation


def prepare(cid, input_id, lease, args):
    validate_args(args)
    key = db.fingerprint(args)
    with db.tx() as cur:
        parent = fence(cur, cid, input_id, lease)
        if args['action'] != 'get':
            prior = _prior(cur, cid, input_id, key)
            if prior:
                return {'prior': prior, 'call_key': key, 'session_id': parent['session_id']}
            if not value('SCRIPT_WRITER_ENABLED'):
                raise failed('scriptwriter_disabled', '当前未开放新编剧操作；原任务仍可读取和恢复')
        task = read(cur, cid, args['task_id'], lock=True) if args.get('task_id') else None
        original = None
        if task and args['action'] == 'get':
            if args.get('artifact_version') is not None:
                cur.execute('SELECT ' + OP_FIELDS + ' FROM scriptwriter_operations '
                    "WHERE task_id=%s AND artifact_version=%s AND state='completed' AND is_deleted=0",
                    (task['task_id'], args['artifact_version']))
                original = cur.fetchone()
                if not original:
                    raise failed('scriptwriter_artifact_missing', '该编剧任务没有指定的已完成稿件版本')
            elif task['status'] in {'working', 'failed', 'unknown'}:
                original = _original(cur, task, lease)
        if task and args['action'] != 'get':
            if task['revision'] != args['expected_revision']:
                raise failed('scriptwriter_version_conflict', '编剧修订已变化，请重新读取当前任务')
            if task['status'] in {'working', 'unknown'}:
                raise failed('scriptwriter_outcome_unknown', '原编剧步骤尚未结束或结果未确认', side_effect='unknown')
        settings = task['effective_settings'] if task else _settings(cur, parent)
        if args['action'] in MODEL_ACTIONS:
            _model_allowed(cur, settings)
        analysis = None
        source = None
        if args['action']=='revise' and 'brief' in args:
            brief = args['brief']
            if not isinstance(brief,dict) or set(brief)!={'run_id','plan_version'} or 'editable_line_ids' in args:
                raise ValueError('原作整稿修订的 brief 只接受 run_id 和 plan_version')
            from .script_confirmation import run_source
            source = run_source(cur,parent,brief['run_id'],brief['plan_version'])
        if args['action']=='create':
            brief = args['brief']
            if 'run_id' in brief:
                if (set(brief) != {'run_id','plan_version','intent'} or not isinstance(brief['intent'],str)
                        or not brief['intent'].strip()):
                    raise ValueError('已有作品改稿只接受 run_id、plan_version 和非空 intent')
                from .script_confirmation import run_source
                source = run_source(cur,parent,brief['run_id'],brief['plan_version'])
            elif {'existing_script_context','source_run_id','plan_version','updream_project_id'} & brief.keys():
                raise ValueError('原作品内容只能从已提交的作品版本恢复')
            from .catalog_selection import require_tokens,writer_tokens
            require_tokens(cur,cid,writer_tokens(brief))
            if brief.get('research_ref_id') or brief.get('research_revision') is not None:
                from . import video_analysis
                analysis = video_analysis.snapshot(cur,parent,brief.get('research_ref_id'),brief.get('research_revision'))
        return {'task': task, 'call_key': key, 'session_id': parent['session_id'],
                'run_source':source, 'revision_prompt': _revision_prompt(cur,parent,input_id,args,task),
                'effective_settings': settings, 'original_operation': original, 'analysis_snapshot':analysis}


def focus(cid, input_id, lease, task_id, revision):
    from .director_context import select_writer
    with db.tx() as cur:
        fence(cur,cid,input_id,lease)
        task=read(cur,cid,task_id,lock=True)
        if task['revision']!=revision:
            raise failed('scriptwriter_version_conflict','编剧任务在读取期间已变化，请重新读取')
        select_writer(cur,cid,task_id)


def reserve(cid, input_id, lease, args, prepared, input_ref, token_budget):
    validate_args(args)
    if prepared['call_key'] != db.fingerprint(args):
        raise failed('scriptwriter_input_changed', '准备期间编剧操作内容已变化')
    model_step = args['action'] in MODEL_ACTIONS
    if type(token_budget) is not int or token_budget < 0 or (not model_step and token_budget != 0):
        raise failed('scriptwriter_budget_invalid', '编剧步骤预算无效')
    if args['action'] == 'get':
        raise failed('scriptwriter_action_invalid', '读取原任务不能预留新步骤')
    duration = value('SCRIPT_WRITER_STEP_SECONDS') if model_step else 0
    with db.tx() as cur:
        parent = fence(cur, cid, input_id, lease)
        prior = _prior(cur, cid, input_id, prepared['call_key'])
        if prior:
            return {'prior': prior}
        if not value('SCRIPT_WRITER_ENABLED'):
            raise failed('scriptwriter_disabled', '当前未开放新的编剧操作')
        if prepared.get('run_source'):
            from .script_confirmation import recheck_source
            recheck_source(cur,parent,prepared['run_source'])
        if args['action'] == 'create':
            from .catalog_selection import require_tokens,writer_tokens
            require_tokens(cur,cid,writer_tokens(args['brief']))
            if prepared.get('analysis_snapshot'):
                from . import video_analysis
                original = prepared['analysis_snapshot']
                if video_analysis.snapshot(cur,parent,original['task_id'],original['revision']) != original:
                    raise failed('scriptwriter_analysis_changed','准备期间原解析引用变化，未请求新模型')
            settings = _settings(cur, parent)
            if settings != prepared['effective_settings']:
                raise failed('scriptwriter_settings_changed', '准备期间设置已变化，请重新准备新剧本')
            limit = value('SCRIPT_WRITER_TASK_LIMIT')
            cur.execute('SELECT id FROM scriptwriter_tasks FORCE INDEX(idx_scriptwriter_conversation) '
                'WHERE conversation_id=%s AND is_deleted=0 ORDER BY id LIMIT %s', (cid, limit))
            if len(cur.fetchall()) >= limit:
                raise failed('scriptwriter_task_limit', '本对话编剧任务已达上限，请修改已有剧本')
            task = {'task_id': db.ident(), 'revision': 0, 'request_count': 0, 'reserved_tokens': 0, 'reserved_seconds': 0}
            cur.execute("INSERT INTO scriptwriter_tasks(task_id,conversation_id,status,effective_settings) VALUES(%s,%s,'working',%s)",
                        (task['task_id'], cid, db.encode(settings)))
        else:
            task = read(cur, cid, args['task_id'], lock=True)
            if task['revision'] != args['expected_revision'] or task['status'] in {'working', 'unknown'}:
                raise failed('scriptwriter_version_conflict', '编剧步骤已变化，请重新读取')
            if _revision_prompt(cur,parent,input_id,args,task) != prepared.get('revision_prompt'):
                raise failed('scriptwriter_settings_changed','编剧提示词授权发生变化，未发送请求')
            if task['effective_settings'] != prepared['effective_settings']:
                raise failed('scriptwriter_settings_changed', '原编剧设置快照不一致，拒绝提交')
        if model_step:
            _model_allowed(cur, prepared['effective_settings'])
        budgets = (('revision', 1, 'SCRIPT_WRITER_REVISION_LIMIT'),
                   ('request_count', int(model_step), 'SCRIPT_WRITER_REQUEST_LIMIT'),
                   ('reserved_tokens', token_budget, 'SCRIPT_WRITER_TOKEN_BUDGET'),
                   ('reserved_seconds', duration, 'SCRIPT_WRITER_EXECUTION_SECONDS'))
        for field, increment, config in budgets:
            if task[field] + increment > value(config):
                raise failed('scriptwriter_budget_exhausted',
                    f'编剧累计预算已达上限：{field} 已用 {task[field]}，本次 {increment}，上限 {value(config)}')
        revision = task['revision'] + 1
        cur.execute("UPDATE scriptwriter_tasks SET revision=%s,status='working',request_count=request_count+%s,"
                    'reserved_tokens=reserved_tokens+%s,reserved_seconds=reserved_seconds+%s WHERE task_id=%s',
                    (revision, int(model_step), token_budget, duration, task['task_id']))
        cur.execute('INSERT INTO scriptwriter_operations(task_id,revision,conversation_id,input_id,lease_token,call_key,action,state,input_ref) '
                    "VALUES(%s,%s,%s,%s,%s,%s,%s,'reserved',%s)",
                    (task['task_id'], revision, cid, input_id, lease, prepared['call_key'], args['action'], db.encode(input_ref)))
        from .director_context import select_writer
        select_writer(cur,cid,task['task_id'])
        db.event(cur, cid, 'turn.progress', {'status': 'working', 'message': '编剧正在创作剧本' if model_step else '编剧正在校验修改后的剧本'}, input_id)
    return {'task_id': task['task_id'], 'revision': revision, 'input_id': input_id,
            'conversation_id': cid, 'lease': lease, 'action': args['action']}


def started(operation, request_id):
    with db.tx() as cur:
        fence(cur, operation['conversation_id'], operation['input_id'], operation['lease'])
        cur.execute("UPDATE scriptwriter_operations SET state='started',side_effect_state='unknown',model_request_id=%s "
            "WHERE task_id=%s AND revision=%s AND lease_token=%s AND state='reserved' "
            "AND action IN ('create','reply','revise') AND is_deleted=0",
            (request_id, operation['task_id'], operation['revision'], operation['lease']))
        if cur.rowcount != 1:
            raise db.LeaseLost()


def response_receipt(operation, request_id, ref):
    with db.tx() as cur:
        cur.execute('SELECT model_request_id,response_ref FROM scriptwriter_operations '
            'WHERE task_id=%s AND revision=%s AND lease_token=%s FOR UPDATE',
            (operation['task_id'], operation['revision'], operation['lease']))
        row = cur.fetchone()
        if not row or row['model_request_id'] != request_id:
            raise failed('scriptwriter_response_identity_mismatch', '原模型响应身份不一致', side_effect='completed')
        original = db.decode(row['response_ref'])
        if original:
            if original != ref:
                raise failed('scriptwriter_response_conflict', '原响应已保存，拒绝用不同正文覆盖', side_effect='completed')
            return
        cur.execute("UPDATE scriptwriter_operations SET response_ref=%s,side_effect_state='completed' "
            'WHERE task_id=%s AND revision=%s AND lease_token=%s',
            (db.encode(ref), operation['task_id'], operation['revision'], operation['lease']))


def receipt(operation, *, result_ref=None, artifact_version=None, error_code=None, unknown=False, failure=None):
    """Late original evidence only; never advances the parent or current task."""
    with db.tx() as cur:
        cur.execute('SELECT action,state,side_effect_state,result_ref FROM scriptwriter_operations '
            'WHERE task_id=%s AND revision=%s AND lease_token=%s FOR UPDATE',
            (operation['task_id'], operation['revision'], operation['lease']))
        row = cur.fetchone()
        if not row:
            return False
        if row['state'] == 'completed':
            if result_ref and db.decode(row['result_ref']) != result_ref:
                raise failed('scriptwriter_result_conflict', '原结果已保存，拒绝覆盖')
            return False
        model_step = row['action'] in MODEL_ACTIONS
        effect = ('completed' if model_step else 'none') if result_ref else (
            failure['side_effect_state'] if failure else 'unknown' if unknown else 'none')
        # Once completed upstream, a local processing error cannot downgrade the fact.
        if row['side_effect_state'] == 'completed':
            effect = 'completed'
        if row['state'] in {'failed', 'unknown'} and not result_ref and effect != 'completed':
            return False
        if failure:
            failure = {**failure, 'side_effect_state': effect}
        state = 'completed' if result_ref else 'unknown' if effect == 'unknown' else 'failed'
        cur.execute('UPDATE scriptwriter_operations SET state=%s,side_effect_state=%s,result_ref=%s,'
            'artifact_version=%s,error_code=%s,failure=%s WHERE task_id=%s AND revision=%s AND lease_token=%s',
            (state, effect, db.encode(result_ref) if result_ref else None, artifact_version,
             error_code, db.encode(failure) if failure else None,
             operation['task_id'], operation['revision'], operation['lease']))
        return True


def _publish_task(cur, task, session, ref):
    if session['task_id'] != task['task_id'] or session['revision'] != task['revision']:
        raise failed('scriptwriter_context_mismatch', '编剧结果对象与原任务修订不一致')
    version = session.get('artifact_version', 0)
    expected = task['artifact_version'] + int(session['status'] == 'completed')
    if session['status'] not in {'completed', 'input-required'} or version != expected:
        raise failed('scriptwriter_artifact_conflict', '编剧稿件版本推进不一致')
    if session.get('settings_hash') != task['effective_settings']['settings_hash']:
        raise failed('scriptwriter_settings_changed', '编剧结果与冻结设置不一致')
    content_hash = session.get('content_sha256') if session['status'] == 'completed' else task['content_hash']
    if session['status'] == 'completed' and (not isinstance(content_hash, str) or not re.fullmatch('[0-9a-f]{64}', content_hash)):
        raise failed('scriptwriter_content_hash_missing', '完成稿缺少准确内容摘要')
    cur.execute('UPDATE scriptwriter_tasks SET status=%s,session_ref=%s,artifact_version=%s,content_hash=%s,'
        'confirmed_artifact_version=0,confirmed_hash=NULL,confirmation_gate_id=NULL '
        'WHERE task_id=%s AND revision=%s AND is_deleted=0',
        (session['status'], db.encode(ref), version, content_hash, task['task_id'], task['revision']))
    return version if session['status'] == 'completed' else None


def publish(operation, session, ref):
    with db.tx() as cur:
        parent = fence(cur, operation['conversation_id'], operation['input_id'], operation['lease'])
        if session.get('_run_source'):
            from .script_confirmation import recheck_source
            recheck_source(cur,parent,session['_run_source'])
        task = read(cur, operation['conversation_id'], operation['task_id'], lock=True)
        if task['revision'] != operation['revision'] or task['status'] != 'working':
            raise db.LeaseLost()
        artifact_version = _publish_task(cur, task, session, ref)
        local = operation['action'] in LOCAL_ACTIONS
        cur.execute("UPDATE scriptwriter_operations SET state='completed',side_effect_state=%s,result_ref=%s,"
            'artifact_version=%s,error_code=NULL,failure=NULL WHERE task_id=%s AND revision=%s AND lease_token=%s '
            'AND action=%s AND state=%s AND is_deleted=0',
            ('none' if local else 'completed', db.encode(ref), artifact_version, task['task_id'], task['revision'],
             operation['lease'], operation['action'], 'reserved' if local else 'started'))
        if cur.rowcount != 1:
            raise db.LeaseLost()
        db.event(cur, operation['conversation_id'], 'turn.progress', {'status': 'working',
            'message': '编剧已完成剧本，主导演正在整理' if session['status'] == 'completed' else '编剧已提出待确认信息，主导演正在核对'},
            operation['input_id'])


def recover_result(cid, input_id, lease, task, session, ref):
    with db.tx() as cur:
        parent = fence(cur, cid, input_id, lease)
        if session.get('_run_source'):
            from .script_confirmation import recheck_source
            recheck_source(cur,parent,session['_run_source'])
        current = read(cur, cid, task['task_id'], lock=True)
        if current['revision'] != task['revision'] or current['status'] not in {'working', 'unknown', 'failed'}:
            raise failed('scriptwriter_version_conflict', '恢复期间编剧状态已变化，请重新读取')
        cur.execute('SELECT state,result_ref,artifact_version FROM scriptwriter_operations WHERE task_id=%s AND revision=%s AND is_deleted=0 FOR UPDATE',
                    (task['task_id'], task['revision']))
        original = cur.fetchone()
        if not original or original['state'] != 'completed' or db.decode(original['result_ref']) != ref:
            raise failed('scriptwriter_receipt_mismatch', '原编剧回执与恢复结果不一致')
        expected = session.get('artifact_version') if session.get('status') == 'completed' else None
        if original['artifact_version'] is not None and original['artifact_version'] != expected:
            raise failed('scriptwriter_artifact_conflict', '原稿件版本与恢复结果不一致')
        version = _publish_task(cur, current, session, ref)
        cur.execute('UPDATE scriptwriter_operations SET artifact_version=%s WHERE task_id=%s AND revision=%s AND is_deleted=0',
                    (version, task['task_id'], task['revision']))
        db.event(cur, cid, 'turn.progress', {'status': 'working', 'message': '主导演已取回编剧的原步骤结果'}, input_id)


def fail(operation, code, *, unknown=False, failure=None):
    if not receipt(operation, error_code=code, unknown=unknown, failure=failure):
        return
    try:
        with db.tx() as cur:
            fence(cur, operation['conversation_id'], operation['input_id'], operation['lease'])
            cur.execute('SELECT state FROM scriptwriter_operations WHERE task_id=%s AND revision=%s',
                        (operation['task_id'], operation['revision']))
            original = cur.fetchone()
            if original['state'] not in {'failed', 'unknown'}:
                return
            cur.execute("UPDATE scriptwriter_tasks SET status=%s WHERE task_id=%s AND revision=%s AND status='working' AND is_deleted=0",
                        (original['state'], operation['task_id'], operation['revision']))
    except (db.LeaseLost, Cancelled):
        pass

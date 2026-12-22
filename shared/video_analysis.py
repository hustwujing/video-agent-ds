"""Analysis identities and immutable versions, scheduled only by the original media queue."""
import math
import re
from pathlib import PurePosixPath

from . import agent_policy, agent_settings, db, turns
from .errors import Failure, OperationError
from .runtime_config import value


TASK_FIELDS = ('task_id,conversation_id,owner_id,revision,current_job_id,source,observed_source,'
               'effective_settings,artifact_revision,artifact_ref,reserved_calls,model_budget,revision_limit')
CREATE_FIELDS = {'ref_id','asset_id','user_confirmed','creative_goal','max_shots','start_sec','end_sec'}


def failure(code, message, *, effect='none'):
    return OperationError(Failure(code, message, 'video_analysis',
        '读取原解析任务及准确版本；未知结果不要重新创建或改换模型', False, effect))


def _text(raw, maximum):
    if not isinstance(raw, str) or not raw.strip() or len(raw.encode()) > maximum or '\x00' in raw:
        raise failure('video_analysis_text_invalid', '解析问题或关注点为空、无效或超过上限')
    return raw.strip()


def validate(operation):
    if not isinstance(operation, dict):raise failure('video_analysis_operation_invalid', '解析操作需要对象')
    action = operation.get('action')
    fields = {'create':CREATE_FIELDS, 'get':{'task_id','revision'},
              'query':{'task_id','expected_revision','question'},
              'refine':{'task_id','expected_revision','start_sec','end_sec','focus'},
              'cancel':{'task_id','expected_revision'}}
    if not isinstance(action, str) or action not in fields:
        raise failure('video_analysis_operation_invalid', '请明确选择新建解析、读取、追问、精查或取消')
    if operation.keys() - fields[action] - {'action'}:
        allowed = '、'.join(sorted(fields[action]))
        raise OperationError(Failure('video_analysis_operation_invalid', '解析参数与所选操作不匹配',
                                     'video_analysis', f'{action} 仅可附带 {allowed}，请移除其他字段'))
    if len(db.encode(operation).encode()) > 32768:
        raise failure('video_analysis_input_limit', '解析操作超过输入字节上限')
    if action != 'create':
        task = operation.get('task_id')
        if type(task) is not str or not agent_policy.ID_PATTERN.fullmatch(task):
            raise failure('video_analysis_operation_invalid', '需要原解析任务编号，请核对原解析回执')
        revision = operation.get('revision' if action == 'get' else 'expected_revision')
        if (action != 'get' or revision is not None) and (type(revision) is not int or not 1 <= revision <= 64):
            raise failure('video_analysis_revision_invalid', '请提供准确的原解析修订')
    if action == 'query':_text(operation.get('question'), value('VIDEO_ANALYSIS_QUERY_BYTES'))
    if action == 'refine':
        if operation.get('focus') is not None:_text(operation['focus'], value('VIDEO_ANALYSIS_QUERY_BYTES'))
        window(operation.get('start_sec'), operation.get('end_sec'))
    if action == 'create':
        if operation.get('user_confirmed') is not True:
            raise failure('video_analysis_confirmation_required', '请先明确确认要解析的原视频')
        if bool(operation.get('ref_id')) == bool(operation.get('asset_id')):
            raise failure('video_analysis_source_invalid', '请选择一个准确的参考候选或视频附件')
        if operation.get('asset_id'):agent_policy.identifier(operation['asset_id'])
        if operation.get('ref_id') and (not isinstance(operation['ref_id'],str)
                or not re.fullmatch(r'[A-Za-z0-9:_-]{1,100}', operation['ref_id'])):
            raise failure('video_analysis_source_invalid', '参考候选标识无效')
        if operation.get('creative_goal') is not None:_text(operation['creative_goal'], 8192)
        if operation.get('max_shots') is not None and (type(operation['max_shots']) is not int
                or not 2 <= operation['max_shots'] <= 32):
            raise failure('video_analysis_shot_limit', '解析镜头上限需要为 2～32 的整数')
        if operation.get('start_sec') is not None or operation.get('end_sec') is not None:
            window(operation.get('start_sec', 0), operation.get('end_sec'))


def window(start, end):
    if any(type(item) not in (int,float) or not math.isfinite(item) for item in (start,end)) or not 0 <= start < end:
        raise failure('video_analysis_window_invalid', '精查时段需要有限且递增的原视频秒数')
    return [start,end]


def read(cur, cid, task_id, *, lock=False):
    cur.execute('SELECT ' + TASK_FIELDS + ' FROM video_analysis_tasks WHERE task_id=%s '
                'AND conversation_id=%s AND is_deleted=0' + (' FOR UPDATE' if lock else ''), (task_id,cid))
    task = cur.fetchone()
    if not task:raise failure('video_analysis_not_found', '当前对话没有该解析任务')
    for key in ('source','observed_source','effective_settings','artifact_ref'):task[key] = db.decode(task[key])
    return task


def snapshot(cur, parent, task_id, revision):
    """Exact retained analysis facts for another agent; never an approval."""
    agent_policy.identifier(task_id)
    if type(revision) is not int or not 1<=revision<=64:
        raise failure('video_analysis_revision_required','引用解析需要准确的任务编号与修订')
    task = read(cur,parent['id'],task_id)
    if task['owner_id']!=parent['owner_id']:raise failure('video_analysis_owner_mismatch','解析来源不属于当前用户')
    cur.execute('SELECT job_id,action,artifact_ref FROM video_analysis_operations '
                'WHERE task_id=%s AND revision=%s AND conversation_id=%s AND is_deleted=0',
                (task_id,revision,parent['id']))
    operation = cur.fetchone()
    if not operation or not operation['artifact_ref']:
        raise failure('video_analysis_artifact_missing','该解析版本没有已归档的原片事实')
    cur.execute('SELECT status FROM media_jobs WHERE id=%s AND conversation_id=%s AND is_deleted=0',
                (operation['job_id'],parent['id']))
    job = cur.fetchone()
    if not job or job['status']!='completed':
        raise failure('video_analysis_artifact_unpublished','该解析操作未成功发布，不能用它推进新创作')
    ref = object_ref(db.decode(operation['artifact_ref']),value('VIDEO_ANALYSIS_ARTIFACT_BYTES'))
    return {'task_id':task_id,'revision':revision,'job_id':operation['job_id'],
            'action':operation['action'],'artifact_ref':ref}


def allowed(cur, settings):
    current = agent_settings.read_policy(cur, 'video_analysis')
    _, registered = agent_policy.registered_models('video_analysis')
    if settings['model'] not in current['allowed_models'] or settings['model'] not in registered:
        raise failure('video_analysis_model_removed', '原解析模型已停止接受新请求；原结果仍可读取和恢复')


def prepare(cur, parent, operation, args):
    """Parent is already fenced; no object/network I/O occurs here."""
    validate(operation)
    action = operation['action']
    if action == 'create':
        limit = value('VIDEO_ANALYSIS_TASK_LIMIT')
        cur.execute('SELECT id FROM video_analysis_tasks FORCE INDEX(idx_video_analysis_quota) '
                    'WHERE conversation_id=%s ORDER BY id LIMIT %s', (parent['id'],limit))
        if len(cur.fetchall()) >= limit:raise failure('video_analysis_task_limit', '本会话保留的解析任务已达上限')
        settings = agent_settings.resolve(cur, parent, 'video_analysis')
        allowed(cur, settings)
        return {'task_id':db.ident(),'revision':1,'settings':settings,'action':action,
                'args':dict(args),'calls':value('REFERENCE_ANALYSIS_MODEL_CALL_LIMIT'), 'task':None}
    task = read(cur, parent['id'], operation['task_id'], lock=True)
    if task['owner_id'] != parent['owner_id']:raise failure('video_analysis_owner_mismatch', '原解析任务归属不符')
    if task['revision'] != operation['expected_revision']:
        raise failure('video_analysis_revision_conflict', '原解析修订已变化，请先读取当前任务')
    cur.execute('SELECT status,result FROM media_jobs WHERE id=%s AND conversation_id=%s AND is_deleted=0',
                (task['current_job_id'], parent['id']))
    previous = cur.fetchone()
    if not previous or previous['status'] != 'completed' or not task['artifact_ref']:
        effect = ((db.decode(previous['result']) or {}).get('error') or {}).get('side_effect_state','unknown') if previous else 'unknown'
        raise failure('video_analysis_original_unresolved', '原解析操作尚未成功完成，不能续接新模型请求', effect=effect)
    calls = 1 if action == 'query' else value('REFERENCE_ANALYSIS_MODEL_CALL_LIMIT')
    if task['revision'] >= task['revision_limit'] or task['reserved_calls'] + calls > task['model_budget']:
        raise failure('video_analysis_budget', '原解析任务已达到修订或累计模型预算')
    allowed(cur, task['effective_settings'])
    if action == 'refine':
        observed = task['observed_source'] or {}
        captured = observed.get('window')
        if not observed.get('object_ref') or not isinstance(captured,list) or len(captured)!=2:
            raise failure('video_analysis_original_media_missing', '原解析未保留可精查的视频；请提供原视频文件后重新授权')
        start, end = window(operation['start_sec'],operation['end_sec'])
        if not captured[0] <= start < end <= captured[1]:
            raise failure('video_analysis_window_unavailable', '所选时段超出已保留的原片范围；请提供包含该时段的原视频')
    return {'task_id':task['task_id'], 'revision':task['revision']+1, 'settings':task['effective_settings'],
            'action':action, 'args':{'user_confirmed':True}, 'calls':calls, 'task':task}


def bind(cur, parent, jid, prepared, operation, source=None):
    task = prepared['task']
    task_id, revision = prepared['task_id'],prepared['revision']
    if task is None:
        if not isinstance(source, dict):raise failure('video_analysis_source_missing', '原视频或候选对象引用缺失')
        cur.execute('INSERT INTO video_analysis_tasks(task_id,conversation_id,owner_id,revision,current_job_id,'
                    'source,effective_settings,reserved_calls,model_budget,revision_limit) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)',
                    (task_id,parent['id'],parent['owner_id'],revision,jid,db.encode(source),db.encode(prepared['settings']),
                     prepared['calls'],value('VIDEO_ANALYSIS_MODEL_BUDGET'),value('VIDEO_ANALYSIS_REVISION_LIMIT')))
    else:
        if not cur.execute('UPDATE video_analysis_tasks SET revision=%s,current_job_id=%s,reserved_calls=reserved_calls+%s '
                           'WHERE task_id=%s AND conversation_id=%s AND revision=%s AND current_job_id=%s AND is_deleted=0',
                           (revision,jid,prepared['calls'],task_id,parent['id'],task['revision'],task['current_job_id'])):
            raise db.LeaseLost()
    artifact = task['artifact_ref'] if task else None
    cur.execute('INSERT INTO video_analysis_operations(task_id,revision,conversation_id,job_id,action,artifact_ref) '
                'VALUES(%s,%s,%s,%s,%s,%s)', (task_id,revision,parent['id'],jid,prepared['action'],
                                          db.encode(artifact) if artifact else None))
    # Freeze recommendation limits separately from the analysis model and
    # its settings hash. Only a new revision may adopt a different video model.
    recommendation = None
    if prepared['action'] != 'query':
        from .generation_settings import video_plan_constraints
        capabilities = video_plan_constraints(agent_settings.resolve(cur, parent, 'video'))
        recommendation = {key: capabilities[key] for key in ('model', 'min_sec', 'max_sec')}
    return {'task_id':task_id,'revision':revision,'action':prepared['action'], 'operation':operation,
            'video_recommendation':recommendation,
            'effective_settings':prepared['settings'], 'model_call_limit':prepared['calls'],
            'source':source if task is None else task['source'],
            'observed_source':task['observed_source'] if task else None, 'artifact_ref':artifact, 'slots':{}}


def model_scope(current):
    scope = (db.decode(current['payload']) or {}).get('_analysis')
    if (not isinstance(scope, dict) or scope.get('action') not in {'create','query','refine'}
            or type(scope.get('model_call_limit')) is not int or not 1 <= scope['model_call_limit'] <= 4
            or not isinstance(scope.get('slots'), dict) or len(scope['slots']) > scope['model_call_limit']):
        raise failure('video_analysis_scope_missing', '原解析执行范围缺失，不能推断模型身份并重发', effect='unknown')
    return scope


def input_required(metadata):
    """Normalize only an explicit no-media result, never a transport/model error."""
    if not isinstance(metadata,dict) or metadata.get('status') != 'metadata_only_cannot_watch':
        raise failure('video_analysis_preparation_invalid','缺少明确的原片不可观看结果')
    summary = _text(metadata.get('summary'),2048)
    missing = metadata.get('missing_hard_assets')
    if not isinstance(missing,list) or not 1 <= len(missing) <= 3:
        raise failure('video_analysis_preparation_invalid','待补素材说明缺失或超过边界')
    missing = [_text(item,2048) for item in missing]
    return {'status':'metadata_only_cannot_watch','a2a_state':'input-required',
            'summary':summary,'questions':missing,'missing_hard_assets':missing}


def needs_input(scope):
    metadata = (scope.get('prepared') or {}).get('metadata') or {}
    return metadata.get('status') == 'metadata_only_cannot_watch'


def record_prepared(job, prepared, observed):
    """Freeze bytes before the first model; original media lease is the sole writer."""
    if (not isinstance(prepared,dict) or prepared.keys()!={'metadata','files'}
            or not isinstance(prepared['metadata'],dict) or not isinstance(prepared['files'],dict)
            or len(prepared['files'])>3 or len(db.encode(prepared).encode())>32768):
        raise failure('video_analysis_preparation_invalid','解析准备信息超过边界')
    waiting = prepared['metadata'].get('status') == 'metadata_only_cannot_watch'
    if waiting:
        if prepared['metadata'] != input_required(prepared['metadata']) or prepared['files'] or observed is not None:
            raise failure('video_analysis_preparation_invalid','待补素材不能带已观看视频或事实文件')
    elif not prepared['files'] or prepared['metadata'].get('status') != 'prepared':
        raise failure('video_analysis_preparation_invalid','原片准备缺少可观看文件')
    for name,ref in prepared['files'].items():
        path = PurePosixPath(name)
        if len(name)>512 or path.is_absolute() or '..' in path.parts or not name.startswith('runs/'):
            raise failure('video_analysis_preparation_invalid','解析准备文件路径不属于当前任务')
        object_ref(ref,value('MAX_UPLOAD_BYTES'))
    if observed is not None:
        if not isinstance(observed,dict) or observed.keys()!={'object_ref','window'}:
            raise failure('video_analysis_source_invalid','原视频归档范围无效')
        object_ref(observed['object_ref'],value('MAX_UPLOAD_BYTES'))
        if not isinstance(observed['window'],list) or len(observed['window'])!=2:
            raise failure('video_analysis_source_invalid','原视频归档窗口无效')
        window(*observed['window'])
    from . import media
    with db.tx() as cur:
        cur.execute('SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE',(job['conversation_id'],))
        if not cur.fetchone():raise db.LeaseLost()
        current = media.owned(cur,job,lock=True)
        if current['cancel_requested']:
            from .errors import Cancelled
            raise Cancelled()
        scope = model_scope(current)
        if waiting and (scope['action'] != 'create' or scope['slots']):
            raise failure('video_analysis_preparation_invalid','已有模型请求或精查不能改成待补素材')
        if scope.get('prepared') is not None:
            if scope['prepared'] != prepared or scope['observed_source'] != observed:raise db.LeaseLost()
            job['payload'] = current['payload']
            return
        cur.execute('SELECT request_key FROM discovery_model_attempts WHERE job_id=%s LIMIT 1',(job['id'],))
        if cur.fetchone():raise failure('video_analysis_preparation_late','原模型已提交，不能替换其准备输入',effect='unknown')
        payload = db.decode(current['payload'])
        payload['_analysis'].update(prepared=prepared,observed_source=observed)
        cur.execute('UPDATE media_jobs SET payload=%s WHERE id=%s AND lease=%s',(db.encode(payload),job['id'],job['lease']))
        job['payload'] = db.encode(payload)


def reserve_slot(cur, current, payload, key, scope):
    """Called only for a fresh request, under the original parent/job locks."""
    step = payload.get('analysis_step')
    if scope['action']!='query' and (not scope.get('prepared') or needs_input(scope)):
        raise failure('video_analysis_preparation_missing','原视频尚未冻结归档，不能开始模型请求')
    if type(step) is not int or not 0 <= step < scope['model_call_limit']:
        raise failure('video_analysis_step_invalid', '解析步骤缺失或超过原任务边界')
    previous = scope['slots'].get(str(step))
    if previous is not None:
        # Matching completed attempts have already returned from the ledger.
        # No matching attempt here means changed input or missing evidence.
        raise failure('video_analysis_step_changed', '原解析步骤已有请求，不能以变化后的输入重发', effect='unknown')
    settings = scope.get('effective_settings') or {}
    if payload.get('model') != settings.get('model') or not settings.get('model'):
        raise failure('video_analysis_model_mismatch', '解析模型与原任务冻结设置不符')
    allowed(cur, settings)
    return '$._analysis.slots.' + '"' + str(step) + '"'


def defer_collection(job, error):
    """Retry only local collection on the same running identity and original deadline."""
    if (job.get('kind') != 'reference_analyze' or error.side_effect_state not in {'completed','none'}
            or error.code not in {'video_analysis_storage_timeout', 'video_analysis_storage_failed',
                                  'video_analysis_storage_process_failed'}):
        return False
    from . import media
    delay = value('MEDIA_COLLECTION_RETRY_SECONDS')
    with db.tx() as cur:
        cur.execute('SELECT id FROM conversations WHERE id=%s AND is_deleted=0 FOR UPDATE', (job['conversation_id'],))
        if not cur.fetchone():raise db.LeaseLost()
        current = media.owned(cur, job, lock=True)
        if (current['status'] != 'running' or current['cancel_requested']
                or current['collection_retries'] >= value('MEDIA_COLLECTION_RETRIES')):
            return False
        scope = model_scope(current)
        waiting = needs_input(scope)
        if (error.side_effect_state=='none') != waiting:return False
        if scope['action'] != 'query' and not scope.get('prepared'):return False
        cur.execute('SELECT %s-TIMESTAMPDIFF(MICROSECOND,started_at,NOW(6))/1000000 AS remaining '
                    'FROM media_jobs WHERE id=%s', (value('REFERENCE_ANALYSIS_TIMEOUT_SECONDS'), job['id']))
        remaining = cur.fetchone()['remaining']
        if remaining is None or remaining <= delay:return False
        cur.execute('SELECT state FROM discovery_model_attempts FORCE INDEX(idx_discovery_job) '
                    'WHERE job_id=%s ORDER BY id LIMIT %s', (job['id'], scope['model_call_limit'] + 1))
        attempts = cur.fetchall()
        if waiting and attempts:return False
        if not waiting and (not attempts or len(attempts) > scope['model_call_limit']
                or any(attempt['state'] != 'completed' for attempt in attempts)):
            return False
        cur.execute("UPDATE media_jobs SET payload=JSON_SET(payload,'$._analysis.recovery_only',CAST('true' AS JSON)) "
                    'WHERE id=%s AND lease=%s', (job['id'], job['lease']))
        media.pause_owned(cur, current, delay, 'recover_analysis', collection_retry=True,
                          event_stage='archive_retry')
        return True


def source_record(args, manifest, asset):
    if args.get('asset_id'):
        return {'asset_id':args['asset_id'],'name':asset['name'],'object_ref':db.decode(asset['object_ref'])}
    ref_id = args['ref_id']
    safe = re.sub(r'[^0-9A-Za-z._-]+','_',ref_id).strip('._')
    path = 'runs/_research/' + safe + '.json'
    if path not in manifest:raise failure('video_analysis_source_missing', '原参考候选记录缺失，请重新查找并确认')
    return {'ref_id':ref_id,'record_path':path,'record_ref':manifest[path]}


def object_ref(ref, maximum):
    if (not isinstance(ref,dict) or type(ref.get('size')) is not int or not 0 < ref['size'] <= maximum
            or not isinstance(ref.get('sha256'),str) or not re.fullmatch('[0-9a-f]{64}',ref['sha256'])
            or len(db.encode(ref).encode()) > 4096):
        raise failure('video_analysis_object_invalid','解析归档对象引用无效或超过边界',effect='completed')
    return ref


def validate_result(current, result):
    scope = model_scope(current)
    if not isinstance(result,dict) or result.keys() != {'task_id','revision','job_id','artifact_ref','result_ref','observed_source'}:
        raise failure('video_analysis_result_missing','原解析尚未完成归档，不能发布成功结果',effect='completed')
    if (result['task_id'],result['revision'],result['job_id']) != (scope['task_id'],scope['revision'],current['id']):
        raise failure('video_analysis_result_mismatch','解析归档与原任务或修订不符',effect='completed')
    if needs_input(scope):
        if scope['action'] != 'create' or scope['slots'] or result['artifact_ref'] is not None or result['observed_source'] is not None:
            raise failure('video_analysis_result_mismatch','待补素材不能发布已解析事实',effect='none')
    else:
        object_ref(result['artifact_ref'],value('VIDEO_ANALYSIS_ARTIFACT_BYTES'))
    object_ref(result['result_ref'],value('VIDEO_ANALYSIS_QUERY_RESPONSE_BYTES'))
    observed = result['observed_source']
    if observed is not None:
        if not isinstance(observed,dict) or observed.keys() != {'object_ref','window'}:
            raise failure('video_analysis_source_invalid','解析原视频归档范围无效',effect='completed')
        object_ref(observed['object_ref'],value('MAX_UPLOAD_BYTES'))
        captured = observed['window']
        if not isinstance(captured,list) or len(captured)!=2:
            raise failure('video_analysis_source_invalid','解析原视频窗口无效',effect='completed')
        window(*captured)
    if observed != scope['observed_source']:
        raise failure('video_analysis_source_changed','结果不能替换原冻结视频与归档窗口',effect='completed')
    if scope['action']=='query' and result['artifact_ref'] != scope['artifact_ref']:
        raise failure('video_analysis_query_changed_source','追问不能替换原解析事实或原视频',effect='completed')


def publish(cur, current, result, *, advance):
    """Parent and original media lease are held by media.finish; objects already exist."""
    validate_result(current,result)
    task = read(cur,current['conversation_id'],result['task_id'],lock=True)
    if (task['revision'],task['current_job_id'],task['owner_id']) != (result['revision'],current['id'],current['owner_id']):
        raise db.LeaseLost()
    cur.execute('UPDATE video_analysis_operations SET artifact_ref=%s,result_ref=%s '
                'WHERE task_id=%s AND revision=%s AND job_id=%s AND conversation_id=%s AND is_deleted=0',
                (db.encode(result['artifact_ref']) if result['artifact_ref'] is not None else None,
                 db.encode(result['result_ref']),task['task_id'],task['revision'],
                 current['id'],current['conversation_id']))
    if cur.rowcount != 1:raise db.LeaseLost()
    if advance:
        scope = model_scope(current)
        if scope['action']=='query' or needs_input(scope):return
        artifact_revision = task['revision']
        cur.execute('UPDATE video_analysis_tasks SET artifact_ref=%s,artifact_revision=%s,observed_source=%s '
                    'WHERE task_id=%s AND revision=%s AND current_job_id=%s AND is_deleted=0',
                    (db.encode(result['artifact_ref']),artifact_revision,db.encode(result['observed_source'])
                     if result['observed_source'] is not None else None,task['task_id'],task['revision'],current['id']))
        if cur.rowcount != 1:raise db.LeaseLost()


def submit(cid, lease, turn, operation):
    validate(operation)
    from . import media
    if operation['action'] in {'get','cancel'}:
        with db.tx() as cur:
            parent = turns.assert_running(cur,cid,turn,lease)
            task = read(cur,cid,operation['task_id'],lock=operation['action']=='cancel')
            if task['owner_id'] != parent['owner_id']:raise failure('video_analysis_owner_mismatch','原解析任务归属不符')
            if operation['action']=='cancel':
                if operation['expected_revision'] != task['revision']:
                    raise failure('video_analysis_revision_conflict','原解析修订已变化，请先读取当前任务')
                status = media.cancel(cur,cid,task['current_job_id'])
                return {'task_id':task['task_id'],'revision':task['revision'],'job_id':task['current_job_id'],'status':status}
            revision = operation.get('revision',task['revision'])
            cur.execute('SELECT job_id,action,artifact_ref,result_ref FROM video_analysis_operations '
                        'WHERE task_id=%s AND revision=%s AND conversation_id=%s AND is_deleted=0',
                        (task['task_id'],revision,cid))
            original = cur.fetchone()
            if not original:raise failure('video_analysis_revision_missing','原解析版本不存在')
            cur.execute('SELECT status,result FROM media_jobs WHERE id=%s AND conversation_id=%s AND is_deleted=0',
                        (original['job_id'],cid))
            job = cur.fetchone()
            if not job:raise failure('video_analysis_original_missing','原解析媒体任务缺失，不能重建请求',effect='unknown')
            from .generation_public import video_result
            result = video_result('reference_analyze', db.decode(job['result']))
            a2a_state = ('input-required' if job['status']=='completed' and
                         isinstance(result,dict) and result.get('a2a_state')=='input-required' else job['status'])
            return {'task_id':task['task_id'],'revision':revision,'job_id':original['job_id'],
                    'a2a_state':a2a_state,
                    'action':original['action'],'status':job['status'],'result':result,
                    'artifact_available':bool(original['artifact_ref']), 'result_available':bool(original['result_ref'])}
    args = {key:operation[key] for key in CREATE_FIELDS if key in operation} if operation['action']=='create' else {}
    return media.submit(cid,lease,turn,'reference_analyze',None,args,analysis_operation=operation)

"""SQL projections of exact paid targets, independent of unrelated plan edits."""
from . import db
from .business import checked_id
from .runtime_config import OPTIONS, value
from . import run_state
from .objects import WORKSPACE, public


RUN_STATE_SCHEMA = 'video_agent.run_state/v6'
SHOOTING_RULESET = 'source@80c7105c79b6a9b68cd95278413183d276d0e36d'
SCOPE_VERSION = 6


def require_run_protocol(state):
    if state.get('schema_version') != RUN_STATE_SCHEMA or state.get('shooting_ruleset') != SHOOTING_RULESET:
        raise ValueError('Run requires explicit offline conversion to the final V6 protocol')


# Execution observations do not grant consent or change the authored inputs.
OBSERVATIONS = frozenset({'status','takes','receipt_replays','active_task_id','active_task_route',
    'active_task_started_at','result_url','local_path','selected_take','selected_take_version',
    'duration_actual_sec','credits_spent','error','attempts','completed_at','started_at',
    'version','needs_regen','stale_reason','node_id','task_id','model_used','route_used',
    'active_task_model','active_take_index','generated_local_path','preprocessed_clip_local','uploaded_clip_url',
    'l0_tech_audit','tech_ok','tech_blockers','tech_warnings','continuation_binding','raw_prompt_binding'})


def dependencies(item):
    found=set(item.get('depends_on_design_ids') or [])
    if item.get('depends_on_design_id'):found.add(item['depends_on_design_id'])
    def visit(part):
        if isinstance(part,dict):
            for child in part.values():visit(child)
        elif isinstance(part,list):
            for child in part:visit(child)
        elif isinstance(part,str) and part.startswith('design:'):
            found.add(part[len('design:'):])
    visit(item)
    return sorted(found)


def prepare(state, manifest, root=None, *, retained=False):
    """Outside SQL transactions: canonical inputs plus immutable referenced objects."""
    run_id=checked_id(state.get('run_id'))
    version=state.get('plan_version')
    if type(version) is not int or version<1:
        raise ValueError('方案缺少有效修订版本')
    limit=OPTIONS['GENERATION_SCOPE_TARGET_LIMIT'][2] if retained else value('GENERATION_SCOPE_TARGET_LIMIT')
    raw_images=state.get('design_image_stage') or []
    raw_videos=state.get('video_shots') or []
    if len(raw_images)>limit or len(raw_videos)>limit:
        raise ValueError('生成对象数量超过本次计划上限')
    # Consent follows immutable inputs, not the director/worker's cache address.
    # Reuse snapshot's exact pinned-package codec; unbound versions fail closed.
    if root is not None:
        state=public(state,root)
        raw_images=state.get('design_image_stage') or []
        raw_videos=state.get('video_shots') or []
    roots=tuple(prefix+'/' for prefix in (str(root) if root else '', WORKSPACE) if prefix)

    def canonical(item):
        if isinstance(item,dict):return {key:canonical(val) for key,val in item.items()}
        if isinstance(item,list):return [canonical(val) for val in item]
        if isinstance(item,str):
            name=item
            for prefix in roots:
                if item.startswith(prefix):name=item[len(prefix):];break
            if name in manifest:return {'workspace_path':name,'object':manifest[name]}
            return name if name!=item else item
        return item

    def indexed(rows,key):
        result={}
        for item in rows:
            identifier=checked_id(item.get(key))
            if identifier in result:raise ValueError('生成对象编号重复：'+identifier)
            result[identifier]=item
        return result

    images=indexed(raw_images,'design_id')
    videos=indexed(raw_videos,'shot_id')
    if set(images)&set(videos):raise ValueError('图片与视频编号不能重复')
    image_hashes={};visiting=set()

    def authored(item):
        def source(part):
            if isinstance(part,list):return [source(child) for child in part]
            if not isinstance(part,dict):return part
            skip={'preprocessed_local','effective_duration_sec','inactive_for_shot'}
            # Uploaded/preprocessed derivatives are not new authored input.
            # A bare remote URL is still an input and must remain in the hash.
            if any(part.get(key) for key in ('stage_ref','local_path','upload_id','cloud_asset_id')):
                skip.add('uploaded_url')
            if part.get('stage_ref'):skip.add('local_path')
            return {key:source(child) for key,child in part.items() if key not in skip}
        return canonical(source({k:v for k,v in item.items() if k not in OBSERVATIONS}))

    def image_hash(identifier):
        if identifier in image_hashes:return image_hashes[identifier]
        if identifier in visiting:raise ValueError('参考图依赖存在循环：'+identifier)
        if identifier not in images:raise ValueError('缺少依赖参考图：'+identifier)
        visiting.add(identifier)
        item=images[identifier]
        refs={key:(image_hash(key),image_output(key)) for key in dependencies(item)}
        digest=db.fingerprint([state.get('aspect_ratio'),authored(item),refs])
        visiting.remove(identifier);image_hashes[identifier]=digest
        return digest

    def image_output(identifier):
        item=images[identifier]
        return canonical({k:item.get(k) for k in ('result_url','local_path','selected_take','selected_take_version','active_take_index')})

    for identifier in images:image_hash(identifier)
    image_inputs={identifier:db.fingerprint([state.get('aspect_ratio'),authored(item)])
                  for identifier,item in images.items()}
    image_refs={identifier:{key:[image_hash(key),image_output(key)] for key in dependencies(item)}
                for identifier,item in images.items()}
    from .video_continuation import graph, selected_take
    _, parents = graph(raw_videos, retained=retained)
    video_inputs={}
    video_outputs={}
    settings={key:state.get(key) for key in ('aspect_ratio','resolution','sound_mode','enable_audio')}
    for identifier,item in videos.items():
        if item.get('shot_state')!='generate':continue
        refs={key:(image_hash(key),image_output(key)) for key in dependencies(item)}
        video_inputs[identifier]=db.fingerprint([settings,authored(item),refs])
    for identifier in set(parents.values()):
        try:
            video_outputs[identifier]=db.fingerprint(canonical(selected_take(videos[identifier])))
        except ValueError:
            # A planned source in the same approved batch need not have a Take
            # yet. freeze rejects a missing external source before any consent.
            video_outputs[identifier]=None
    video_hashes={}
    def video_hash(identifier):
        if identifier not in video_hashes:
            parent=parents.get(identifier)
            source=([video_hash(parent),video_outputs[parent]] if parent in video_inputs
                    else [db.fingerprint(authored(videos[parent])),video_outputs[parent]] if parent else None)
            video_hashes[identifier]=db.fingerprint([video_inputs[identifier],source])
        return video_hashes[identifier]
    for identifier in video_inputs:video_hash(identifier)
    from .script_confirmation import prepare as prepare_script
    creative=prepare_script(state)['content_hash'] if state.get('script_doc') else None
    post=db.fingerprint([settings,canonical(state.get('post_assembly') or {}),
                         canonical([{k:v for k,v in item.items() if k not in {'attempts','receipt_replays'}}
                                    for item in raw_videos])])
    targets={'scope_protocol':SCOPE_VERSION,'image':image_hashes,'video':video_hashes,'post':{'post':post},
             'image_inputs':image_inputs,'image_refs':image_refs,
             'video_inputs':video_inputs,'video_parents':parents,'video_outputs':video_outputs}
    if state.get('generation_settings') is not None:
        from .generation_settings import validate
        targets['generation_settings'] = validate(state['generation_settings'])
    from .design_reviews import prepare as prepare_reviews
    result={'run_id':run_id,'plan_version':version,'targets':targets,'creative_hash':creative,
            'design_reviews':prepare_reviews(images,image_hashes,image_output)}
    maximum = OPTIONS['GENERATION_SCOPE_MAX_BYTES'][2] if retained else value('GENERATION_SCOPE_MAX_BYTES')
    if len(db.encode(result).encode()) > maximum:
        raise ValueError('生成范围摘要超过存储上限')
    return result


def freeze(prepared, domain, phase, targets):
    if prepared.get('targets',{}).get('scope_protocol') != SCOPE_VERSION:
        raise ValueError('Generation projection requires offline V6 rebuild')
    allowed={'image':{'design','repair'},'video':{'smoke','batch','repair'},'post':{'post'}}
    if domain not in allowed or phase not in allowed[domain]:raise ValueError('生成域与阶段不匹配')
    if not isinstance(targets,list) or not targets or len(targets)>value('GENERATION_SCOPE_TARGET_LIMIT'):
        raise ValueError('必须确认明确且有界的生成对象，不能使用空范围')
    names=sorted(set(checked_id(item) for item in targets))
    known=prepared['targets'][domain]
    if any(name not in known for name in names):raise ValueError('生成范围包含未知对象或混合媒体类型')
    if phase=='smoke' and len(names)!=1:raise ValueError('试拍只能确认一个视频镜头')
    if domain=='post' and names!=['post']:raise ValueError('合片确认必须覆盖当前整片')
    target_hashes={name:known[name] for name in names}
    if domain=='image':
        # A dependent image may use a new output from another exact target in
        # this same paid batch. Bind both authored inputs, not that target's
        # changing progress/output. External dependency outputs stay frozen.
        memo={}
        def selected_hash(name):
            if name not in memo:
                refs={key:({'selected_input':selected_hash(key)} if key in target_hashes else {'external':identity})
                      for key,identity in prepared['targets']['image_refs'][name].items()}
                memo[name]=db.fingerprint([prepared['targets']['image_inputs'][name],refs])
            return memo[name]
        target_hashes={name:selected_hash(name) for name in names}
    if domain=='video':
        projection=prepared['targets'];memo={}
        def selected_video_hash(name):
            if name not in memo:
                parent=projection['video_parents'].get(name)
                source=None
                if parent in names:
                    source={'selected_input':selected_video_hash(parent)}
                elif parent:
                    output=projection['video_outputs'][parent]
                    if not output:raise ValueError(f'镜头 {name} 的外部接续来源 {parent} 缺少已完成的准确 Take')
                    source={'external_output':output,'input':known.get(parent)}
                memo[name]=db.fingerprint([projection['video_inputs'][name],source])
            return memo[name]
        target_hashes={name:selected_video_hash(name) for name in names}
    frozen={'version':SCOPE_VERSION,'run_id':prepared['run_id'],'domain':domain,'phase':phase,
            'shot_ids':names,'target_hashes':target_hashes}
    if domain in {'image','video'} and prepared['targets'].get('generation_settings') is not None:
        frozen['generation_settings'] = prepared['targets']['generation_settings'][domain]
    if domain!='image':frozen['creative_hash']=prepared['creative_hash']
    return frozen


def matches(prepared, frozen):
    if not isinstance(frozen,dict) or frozen.get('version')!=SCOPE_VERSION:return False
    if 'direct_batch' in frozen:
        if (frozen.get('direct_plan_version') != prepared.get('plan_version')
                or frozen.get('domain') not in ('image','video')):
            return False
        # Only compare the plan here. The direct consumer separately verifies
        # the sale, expiry and item-level quote against the original approval.
        frozen = {k:v for k,v in frozen.items() if k not in (
            'direct_batch','direct_plan_version','direct_expires_us','quote_digest')}
    try:return frozen==freeze(prepared,frozen['domain'],frozen['phase'],frozen['shot_ids'])
    except (ValueError,KeyError,TypeError):return False


def read(cur,cid,run_id):
    cur.execute('SELECT run_id,plan_version,targets,creative_hash FROM generation_plans '
                'WHERE conversation_id=%s AND run_id=%s AND is_deleted=0 LIMIT 1',(cid,run_id))
    row=cur.fetchone()
    if not row:raise ValueError('方案尚未建立图片／视频范围，请先更新方案再确认')
    row['targets']=db.decode(row['targets'])
    return row


def require_current(cur,cid,run_id,frozen):
    if not matches(read(cur,cid,run_id),frozen):
        raise ValueError('当前生成内容或依赖已变化，请确认最新范围')
    return True


def sync(cur,cid,prepared,*,invalidate_all=False,source_job_id=None,source_targets=()):
    """Caller holds the conversation lock and publishes its workspace atomically."""
    from .design_reviews import sync as sync_reviews
    sync_reviews(cur,cid,prepared['run_id'],prepared['design_reviews'],source_job_id=source_job_id,source_targets=source_targets)
    cur.execute('INSERT INTO generation_plans(conversation_id,run_id,plan_version,targets,creative_hash) '
                'VALUES(%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE plan_version=VALUES(plan_version),'
                'targets=VALUES(targets),creative_hash=VALUES(creative_hash),is_deleted=0',
                (cid,prepared['run_id'],prepared['plan_version'],db.encode(prepared['targets']),prepared['creative_hash']))
    limit=value('APPROVAL_ACTIVE_LIMIT')
    cur.execute("SELECT id,scope FROM approvals FORCE INDEX(ix_approval_conv) WHERE conversation_id=%s AND run_id=%s "
                "AND status IN ('pending','approved') AND is_deleted=0 ORDER BY id LIMIT %s",
                (cid,prepared['run_id'],limit+1))
    approvals=cur.fetchall()
    if len(approvals)>limit:raise RuntimeError('Active approval bound exceeded')
    invalid=[row['id'] for row in approvals if invalidate_all or not matches(prepared,db.decode(row['scope']))]
    if invalid:
        from .materials import release_approvals
        marks=','.join(['%s']*len(invalid))
        cur.execute("UPDATE approvals SET status='invalidated' WHERE conversation_id=%s AND id IN ("+marks+") AND is_deleted=0",(cid,*invalid))
        release_approvals(cur,cid,invalid)
        db.approval_invalidated_events(cur,cid,invalid)


def job_scope(cur, job):
    """A model-authored JSON flag cannot authorize a paid provider request."""
    args=db.decode(job['payload']) or {}
    cur.execute('SELECT scope,status,consumed_job_id FROM approvals '
                'WHERE id=%s AND conversation_id=%s AND run_id=%s AND is_deleted=0 LIMIT 1',
                (args.get('approval_id'),job['conversation_id'],job['run_id']))
    row=cur.fetchone()
    if not row or row['status']!='consumed' or row['consumed_job_id']!=job['id']:
        raise ValueError('付费授权未绑定本次原任务，禁止新提交')
    frozen=db.decode(row['scope'])
    if 'direct_batch' in frozen or '_direct_order' in args:
        raise ValueError('直连生成授权禁止用于旧生成链路')
    if frozen.get('version') != SCOPE_VERSION:
        raise ValueError('历史已消费授权仅作审计保留，不能恢复为 V6 执行授权')
    if frozen.get('domain')!=job['generation_domain'] or frozen.get('phase')!=args.get('phase'):
        raise ValueError('付费授权与媒体任务的域或阶段不一致')
    return frozen


def require_provider_target(cur,job,domain,item_id):
    frozen=job_scope(cur,job)
    if domain!=frozen['domain'] or item_id not in frozen['shot_ids']:
        raise ValueError('供应商提交超出本次明确授权的媒体域或对象')
    if frozen.get('generation_settings') != (db.decode(job['payload']) or {}).get('_generation_settings'):
        raise ValueError('生成模型设置与本次原批准范围不一致')
    require_current(cur,job['conversation_id'],job['run_id'],frozen)


def stage_execution(job,workspace,manifest):
    """Project consumed SQL consent into this task's private compiler workspace."""
    from . import media
    from .workspace import read_state
    state=read_state(workspace,job['run_id'])
    require_run_protocol(state)
    prepared=prepare(state,manifest,workspace,retained=True)
    limit=value('GENERATION_SCOPE_TARGET_LIMIT')
    over_limit=(any(len(state.get(group) or []) > limit for group in ('video_shots','design_image_stage'))
                or len(db.encode(prepared).encode()) > value('GENERATION_SCOPE_MAX_BYTES'))
    original_attempts=[]
    with db.tx() as cur:
        current=media.owned(cur,job)
        frozen=job_scope(cur,current)
        if not job.get('recovery_only'):
            current_scope=read(cur,current['conversation_id'],current['run_id'])
            if over_limit or not matches(current_scope,frozen) or not matches(prepared,frozen):
                # A changed plan cannot authorize new submissions, but must not
                # strand an already paid request behind a repeated scope error.
                cur.execute("SELECT pk_id FROM provider_attempts WHERE job_id=%s AND is_deleted=0 LIMIT 1",(job['id'],))
                if not cur.fetchone():
                    raise ValueError('执行工作区或当前方案与已确认生成内容不一致')
                job['recovery_only']=True
        if prepared['targets']['video_parents']:
            maximum=3*OPTIONS['GENERATION_SCOPE_TARGET_LIMIT'][2]
            cur.execute('SELECT request_key,item_id,task_id,state,receipt FROM provider_attempts '
                        'WHERE job_id=%s AND is_deleted=0 ORDER BY request_key LIMIT %s', (job['id'],maximum+1))
            original_attempts=cur.fetchall()
            if len(original_attempts)>maximum:raise ValueError('原生成任务的供应商请求超过接续恢复边界')
            for attempt in original_attempts:attempt['receipt']=db.decode(attempt['receipt']) or {}
    domain=frozen['domain']
    entry={'scope':'design' if domain=='image' else frozen['phase'],
           'approved_design_ids' if domain=='image' else 'approved_shot_ids':frozen['shot_ids'],
           'approved_plan_version':state['plan_version'],
           'approved_scope_version':int(state.get('billing_scope_version') or 1),
           'approved_domain_scope_version':int(state.get(domain+'_scope_version') or state.get('billing_scope_version') or 1),
           'stale':False,'stale_reason':None}
    state['generation_auth']={**entry,'approved_run_id':job['run_id'],'scopes':{domain:entry}}
    state['generation_execution']={'job_id':job['id'],'original_attempts':original_attempts}
    target=workspace/'runs'/job['run_id']/'run_state.json'
    run_state.write(target, state, recovery=True)


def clear_execution(workspace,run_id):
    """Execution descriptors never become durable workspace consent."""
    from .workspace import read_state
    state=read_state(workspace,run_id)
    if not any(key in state for key in ('generation_auth','generation_execution')):return
    state.pop('generation_auth',None)
    state.pop('generation_execution',None)
    run_state.write(workspace/'runs'/run_id/'run_state.json', state, recovery=True)

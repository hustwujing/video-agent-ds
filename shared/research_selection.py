"""Persisted discovery groups and exact-reference selection fences.

Every writer runs under the existing conversation lock. These records authorize
reference use only, never model submission or paid generation. No name matching.
"""
import re
import unicodedata
import os
from pathlib import Path
from . import db

MAX_GROUPS = 128
MAX_CANDIDATES = 12
MAX_PLAN_TOKENS = 64
IMAGE = re.compile(r'research_img:[0-9a-f]{12}')
VIDEO = re.compile(r'research_ref:[A-Za-z0-9:_-]{1,100}')


def _tokens(items, modality):
    pattern = IMAGE if modality == 'image' else VIDEO
    if not isinstance(items, list) or len(items) > MAX_CANDIDATES:
        raise ValueError('搜索候选数量超过选择协议上限')
    tokens = []
    for item in items:
        if not isinstance(item, dict):raise ValueError('搜索候选格式无效')
        token = item.get('ref_token', '')
        if not token and modality == 'video' and item.get('ref_id'):
            token = 'research_ref:' + str(item['ref_id'])
        if not isinstance(token, str) or not pattern.fullmatch(token):
            raise ValueError('搜索候选缺少准确素材引用')
        if token not in tokens:tokens.append(token)
    return tokens


def available_budget(cur, cid):
    cur.execute("SELECT id FROM research_selection_groups WHERE conversation_id=%s AND state='pending' AND is_deleted=0 "
                'ORDER BY id LIMIT %s', (cid, MAX_GROUPS + 1))
    if len(cur.fetchall()) > MAX_GROUPS - 2:
        raise ValueError('当前待确认搜索组已达到上限，请先确认或明确跳过已有候选')


def discover_groups(kind, args, result):
    """Actual producer shape: one image query; optional distinct video group."""
    if kind == 'image_search':
        return [('image', _tokens(result.get('images', result.get('preview_images', [])), 'image'))]
    if kind != 'reference_discover' or result.get('matched_local_blueprint'):return []
    videos = result.get('video_candidates') or []
    if not isinstance(videos, list) or len(videos) > 5:raise ValueError('视频候选列表无效')
    groups = []
    if videos and result.get('requires_user_confirmation'):
        groups.append(('video', _tokens(videos, 'video')))
    elif result.get('mode') == 'url' and result.get('ref_id'):
        groups.append(('video', _tokens([{'ref_id':result['ref_id']}], 'video')))
    explicit_visual = args.get('task_type') not in (None, '', 'video_meme')
    image_gate = (result.get('status') == 'character_needs_confirmation' or
                  result.get('requires_user_confirmation') or result.get('mode') == 'search')
    if image_gate and (not videos or explicit_visual):
        covers = {item.get('cover_ref_token') for item in videos if isinstance(item, dict)}
        images = result.get('preview_images') or []
        if not isinstance(images, list) or len(images)>MAX_CANDIDATES:raise ValueError('图片候选列表无效')
        groups.append(('image', _tokens([item for item in images if isinstance(item,dict)
                                       and item.get('ref_token') not in covers], 'image')))
    return [(modality,tokens) for modality,tokens in groups if tokens]


def attach_subjects(cur, cid, groups):
    ids = sorted({row['discovery_job_id'] for row in groups})
    if not ids:
        return
    if len(ids) > MAX_GROUPS:
        raise ValueError('搜索主题投影超过上限')
    cur.execute("SELECT id,LEFT(JSON_UNQUOTE(JSON_EXTRACT(payload,'$.subject')),80) AS subject "
                "FROM media_jobs FORCE INDEX(uk_media_id) WHERE conversation_id=%s AND id IN %s "
                "AND is_deleted=0 LIMIT %s", (cid, tuple(ids), len(ids)))
    subjects = {row['id']: row['subject'] for row in cur.fetchall()}
    for row in groups:
        row['subject'] = subjects.get(row.pop('discovery_job_id')) or ''


def _subject(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def _replace_pending(cur, cid, subject, purpose, modality, replacement):
    cur.execute("SELECT group_id,discovery_job_id,modality,purpose FROM research_selection_groups "
                "FORCE INDEX(idx_research_group_pending) WHERE conversation_id=%s AND state='pending' "
                "AND is_deleted=0 ORDER BY id LIMIT %s", (cid, MAX_GROUPS+1))
    rows = cur.fetchall()
    if len(rows) > MAX_GROUPS:
        raise ValueError('待确认搜索组超过上限')
    rows = [row for row in rows if row['modality']==modality and row['purpose']==purpose]
    attach_subjects(cur, cid, rows)
    ids = {row['group_id'] for row in rows if _subject(row['subject']) == _subject(subject)}
    if not ids:
        return
    from . import interactions
    cur.execute("SELECT gate_id,revision,state,JSON_UNQUOTE(JSON_EXTRACT(content,'$.research_group_id')) AS gid,"
                "JSON_EXTRACT(content,'$.question_group') AS grouped FROM interaction_gates "
                "FORCE INDEX(idx_interaction_active) WHERE conversation_id=%s AND state IN ('pending','refreshing') "
                "AND is_deleted=0 ORDER BY state,id LIMIT 5 FOR UPDATE", (cid,))
    gates = cur.fetchall()
    if len(gates)>interactions.MAX_ACTIVE:
        raise ValueError('活跃卡片超过上限')
    for gate in gates:
        # Refresh and grouped cards own their version transitions.
        if gate['state']=='refreshing' or gate['grouped']:
            ids.discard(gate['gid'])
    if not ids:
        return
    for gate in gates:
        if gate['gid'] in ids:
            interactions._terminal(cur, cid, gate, 'superseded')
    cur.execute("UPDATE research_selection_groups SET state='replaced',replaced_by=%s,mtime=NOW(6) "
                "WHERE conversation_id=%s AND group_id IN %s AND state='pending' AND is_deleted=0",
                (replacement,cid,tuple(sorted(ids))))
    cur.execute("UPDATE research_selection_candidates SET usable=0,mtime=NOW(6) "
                "WHERE conversation_id=%s AND group_id IN %s AND is_deleted=0", (cid,tuple(sorted(ids))))


def record_completion(cur, job, result):
    groups = discover_groups(job['kind'], db.decode(job['payload']) or {}, result)
    projected = []
    args=db.decode(job['payload']) or {}
    probe = job['kind']=='reference_discover' and args.get('probe') is True
    subject = args.get('subject') or ''
    purpose = args.get('task_type') or ('character_art' if result.get('status')=='character_needs_confirmation' else '')
    result = {key:value for key,value in result.items() if key not in ('probe','subject','research_groups')}
    if subject:
        result['subject'] = subject
    if probe:
        result['probe'] = True
    for modality, tokens in groups:
        if not tokens:continue
        group_id = db.fingerprint([job['id'], modality])[:32]
        # A supplied URL is not a system-searched batch requiring a decision.
        # Keep its exact membership for an optional card; this grants no consent.
        state = 'available' if modality == 'video' and result.get('mode') == 'url' else 'pending'
        if probe:
            state = 'probe'
        elif subject and state=='pending':
            _replace_pending(cur, job['conversation_id'], subject, purpose, modality, group_id)
        cur.execute('INSERT INTO research_selection_groups(group_id,conversation_id,discovery_job_id,discovery_turn_id,modality,purpose,state) '
                    'VALUES(%s,%s,%s,%s,%s,%s,%s)', (group_id,job['conversation_id'],job['id'],job['turn_id'],modality,
                    purpose,state))
        cur.executemany('INSERT INTO research_selection_candidates(conversation_id,group_id,ref_token,usable) VALUES(%s,%s,%s,%s)',
                        [(job['conversation_id'],group_id,token,int(not probe)) for token in tokens])
        projected.append({'group_id':group_id,'modality':modality,'candidate_tokens':tokens,'subject':subject,'probe':probe,'purpose':purpose})
    return {**result,'research_groups':projected} if projected else result


def _matching(cur, cid, tokens):
    if not tokens:return [], []
    if len(tokens)>MAX_PLAN_TOKENS:raise ValueError('本次引用数量超过上限')
    marks=','.join(['%s']*len(tokens))
    cur.execute('SELECT group_id,ref_token,selected FROM research_selection_candidates FORCE INDEX(idx_research_candidate_token) '
                'WHERE conversation_id=%s AND ref_token IN ('+marks+') AND usable=1 AND is_deleted=0 ORDER BY id LIMIT %s',
                (cid,*tokens,MAX_GROUPS*MAX_CANDIDATES+MAX_PLAN_TOKENS+1))
    candidates=cur.fetchall()
    if len(candidates)>MAX_GROUPS*MAX_CANDIDATES+MAX_PLAN_TOKENS:raise ValueError('搜索选择投影超过上限')
    ids=sorted({item['group_id'] for item in candidates})
    if not ids:return [],[]
    marks=','.join(['%s']*len(ids))
    cur.execute('SELECT group_id,state,modality FROM research_selection_groups WHERE conversation_id=%s '
                'AND group_id IN ('+marks+') AND is_deleted=0 ORDER BY id LIMIT %s',(cid,*ids,MAX_GROUPS+MAX_PLAN_TOKENS+1))
    return candidates,cur.fetchall()


def bind_card(cur, cid, content, *, previous=None, refresh_selected=()):
    """Freeze exact server-derived group into the already verified card revision."""
    tokens={item.get('ref_token') for item in content['options']
            if str(item.get('ref_token','')).startswith(('research_img:','research_ref:'))}
    if not tokens:
        if previous and previous.get('research_group_id'):
            content['research_group_id']=previous['research_group_id']
        elif content.get('research_group_id'):raise ValueError('搜索组卡片缺少实际候选')
        return
    if content['gate_type'] not in {'reference_select','style_select'} or content['selection_mode']=='confirm':
        raise ValueError('搜索候选必须使用参考或画风选择卡片')
    preserved=set()
    old_group=previous.get('research_group_id') if previous else None
    if old_group:
        preserved={item.get('ref_token') for item in previous['options'] if item['id'] not in refresh_selected
                   and str(item.get('ref_token','')).startswith(('research_img:','research_ref:'))}
        if not refresh_selected:preserved=set()
    requested=content.get('research_group_id')
    search_tokens=tokens-preserved
    if requested:
        cur.execute('SELECT group_id,state,modality FROM research_selection_groups WHERE conversation_id=%s AND group_id=%s AND is_deleted=0',(cid,requested))
        groups=cur.fetchall()
        cur.execute('SELECT group_id,ref_token,selected FROM research_selection_candidates WHERE conversation_id=%s AND group_id=%s AND is_deleted=0 ORDER BY id LIMIT %s',(cid,requested,MAX_CANDIDATES+1))
        candidates=cur.fetchall()
        if len(candidates)>MAX_CANDIDATES:raise ValueError('搜索组候选超过上限')
    else:candidates,groups=_matching(cur,cid,sorted(search_tokens))
    membership={group['group_id']:{item['ref_token'] for item in candidates if item['group_id']==group['group_id']}
                for group in groups if group['state'] in {'probe','available','pending','selected'} and group['modality']==content['media_modality']}
    eligible=[key for key,values in membership.items() if search_tokens<=values and (not requested or key==requested)]
    if len(eligible)!=1:raise ValueError('请按实际搜索组分别展示候选，并传入准确 research_group_id')
    group_id=eligible[0]
    if preserved and group_id!=old_group:
        cur.execute('SELECT ref_token FROM research_selection_candidates WHERE conversation_id=%s AND group_id=%s AND is_deleted=0 ORDER BY id LIMIT %s',(cid,old_group,MAX_CANDIDATES+1))
        old_candidates=cur.fetchall()
        if not old_group or not preserved<={item['ref_token'] for item in old_candidates}:
            raise ValueError('刷新保留项不属于原搜索组')
        cur.execute('SELECT ref_token FROM research_selection_candidates WHERE conversation_id=%s AND group_id=%s '
                    'AND is_deleted=0 ORDER BY id LIMIT %s',(cid,group_id,MAX_CANDIDATES+1))
        current={item['ref_token'] for item in cur.fetchall()}
        if len(current|preserved)>MAX_CANDIDATES:raise ValueError('刷新候选超过组容量')
        additions=preserved-current
        if additions:cur.executemany('INSERT INTO research_selection_candidates(conversation_id,group_id,ref_token) VALUES(%s,%s,%s)',
                                    [(cid,group_id,token) for token in sorted(additions)])
    if old_group and old_group!=group_id:
        from .reference_dispatch import withdraw
        withdraw(cur,cid,old_group)
        cur.execute("UPDATE research_selection_groups SET state='replaced',replaced_by=%s,mtime=NOW(6) "
                    "WHERE conversation_id=%s AND group_id=%s AND state IN ('probe','available','pending','selected') AND is_deleted=0",
                    (group_id,cid,old_group))
        cur.execute('UPDATE research_selection_candidates SET usable=0,mtime=NOW(6) WHERE conversation_id=%s AND group_id=%s AND is_deleted=0',(cid,old_group))
    content['research_group_id']=group_id


def decide(cur, cid, content, action, selected_ids, gate_id, revision):
    group=content.get('research_group_id')
    if not group or action not in {'select','decline'}:return
    tokens=[item.get('ref_token') for item in content['options'] if item['id'] in selected_ids
            and str(item.get('ref_token','')).startswith(('research_img:','research_ref:'))]
    state='selected' if action=='select' and tokens else 'skipped'
    changed=cur.execute('UPDATE research_selection_groups SET state=%s,confirmation_gate_id=%s,confirmation_revision=%s,mtime=NOW(6) '
                        "WHERE conversation_id=%s AND group_id=%s AND state IN ('probe','available','pending','selected','skipped') AND is_deleted=0",
                        (state,gate_id,revision,cid,group))
    if changed!=1:raise ValueError('搜索组已被替换，请读取新的候选卡片')
    cur.execute('UPDATE research_selection_candidates SET selected=0,usable=0,mtime=NOW(6) WHERE conversation_id=%s AND group_id=%s AND is_deleted=0',(cid,group))
    if tokens:
        marks=','.join(['%s']*len(tokens))
        cur.execute('UPDATE research_selection_candidates SET usable=0,mtime=NOW(6) WHERE conversation_id=%s AND ref_token IN ('+marks+') AND selected=1 AND usable=1 AND is_deleted=0',(cid,*tokens))
        changed=cur.execute('UPDATE research_selection_candidates SET selected=1,usable=1,mtime=NOW(6) WHERE conversation_id=%s AND group_id=%s '
                            'AND ref_token IN ('+marks+') AND is_deleted=0',(cid,group,*tokens))
        if changed!=len(set(tokens)):raise ValueError('所选引用不属于实际搜索组')
    if content.get('media_modality')=='video':
        from .reference_dispatch import selected
        refs = [token[len('research_ref:'):] for token in tokens if token.startswith('research_ref:')]
        if refs:
            cur.execute("SELECT discovery_job_id,discovery_turn_id FROM research_selection_groups "
                        "WHERE conversation_id=%s AND group_id=%s AND is_deleted=0", (cid,group))
            origin = cur.fetchone()
            cur.executemany("INSERT INTO reference_candidates(conversation_id,ref_id,discovery_job_id,discovery_turn_id) "
                            "VALUES(%s,%s,%s,%s) ON DUPLICATE KEY UPDATE "
                            "discovery_job_id=IF(state='available',VALUES(discovery_job_id),discovery_job_id),"
                            "discovery_turn_id=IF(state='available',VALUES(discovery_turn_id),discovery_turn_id),"
                            "direct_confirmed=0,mtime=NOW(6)",
                            [(cid,ref,origin['discovery_job_id'],origin['discovery_turn_id']) for ref in refs])
        selected(cur,cid,group,gate_id,revision,refs)


def authorize_video_analysis(cur, cid, ref_id, discovery_job_id):
    """Called after exact authority; group is the original candidate's job."""
    token='research_ref:'+ref_id
    group=db.fingerprint([discovery_job_id,'video'])[:32]
    changed=cur.execute("UPDATE research_selection_groups SET state='selected',mtime=NOW(6) WHERE conversation_id=%s "
                        "AND group_id=%s AND state IN ('available','pending','selected') AND is_deleted=0",(cid,group))
    if not changed:
        cur.execute("SELECT state FROM research_selection_groups WHERE conversation_id=%s AND group_id=%s "
                    "AND is_deleted=0 LIMIT 1", (cid,group))
        previous = cur.fetchone()
        if previous and previous['state'] in {'replaced','skipped','probe'}:
            raise ValueError('该视频参考组已替换、跳过或尚未确认，请重新确认有效候选')
        return
    cur.execute('UPDATE research_selection_candidates SET usable=0,mtime=NOW(6) WHERE conversation_id=%s AND ref_token=%s AND selected=1 AND usable=1 AND is_deleted=0',(cid,token))
    cur.execute('UPDATE research_selection_candidates SET selected=(ref_token=%s OR (selected=1 AND usable=1)),'
                'usable=(ref_token=%s OR (selected=1 AND usable=1)),mtime=NOW(6) WHERE conversation_id=%s '
                'AND group_id=%s AND is_deleted=0',(token,token,cid,group))


def plan_tokens(value):
    tokens=set(); stack=[value];visited=0
    while stack:
        visited+=1
        if visited>10000:raise ValueError('方案结构超过校验上限')
        item=stack.pop()
        if isinstance(item,dict):stack.extend(item.values())
        elif isinstance(item,list):stack.extend(item)
        elif isinstance(item,str) and (match:=re.fullmatch(r'(?:char:)?research_([0-9a-f]{12})(?:[#@][^#@\s]{1,100})?',item)):
            tokens.add('research_img:'+match[1])
        elif isinstance(item,str) and item.startswith('char:research_'):
            raise ValueError('研究角色引用格式无效')
        elif isinstance(item,str) and item.startswith(('research_img:','research_ref:')):
            if not (IMAGE.fullmatch(item) or VIDEO.fullmatch(item)):raise ValueError('素材引用格式无效')
            tokens.add(item)
        if len(tokens)>MAX_PLAN_TOKENS:raise ValueError('本次引用数量超过上限')
    return tokens


def require_input_sources(args, index, root):
    """Validate original tool inputs against this workspace's authoritative index.

    Resolved compiler objects are not inputs to this function. A concrete object
    may retain its exact original location, but cannot borrow another image's
    token or bypass selection by passing a candidate's naked path/URL.
    """
    from .discovery_contract import IMAGE_INDEX_MAX_RECORDS
    if not isinstance(index,dict) or len(index)>IMAGE_INDEX_MAX_RECORDS:
        raise ValueError('研究图片索引超出有界协议')
    locations={'local_path','url','image_url','uploaded_url','preview_url','cloud_asset_id','stage_ref'}
    def location(value):
        if not isinstance(value,str) or not value:return None
        if '://' in value or value.startswith(('design:','ref:')):return value
        return os.path.normpath(str(Path(root)/value))
    indexed={location(value) for record in index.values() if isinstance(record,dict)
             for key,value in record.items() if key in locations and location(value)}
    stack=[args];visited=0
    while stack:
        visited+=1
        if visited>10000:raise ValueError('方案结构超过校验上限')
        item=stack.pop()
        if isinstance(item,list):stack.extend(item);continue
        if isinstance(item,str):
            if location(item) in indexed:raise ValueError('研究候选必须使用原research_img引用，不能用裸路径或URL绕过选择')
            continue
        if not isinstance(item,dict):continue
        explicit=plan_tokens([value for value in item.values() if isinstance(value,str)])
        explicit={token for token in explicit if IMAGE.fullmatch(token)}
        concrete={key for key in locations if item.get(key)}
        if concrete and (explicit or item.get('kind')=='research_image'):
            if len(explicit)!=1:raise ValueError('具体研究图片必须声明唯一原research_img引用')
            token=next(iter(explicit));original=index.get(token.removeprefix('research_img:'))
            if not isinstance(original,dict):raise ValueError('当前工作区没有该研究图片的原来源记录')
            for key in concrete:
                expected=original.get(key)
                if key in {'url','image_url'}:expected=original.get(key) or original.get('image_url') or original.get('url')
                if not expected or location(item[key])!=location(expected):
                    raise ValueError('研究图片具体来源与原research_img不一致，不能拼接其他路径或URL冒充原参考')
            stack.extend(value for key,value in item.items() if key not in concrete)
        else:stack.extend(item.values())


def require_plan(cur, cid, name, args):
    operations=_design_operations(args)
    selected_character=False
    if name=='plan_init':
        cur.execute("SELECT group_id FROM research_selection_groups WHERE conversation_id=%s AND state='pending' "
                    'AND is_deleted=0 ORDER BY id LIMIT 1',(cid,))
        if cur.fetchone():raise ValueError('请先用选择卡片确认或明确跳过待选搜索组，再创建方案')
    for operation in operations:
        payload=operation.get('payload') or {}
        if (operation.get('stage') in {'add_ref_image','add_design_image'} and
                str(payload.get('layer_role','')).strip().lower() not in {'scene','style','prop'} and
                not (payload.get('source_refs') or payload.get('ref_images'))):
            cur.execute("SELECT group_id FROM research_selection_groups WHERE conversation_id=%s AND purpose='character_art' "
                        "AND state='selected' AND is_deleted=0 ORDER BY id LIMIT 1",(cid,))
            selected_character=cur.fetchone() is not None
            if selected_character and not (payload.get('replaces_pack_id') or payload.get('replaces_pack_ids')):
                raise ValueError('已确认角色参考，请明确原pack与source_refs；不能按名称猜测并改成纯文生图')
            break
    tokens=plan_tokens(args)
    if args.get('research_ref_id'):tokens.add('research_ref:'+str(args['research_ref_id']))
    if not tokens:return selected_character
    candidates,groups=_matching(cur,cid,sorted(tokens))
    selected={group['group_id'] for group in groups if group['state']=='selected'}
    allowed={item['ref_token'] for item in candidates if item['group_id'] in selected and item['selected']}
    if tokens-allowed:raise ValueError('方案引用尚未由用户确认，请先展示准确候选并完成选择')
    return selected_character


def _design_operations(args):
    if not isinstance(args,dict):raise ValueError('方案参数须为对象')
    payload=args.get('payload',{})
    if not isinstance(payload,dict):raise ValueError('计划修改payload须为对象')
    if args.get('stage')=='batch':
        operations=payload.get('operations') or payload.get('ops') or []
        if not isinstance(operations,list) or not 1<=len(operations)<=64:
            raise ValueError('批量修改须为1–64项操作')
    else:operations=[{'stage':args.get('stage'),'payload':payload}]
    for operation in operations:
        if not isinstance(operation,dict) or not isinstance(operation.get('payload',{}),dict):
            raise ValueError('每项计划修改须为对象且payload须为对象')
        data=operation.get('payload',{})
        if not isinstance(data.get('replaces_pack_ids',[]),list) or any(not isinstance(item,str) for item in data.get('replaces_pack_ids',[])):
            raise ValueError('替换角色编号须为字符串列表')
        if 'replaces_pack_id' in data and not isinstance(data['replaces_pack_id'],str):
            raise ValueError('替换角色编号须为字符串')
        for key in ('source_refs','ref_images'):
            if key in data and (not isinstance(data[key],list) or len(data[key])>MAX_PLAN_TOKENS):
                raise ValueError('角色来源引用须为有界列表')
    return operations


def require_design(args, state, *, selected_character=False, compiled=None):
    """No label/role-name inference: target pack and source token must agree."""
    operations=_design_operations(args)
    bound={str(item.get('pack_id','')) for item in (state.get('bound_characters') or []) if isinstance(item,dict)}
    research_bound={pack for pack in bound if re.fullmatch(r'research_[0-9a-f]{12}',pack)}
    for operation in operations:
        if operation.get('stage') not in {'add_ref_image','add_design_image'}:continue
        payload=operation.get('payload') or {}
        if str(payload.get('layer_role','')).strip().lower() in {'scene','style','prop'}:continue
        targets=set(payload.get('replaces_pack_ids') or [])
        if payload.get('replaces_pack_id'):targets.add(payload['replaces_pack_id'])
        required={'research_img:'+pack.removeprefix('research_') for pack in targets
                  if isinstance(pack,str) and re.fullmatch(r'research_[0-9a-f]{12}',pack)}
        refs=payload.get('source_refs') or payload.get('ref_images') or []
        supplied=plan_tokens(refs)
        if required-supplied:raise ValueError('角色定妆必须将原 research_img 引用传入 source_refs，不能改成纯文生图')
        if research_bound and (not targets or targets-bound) and not refs:
            raise ValueError('已有参考角色，请明确 replaces_pack_id 和 source_refs；不能按角色名称猜测或纯文生图')
        if selected_character and (not targets or targets-bound) and not refs:
            raise ValueError('已确认角色参考，替换目标须为当前准确pack并保留source_refs，不能用未知pack绕过纯文生图保护')
    if compiled is not None:
        _require_design_provenance(state,compiled,operations)


def _require_design_provenance(previous, compiled, operations):
    """Check actual compiled references for every mutation, including batch/world adaptation.

    Deleting a design or explicitly replacing a slot remains legal. A surviving
    research character design cannot erase its identity by relabelling itself.
    """
    def character(item):
        return str(item.get('layer_role','')).strip().lower() not in {'scene','style','prop'}

    def sources(item):
        return {token for token in plan_tokens(item.get('ref_images') or []) if IMAGE.fullmatch(token)}

    def required(item):
        targets=[item.get('replaces_pack_id'),*(item.get('replaces_pack_ids') or [])]
        return {token for token in plan_tokens(targets) if IMAGE.fullmatch(token)}

    old={item['design_id']:required(item) or sources(item)
         for item in previous.get('design_image_stage',[]) if character(item)}
    replacements={}
    for operation in operations:
        data=operation.get('payload') or {}
        if operation.get('stage')!='update_ref_image' or not any(key in data for key in ('replaces_pack_id','replaces_pack_ids')):
            continue
        targets=[data.get('replaces_pack_id'),*(data.get('replaces_pack_ids') or [])]
        targets=[target for target in targets if target]
        needs=required(data)
        # Explicit replacement by selected research identities is checked by
        # require_plan in both publication transactions. Relabelling alone is not consent.
        if needs and len(needs)==len(set(targets)) and needs <= plan_tokens(data.get('source_refs') or data.get('ref_images') or []):
            replacements[str(data.get('ref_id') or data.get('design_id') or '')]=needs
    for item in compiled.get('design_image_stage',[]):
        needs=replacements.get(item['design_id'],old.get(item['design_id'],set())) | (required(item) if character(item) else set())
        if needs-sources(item):
            raise ValueError('角色定妆修改必须保留原研究参考来源；不能清空source_refs、改绑或改层绕过纯文生图保护')

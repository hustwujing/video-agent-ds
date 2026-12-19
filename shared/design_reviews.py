"""Versioned image-review consent, independent of any paid generation approval."""
import re
import mimetypes

from . import db
from .business import checked_id
from .runtime_config import OPTIONS

MAX_TARGETS = OPTIONS['GENERATION_SCOPE_TARGET_LIMIT'][2]
FIELDS = ('target_id,content_hash,state,source_job_id,media_type,CASE WHEN OCTET_LENGTH(object_ref)<=16384 '
          'THEN object_ref END AS object_ref')


def prepare(images, image_hashes, image_output):
    """Called outside SQL with canonical, immutable output references."""
    result={}
    for identifier,item in images.items():
        if item.get('enabled') is False or item.get('status')!='completed':continue
        output=image_output(identifier)
        local=output.get('local_path')
        ref=local.get('object') if isinstance(local,dict) else None
        if ref is not None and (not isinstance(ref,dict) or len(db.encode(ref).encode())>16384
                or not re.fullmatch('[0-9a-f]{64}',str(ref.get('sha256','')))
                or type(ref.get('size')) is not int or ref['size']<=0):
            raise ValueError('设计图原件引用无效或超过边界')
        name=local.get('workspace_path','') if isinstance(local,dict) else str(local or '')
        result[identifier]={'content_hash':db.fingerprint([image_hashes[identifier],output]),'object_ref':ref,
                            'media_type':mimetypes.guess_type(name)[0]}
    if len(result)>MAX_TARGETS:raise ValueError('设计图审看数量超过协议边界')
    return result


def sync(cur,cid,run_id,items,*,source_job_id=None,source_targets=()):
    """Original fenced publication transaction owns the parent lock."""
    if not isinstance(items,dict) or len(items)>MAX_TARGETS:raise ValueError('设计图审看投影无效')
    run_id=checked_id(run_id)
    if len(source_targets)>MAX_TARGETS:raise ValueError('本次设计图发布超过协议边界')
    source_targets=set(source_targets)
    if source_targets and not source_job_id:raise ValueError('设计图发布缺少原任务身份')
    cur.execute('SELECT id,target_id,base_hash,content_hash,state,source_job_id FROM design_review_states '
        'FORCE INDEX(idx_design_review_run) WHERE conversation_id=%s AND run_id=%s '
        'AND is_deleted=0 ORDER BY id LIMIT %s',(cid,run_id,MAX_TARGETS+1))
    rows=cur.fetchall()
    if len(rows)>MAX_TARGETS:raise ValueError('设计图审看投影超过协议边界')
    old={row['target_id']:row for row in rows}
    updates=[]
    for target,item in sorted(items.items()):
        checked_id(target)
        if not re.fullmatch('[0-9a-f]{64}',str(item.get('content_hash',''))):raise ValueError('设计图摘要无效')
        prior=old.get(target)
        producer=source_job_id if target in source_targets else prior['source_job_id'] if prior else None
        if prior and prior['base_hash']==item['content_hash'] and prior['source_job_id']==producer:continue
        updates.append((cid,run_id,target,item['content_hash'],db.fingerprint([item['content_hash'],producer]),
                        db.encode(item['object_ref']) if item['object_ref'] else None,item['media_type'],producer))
    if updates:
        cur.executemany('INSERT INTO design_review_states(conversation_id,run_id,target_id,base_hash,content_hash,object_ref,media_type,source_job_id) '
            'VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE base_hash=VALUES(base_hash),content_hash=VALUES(content_hash),'
            "object_ref=VALUES(object_ref),media_type=VALUES(media_type),source_job_id=VALUES(source_job_id),state='pending',"
            'confirmation_gate_id=NULL,confirmation_revision=NULL,confirmation_turn_id=NULL,is_deleted=0,mtime=NOW(6)',updates)
    removed=[row['id'] for row in rows if row['target_id'] not in items]
    if removed:
        cur.execute('UPDATE design_review_states SET is_deleted=1,mtime=NOW(6) WHERE conversation_id=%s '
            'AND id IN %s AND is_deleted=0',(cid,tuple(removed)))


def selected(cur,cid,run_id,options):
    if not isinstance(options,list) or not 1<=len(options)<=12:raise ValueError('设计图审看每卡限 1–12 项')
    targets=[]
    for option in options:
        token=option.get('ref_token','')
        if not isinstance(token,str) or not token.startswith('design:'):raise ValueError('设计图审看必须使用 design:编号')
        targets.append(checked_id(token[7:]))
    if len(set(targets))!=len(targets):raise ValueError('设计图审看编号重复')
    cur.execute('SELECT '+FIELDS+' FROM design_review_states WHERE conversation_id=%s AND run_id=%s '
        'AND target_id IN %s AND is_deleted=0 LIMIT %s',(cid,checked_id(run_id),tuple(targets),len(targets)))
    rows={row['target_id']:row for row in cur.fetchall()}
    if set(rows)!=set(targets):raise ValueError('设计图已变化或尚未完成，请读取当前方案')
    for row in rows.values():row['object_ref']=db.decode(row['object_ref'])
    return rows


def _preview(row):
    from .interaction_media import IMAGE_TYPES, MAX_PREVIEW_BYTES
    if not row['object_ref'] or row['media_type'] not in IMAGE_TYPES:
        raise ValueError('设计图原件尚未归档或格式无效，请先回收原任务结果')
    if not 0<row['object_ref'].get('size',0)<=MAX_PREVIEW_BYTES:raise ValueError('设计图预览超过大小上限')
    return {'kind':'image','object_ref':row['object_ref'],'media_type':row['media_type'],
            'name':row['target_id']+(mimetypes.guess_extension(row['media_type']) or '')}


def resolve(cur,cid,spec):
    rows=selected(cur,cid,spec['run_id'],spec['options'])
    result={}
    for option in spec['options']:
        row=rows[option['ref_token'][7:]]
        result[option['id']]={'media':[_preview(row)]}
    from .interaction_media import MAX_PREVIEW_BYTES
    if sum(row['object_ref']['size'] for row in rows.values())>MAX_PREVIEW_BYTES:
        raise ValueError('本批设计图预览超过大小上限，请分批审看')
    return result


def bind_card(cur,cid,content):
    if content['gate_type']!='design_review':return
    rows=selected(cur,cid,content['run_id'],content['options'])
    frozen={}
    for option in content['options']:
        target=option['ref_token'][7:];row=rows[target]
        if option['media']!=[_preview(row)]:
            raise ValueError('设计图卡片不是当前准确原件，请重新读取')
        frozen[target]=row['content_hash']
    content['design_versions']=frozen


def decide(cur,cid,content,action,selected_ids,gate_id,revision):
    if action=='skip_review' and content['gate_type']!='design_review':raise ValueError('只有设计图卡片可以跳过验图')
    if content['gate_type']!='design_review' or action not in {'select','skip_review'}:return
    rows=selected(cur,cid,content['run_id'],content['options'])
    if content.get('design_versions')!={key:row['content_hash'] for key,row in rows.items()}:
        raise ValueError('设计图已经换版，请审看最新原件')
    targets=[option['ref_token'][7:] for option in content['options']
             if action=='skip_review' or option['id'] in selected_ids]
    if targets:
        cur.execute('UPDATE design_review_states SET state=%s,confirmation_gate_id=%s,confirmation_revision=%s,confirmation_turn_id=NULL,mtime=NOW(6) '
            'WHERE conversation_id=%s AND run_id=%s AND target_id IN %s AND is_deleted=0',
            ('skipped' if action=='skip_review' else 'confirmed',gate_id,revision,cid,content['run_id'],tuple(targets)))


def user_input(cur,cid,run_id,turn_id,text):
    """Only db.enqueue's newly accepted authenticated user input calls this."""
    from .design_confirmation import parse
    decision=parse(text) if run_id else None
    if decision is None:return
    cur.execute('SELECT id,target_id,content_hash FROM design_review_states FORCE INDEX(idx_design_review_pending) '
        "WHERE conversation_id=%s AND run_id=%s AND state='pending' AND is_deleted=0 ORDER BY id LIMIT %s",
        (cid,run_id,MAX_TARGETS+1))
    rows=cur.fetchall()
    if len(rows)>MAX_TARGETS:raise RuntimeError('Design review pending projection exceeds protocol bound')
    targets=set(decision['targets']) if decision['targets'] is not None else None
    selected=[row['id'] for row in rows if targets is None or row['target_id'] in targets]
    if selected:
        cur.execute('UPDATE design_review_states SET state=%s,confirmation_turn_id=%s,confirmation_gate_id=NULL,'
            'confirmation_revision=NULL,mtime=NOW(6) WHERE conversation_id=%s AND id IN %s '
            "AND state='pending' AND is_deleted=0",(decision['state'],turn_id,cid,tuple(selected)))
        from .interactions import finish_design_input
        finish_design_input(cur,cid,run_id,turn_id,
                            {row['target_id']:row['content_hash'] for row in rows if row['id'] in selected})


def pending(cur,cid,run_id):
    cur.execute('SELECT target_id,source_job_id FROM design_review_states FORCE INDEX(idx_design_review_pending) '
        "WHERE conversation_id=%s AND run_id=%s AND state='pending' AND is_deleted=0 ORDER BY id LIMIT 3",(cid,run_id))
    return list(cur.fetchall())


def require_reviewed(cur,cid,run_id):
    if pending(cur,cid,run_id):raise ValueError('参考图尚待用户确认；请先验图并用设计图审看卡确认，或由用户明确跳过验图')
    # There can be at most two active media jobs per conversation. Filter in
    # memory so historical image jobs never expand this indexed read.
    cur.execute('SELECT run_id,kind,generation_domain FROM media_jobs FORCE INDEX(ix_media_conversation_active) '
        "WHERE conversation_id=%s AND is_deleted=0 AND status IN ('queued','running') "
        'ORDER BY status,created_at,id LIMIT 3',(cid,))
    rows=cur.fetchall()
    if len(rows)>2:raise ValueError('活动媒体任务超过协议边界')
    if any(row['run_id']==run_id and row['kind']=='run_generation' and row['generation_domain']=='image' for row in rows):
        raise ValueError('参考图仍在生成，请等待原任务完成并确认图片')

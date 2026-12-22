"""Exact catalog-character consent; callers hold the fenced conversation lock."""
import re

from . import db

MAX_PACKS = 64
MAX_VARIANTS = 64
TOKEN = re.compile(r'char:([A-Za-z0-9_.-]{1,100})(?:#([A-Za-z0-9_.-]{1,64}))?')
NON_BINDING_STAGES = frozenset({'remove_ref_image','remove_design_image','remove_shots',
    'reorder_shots','select_take','confirm_script','phase','updream_project','editing_preset',
    'subtitles','image_settings','budget'})
FIELDS = ('pack_id,state,item_id,item_version,CASE WHEN OCTET_LENGTH(confirmed_variants)<=16384 '
          'THEN confirmed_variants END AS confirmed_variants')


def parse(token):
    match=TOKEN.fullmatch(token) if isinstance(token,str) and len(token)<=160 else None
    if not match or '..' in token:
        raise ValueError('库内角色引用格式无效')
    return match[1],match[2] or 'default'


def _tokens(tokens):
    if not isinstance(tokens,(list,tuple,set)) or len(tokens)>MAX_PACKS:
        raise ValueError('本次角色确认引用超过上限')
    return sorted({parse(token) for token in tokens})


def _rows(cur,cid,packs):
    if not packs:return {}
    marks=','.join(['%s']*len(packs))
    cur.execute('SELECT '+FIELDS+' FROM catalog_character_selections WHERE conversation_id=%s '
                'AND pack_id IN ('+marks+') AND is_deleted=0 LIMIT %s',(cid,*packs,len(packs)))
    rows={row['pack_id']:row for row in cur.fetchall()}
    for row in rows.values():
        variants=db.decode(row['confirmed_variants'])
        if (not isinstance(variants,list) or len(variants)>MAX_VARIANTS
                or any(not isinstance(item,str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}',item) for item in variants)
                or len(set(variants))!=len(variants)):
            raise ValueError('库内角色确认投影超过协议边界')
        row['confirmed_variants']=variants
    return rows


def bound_versions(cur,cid,packs):
    """Two fixed batch reads, including retained original versions after deletion."""
    packs=sorted(set(packs))
    if not packs:return {}
    if len(packs)>MAX_PACKS:raise ValueError('本次角色数量超过上限')
    marks=','.join(['%s']*len(packs))
    cur.execute("SELECT id,entity_id FROM material_items FORCE INDEX(uk_material_entity) "
                "WHERE kind='character' AND entity_id IN ("+marks+') LIMIT %s',(*packs,len(packs)))
    items={row['id']:row['entity_id'] for row in cur.fetchall()}
    if set(items.values())!=set(packs):raise ValueError('库内角色尚未绑定准确素材，请先 catalog_get')
    marks=','.join(['%s']*len(items))
    cur.execute('SELECT item_id,item_version FROM conversation_material_refs FORCE INDEX(idx_conversation_material_current) '
                'WHERE conversation_id=%s AND is_deleted=0 AND item_id IN ('+marks+') ORDER BY item_id,id LIMIT %s',
                (cid,*items,len(items)+1))
    rows=cur.fetchall()
    if len(rows)!=len(items) or len({row['item_id'] for row in rows})!=len(items):
        raise ValueError('库内角色尚未绑定唯一素材版本，请先 catalog_get')
    return {items[row['item_id']]:{'item_id':row['item_id'],'item_version':row['item_version']} for row in rows}


def _pending(cur,cid,packs):
    if packs:
        cur.executemany('INSERT INTO catalog_character_selections(conversation_id,pack_id,state,confirmed_variants) '
            "VALUES(%s,%s,'pending','[]') ON DUPLICATE KEY UPDATE "
            "state=IF(state='confirmed',state,'pending'),mtime=NOW(6)",[(cid,pack) for pack in sorted(packs)])


def remember_search(cur,cid,result):
    rows=result.get('results') or []
    if len(rows)>20:raise ValueError('导演目录搜索结果超过登记上限')
    packs=set()
    for row in rows:
        if row.get('is_index_only') or row.get('match_confidence') == 'weak':continue
        token=row.get('ref_token') or ('char:'+row['id'] if row.get('entity_type')=='character' else '')
        if token.startswith('char:'):packs.add(parse(token)[0])
    _pending(cur,cid,packs)


def bind_card(cur,cid,content,*,previous=None):
    tokens=[option['ref_token'] for option in content['options'] if str(option.get('ref_token','')).startswith('char:')]
    if tokens and (content['gate_type'],content['media_modality'],content['selection_mode'])!=('catalog_assets','image','multi'):
        raise ValueError('库内角色须使用 catalog_assets/image/multi 卡片逐项确认')
    pairs=_tokens(tokens);packs=sorted({pack for pack,_ in pairs})
    versions=bound_versions(cur,cid,packs)
    if previous:
        prior={parse(option['ref_token'])[0] for option in previous['options']
               if str(option.get('ref_token','')).startswith('char:')}
        removed=sorted(prior-set(packs))
        if removed:
            marks=','.join(['%s']*len(removed))
            cur.execute("UPDATE catalog_character_selections SET state='handled',mtime=NOW(6) "
                        "WHERE conversation_id=%s AND pack_id IN ("+marks+") AND state='pending' AND is_deleted=0",(cid,*removed))
    _pending(cur,cid,packs)
    if packs:content['catalog_versions']=versions


def decide(cur,cid,content,action,selected_ids,gate_id,revision):
    if action not in {'select','decline'}:return
    options=[item for item in content['options'] if str(item.get('ref_token','')).startswith('char:')]
    if not options:return
    pairs=_tokens([item['ref_token'] for item in options]);packs=sorted({pack for pack,_ in pairs})
    versions=bound_versions(cur,cid,packs)
    if content.get('catalog_versions')!=versions:
        raise ValueError('角色卡片素材版本已变化，请重新展示准确版本')
    if (content['gate_type'],content['media_modality'],content['selection_mode'])!=('catalog_assets','image','multi'):
        raise ValueError('库内角色须使用 catalog_assets/image/multi 卡片逐项确认')
    chosen=set(_tokens([item['ref_token'] for item in options if item['id'] in selected_ids])) if action=='select' else set()
    record(cur,cid,packs,versions,chosen,gate_id,revision)


def record(cur,cid,packs,versions,chosen,gate_id,revision):
    """Only actual click or the offline verified original receipt may call this."""
    rows=_rows(cur,cid,packs)
    updates=[]
    for pack in packs:
        old=rows.get(pack,{})
        granted=set(old.get('confirmed_variants',[]))
        if granted and any(old.get(key)!=val for key,val in versions[pack].items()):
            raise ValueError('已确认角色的素材版本不一致，不能跨版本继承确认')
        granted.update(variant for pid,variant in chosen if pid==pack)
        if len(granted)>MAX_VARIANTS:raise ValueError('同一角色已确认造型超过上限')
        updates.append((cid,pack,'confirmed' if granted else 'handled',versions[pack]['item_id'],
                        versions[pack]['item_version'],db.encode(sorted(granted)),gate_id,revision))
    cur.executemany('INSERT INTO catalog_character_selections'
        '(conversation_id,pack_id,state,item_id,item_version,confirmed_variants,confirmation_gate_id,confirmation_revision) '
        'VALUES(%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE state=VALUES(state),item_id=VALUES(item_id),'
        'item_version=VALUES(item_version),confirmed_variants=VALUES(confirmed_variants),'
        'confirmation_gate_id=VALUES(confirmation_gate_id),confirmation_revision=VALUES(confirmation_revision),mtime=NOW(6)',updates)


def require_tokens(cur,cid,tokens):
    pairs=_tokens(tokens)
    if not pairs:return
    packs=sorted({pack for pack,_ in pairs});rows=_rows(cur,cid,packs)
    for pack,variant in pairs:
        row=rows.get(pack)
        if not row or row['state']!='confirmed' or variant not in row['confirmed_variants']:
            raise ValueError('请先用 catalog_assets/image/multi 卡片确认角色及造型：char:'+pack+'#'+variant)
    versions=bound_versions(cur,cid,packs)
    if any(any(rows[pack][key]!=val for key,val in version.items()) for pack,version in versions.items()):
        raise ValueError('角色确认与当前绑定素材版本不一致')


def pending(cur,cid):
    cur.execute('SELECT pack_id FROM catalog_character_selections FORCE INDEX(idx_catalog_selection_pending) '
                "WHERE conversation_id=%s AND state='pending' AND is_deleted=0 ORDER BY id LIMIT 3",(cid,))
    return list(cur.fetchall())


def explicit_tokens(value, *, skip_removals=False):
    """Early explicit guard; final resolved cast is checked again before publication."""
    found=set();stack=[value];count=0
    while stack:
        count+=1
        if count>10000:raise ValueError('角色输入超过结构校验上限')
        item=stack.pop()
        if isinstance(item,dict):
            stack.extend(child for key,child in item.items() if not skip_removals or
                key not in {'remove_refs','remove_characters','replaces_pack_id','replaces_pack_ids'})
        elif isinstance(item,list):stack.extend(item)
        elif isinstance(item,str) and item.startswith('char:'):
            pack,variant=parse(item)
            if not re.fullmatch(r'research_[0-9a-f]{12}',pack):found.add('char:'+pack+'#'+variant)
        if len(found)>MAX_PACKS:raise ValueError('本次角色引用超过上限')
    return sorted(found)


def binding_inputs(name,args):
    """Source phase guard semantics; removing or labelling is not adopting cast."""
    if name == 'plan_init':return [args]
    if name != 'plan_patch':raise ValueError('角色采用校验只接受计划创建或修改')
    stage=args.get('stage')
    payload=args.get('payload')
    if stage != 'batch':return [] if stage in NON_BINDING_STAGES else [payload]
    if not isinstance(payload,dict):raise ValueError('batch payload 必须是对象')
    operations=payload.get('operations') or payload.get('ops') or []
    if not isinstance(operations,list) or not operations or len(operations)>32:
        raise ValueError('batch operations 必须是有界的非空列表')
    found=[]
    for operation in operations:
        if not isinstance(operation,dict) or not isinstance(operation.get('stage'),str):
            raise ValueError('batch operation 必须包含 stage 和 payload')
        if operation['stage']=='batch':raise ValueError('不支持嵌套 batch')
        if operation['stage'] not in NON_BINDING_STAGES:found.append(operation.get('payload'))
    return found


def writer_tokens(brief):
    found=[]
    for item in brief.get('cast_assets') or []:
        if not isinstance(item,dict):raise ValueError('cast_assets 必须是角色对象列表')
        token=item.get('ref_token') or item.get('research_img') or ('char:'+item['pack_id'] if item.get('pack_id') else '')
        if not isinstance(token,str):raise ValueError('角色 ref_token 必须是字符串')
        if token.startswith('char:'):found.append(token)
    return explicit_tokens(found)


def compiled_tokens(state):
    # Only host-generated summaries carry this field; do not trust input adhoc flags.
    found=set();packs=set()
    rows=state.get('bound_characters') or []
    if not isinstance(rows,list) or len(rows)>MAX_PACKS:raise ValueError('计划角色超过确认校验上限')
    for row in rows:
        if 'catalog_ref_token' not in row:
            raise ValueError('新计划缺少宿主校验的角色来源，尚未发布')
        if row['catalog_ref_token']:
            pack,variant=parse(row['catalog_ref_token'])
            if pack!=row.get('pack_id') or variant!=(row.get('selected_variant_id') or 'default'):
                raise ValueError('编译角色来源与实际造型不一致')
            packs.add(pack);found.add(row['catalog_ref_token'])
    # A per-shot costume switch need not change the global cast summary. Check
    # the actual image inputs too, never the unused available_views catalog.
    nodes=[state.get('video_shots') or [],state.get('design_image_stage') or []]
    visited=0
    while nodes:
        visited+=1
        if visited>10000:raise ValueError('计划角色引用超过结构校验上限')
        node=nodes.pop()
        if isinstance(node,list):nodes.extend(node)
        elif isinstance(node,dict):
            if node.get('pack_id') in packs and node.get('variant_id'):
                found.add('char:'+node['pack_id']+'#'+node['variant_id'])
            nodes.extend(item for key,item in node.items() if key not in {'available_views','style_variants'} and isinstance(item,(dict,list)))
        if len(found)>MAX_PACKS:raise ValueError('计划采用造型超过校验上限')
    return sorted(found)

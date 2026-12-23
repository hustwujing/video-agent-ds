"""Durable ask_user/v1 decisions. Conversation lock precedes every card write.

These records never authorize paid generation. A response, its immutable
receipt, the director continuation and the public event commit together.
Media resolution happens before this module, against a fenced workspace.
"""
import re
from urllib.parse import quote

from . import db, turns
from .errors import WorkspaceChanged
from .materials import inherit, release
from .runtime_config import value


MAX_ACTIVE = 4
PARALLEL_KINDS = {'reference_select', 'catalog_assets', 'style_select', 'clarify_choice'}
MAX_OPTIONS = 12
MAX_PAYLOAD_BYTES = 65536
MAX_REFRESHES = 5
TTL_SECONDS = 86400
KINDS = {'catalog_assets', 'reference_select', 'style_select', 'script_confirm', 'clarify_choice', 'design_review'}
ACTIVE = ('pending', 'refreshing')
OPTION_SCHEMA = {
    'type': 'object',
    'properties': {
        'id': {'type': 'string', 'minLength': 1, 'maxLength': 128,
               'description': '卡内唯一稳定编号，非令牌。'},
        'label': {'type': 'string', 'minLength': 1, 'maxLength': 200,
                  'description': '选项标题。'},
        'subtitle': {'type': 'string', 'maxLength': 1000},
        'badge': {'type': 'string', 'maxLength': 80},
        'ref_token': {'type': 'string', 'minLength': 1, 'maxLength': 160,
                      'description': '纯文字省略，禁空串或 null。图/视频必填真实素材令牌，禁网址和路径。'},
        'default_selected': {'type': 'boolean'},
    },
    'required': ['id', 'label'],
    'additionalProperties': False,
}


def _text(value, maximum, label, *, empty=False):
    if not isinstance(value, str) or len(value) > maximum or (not empty and not value.strip()):
        raise ValueError(label + '无效或超过长度上限')
    return value.strip()


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{32}', value):
        raise ValueError('交互记录编号无效')
    return value


def normalize(spec, resolved=None):
    """Whitelist model presentation inputs; never accept model-provided URLs."""
    allowed = {'gate_type', 'title', 'description', 'media_modality', 'selection_mode', 'options',
               'allow_custom', 'allow_upload', 'allow_refresh', 'run_id', 'refresh_of', 'expected_revision', 'research_group_id',
               'script_task_id', 'script_version'}
    if not isinstance(spec, dict) or set(spec) - allowed:
        raise ValueError('选择卡片参数无效')
    kind = spec.get('gate_type')
    if kind not in KINDS:
        raise ValueError('选择卡片类型无效')
    modality = spec.get('media_modality', 'script' if kind == 'script_confirm' else 'text')
    if modality not in {'text', 'image', 'video', 'script'} or ((kind == 'script_confirm') != (modality == 'script')):
        raise ValueError('选择卡片媒体类型无效')
    mode = 'confirm' if modality == 'script' else spec.get('selection_mode', 'single')
    if mode not in {'single', 'multi', 'confirm'}:
        raise ValueError('选择卡片模式无效')
    content = {'schema': 'ask_user/v1', 'gate_type': kind, 'media_modality': modality, 'selection_mode': mode,
               'title': _text(spec.get('title'), 160, '卡片标题'),
               'description': _text(spec.get('description', ''), 2000, '卡片说明', empty=True)}
    for flag in ('allow_custom', 'allow_upload', 'allow_refresh'):
        if type(spec.get(flag, False)) is not bool:
            raise ValueError('卡片开关须为布尔值')
        content[flag] = spec.get(flag, False)
    if kind=='design_review' and (modality!='image' or mode!='multi' or not spec.get('run_id')
            or content['allow_refresh'] or content['allow_upload']):
        raise ValueError('设计图审看须指定 run_id，使用 image/multi；换图请先修改方案或生成')
    if content['allow_upload'] and not content['allow_custom']:
        raise ValueError('允许上传时必须允许自定义输入')
    resolved = resolved or {}
    options = spec.get('options', [])
    if not isinstance(options, list) or len(options) > MAX_OPTIONS or (not options and modality != 'script'):
        raise ValueError('卡片选项数量须为 1–12')
    clean = []
    seen = set()
    for index, option in enumerate(options):
        field = f'options[{index}]'
        if not isinstance(option, dict) or set(option) - set(OPTION_SCHEMA['properties']):
            raise ValueError(field + ' 只能包含 id、label、subtitle、badge、ref_token、default_selected；'
                             '标题使用 label，图片/视频使用 ref_token，不接受网址或路径')
        key = _text(option.get('id'), 128, field + '.id（选项编号）')
        if key in seen:
            raise ValueError('选项编号重复')
        seen.add(key)
        item = {'id': key, 'label': _text(option.get('label'), 200, field + '.label（选项标题）'),
                'subtitle': _text(option.get('subtitle', ''), 1000, field + '.subtitle', empty=True),
                'badge': _text(option.get('badge', ''), 80, field + '.badge', empty=True)}
        if type(option.get('default_selected', False)) is not bool:
            raise ValueError(field + '.default_selected 须为布尔值')
        item['default_selected'] = option.get('default_selected', False)
        if modality in {'image', 'video'} or 'ref_token' in option:
            hint = '纯文字选项请省略 ref_token' if modality == 'text' else '实际素材令牌'
            item['ref_token'] = _text(option.get('ref_token'), 160, field + '.ref_token（' + hint + '）')
        if modality in {'image', 'video'}:
            media = resolved.get(key)
            if not isinstance(media, dict) or not media.get('media'):
                raise ValueError('选项素材尚未验证归属')
            item.update(media=media['media'])
        clean.append(item)
    content['options'] = clean
    if spec.get('research_group_id'):
        content['research_group_id'] = _id(spec['research_group_id'])
    if modality == 'script':
        doc = resolved.get('script_doc')
        writer = 'script_task_id' in spec
        version = resolved.get('script_hash' if writer else 'plan_version')
        if not isinstance(doc, dict) or not doc or not isinstance(version, str) or not re.fullmatch(r'[a-f0-9]{64}', version):
            raise ValueError('剧本确认必须绑定当前方案和剧本版本')
        if writer:
            if ('run_id' in spec or type(spec.get('script_version')) is not int or spec['script_version'] < 1
                    or spec['script_version'] != resolved.get('script_version') or content['allow_refresh']
                    or not isinstance(resolved.get('script_artifact'), dict) and not isinstance(resolved.get('script_pages'), dict)):
                raise ValueError('编剧确认须指定准确稿件版本，不能混用方案或刷新')
            content.update(script_task_id=_id(spec['script_task_id']), script_version=spec['script_version'],
                script_revision=resolved['script_revision'], script_hash=version, script_doc=doc)
            if resolved.get('script_pages'):
                from .script_pages import range_for, line_keys
                range_for(resolved['script_pages'], 0)
                line_keys(resolved)
                content.update(script_pages=resolved['script_pages'], script_line_keys=resolved['script_line_keys'])
            else:
                content['script_artifact'] = resolved['script_artifact']
        else:
            if 'script_version' in spec:
                raise ValueError('编剧版本必须与编剧任务一起提供')
            content.update(script_doc=doc, plan_version=version, run_id=_text(spec.get('run_id'), 80, '方案编号'))
    elif 'script_task_id' in spec or 'script_version' in spec:
        raise ValueError('编剧稿件只能用于剧本确认卡')
    elif spec.get('run_id'):
        content['run_id'] = _text(spec['run_id'], 80, '方案编号')
    if len(db.encode(content).encode()) > MAX_PAYLOAD_BYTES:
        raise ValueError('卡片内容超过大小上限')
    return content


def _closed_original(option):
    return (str(option.get('ref_token', '')).startswith('original:')
            and not (value('TEMPLATE_ORIGINAL_ENABLED') and value('LIBRARY_SYNC_ENABLED')))


def _public(row):
    content = db.decode(row['content'])
    options = []
    for option in content['options']:
        if row['state'] in ACTIVE and _closed_original(option):
            continue
        media = []
        for index, source in enumerate(option.get('media', [])):
            entry = {key: source[key] for key in ('kind', 'url') if key in source}
            if source.get('object_ref'):
                entry['url'] = ('./api/conversations/' + row['conversation_id'] + '/interactions/' + row['gate_id'] +
                                '/media/' + quote(option['id'], safe='') + '/' + str(index) + '?revision=' + str(row['revision']))
            media.append(entry)
        options.append({**option, 'media': media})
    public = {key:value for key,value in content.items() if key not in {'catalog_versions','design_versions','script_pages','script_line_keys'}}
    if content.get('script_pages'):
        public['script_pages'] = {'count': len(content['script_pages']['pages'])}
    return {**public, 'options': options, 'id': row['gate_id'], 'revision': row['revision'],
            'status': row['state'], 'expires_at': int(row['expires_ms']),
            'refresh_count': row['refresh_count'], 'response': db.decode(row.get('response'))}


def _read(cur, cid, gate_id, *, lock=False):
    cur.execute('SELECT *,UNIX_TIMESTAMP(expires_at)*1000 AS expires_ms,expires_at<=NOW(6) AS expired '
                'FROM interaction_gates WHERE gate_id=%s AND conversation_id=%s AND is_deleted=0' +
                (' FOR UPDATE' if lock else ''), (gate_id, cid))
    return cur.fetchone()


def _terminal(cur, cid, row, state, *, notify=True):
    cur.execute('UPDATE interaction_gates SET state=%s,refresh_turn_id=NULL,refresh_job_id=NULL '
                'WHERE gate_id=%s AND is_deleted=0', (state, row['gate_id']))
    release(cur, 'interaction', row['gate_id'])
    if notify:
        db.event(cur, cid, 'interaction.updated', {'id': row['gate_id'], 'revision': row['revision'], 'status': state})


def _members(cur, cid, ids):
    if not 2 <= len(ids) <= MAX_ACTIVE or len(set(ids)) != len(ids):
        raise ValueError('问题组成员数量或身份无效')
    cur.execute('SELECT *,UNIX_TIMESTAMP(expires_at)*1000 AS expires_ms,expires_at<=NOW(6) AS expired '
                'FROM interaction_gates FORCE INDEX(uk_interaction_gate) WHERE gate_id IN %s '
                'AND conversation_id=%s AND is_deleted=0 LIMIT 4 FOR UPDATE', (tuple(ids), cid))
    return {row['gate_id']: row for row in cur.fetchall()}


def _independent(contents):
    used = set()
    for content in contents:
        keys = {('title', content['title'])}
        if content.get('research_group_id'):
            keys.add(('research', content['research_group_id']))
        for option in content['options']:
            token = option.get('ref_token')
            if token:
                keys.add(('token', token.split('#')[0] if token.startswith('char:') else token))
        if used & keys:
            raise ValueError('同组问题的标题、搜索组或候选重复，请按独立范围分组')
        used.update(keys)


def create_group(cur, cid, tid, lease, prepared):
    """Publish a complete set or none. All preview work precedes the transaction."""
    if not 2 <= len(prepared) <= MAX_ACTIVE:
        raise ValueError('一次只能并行展示 2 至 4 张独立卡片')
    specs = [item[0] for item in prepared]
    if any(spec.get('gate_type') not in PARALLEL_KINDS or
           any(key in spec for key in ('refresh_of','expected_revision','original_blueprint_id'))
           for spec in specs):
        raise ValueError('刷新、剧本、设计审看与原片直发不能并行发卡')
    contents = [normalize(spec, resolved) for spec, resolved, _ in prepared]
    if sum(len(card['options']) for card in contents) > MAX_OPTIONS:
        raise ValueError('一组独立问题总计最多 12 个选项')
    turns.assert_running(cur, cid, tid, lease)
    conversation = db.fence(cur, cid, lease)
    workspace = db.fingerprint(db.decode(conversation['workspace']) or {})
    if any(version != workspace for _, _, version in prepared):
        raise WorkspaceChanged('准备选择卡期间工作区已变化，请重新核对')
    group = db.fingerprint([cid, tid, specs])[:32]
    keys = [db.fingerprint(['question', group, i]) for i in range(len(specs))]
    ids = [key[:32] for key in keys]
    existing = _members(cur, cid, ids)
    if existing:
        if len(existing) != len(ids):
            raise ValueError('问题组原回执不完整，不能重建')
        return [_public(existing[key]) for key in ids]
    if _active(cur, cid):
        raise ValueError('请先处理当前待答卡片，再发布独立问题组')
    from .research_selection import bind_card
    from .catalog_selection import bind_card as bind_catalog
    for content in contents:
        bind_card(cur, cid, content)
        bind_catalog(cur, cid, content)
        content.update(question_group=group, member_ids=ids)
    _independent(contents)
    encoded = [db.encode(content) for content in contents]
    if sum(len(item.encode()) for item in encoded) > MAX_PAYLOAD_BYTES:
        raise ValueError('问题组内容总量超过单次展示上限')
    cur.executemany('INSERT INTO interaction_gates(gate_id,conversation_id,turn_id,dedupe_key,content,workspace_version,expires_at) '
                    'VALUES(%s,%s,%s,%s,%s,%s,NOW(6)+INTERVAL %s SECOND)',
                    [(gate, cid, tid, key, data, workspace, TTL_SECONDS) for gate, key, data in zip(ids, keys, encoded)])
    from .materials import inherit_new_cards
    inherit_new_cards(cur, cid, tid, ids)
    saved = _members(cur, cid, ids)
    cards = [_public(saved[key]) for key in ids]
    for card in cards:
        db.event(cur, cid, 'interaction.required', card, tid)
    return cards


def _active(cur, cid, *, for_publish=False):
    cur.execute("SELECT gate_id,revision,state,turn_id,workspace_version,expires_at<=NOW(6) AS expired,"
                "IF(%s,content,NULL) AS content "
                "FROM interaction_gates FORCE INDEX(idx_interaction_active) WHERE conversation_id=%s "
                "AND state IN ('pending','refreshing') AND is_deleted=0 ORDER BY state,id LIMIT 5 FOR UPDATE",
                (for_publish, cid))
    rows = cur.fetchall()
    if len(rows) > MAX_ACTIVE:
        raise RuntimeError('Interaction active-card invariant violated')
    return rows


def _groupable(card):
    return (card['gate_type'] in PARALLEL_KINDS
            and not any(option.get('ref_token', '').startswith('original:') for option in card['options']))


def _extend_questions(active, cid, tid, workspace, gate_id, content):
    """Only a still-intact run of independent single calls may grow, in publication order."""
    if not active:
        return None
    cards = [db.decode(row['content']) for row in active]
    prior = [row['gate_id'] for row in active]
    # A different namespace from explicit parallel groups. The first gate is immutable.
    group = db.fingerprint(['consecutive', cid, tid, prior[0]])[:32]
    eligible = (_groupable(content) and all(_groupable(card) for card in cards)
                and all(row['turn_id'] == tid and row['state'] == 'pending' and row['revision'] == 1
                        for row in active))
    if len(active) > 1 or cards[0].get('question_group'):
        # A partial reply, refresh or expiry seals the group. Never rewrite a past decision.
        if (not eligible or len(active) < 2 or any(card.get('question_group') != group
                or card.get('member_ids') != prior for card in cards)):
            raise ValueError('仍有独立问题待答，请按原卡编号刷新，不能覆盖整组')
    elif not eligible:
        return None
    if any(row['expired'] for row in active):
        raise ValueError('原问题已过期，请核对后重新发卡')
    if any(row['workspace_version'] != workspace for row in active):
        raise WorkspaceChanged('待答卡片的工作区已变化，请重新核对')
    if len(active) >= MAX_ACTIVE:
        raise ValueError('同轮最多并行展示 4 张独立卡片，请等待用户答复')
    cards.append(content)
    _independent(cards)
    if sum(len(card['options']) for card in cards) > MAX_OPTIONS:
        raise ValueError('一组独立问题总计最多 12 个选项')
    fields = dict(question_group=group, member_ids=[*prior, gate_id])
    if sum(len(db.encode({**card, **fields}).encode()) for card in cards) > MAX_PAYLOAD_BYTES:
        raise ValueError('问题组内容总量超过单次展示上限')
    return fields


def _announce_extension(cur, cid, tid, active, result):
    events = [('interaction.updated', dict(id=row['gate_id'], revision=row['revision'], status=row['state'],
               question_group=result['question_group'], member_ids=result['member_ids'])) for row in active]
    events.append(('interaction.required', result))
    db._append_card_events(cur, cid, 'interaction', tid, events)


def create(cur, cid, tid, lease, spec, *, workspace, resolved=None):
    content = normalize(spec, resolved)
    turns.assert_running(cur, cid, tid, lease)
    conversation = db.fence(cur, cid, lease)
    if db.fingerprint(db.decode(conversation['workspace']) or {}) != workspace:
        raise WorkspaceChanged('工作区已更新，请重新读取后展示卡片')
    if content.get('script_task_id'):
        from .script_confirmation import current_writer
        current_writer(cur, cid, content)
    from .design_reviews import bind_card as bind_design
    bind_design(cur,cid,content)
    dedupe = db.fingerprint([tid, spec, content])
    cur.execute('SELECT gate_id FROM interaction_gates WHERE conversation_id=%s AND dedupe_key=%s AND is_deleted=0 LIMIT 1', (cid, dedupe))
    duplicate = cur.fetchone()
    if duplicate:
        return _public(_read(cur, cid, duplicate['gate_id']))
    refreshing = spec.get('refresh_of')
    if refreshing:
        row = _read(cur, cid, _id(refreshing), lock=True)
        if (not row or row['state'] != 'refreshing' or row['expired'] or
                row['revision'] != spec.get('expected_revision') or row['refresh_turn_id'] != tid or row['refresh_job_id']):
            raise ValueError('刷新请求已失效，请读取当前卡片')
        original = db.decode(row['content'])
        if any(content.get(key) != original.get(key) for key in ('gate_type', 'media_modality', 'selection_mode', 'run_id')):
            raise ValueError('刷新不能改变卡片类型或所属方案')
        selected = db.decode(row['refresh_selection']) or []
        if selected:
            replacements = {item['id']: item for item in content['options']}
            if set(replacements) != set(selected):
                raise ValueError('单项刷新必须只替换用户指定的选项')
            content['options'] = [replacements.get(item['id'], item) for item in original['options']]
        from .research_selection import bind_card
        bind_card(cur,cid,content,previous=original,refresh_selected=selected)
        from .catalog_selection import bind_card as bind_catalog
        bind_catalog(cur,cid,content,previous=original)
        if original.get('question_group'):
            members = _members(cur, cid, original['member_ids'])
            if len(members) != len(original['member_ids']):
                raise ValueError('问题组缺少原卡，不能刷新')
            content.update(question_group=original['question_group'], member_ids=original['member_ids'])
            group = [content] + [db.decode(item['content']) for key, item in members.items() if key != refreshing]
            _independent(group)
            if (sum(len(item['options']) for item in group) > MAX_OPTIONS or
                    sum(len(db.encode(item).encode()) for item in group) > MAX_PAYLOAD_BYTES):
                raise ValueError('刷新后的问题组超过选项或内容上限')
        if len(db.encode(content).encode()) > MAX_PAYLOAD_BYTES:
            raise ValueError('刷新后的卡片内容超过大小上限')
        cur.execute("UPDATE interaction_gates SET state='pending',content=%s,response=NULL,workspace_version=%s,turn_id=%s,dedupe_key=%s,"
                    "refresh_turn_id=NULL,refresh_job_id=NULL "
                    "WHERE gate_id=%s AND is_deleted=0", (db.encode(content), workspace, tid, dedupe, refreshing))
        inherit(cur, 'turn', tid, 'interaction', refreshing, cid)
        result = _public(_read(cur, cid, refreshing))
        db.event(cur, cid, 'interaction.required', result, tid)
        return result
    active = _active(cur, cid, for_publish=True)
    from .research_selection import bind_card
    bind_card(cur,cid,content)
    from .catalog_selection import bind_card as bind_catalog
    bind_catalog(cur,cid,content)
    if len(db.encode(content).encode())>MAX_PAYLOAD_BYTES:
        raise ValueError('卡片与素材版本信息超过大小上限')
    gate_id = db.ident()
    extension = _extend_questions(active, cid, tid, workspace, gate_id, content)
    if extension:
        content.update(extension)
        cur.execute("UPDATE interaction_gates FORCE INDEX(uk_interaction_gate) SET content="
                    "JSON_SET(content,'$.question_group',%s,'$.member_ids',CAST(%s AS JSON)) "
                    "WHERE gate_id IN %s AND conversation_id=%s AND turn_id=%s AND workspace_version=%s "
                    "AND state='pending' AND revision=1 AND is_deleted=0 AND expires_at>NOW(6)",
                    (extension['question_group'], db.encode(extension['member_ids']),
                     tuple(row['gate_id'] for row in active), cid, tid, workspace))
        if cur.rowcount != len(active):
            raise ValueError('原问题已过期或变化，请核对后重新发卡')
    elif active:
        _terminal(cur, cid, active[0], 'superseded')
    cur.execute('INSERT INTO interaction_gates(gate_id,conversation_id,turn_id,dedupe_key,content,workspace_version,expires_at) '
                'VALUES(%s,%s,%s,%s,%s,%s,NOW(6)+INTERVAL %s SECOND)',
                (gate_id, cid, tid, dedupe, db.encode(content), workspace, TTL_SECONDS))
    inherit(cur, 'turn', tid, 'interaction', gate_id, cid)
    result = _public(_read(cur, cid, gate_id))
    if extension:
        _announce_extension(cur, cid, tid, active, result)
    else:
        db.event(cur, cid, 'interaction.required', result, tid)
    return result


def _owned(cur, cid, owner):
    cur.execute('SELECT workspace FROM conversations WHERE id=%s AND owner_id=%s AND is_deleted=0 FOR UPDATE', (cid, owner))
    row = cur.fetchone()
    if not row:
        raise ValueError('对话不存在')
    return row


def respond(cur, cid, owner, gate_id, request):
    _id(gate_id)
    if not isinstance(request, dict) or set(request) - {'request_id', 'revision', 'action', 'selected_ids', 'text', 'asset_ids', 'script_edits', 'refresh_prompt'}:
        raise ValueError('卡片回复参数无效')
    request_id = _id(request.get('request_id'))
    revision = request.get('revision')
    if type(revision) is not int or not 1 <= revision <= MAX_REFRESHES + 1:
        raise ValueError('卡片版本无效')
    action = request.get('action')
    if action not in {'select', 'confirm', 'decline', 'custom', 'refresh', 'edit', 'skip_review'}:
        raise ValueError('卡片操作无效')
    if len(db.encode(request).encode()) > MAX_PAYLOAD_BYTES:
        raise ValueError('卡片回复过大')
    conversation = _owned(cur, cid, owner)
    if type(request.get('refresh_prompt',False)) is not bool:
        raise ValueError('提示词更新选项必须为布尔值')
    if request.get('refresh_prompt') is False:
        request = {key:val for key,val in request.items() if key!='refresh_prompt'}
    fingerprint = db.fingerprint([gate_id, request])
    cur.execute('SELECT request_hash,result FROM interaction_receipts WHERE conversation_id=%s AND request_id=%s AND is_deleted=0 LIMIT 1',
                (cid, request_id))
    receipt = cur.fetchone()
    if receipt:
        if receipt['request_hash'] != fingerprint:
            raise ValueError('幂等编号已用于不同回复')
        return db.decode(receipt['result'])
    row = _read(cur, cid, gate_id, lock=True)
    if not row:
        raise ValueError('选择卡片不存在')
    if row['revision'] != revision:
        raise ValueError('卡片版本已变化，请刷新后选择')
    if row['expired']:
        raise ValueError('卡片已过期，请重新发起选择')
    if row['state'] != 'pending':
        raise ValueError('卡片已处理或正在刷新')
    content = db.decode(row['content'])
    edits = request.get('script_edits', {})
    if action == 'edit':
        from .script_contract import validate_edits
        from .script_confirmation import read
        if content['gate_type'] != 'script_confirm':
            raise ValueError('只有剧本卡片可以修改剧本')
        if content.get('script_task_id'):
            from .script_confirmation import current_writer, validate_writer_edits
            current_writer(cur, cid, content)
            validate_writer_edits(content, edits)
        else:
            validate_edits(edits)
            current = read(cur, cid, content['run_id'])
            if current['plan_version'] != content['plan_version']:
                raise ValueError('剧本版本已变化，请读取最新剧本后修改')
            shot_ids = {item['shot_id'] for item in current['script_doc'].get('shots_outline', [])}
            if any(item['shot_id'] not in shot_ids for item in edits.get('shots_outline', [])):
                raise ValueError('修改的镜头不属于当前剧本')
    elif edits != {}:
        raise ValueError('此操作不能携带剧本修改')
    selected = request.get('selected_ids', [])
    if not isinstance(selected, list) or len(selected) > MAX_OPTIONS or any(not isinstance(item, str) for item in selected):
        raise ValueError('选项列表无效')
    if len(set(selected)) != len(selected):
        raise ValueError('选项不能重复')
    options = {item['id']: item for item in content['options']}
    if set(selected) - options.keys():
        raise ValueError('选项不属于当前卡片')
    text = _text(request.get('text', ''), 4000, '自定义内容', empty=True)
    assets = request.get('asset_ids', [])
    if not isinstance(assets, list) or len(assets) > 8 or any(not isinstance(item, str) or not re.fullmatch(r'[a-f0-9]{32}', item) for item in assets):
        raise ValueError('附件列表无效')
    if action != 'custom' and (text or assets):
        raise ValueError('此操作不能携带自定义内容或附件')
    if action not in {'select', 'refresh'} and selected:
        raise ValueError('此操作不能携带选项')
    if action == 'select' and (not selected or content['selection_mode'] == 'confirm' or
                               content['selection_mode'] == 'single' and len(selected) != 1):
        raise ValueError('请选择当前模式要求的选项数量')
    if action == 'confirm' and content['selection_mode'] != 'confirm':
        raise ValueError('此卡片需要选择具体选项')
    if action == 'custom' and (not content['allow_custom'] or not (text or assets)):
        raise ValueError('此卡片不接受空白或自定义回复')
    attachments = []
    if assets:
        if not content['allow_upload']:
            raise ValueError('此卡片不接受附件')
        marks = ','.join(['%s'] * len(assets))
        cur.execute('SELECT id,name,media_type FROM assets WHERE conversation_id=%s AND is_deleted=0 AND id IN (' + marks + ') LIMIT 8',
                    (cid, *assets))
        attachments = cur.fetchall()
        if {item['id'] for item in attachments} != set(assets):
            raise ValueError('附件不属于当前对话或已删除')
    if content['gate_type'] == 'script_confirm' and action == 'confirm':
        from .script_confirmation import record_confirmation, record_writer_confirmation
        if content.get('script_task_id'):
            record_writer_confirmation(cur, cid, content, gate_id)
        else:
            record_confirmation(cur, cid, content, conversation, gate_id)
    if action == 'refresh':
        if not content['allow_refresh'] or row['refresh_count'] >= MAX_REFRESHES:
            raise ValueError('此卡片不可刷新或已达到刷新上限')
        revision += 1
        state = 'refreshing'
    else:
        state = 'declined' if action == 'decline' else 'answered'
    if any(_closed_original(options[key]) for key in selected):
        raise ValueError('原片直发已关闭，请刷新卡片选择其他改编方式')
    public_options = {item['id']: item for item in _public(row)['options']}
    payload = {'id': gate_id, 'revision': revision, 'action': action, 'gate_type': content['gate_type'],
               'origin_turn_id': row['turn_id'], 'selected': [public_options[key] for key in selected],
               'text': text, 'attachments': attachments}
    if request.get('refresh_prompt'):
        if action != 'custom' or content['gate_type'] != 'script_confirm' or not content.get('script_task_id'):
            raise ValueError('更新提示词只适用于当前编剧稿的修改要求')
        from .script_confirmation import current_writer
        from .scriptwriters import prompt_selection
        original = current_writer(cur,cid,content)
        selected_prompt = prompt_selection(cur,{'id':cid,'owner_id':owner})
        payload.update(script_task_id=original['task_id'],script_revision=original['revision'],
                       script_version=original['artifact_version'],prompt_selection_hash=db.fingerprint(selected_prompt))
    if action == 'edit':
        if content.get('script_task_id'):
            payload.update(script_task_id=content['script_task_id'], script_version=content['script_version'],
                script_revision=content['script_revision'], script_edits=edits)
        else:
            payload.update(run_id=content['run_id'], script_version=content['plan_version'], script_edits=edits)
    if action == 'refresh':
        payload['refresh_spec'] = {key: content[key] for key in ('gate_type', 'title', 'description', 'media_modality',
                                  'selection_mode', 'allow_custom', 'allow_upload', 'allow_refresh', 'options')}
        payload['refresh_spec']['options'] = [{key: value for key, value in item.items() if key != 'media'}
                                              for item in content['options']]
        if content.get('run_id'):
            payload['refresh_spec']['run_id'] = content['run_id']
    from .research_selection import decide as decide_research
    decide_research(cur,cid,content,action,selected,gate_id,revision)
    from .catalog_selection import decide as decide_catalog
    decide_catalog(cur,cid,content,action,selected,gate_id,revision)
    from .design_reviews import decide as decide_design
    decide_design(cur,cid,content,action,selected,gate_id,revision)
    if content.get('question_group'):
        ids = content['member_ids']
        members = _members(cur, cid, ids)
        if gate_id not in ids or len(members) != len(ids):
            raise ValueError('独立问题组缺少原卡，无法继续')
        states = {key: state if key == gate_id else member['state'] for key, member in members.items()}
        payload.update(question_group=content['question_group'], member_states=states,
                       group_complete=all(item in {'answered', 'declined'} for item in states.values()))
    turn_id = db.enqueue(cur, cid, 'interaction:' + request_id, 'interaction', payload)
    response = {'action': action, 'selected_ids': selected, 'text': text, 'attachments': attachments}
    if action == 'edit':
        response['script_edits'] = edits
    if request.get('refresh_prompt'):
        response['refresh_prompt'] = True
    cur.execute('UPDATE interaction_gates SET state=%s,revision=%s,refresh_count=refresh_count+%s,refresh_turn_id=%s,refresh_job_id=NULL,refresh_selection=%s,response=%s '
                'WHERE gate_id=%s AND is_deleted=0', (state, revision, int(action == 'refresh'),
                turn_id if action == 'refresh' else None, db.encode(selected) if action == 'refresh' else None, db.encode(response), gate_id))
    if action != 'refresh':
        release(cur, 'interaction', gate_id)
    result = {'id': gate_id, 'revision': revision, 'status': state, 'turn_id': turn_id, 'response': response}
    cur.execute('INSERT INTO interaction_receipts(conversation_id,gate_id,request_id,request_hash,result) VALUES(%s,%s,%s,%s,%s)',
                (cid, gate_id, request_id, fingerprint, db.encode(result)))
    db.event(cur, cid, 'interaction.updated', {**result, 'action': action, 'selected_ids': selected, 'text': text, 'attachments': attachments})
    return result


def _refreshing(cur, cid, *, tid=None, jid=None):
    """Caller holds the conversation lock. Resolve exactly one refresh owner."""
    if bool(tid) == bool(jid):
        raise ValueError('刷新必须指定唯一原轮次或任务')
    field = 'refresh_turn_id' if tid else 'refresh_job_id'
    cur.execute("SELECT gate_id,revision,content,refresh_job_id,refresh_turn_id,refresh_selection,expires_at<=NOW(6) AS expired "
                "FROM interaction_gates FORCE INDEX(idx_interaction_active) WHERE conversation_id=%s "
                f"AND state='refreshing' AND is_deleted=0 AND {field}=%s LIMIT 2 FOR UPDATE", (cid, tid or jid))
    rows = cur.fetchall()
    if len(rows) > 1:
        raise RuntimeError('Interaction refresh owner is ambiguous')
    return rows[0] if rows else None


def finish_design_input(cur,cid,run_id,turn_id,confirmed):
    """An actual user input closes only its matching current design card."""
    cur.execute('SELECT gate_id,revision,CASE WHEN OCTET_LENGTH(content)<=65536 THEN content END AS content '
        "FROM interaction_gates FORCE INDEX(idx_interaction_active) WHERE conversation_id=%s "
        "AND state='pending' AND is_deleted=0 ORDER BY id LIMIT 5",(cid,))
    rows=cur.fetchall()
    if len(rows)>MAX_ACTIVE:raise RuntimeError('Interaction active-card invariant violated')
    if any(row['content'] is None for row in rows):
        raise RuntimeError('Interaction card exceeds protocol bound')
    rows = [row for row in rows if db.decode(row['content']).get('gate_type') == 'design_review']
    if len(rows) > 1:
        raise RuntimeError('Multiple active design reviews')
    if not rows:return
    row=rows[0];content=db.decode(row['content'])
    if not isinstance(content,dict):raise RuntimeError('Interaction card exceeds protocol bound')
    if content.get('gate_type')!='design_review' or content.get('run_id')!=run_id:return
    versions=content.get('design_versions') or {}
    relevant={key for key in confirmed if key in versions}
    if not relevant:return
    if any(versions[key]!=confirmed[key] for key in relevant):
        _terminal(cur,cid,row,'superseded')
        return
    selected=[item['id'] for item in content['options'] if item['ref_token'][7:] in relevant]
    response={'action':'text_confirm','selected_ids':selected,'text':'','attachments':[],'input_id':turn_id}
    cur.execute('UPDATE interaction_gates SET response=%s WHERE gate_id=%s AND is_deleted=0',
                (db.encode(response),row['gate_id']))
    _terminal(cur,cid,row,'answered',notify=False)
    db.event(cur,cid,'interaction.updated',{'id':row['gate_id'],'revision':row['revision'],'status':'answered',
        'response':response,'action':'text_confirm','selected_ids':selected,'text':'','attachments':[]},turn_id)


def bind_refresh_job(cur, cid, tid, jid):
    """Only the owning input can delegate a refresh to its admitted search job."""
    row = _refreshing(cur, cid, tid=tid)
    if not row or row['refresh_turn_id'] != tid:
        return
    if row['expired']:
        _terminal(cur, cid, row, 'expired')
        raise ValueError('卡片刷新已过期')
    if row['refresh_job_id'] not in {None, jid}:
        raise ValueError('卡片刷新已有搜索任务')
    cur.execute('UPDATE interaction_gates SET refresh_job_id=%s WHERE gate_id=%s AND is_deleted=0', (jid, row['gate_id']))


def refresh_result(cur, cid, jid, outcome):
    """Read the original job fence before enqueue; never trust model lineage."""
    row = _refreshing(cur, cid, jid=jid)
    if not row or row['refresh_job_id'] != jid:
        return None
    if row['expired'] or outcome != 'completed':
        _terminal(cur, cid, row, 'expired' if row['expired'] else 'cancelled' if outcome == 'cancelled' else 'refresh_failed')
        return None
    content = db.decode(row['content'])
    spec = {key: content[key] for key in ('gate_type', 'title', 'description', 'media_modality',
            'selection_mode', 'allow_custom', 'allow_upload', 'allow_refresh')}
    spec['options'] = [{key: value for key, value in item.items() if key != 'media'} for item in content['options']]
    if content.get('run_id'):
        spec['run_id'] = content['run_id']
    return {'id': row['gate_id'], 'revision': row['revision'], 'selected_ids': db.decode(row['refresh_selection']) or [],
            'refresh_spec': spec}


def transfer_refresh(cur, cid, jid, tid, context):
    if not context:
        return
    changed = cur.execute('UPDATE interaction_gates SET refresh_turn_id=%s,refresh_job_id=NULL '
                          "WHERE gate_id=%s AND conversation_id=%s AND revision=%s AND refresh_job_id=%s "
                          "AND state='refreshing' AND is_deleted=0", (tid, context['id'], cid, context['revision'], jid))
    if changed != 1:
        raise RuntimeError('Interaction refresh transfer fence lost')


def finish_refresh_turn(cur, cid, tid, status):
    row = _refreshing(cur, cid, tid=tid)
    if not row or row['refresh_turn_id'] != tid:
        return
    # A committed search owns further progress even if its submitting process
    # exits. Cancelling this turn must not cancel or replay the paid search.
    if row['refresh_job_id']:
        return
    _terminal(cur, cid, row, 'expired' if row['expired'] else 'cancelled' if status == 'cancelled' else 'refresh_failed')


def selection_allows_reference(cur, cid, tid, source_turn, *, ref_id=None, asset_id=None):
    """Verify an immutable user click, never a tool's user_confirmed assertion."""
    if not source_turn or source_turn['source'] != 'interaction':
        return False
    key = source_turn.get('dedupe_key') or ''
    if not re.fullmatch(r'interaction:[a-f0-9]{32}', key):
        return False
    payload = db.decode(source_turn['payload']) or {}
    cur.execute('SELECT gate_id,result FROM interaction_receipts WHERE conversation_id=%s AND request_id=%s '
                'AND is_deleted=0 LIMIT 1', (cid, key.split(':', 1)[1]))
    receipt = cur.fetchone()
    if not receipt:
        return False
    result = db.decode(receipt['result'])
    if result.get('turn_id') != tid or result.get('status') != 'answered' or result.get('revision') != payload.get('revision'):
        return False
    row = _read(cur, cid, receipt['gate_id'])
    if not row or row['state'] != 'answered' or row['revision'] != result['revision']:
        return False
    content = db.decode(row['content'])
    if content['gate_type'] != 'reference_select' or content['media_modality'] != 'video':
        return False
    if payload.get('action') == 'select':
        token = 'asset:' + asset_id if asset_id else 'research_ref:' + ref_id if ref_id else None
        selected = {item['id'] for item in payload.get('selected', [])}
        return bool(token and any(item['id'] in selected and item.get('ref_token') == token for item in content['options']))
    return bool(asset_id and payload.get('action') == 'custom' and
                any(item['id'] == asset_id for item in payload.get('attachments', [])))


def expire_one(state):
    """One indexed expiry per invocation; skip contended conversation locks."""
    if state not in ACTIVE:
        raise ValueError('Invalid interaction expiry state')
    with db.tx() as cur:
        cur.execute('SELECT gate_id,conversation_id FROM interaction_gates FORCE INDEX(idx_interaction_expiry) '
                    'WHERE state=%s AND is_deleted=0 AND expires_at<=NOW(6) ORDER BY expires_at,id LIMIT 1', (state,))
        candidate = cur.fetchone()
        if not candidate:
            return False
        cid = candidate['conversation_id']
        cur.execute('SELECT id,is_deleted FROM conversations WHERE id=%s FOR UPDATE SKIP LOCKED', (cid,))
        conversation = cur.fetchone()
        if not conversation:
            return False
        row = _read(cur, cid, candidate['gate_id'], lock=True)
        if not row or row['state'] not in ACTIVE or not row['expired']:
            return False
        _terminal(cur, cid, row, 'expired', notify=not conversation['is_deleted'])
        return True


def invalidate(cur, cid, *, reason='plan_updated'):
    """Caller already owns the conversation lock."""
    for row in _active(cur, cid):
        _terminal(cur, cid, row, 'invalidated')


def page(cur, cid, *, before=0, limit=20):
    if type(limit) is not int or not 1 <= limit <= 20 or type(before) is not int or before < 0:
        raise ValueError('卡片分页参数无效')
    cur.execute('SELECT *,UNIX_TIMESTAMP(expires_at)*1000 AS expires_ms FROM interaction_gates FORCE INDEX(idx_interaction_page) '
                'WHERE conversation_id=%s AND is_deleted=0' + (' AND id<%s' if before else '') +
                ' ORDER BY id DESC LIMIT %s', (cid, before, limit + 1) if before else (cid, limit + 1))
    rows = cur.fetchall()
    return {'items': [_public(row) for row in rows[:limit]], 'next_cursor': rows[limit - 1]['id'] if len(rows) > limit else None}

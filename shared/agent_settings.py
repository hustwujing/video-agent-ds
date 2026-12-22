"""SQL-authoritative settings with owner isolation, revision CAS and exact write receipts."""
import re

from . import agent_policy as policy, db, direct_channel
from .runtime_config import value


def _account(cur, owner_id):
    policy.identifier(owner_id)
    cur.execute('SELECT id FROM accounts WHERE id=%s AND is_deleted=0 FOR UPDATE', (owner_id,))
    if not cur.fetchone():
        raise policy.rejected('agent_settings_forbidden', '账号已不可用')


def parent(cur, owner_id, cid, *, lock=False):
    policy.identifier(cid)
    cur.execute('SELECT id,owner_id FROM conversations WHERE id=%s AND owner_id=%s '
                'AND is_deleted=0' + (' FOR UPDATE' if lock else ''), (cid, owner_id))
    row = cur.fetchone()
    if not row:
        raise policy.rejected('agent_settings_conversation_missing', '当前账号没有该对话')
    return row


def _request(request_id, data):
    if not isinstance(request_id, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,80}', request_id):
        raise policy.rejected('agent_settings_request_invalid', '请提供准确的设置请求标识')
    return db.fingerprint(data)


def _prior(cur, owner_id, request_id, request_hash):
    cur.execute('SELECT request_hash,result FROM agent_settings_receipts '
                'WHERE owner_id=%s AND request_id=%s', (owner_id, request_id))
    row = cur.fetchone()
    if not row:
        return None
    if row['request_hash'] != request_hash:
        raise policy.rejected('agent_settings_request_conflict', '同一请求标识不能用于不同设置内容')
    return db.decode(row['result'])


def _receipt(cur, owner_id, cid, request_id, request_hash, result):
    cur.execute('INSERT INTO agent_settings_receipts(owner_id,conversation_id,request_id,request_hash,result) '
                'VALUES(%s,%s,%s,%s,%s)', (owner_id, cid, request_id, request_hash, db.encode(result)))
    return result


def _revision(revision):
    if type(revision) is not int or not 0 <= revision < 2147483647:
        raise policy.rejected('agent_settings_revision_invalid', '设置版本无效，请重新读取')
    return revision


def _name(name):
    if not isinstance(name, str) or not name.strip() or len(name) > 80:
        raise policy.rejected('agent_profile_name_invalid', '提示词名称须为1至80个字符')
    return name.strip()


def _body_ref(ref):
    """Host-created immutable reference only; API accepts text, never this structure."""
    if (not isinstance(ref, dict) or not {'size', 'sha256'} <= ref.keys()
            or ref.keys() - {'size', 'sha256', 'storage', 'prefix'}
            or type(ref['size']) is not int or not 0 < ref['size'] <= value('AGENT_PROFILE_BYTES')
            or not isinstance(ref['sha256'], str) or not re.fullmatch(r'[0-9a-f]{64}', ref['sha256'])
            or any(not isinstance(ref[k], str) or len(ref[k]) > 512 for k in ('storage', 'prefix') if k in ref)):
        raise policy.rejected('agent_profile_object_invalid', '提示词原正文引用无效')
    return dict(ref)


def read_policy(cur, role, *, lock=False):
    role = policy.role_name(role)
    cur.execute('SELECT revision,default_model,allowed_models,profile_name,prompt_ref '
                'FROM agent_model_policies WHERE role=%s AND is_deleted=0'
                + (' FOR UPDATE' if lock else ''), (role,))
    return _decode_policy(role, cur.fetchone())


def _decode_policy(role, row):
    if not row:
        raise policy.rejected('agent_policy_missing', '模型设置尚未完成初始化')
    if row['revision'] == 0:
        model, allowed = policy.registered_models(role)
        row.update(default_model=model, allowed_models=allowed)
    else:
        row['allowed_models'] = db.decode(row['allowed_models'])
    row['prompt_ref'] = db.decode(row['prompt_ref'])
    return row


def read_profile(cur, owner_id, role, reference, *, archived=False):
    reference = policy.profile_reference(reference)
    if reference is None:
        return None
    if 'builtin' in reference:
        # Release constants, no SQL or file I/O and no personal quota row.
        policy.builtin_profile(role, reference)
        return None
    cur.execute('SELECT profile_id,version,role,name,body_ref FROM agent_prompt_profiles '
                'WHERE profile_id=%s AND version=%s AND owner_id=%s'
                + ('' if archived else ' AND is_deleted=0'),
                (reference['profile_id'], reference['version'], owner_id))
    row = cur.fetchone()
    if not row or row['role'] != role:
        raise policy.rejected('agent_profile_not_found', '当前账号没有该角色的提示词版本')
    row['body_ref'] = db.decode(row['body_ref'])
    return row


def decode_selection(role, row):
    # The profile column is a role-specific reference. Media never reads
    # prompt profiles and prompt roles cannot select a media provider.
    selected = dict(row, profile=db.decode(row.get('profile')))
    ref = selected['profile']
    if role in ('image', 'video') and ref is not None:
        if type(ref) is not dict or set(ref) != {'provider'}:
            raise policy.rejected('agent_provider_invalid', '会话供应商设置无效，请重新选择')
        selected['provider'] = policy.provider_name(role, row.get('model'), ref['provider'])
        selected['profile'] = None
    return selected


def resolve(cur, conversation, role, *, check_policy=None):
    """Caller holds an authorized parent snapshot; fixed single-role indexed reads."""
    role = policy.role_name(role)
    current = read_policy(cur, role)
    if check_policy is not None:
        check_policy(current)
    cur.execute('SELECT revision,model,profile FROM conversation_agent_settings '
                'WHERE conversation_id=%s AND role=%s AND owner_id=%s AND is_deleted=0',
                (conversation['id'], role, conversation['owner_id']))
    selected = decode_selection(role, cur.fetchone() or {})
    profile = None
    if value('USER_PROMPT_PROFILES_ENABLED') and selected.get('profile'):
        profile = read_profile(cur, conversation['owner_id'], role, selected['profile'])
    return policy.effective(role, current, selected, profile)


def writer_settings(cur, conversation):
    """Freeze all three roles under the same authorized conversation lock."""
    roles = ('script_writer', 'image', 'video')
    cur.execute('SELECT role,revision,default_model,allowed_models,profile_name,prompt_ref '
                'FROM agent_model_policies WHERE role IN (%s,%s,%s) AND is_deleted=0', roles)
    policies = {r.pop('role'):r for r in cur.fetchall()}
    cur.execute('SELECT role,revision,model,profile FROM conversation_agent_settings '
                'WHERE conversation_id=%s AND owner_id=%s AND role IN (%s,%s,%s) AND is_deleted=0',
                (conversation['id'],conversation['owner_id'],*roles))
    selections = {r.pop('role'):r for r in cur.fetchall()}
    result = {}
    for role in roles:
        selected = decode_selection(role, selections.get(role, {}))
        profile = None
        if value('USER_PROMPT_PROFILES_ENABLED') and selected['profile']:
            profile = read_profile(cur, conversation['owner_id'], role, selected['profile'])
        result[role] = policy.effective(role, _decode_policy(role, policies.get(role)), selected, profile)
    return result


def save_selection(owner_id, cid, role, *, model, profile, expected_revision, request_id, provider=None):
    role = policy.role_name(role)
    model = policy.model_name(model) if model is not None else None
    profile = policy.profile_reference(profile)
    expected_revision = _revision(expected_revision)
    if role in ('image', 'video') and profile is not None:
        raise policy.rejected('agent_profile_role_invalid', '生成模型不接受提示词偏好')
    reference = profile if provider is None else {'provider': policy.provider_name(role, model, provider)}
    digest = _request(request_id, ['conversation', cid, role, model, reference, expected_revision])
    with db.tx() as cur:
        conversation = parent(cur, owner_id, cid, lock=True)
        _account(cur, owner_id)
        original = _prior(cur, owner_id, request_id, digest)
        if original is not None:
            return original
        if model is not None and not value('CONVERSATION_MODEL_OVERRIDES_ENABLED'):
            raise policy.rejected('agent_model_overrides_disabled', '当前未开放会话模型选择')
        if profile is not None and not value('USER_PROMPT_PROFILES_ENABLED'):
            raise policy.rejected('agent_profiles_disabled', '当前未开放个人提示词选择')
        current = read_policy(cur, role)
        exact_profile = read_profile(cur, owner_id, role, profile)
        snapshot = policy.effective(role, current,
            {'revision': expected_revision + 1, 'model': model, 'profile': profile, 'provider': provider}, exact_profile)
        offers = direct_channel.current()
        if provider is not None and offers is None:
            raise policy.rejected('agent_provider_invalid', '当前供应商目录不可用')
        if offers is not None and role in ('image', 'video'):
            # This also checks the actual default on reset. A committed receipt above stays replayable.
            offers.resolve(role, snapshot['model'], provider)
        cur.execute('SELECT revision FROM conversation_agent_settings '
                    'WHERE conversation_id=%s AND role=%s AND is_deleted=0 FOR UPDATE', (cid, role))
        row = cur.fetchone()
        if (row['revision'] if row else 0) != expected_revision:
            raise policy.rejected('agent_settings_revision_conflict', '会话设置已更新，请重新读取')
        if row:
            cur.execute('UPDATE conversation_agent_settings SET revision=%s,model=%s,profile=%s '
                        'WHERE conversation_id=%s AND role=%s AND revision=%s AND is_deleted=0',
                        (expected_revision + 1, model, db.encode(reference) if reference else None,
                         cid, role, expected_revision))
        else:
            cur.execute('INSERT INTO conversation_agent_settings(conversation_id,owner_id,role,revision,model,profile) '
                        'VALUES(%s,%s,%s,1,%s,%s)',
                        (conversation['id'], owner_id, role, model, db.encode(reference) if reference else None))
        return _receipt(cur, owner_id, cid, request_id, digest, snapshot)


def save_policy(owner_id, role, *, default_model, allowed_models, profile_name,
                prompt_ref, expected_revision, request_id, prepare_only=False):
    policy.require_admin(owner_id)
    role = policy.role_name(role)
    allowed = policy.checked_models(role, default_model, allowed_models)
    name = _name(profile_name)
    if prompt_ref is not None and role not in policy.PROMPT_ROLES:
        raise policy.rejected('agent_profile_role_invalid', '该角色不支持提示词 Profile')
    prompt_ref = _body_ref(prompt_ref) if prompt_ref is not None else None
    expected_revision = _revision(expected_revision)
    prompt_identity = {key: prompt_ref[key] for key in ('size', 'sha256')} if prompt_ref else None
    digest = _request(request_id, ['global', role, default_model, allowed, name, prompt_identity, expected_revision])
    with db.tx() as cur:
        _account(cur, owner_id)
        original = _prior(cur, owner_id, request_id, digest)
        if original is not None:
            return original
        current = read_policy(cur, role, lock=True)
        if current['revision'] != expected_revision:
            raise policy.rejected('agent_settings_revision_conflict', '全局设置已更新，请重新读取')
        if prepare_only:
            return None
        cur.execute('UPDATE agent_model_policies SET revision=%s,default_model=%s,allowed_models=%s,'
                    'profile_name=%s,prompt_ref=%s,updated_by=%s WHERE role=%s AND revision=%s AND is_deleted=0',
                    (expected_revision + 1, default_model, db.encode(allowed), name,
                     db.encode(prompt_ref) if prompt_ref else None, owner_id, role, expected_revision))
        result = {'role': role, 'revision': expected_revision + 1, 'default_model': default_model,
                  'allowed_models': allowed, 'profile_name': name, 'prompt_ref': prompt_ref}
        return _receipt(cur, owner_id, None, request_id, digest, result)


def save_profile(owner_id, role, *, name, body_ref, profile_id=None, expected_version=0,
                 request_id, prepare_only=False):
    """Preflight before object I/O; final call rechecks all authority and CAS.

    prepare_only never reserves or publishes a version. It returns an existing
    receipt, or None when an upload may proceed under the API transfer budget.
    """
    role = policy.role_name(role)
    if role not in policy.PROMPT_ROLES:
        raise policy.rejected('agent_profile_role_invalid', '该角色不支持提示词 Profile')
    name, body_ref = _name(name), _body_ref(body_ref)
    expected_version = _revision(expected_version)
    if profile_id is not None:
        policy.identifier(profile_id)
    elif expected_version != 0:
        raise policy.rejected('agent_profile_version_invalid', '创建提示词不能指定已有版本')
    body_identity = {key: body_ref[key] for key in ('size', 'sha256')}
    digest = _request(request_id, ['profile', role, name, body_identity, profile_id, expected_version])
    with db.tx() as cur:
        _account(cur, owner_id)
        original = _prior(cur, owner_id, request_id, digest)
        if original is not None:
            return original
        if not value('USER_PROMPT_PROFILES_ENABLED'):
            raise policy.rejected('agent_profiles_disabled', '当前未开放个人提示词修改')
        if profile_id:
            cur.execute('SELECT version,role,is_deleted FROM agent_prompt_profiles FORCE INDEX(idx_agent_profile_latest) '
                        'WHERE owner_id=%s AND profile_id=%s ORDER BY version DESC,id DESC LIMIT 1',
                        (owner_id, profile_id))
            previous = cur.fetchone()
            if (not previous or previous['is_deleted'] or previous['role'] != role
                    or previous['version'] != expected_version):
                raise policy.rejected('agent_profile_version_conflict', '提示词不存在或版本已变化，请重新读取')
        elif not prepare_only:
            profile_id = db.ident()
        limit = value('AGENT_PROFILE_VERSION_LIMIT')
        cur.execute('SELECT id FROM agent_prompt_profiles FORCE INDEX(idx_agent_profile_quota) '
                    'WHERE owner_id=%s ORDER BY id LIMIT %s', (owner_id, limit))
        if len(cur.fetchall()) >= limit:
            raise policy.rejected('agent_profile_version_limit', '个人提示词保留版本已达上限')
        if prepare_only:
            return None
        version = expected_version + 1
        cur.execute('INSERT INTO agent_prompt_profiles(profile_id,version,owner_id,role,name,body_ref) '
                    'VALUES(%s,%s,%s,%s,%s,%s)', (profile_id, version, owner_id, role, name, db.encode(body_ref)))
        result = {'profile_id': profile_id, 'version': version, 'role': role, 'name': name, 'body_ref': body_ref}
        return _receipt(cur, owner_id, None, request_id, digest, result)


def archive_profile(owner_id, profile_id, *, expected_version, request_id):
    """Hide bounded retained versions; original task references remain recoverable."""
    policy.identifier(profile_id)
    expected_version = _revision(expected_version)
    digest = _request(request_id, ['archive_profile', profile_id, expected_version])
    with db.tx() as cur:
        _account(cur, owner_id)
        original = _prior(cur, owner_id, request_id, digest)
        if original is not None:
            return original
        cur.execute('SELECT version,is_deleted FROM agent_prompt_profiles '
                    'FORCE INDEX(idx_agent_profile_latest) WHERE owner_id=%s AND profile_id=%s '
                    'ORDER BY version DESC,id DESC LIMIT 1', (owner_id, profile_id))
        latest = cur.fetchone()
        if not latest or latest['is_deleted'] or latest['version'] != expected_version:
            raise policy.rejected('agent_profile_version_conflict', '提示词不存在或版本已变化，请重新读取')
        # Configuration may have been reduced since creation. Use the protocol hard
        # ceiling, rather than truncating an existing profile to the new quota.
        cur.execute('SELECT id FROM agent_prompt_profiles FORCE INDEX(idx_agent_profile_latest) '
                    'WHERE owner_id=%s AND profile_id=%s ORDER BY version,id LIMIT 1025',
                    (owner_id, profile_id))
        ids = [row['id'] for row in cur.fetchall()]
        if len(ids) > 1024:
            raise policy.rejected('agent_profile_history_invalid', '提示词历史超过协议上限，需要维护核查')
        placeholders = ','.join(['%s'] * len(ids))
        cur.execute('UPDATE agent_prompt_profiles FORCE INDEX(PRIMARY) SET is_deleted=1 '
                    'WHERE id BETWEEN %s AND %s AND id IN (' + placeholders + ') AND owner_id=%s',
                    (min(ids), max(ids), *ids, owner_id))
        result = {'profile_id': profile_id, 'version': expected_version, 'archived': True}
        return _receipt(cur, owner_id, None, request_id, digest, result)


def list_profiles(cur, owner_id, *, after=0, limit=32):
    policy.identifier(owner_id)
    if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= value('AGENT_SETTINGS_PAGE_LIMIT'):
        raise policy.rejected('agent_settings_cursor_invalid', '列表游标或页大小无效')
    cur.execute('SELECT id,profile_id,version,role,name,body_ref FROM agent_prompt_profiles '
                'FORCE INDEX(idx_agent_profile_owner) WHERE owner_id=%s AND is_deleted=0 AND id>%s '
                'ORDER BY id LIMIT %s', (owner_id, after, limit + 1))
    rows = cur.fetchall()
    more = len(rows) > limit
    page = list(rows[:limit])
    for row in page:
        row['body_ref'] = db.decode(row['body_ref'])
    return {'items': page, 'page_size': limit, 'has_more': more,
            'next_cursor': page[-1]['id'] if more else None}


def read_receipt(cur, owner_id, request_id):
    _request(request_id, None)
    policy.identifier(owner_id)
    cur.execute('SELECT conversation_id,result FROM agent_settings_receipts '
                'WHERE owner_id=%s AND request_id=%s', (owner_id, request_id))
    row = cur.fetchone()
    if not row:
        raise policy.rejected('agent_settings_receipt_missing', '没有找到该账号的原设置回执')
    if row['conversation_id']:
        parent(cur, owner_id, row['conversation_id'])
    return db.decode(row['result'])

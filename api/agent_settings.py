"""Authenticated settings metadata; bounded prompt I/O stays outside SQL transactions."""
from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .auth import owner
from shared import agent_policy as policy, agent_profile_storage, agent_settings as settings, db, direct_channel, media_catalog
from shared.errors import Failure, OperationError
from shared.runtime_config import value


router = APIRouter(prefix='/api')
Role = Literal['script_writer', 'storyboard', 'video_analysis', 'image', 'video']
PromptRole = Literal['script_writer', 'storyboard', 'video_analysis']


class Write(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    request_id: str = Field(pattern=r'^[A-Za-z0-9_-]{8,80}$')


class ProfileReference(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    profile_id: str = Field(pattern=r'^[a-f0-9]{32}$')
    version: int = Field(ge=1, le=2147483647)


class BuiltinReference(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    builtin: str = Field(pattern=r'^[a-z][a-z0-9_]{0,79}$')
    sha256: str = Field(pattern=r'^[a-f0-9]{64}$')


class Selection(Write):
    expected_revision: int = Field(ge=0, lt=2147483647)
    model: str | None = Field(default=None, max_length=120)
    provider: str | None = Field(default=None, min_length=1, max_length=48)
    profile: ProfileReference | BuiltinReference | None = None


class PromptWrite(Write):
    role: PromptRole
    name: str = Field(min_length=1, max_length=80)
    text: str = Field(min_length=1, max_length=262144)
    profile_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{32}$')
    expected_version: int = Field(default=0, ge=0, lt=2147483647)


class PolicyWrite(Write):
    expected_revision: int = Field(ge=0, lt=2147483647)
    default_model: str = Field(min_length=1, max_length=120)
    allowed_models: list[str] = Field(min_length=1, max_length=64)
    profile_name: str = Field(default='default', min_length=1, max_length=80)
    text: str | None = Field(default=None, min_length=1, max_length=262144)


class Archive(Write):
    expected_version: int = Field(ge=1, lt=2147483647)


@contextmanager
def errors():
    try:
        yield
    except OperationError as exc:
        code = exc.failure.code
        if code == 'agent_settings_forbidden':
            status = 403
        elif code in {'agent_settings_conversation_missing', 'agent_profile_not_found', 'agent_settings_receipt_missing'}:
            status = 404
        elif code.endswith('_conflict'):
            status = 409
        elif exc.failure.phase == 'agent_profile' or code.startswith('storage_'):
            # Transfer diagnostics belong to bounded server logs, not the UI.
            raise HTTPException(503, Failure('agent_profile_transfer_failed', '提示词文件暂时无法读取或保存',
                'agent_settings', '保留原请求标识，先查询回执后重试', True),
                headers={'Retry-After': str(value('QUEUE_RETRY_SECONDS'))}) from None
        else:
            status = 422
        raise HTTPException(status, exc.failure) from None


def public(record):
    """Object locators stay server-side; the browser gets digest/size metadata."""
    result = dict(record)
    for field in ('body_ref', 'prompt_ref'):
        ref = result.pop(field, None)
        if ref:
            result['prompt'] = {key: ref[key] for key in ('size', 'sha256')}
    return result


@router.get('/agent-settings/policies/{role}')
def read_policy(role: Role, uid: str = Depends(owner)):
    with errors(), db.tx() as cur:
        row = settings.read_policy(cur, role)
    return {**public(row), 'role': role, 'can_manage': uid in policy.admin_ids(),
            'model_overrides_enabled': bool(value('CONVERSATION_MODEL_OVERRIDES_ENABLED')),
            'profiles_enabled': bool(value('USER_PROMPT_PROFILES_ENABLED'))}


@router.get('/agent-settings/policies/{role}/prompt')
def read_policy_prompt(role: PromptRole, uid: str = Depends(owner)):
    with errors():
        policy.require_admin(uid)
        with db.tx() as cur:
            row = settings.read_policy(cur, role)
        text = agent_profile_storage.transfer(ref=row['prompt_ref']) if row['prompt_ref'] else None
        return {'role': role, 'revision': row['revision'], 'text': text}


@router.put('/agent-settings/policies/{role}')
def write_policy(role: Role, body: PolicyWrite, uid: str = Depends(owner)):
    with errors():
        policy.require_admin(uid)
        params = body.model_dump(exclude={'text'})
        ref = policy.prompt_identity(body.text) if body.text is not None else None
        original = settings.save_policy(uid, role, **params, prompt_ref=ref, prepare_only=True)
        if original is not None:
            return public(original)
        ref = agent_profile_storage.transfer(text=body.text) if body.text is not None else None
        return public(settings.save_policy(uid, role, **params, prompt_ref=ref))


@router.get('/conversations/{cid}/agent-settings/{role}')
def read_selection(cid: str, role: Role, uid: str = Depends(owner)):
    with errors(), db.tx() as cur:
        settings.parent(cur, uid, cid)
        current = settings.read_policy(cur, role)
        cur.execute('SELECT revision,model,profile FROM conversation_agent_settings '
            'WHERE conversation_id=%s AND role=%s AND owner_id=%s AND is_deleted=0', (cid, role, uid))
        selected = cur.fetchone() or {'revision': 0, 'model': None, 'profile': None}
        selected = settings.decode_selection(role, selected)
    # Keep obsolete selections visible for reset. Never rewrite global policy
    # with just the currently sellable subset when an administrator edits it.
    can_manage = uid in policy.admin_ids()
    if role in ('image', 'video') and (offers := direct_channel.current()) is not None:
        models = policy.checked_models(role, current['default_model'], current['allowed_models'])
        direct = media_catalog.available(role, models)
        if can_manage:
            current['managed_models'] = models
        current['provider_options'] = {m: list(peers) for m in models if (peers := offers.providers(role, m))}
        current['allowed_models'] = list(current['provider_options'])
        current['providers'] = {k: v.route.provider for k, v in direct.items()}
    return {'role': role, 'owner_id': uid, 'selection': selected, 'policy': public(current),
            'builtin_profiles': policy.agent_builtin_profiles.entries(role),
            'can_manage': can_manage,
            'limits': {'profile_bytes': value('AGENT_PROFILE_BYTES'),
                       'profile_page_size': value('AGENT_SETTINGS_PAGE_LIMIT')},
            'model_overrides_enabled': bool(value('CONVERSATION_MODEL_OVERRIDES_ENABLED')),
            'profiles_enabled': bool(value('USER_PROMPT_PROFILES_ENABLED'))}


@router.get('/agent-settings/builtins/{role}/{name}')
def read_builtin(role: PromptRole, name: str, sha256: str, uid: str = Depends(owner)):
    with errors():
        reference = policy.profile_reference({'builtin': name, 'sha256': sha256})
        item = policy.builtin_profile(role, reference)
    return {'role': role, 'reference': reference, 'name': item['label'], 'text': item['text']}


@router.put('/conversations/{cid}/agent-settings/{role}')
def write_selection(cid: str, role: Role, body: Selection, uid: str = Depends(owner)):
    with errors():
        return public(settings.save_selection(uid, cid, role, **body.model_dump()))


@router.get('/agent-settings/profiles')
def profiles(after: int = 0, limit: int = 32, uid: str = Depends(owner)):
    with errors(), db.tx() as cur:
        result = settings.list_profiles(cur, uid, after=after, limit=limit)
    result['items'] = [public(row) for row in result['items']]
    return result


@router.post('/agent-settings/profiles')
def write_profile(body: PromptWrite, uid: str = Depends(owner)):
    with errors():
        params = body.model_dump(exclude={'text', 'role'})
        ref = policy.prompt_identity(body.text)
        original = settings.save_profile(uid, body.role, **params, body_ref=ref, prepare_only=True)
        if original is not None:
            return public(original)
        ref = agent_profile_storage.transfer(text=body.text)
        return public(settings.save_profile(uid, body.role, **params, body_ref=ref))


@router.get('/agent-settings/profiles/{profile_id}/versions/{version}')
def read_profile(profile_id: str, version: int, role: PromptRole, uid: str = Depends(owner)):
    with errors():
        with db.tx() as cur:
            row = settings.read_profile(cur, uid, role, {'profile_id': profile_id, 'version': version})
        text = agent_profile_storage.transfer(ref=row['body_ref'])
        return {**public(row), 'text': text}


@router.post('/agent-settings/profiles/{profile_id}/archive')
def archive_profile(profile_id: str, body: Archive, uid: str = Depends(owner)):
    with errors():
        return settings.archive_profile(uid, profile_id, **body.model_dump())


@router.get('/agent-settings/receipts/{request_id}')
def read_receipt(request_id: str, uid: str = Depends(owner)):
    with errors(), db.tx() as cur:
        return public(settings.read_receipt(cur, uid, request_id))

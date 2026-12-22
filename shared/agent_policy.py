"""Bounded agent policy validation; no network, persistence or user-supplied routes."""
from copy import deepcopy
import hashlib
import json
import os
import re

from .errors import Failure, OperationError
from .runtime_config import value
from . import agent_builtin_profiles


ROLES = ('script_writer', 'storyboard', 'video_analysis', 'image', 'video')
PROMPT_ROLES = frozenset(('script_writer', 'storyboard', 'video_analysis'))
PROVIDER_PATTERN = re.compile(r'[a-z][a-z0-9_-]{0,47}')
MODEL_PATTERN = re.compile(r'[A-Za-z0-9_.:/-]{1,120}')
ID_PATTERN = re.compile(r'[0-9a-f]{32}')
DEFAULT_MODELS = {
    'script_writer': 'hy4-flash',
    'storyboard': 'hy4-flash',
    'video_analysis': 'qwen3.8-flash',
    'image': 'seedream-5.0-pro',
    'video': 'paiwo-v7',
}


def rejected(code, message):
    return OperationError(Failure(code, message, 'agent_settings',
        '请读取当前设置后修改；原任务继续使用已保存的版本', False, 'none'))


def role_name(role):
    if not isinstance(role, str) or role not in ROLES:
        raise rejected('agent_role_invalid', '不支持该模型角色')
    return role


def model_name(model):
    if not isinstance(model, str) or not MODEL_PATTERN.fullmatch(model):
        raise rejected('agent_model_invalid', '模型名称格式无效')
    return model


def provider_name(role, model, provider):
    if (role not in ('image', 'video') or not model or type(provider) is not str
            or not PROVIDER_PATTERN.fullmatch(provider)):
        raise rejected('agent_provider_invalid', '请同时选择可用的生成模型和供应商')
    return provider


def identifier(ident):
    if not isinstance(ident, str) or not ID_PATTERN.fullmatch(ident):
        raise rejected('agent_settings_identity_invalid', '设置或版本标识无效')
    return ident


def admin_ids():
    """An empty explicit set grants no global mutation rights to application users."""
    raw = os.getenv('XIAOBAI_MODEL_SETTINGS_ADMIN_IDS', '')
    limit = value('AGENT_SETTINGS_ADMIN_LIMIT')
    if len(raw) > limit * 33:
        raise ValueError('XIAOBAI_MODEL_SETTINGS_ADMIN_IDS exceeds its bound')
    ids = raw.split(',') if raw else []
    if len(ids) > limit or any(not ID_PATTERN.fullmatch(item.strip()) for item in ids):
        raise ValueError('Invalid XIAOBAI_MODEL_SETTINGS_ADMIN_IDS')
    return frozenset(item.strip() for item in ids)


def require_admin(owner_id):
    if owner_id not in admin_ids():
        raise rejected('agent_settings_forbidden', '只有全局设置管理员可以执行该操作')


def registered_models(role):
    """Trusted deployment registration, populated only after provider capability checks.

    This is an operator allowlist, not a claim of live provider availability.
    Application users and model tool arguments cannot register routes or models.
    """
    role = role_name(role)
    prefix = 'XIAOBAI_' + role.upper()
    fallback = DEFAULT_MODELS[role]
    if role == 'video_analysis':
        fallback = os.getenv('XIAOBAI_VIDEO_REVIEW_MODEL', os.getenv('XIAOBAI_VISION_MODEL', fallback))
    default = model_name(os.getenv(prefix + '_MODEL', fallback))
    raw = os.getenv(prefix + '_ALLOWED_MODELS', default)
    limit = value('AGENT_ALLOWED_MODEL_LIMIT')
    if len(raw) > limit * 121:
        raise ValueError(prefix + '_ALLOWED_MODELS exceeds its bound')
    models = [model_name(item.strip()) for item in raw.split(',')]
    if len(models) > limit or len(set(models)) != len(models) or default not in models:
        raise ValueError(prefix + '_ALLOWED_MODELS must uniquely include its default')
    if role in {'image', 'video'}:
        from .generation_profiles import IMAGE, VIDEO
        profiles = IMAGE if role == 'image' else VIDEO
        if not set(models) <= profiles.keys():
            raise ValueError(prefix + '_ALLOWED_MODELS contains models without an implemented adapter')
    return default, models


def checked_models(role, default, allowed):
    _, registered = registered_models(role)
    if (not isinstance(allowed, list) or not 1 <= len(allowed) <= value('AGENT_ALLOWED_MODEL_LIMIT')
            or any(not isinstance(model, str) for model in allowed)):
        raise rejected('agent_model_policy_invalid', '允许模型清单为空或超过上限')
    if len(set(allowed)) != len(allowed) or not set(allowed) <= set(registered):
        raise rejected('agent_model_unregistered', '模型必须先由运维登记并核验能力')
    if model_name(default) not in allowed:
        raise rejected('agent_default_model_invalid', '默认模型必须属于允许清单')
    return list(allowed)


def prompt_bytes(text):
    if not isinstance(text, str) or not text.strip() or '\x00' in text:
        raise rejected('agent_profile_invalid', '提示词正文不能为空或包含空字符')
    data = text.encode('utf-8')
    if len(data) > value('AGENT_PROFILE_BYTES'):
        raise rejected('agent_profile_limit', '提示词正文超过字节上限')
    return data


def prompt_identity(text):
    data = prompt_bytes(text)
    return {'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}


def profile_reference(profile):
    if profile is None:
        return None
    if isinstance(profile, dict) and set(profile) == {'builtin', 'sha256'}:
        if (not isinstance(profile['builtin'], str)
                or not re.fullmatch(r'[a-z][a-z0-9_]{0,79}', profile['builtin'])
                or not isinstance(profile['sha256'], str)
                or not re.fullmatch(r'[0-9a-f]{64}', profile['sha256'])):
            raise rejected('agent_profile_reference_invalid', '请选择准确的内置创作偏好版本')
        # Validate shape before idempotent receipt lookup; current release
        # membership is checked only when accepting a new selection/task.
        return dict(profile)
    if (not isinstance(profile, dict) or set(profile) != {'profile_id', 'version'}
            or type(profile['version']) is not int or profile['version'] < 1):
        raise rejected('agent_profile_reference_invalid', '请选择准确的提示词版本')
    return {'profile_id': identifier(profile['profile_id']), 'version': profile['version']}


def builtin_profile(role, reference):
    try:
        return agent_builtin_profiles.read(role, reference)
    except ValueError as exc:
        raise rejected('agent_builtin_profile_invalid', str(exc)) from exc


def effective(role, policy, selection=None, profile=None):
    """Resolve only new task inputs. Recovery must use its frozen snapshot instead.

    The SQL caller verifies owner/conversation and the exact immutable profile row.
    All returned nested values are detached from the mutable caller's records.
    """
    role = role_name(role)
    default, registered = registered_models(role)
    policy = policy or {'revision': 0, 'default_model': default, 'allowed_models': registered,
                        'prompt_ref': None, 'profile_name': 'default'}
    allowed = checked_models(role, policy['default_model'], policy['allowed_models'])
    model = policy['default_model']
    prompt_ref = policy.get('prompt_ref')
    profile_name = policy.get('profile_name') or 'default'
    chosen_profile = None
    selection = selection or {}
    if value('CONVERSATION_MODEL_OVERRIDES_ENABLED') and selection.get('model'):
        model = model_name(selection['model'])
    if model not in allowed:
        raise rejected('agent_model_disallowed', '所选模型已不在允许清单中，请重新选择')
    if value('USER_PROMPT_PROFILES_ENABLED') and selection.get('profile'):
        chosen_profile = profile_reference(selection['profile'])
        if 'builtin' in chosen_profile:
            builtin = builtin_profile(role, chosen_profile)
            prompt_ref, profile_name = None, builtin['name']
        elif (role not in PROMPT_ROLES or not profile
                or profile['profile_id'] != chosen_profile['profile_id']
                or profile['version'] != chosen_profile['version'] or profile['role'] != role):
            raise rejected('agent_profile_not_found', '当前账号没有该角色的提示词版本')
        else:
            prompt_ref, profile_name = profile['body_ref'], profile['name']
    snapshot = deepcopy({'role': role, 'model': model, 'policy_revision': policy['revision'],
                         'selection_revision': selection.get('revision', 0),
                         'profile': chosen_profile, 'profile_name': profile_name,
                         'prompt_ref': prompt_ref})
    if value('CONVERSATION_MODEL_OVERRIDES_ENABLED') and selection.get('provider') is not None:
        snapshot['provider'] = provider_name(role, selection.get('model'), selection['provider'])
    raw = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    snapshot['settings_hash'] = hashlib.sha256(raw.encode()).hexdigest()
    return snapshot


def validate_environment():
    admin_ids()
    for role in ROLES:
        registered_models(role)

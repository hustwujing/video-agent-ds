"""Frozen generation choices; no provider submission or alternate task ledger."""
from copy import deepcopy
import hashlib
import json
import re

from . import agent_policy, agent_settings, db, direct_channel
from .generation_profiles import IMAGE, VIDEO
from .errors import OperationError


IMAGE_SETTINGS_VERSION = 1


def needs_image_settings(state):
    """Host protocol check only; the existing CLI owns image compilation."""
    from .runtime_config import value
    designs = state.get('design_image_stage') or []
    if len(designs) > value('GENERATION_SCOPE_TARGET_LIMIT'):
        raise ValueError('设计图数量超过本次计划上限')
    return any(item.get('image_settings_version') != IMAGE_SETTINGS_VERSION
               for item in designs if item.get('enabled', True) and item.get('status') != 'completed'
               and not item.get('active_task_id'))


def validate(settings):
    if not isinstance(settings, dict) or set(settings) != {'image', 'video'}:
        raise ValueError('生成设置缺少准确图片/视频快照')
    if len(db.encode(settings).encode()) > 8192:
        raise ValueError('生成设置超过字节上限')
    for role, snapshot in settings.items():
        validate_role(role, snapshot)
    return deepcopy(settings)


def validate_role(role, snapshot):
    fields = {'role', 'model', 'policy_revision', 'selection_revision', 'profile',
              'profile_name', 'prompt_ref', 'settings_hash'}
    if type(snapshot) is dict and 'provider' in snapshot:
        agent_policy.provider_name(role, snapshot.get('model'), snapshot['provider'])
        fields.add('provider')
    if (role not in {'image', 'video'} or not isinstance(snapshot, dict) or set(snapshot) != fields
            or snapshot['role'] != role or snapshot['profile'] is not None or snapshot['prompt_ref'] is not None
            or not isinstance(snapshot['model'], str)
            or snapshot['model'] not in (IMAGE if role == 'image' else VIDEO)
            or len(db.encode(snapshot).encode()) > 4096):
        raise ValueError('生成模型未登记适配，或设置包含不支持的提示词正文')
    raw = json.dumps({key: val for key, val in snapshot.items() if key != 'settings_hash'},
                     ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    if hashlib.sha256(raw.encode()).hexdigest() != snapshot['settings_hash']:
        raise ValueError('生成设置摘要与原快照不符')
    return deepcopy(snapshot)


def resolve(cur, parent):
    return validate({role: agent_settings.resolve(cur, parent, role) for role in ('image', 'video')})


def _sample_bounds(model, samples):
    from .media_capabilities import CANDIDATE_PROMPT_LIMIT
    seconds = [s['duration_sec'] for s in samples]
    return dict(model=model, min_sec=min(seconds), max_sec=max(seconds),
                max_prompt_length=CANDIDATE_PROMPT_LIMIT,
                aspect_ratios=list(dict.fromkeys(s['aspect_ratio'] for s in samples)))


def video_capabilities(snapshot):
    snapshot = validate_role('video', snapshot)
    offers = direct_channel.current()
    if offers is not None:
        samples = offers.resolve('video', snapshot['model'], snapshot.get('provider')).samples
        return _sample_bounds(snapshot['model'], samples)
    return _profile_bounds(snapshot)


def _profile_bounds(snapshot):
    spec = VIDEO[snapshot['model']]
    bounds = re.fullmatch(r'round_clamp_(\d+)_(\d+)', spec['duration_mode'])
    if not bounds:
        raise ValueError('所选视频模型缺少明确的镜头时长范围')
    return {'model':snapshot['model'], 'min_sec':int(bounds[1]), 'max_sec':int(bounds[2]),
            'max_prompt_length':spec['max_prompt_length'], 'aspect_ratios':list(spec['aspect_ratios'])}


def video_plan_constraints(snapshot):
    """Creative guidance only. A plan is never proof of availability or authorization."""
    snapshot = validate_role('video', snapshot)
    offers = direct_channel.current()
    if offers is not None:
        try:
            offer = offers.resolve('video', snapshot['model'], snapshot.get('provider'))
        except OperationError as error:
            if error.failure.code != 'generation_route_unavailable':
                raise
        else:
            samples = [{k: row[k] for k in ('mode', 'duration_sec', 'resolution', 'aspect_ratio',
                        'enable_audio', 'reference_images', 'reference_audios', 'reference_videos')}
                       for row in offer.samples]
            return dict(_sample_bounds(snapshot['model'], samples), planning_only=False,
                        samples=samples, settings_hash=snapshot['settings_hash'])
    return dict(_profile_bounds(snapshot), planning_only=True, samples=[], settings_hash=snapshot['settings_hash'])


def storyboard_durations(snapshot, constraints):
    """Replay the original creative bounds in the child, without resolving current sales."""
    snapshot = validate_role('video', snapshot)
    profile = _profile_bounds(snapshot)
    if constraints is not None and type(constraints) is not dict:
        raise ValueError('分镜约束类型无效')
    if constraints is None or 'planning_only' not in constraints:
        # Legacy sessions were validated by the isolated compiler against the profile.
        return profile['min_sec'], profile['max_sec'], None
    if (constraints.get('model') != snapshot['model']
            or constraints.get('settings_hash') != snapshot['settings_hash']
            or type(constraints['planning_only']) is not bool or type(constraints.get('samples')) is not list):
        raise ValueError('分镜约束与原视频设置不一致')
    rows = constraints['samples']
    if constraints['planning_only']:
        if rows or any(constraints.get(k) != v for k, v in profile.items()):
            raise ValueError('仅创作的分镜不能声明或变更可售组合')
        return profile['min_sec'], profile['max_sec'], None
    if not rows or any(type(row) is not dict or type(row.get('duration_sec')) is not int
                       or not profile['min_sec'] <= row['duration_sec'] <= profile['max_sec'] for row in rows):
        raise ValueError('分镜镜头时长与原计划不一致')
    durations = frozenset(row['duration_sec'] for row in rows)
    if (constraints.get('min_sec'), constraints.get('max_sec')) != (min(durations), max(durations)):
        raise ValueError('分镜时长边界与原规格不一致')
    return min(durations), max(durations), durations


def allowed(cur, role, snapshot):
    current = agent_settings.read_policy(cur, role)
    _, registered = agent_policy.registered_models(role)
    if snapshot['model'] not in current['allowed_models'] or snapshot['model'] not in registered:
        raise agent_policy.rejected('generation_model_removed', '原方案模型已停止接受新请求，请更新方案并重新确认')


def provider_model(cur, job, role, command):
    """Fresh requests only; original receipts must be handled before this guard."""
    settings = (db.decode(job['payload']) or {}).get('_generation_settings')
    snapshot = validate_role(role, settings)
    if command.count('--model') != 1:
        raise ValueError('供应商请求缺少唯一模型参数')
    index = command.index('--model') + 1
    if index >= len(command) or command[index] != snapshot['model']:
        raise ValueError('供应商模型与原批准方案不一致')
    allowed(cur, role, snapshot)


def shot_sound_mode(shot, default):
    # A silent shot is explicit even in a film with native dialogue.
    enabled = (shot.get('shot_spec') or {}).get('audio_enabled')
    if type(enabled) is not bool:
        enabled = shot.get('enable_audio')
    if type(enabled) is not bool:
        enabled = (shot.get('adapter_routes') or {}).get('primary', {}).get('params', {}).get('sound')
    if type(enabled) is bool:
        return '用角色预装干声说新台词' if enabled else '纯音乐后期贴回'
    return default


def _shared_profiles(snapshot, modes, offers):
    model = validate_role('video', snapshot)['model']
    samples = offers.resolve('video', model, snapshot.get('provider')).samples
    aliases = {'文生视频': 'text_to_video', 't2v': 'text_to_video',
               'i2v': 'image_to_video', 'ref2v': 'reference_to_video'}
    selected = {aliases.get(mode, mode) for mode in modes}
    # Intersect entire priced tuples. Separate intersections can advertise audio
    # at one duration when the only common duration is silent.
    profiles = {}
    for sample in samples:
        key = tuple(sample[k] for k in _VIDEO_KEYS)
        profiles.setdefault(key, set()).add(sample['mode'])
    return [dict(zip(_VIDEO_KEYS, key)) for key, available in profiles.items()
            if selected.issubset(available)]


_VIDEO_KEYS = ('duration_sec', 'resolution', 'aspect_ratio', 'enable_audio')


def video_options(snapshot, modes=()):
    offers = direct_channel.current()
    if offers is not None:
        common = _shared_profiles(snapshot, modes, offers)
        return {k: sorted({s[k] for s in common}) for k in _VIDEO_KEYS}
    capabilities = video_capabilities(snapshot)
    spec = VIDEO[snapshot['model']]
    durations = [n for n in (5, 10, 15, 20) if capabilities['min_sec'] <= n <= capabilities['max_sec']]
    for mode in set(modes):
        rule = spec.get('duration_mode_by_gen', {}).get(mode, spec['duration_mode'])
        bounds = re.fullmatch(r'round_clamp_(\d+)_(\d+)', rule)
        durations = [n for n in durations if bounds and int(bounds[1]) <= n <= int(bounds[2])]
    return {
        'duration_sec': durations,
        'aspect_ratio': [r for r in ('1:1', '9:16', '16:9') if r in capabilities['aspect_ratios']],
        'resolution': [r for r in ('480p','720p','1080p')
                       if spec.get('resolution_map', {}).get(r,r).lower() == r],
        'enable_audio': [True, False],
    }


def video_settings_patch(scope, updates, modes=()):
    """Only SQL decides which shots the user is revising."""
    if scope.get('domain') != 'video' or scope.get('phase') not in ('smoke', 'batch'):
        raise ValueError('仅支持修改待拍视频确认卡的规格')
    if not scope.get('generation_settings'):
        raise ValueError('历史确认缺少模型快照，请重新获取报价')
    modes = tuple(modes)
    options = video_options(scope['generation_settings'], modes)
    if (not isinstance(updates, dict) or not updates or any(
            key not in options or not any(type(v) is type(choice) and v == choice for choice in options[key])
            for key, v in updates.items())):
        raise ValueError('请使用当前视频确认卡支持的时长、画幅、分辨率和声音设置')
    offers = direct_channel.current()
    if offers is not None and not any(
            all(profile[k] == item for k, item in updates.items())
            for profile in _shared_profiles(scope['generation_settings'], modes, offers)):
        raise ValueError('这些设置没有共同可用的生成规格，请核对时长与声音的组合')
    operations = []
    for stage, keys in (('budget', ('aspect_ratio','resolution')), ('shot_refs', ('duration_sec','enable_audio'))):
        fields = {key:updates[key] for key in keys if key in updates}
        if fields:
            if stage == 'shot_refs':
                fields['shot_ids'] = scope['shot_ids']
            operations.append({'stage':stage, 'payload':fields})
    return {'stage':'batch', 'payload':{'operations':operations}}

"""Pure source adapter rules over host-frozen settings, never a live model catalog."""
from copy import deepcopy
import math
import re

from shared.generation_profiles import IMAGE, VIDEO
from shared.generation_settings import shot_sound_mode, validate


TIERS = ('primary', 'fallback_1', 'fallback_2')


def video_route(model, mode, *, short=False):
    spec = VIDEO[model]
    fields = {'ref_images':'ref_images', 'aspect_ratio':'aspect_ratio', 'duration':'duration'}
    if mode == '原片视觉换角':fields['ref_videos'] = 'ref_videos'
    if spec['limits']['supports_audio_url']:fields['ref_audios'] = 'audio_urls'
    duration = (spec.get('duration_mode_by_gen') or {}).get(mode, spec['duration_mode'])
    if short:duration = spec.get('short_duration_mode', duration)
    route = {'model': model, 'generate_type':spec['generate_types'][mode],
             'aspect_ratio_mode':(spec.get('aspect_ratio_mode_by_gen') or {}).get(mode, spec['aspect_ratio_mode']),
             'duration_mode':duration,
             'extra_params':deepcopy(spec['extra_params_audio' if mode == '多图配干声重拍' else 'extra_params_silent']),
             'updream_field_map':fields}
    for field, target in (('resolution_map','resolution'), ('mode_map','mode')):
        if field in spec:
            route[field] = deepcopy(spec[field])
            fields[target] = target
    return route


def image_route(model):
    spec = IMAGE[model]
    fields = {'ref_images':'reference_images', 'aspect_ratio':'ratio', 'resolution':'image_resolution'}
    params = {'image_resolution':spec.get('default_resolution', '2K')}
    if spec.get('supports_quality'):
        params['image_quality'] = spec.get('default_quality', 'high')
        fields['quality'] = 'image_quality'
    return {'model':model, 'aspect_ratio_mode':'inherit_template', 'params':params, 'updream_field_map':fields}


def chain(original, chosen):
    # Keep exact local primary parameters when the selected model already matches.
    primary = original.get('primary') or {}
    selected = primary if primary.get('model') == chosen['model'] else chosen
    return {tier:deepcopy(selected) for tier in TIERS}


def apply(base, settings):
    if settings is None:return base
    settings = validate(settings)
    result = deepcopy(base)
    video = settings['video']['model']
    image = settings['image']['model']
    rates = result.setdefault('credit_estimates', {})
    overrides = rates.get('image_per_task_by_model', {})
    if image in overrides:
        estimate = overrides[image]
        if type(estimate) is not int or estimate <= 0:
            raise ValueError('生图模型的单张积分估算必须是正整数')
        rates['image_per_task'] = estimate
    image_prices = rates.get('image_per_task_by_model_and_resolution', {})
    if not isinstance(image_prices, dict):
        raise ValueError('生图积分估算须按模型配置')
    per_size = image_prices.get(image, {})
    if not isinstance(per_size, dict) or any(
            size not in ('1K', '2K', '4K') or type(cost) is not int or cost <= 0
            for size, cost in per_size.items()):
        raise ValueError('生图分辨率或单张积分估算无效')
    rates['image_per_task_by_resolution'] = dict(per_size)
    video_rates = rates.get('video_per_sec_by_model', {}).get(video, {})
    if not isinstance(video_rates, dict):
        raise ValueError('视频模型估算须按分辨率配置')
    for resolution, estimate in video_rates.items():
        if resolution not in ('480p', '720p', '1080p') or type(estimate) is not int or estimate <= 0:
            raise ValueError('视频分辨率或每秒积分估算无效')
        rates['video_per_sec_by_resolution'][resolution] = estimate
    result['unified_video_model'] = video
    result['generation_settings'] = settings
    for name, original in base.get('image_routes', {}).items():
        result['image_routes'][name] = chain(original, image_route(image))
    for mode, buckets in result['video_routes'].items():
        if mode not in VIDEO[video]['generate_types']:
            raise ValueError('所选模型不支持方案生成模式：' + mode)
        for risk in ('standard', 'high_risk'):
            original = buckets[risk]
            updated = chain(original, video_route(video, mode))
            if 'short_clip_chain' in original:
                updated['short_clip_chain'] = chain(original['short_clip_chain'], video_route(video, mode, short=True))
            buckets[risk] = updated
    spec = VIDEO[video]
    limits = result.setdefault('updream_field_map', {}).setdefault('model_reference_limits', {})
    limits.setdefault(video, deepcopy(spec['limits']))
    live = result.setdefault('live_operation_constraints', {})
    if video not in live:
        edit = deepcopy(spec['limits'])
        if video in {'wan-3.0', 'wan-3.0-enhanced'}:
            edit = {'max_ref_images':10, 'max_ref_videos':1, 'max_ref_audios':0, 'supports_audio_url':False}
        live[video] = {'aspect_ratios':list(spec['aspect_ratios']), 'ref2v':deepcopy(spec['limits']),
                      'video_edit':edit,
                      'i2v':{'max_ref_images':1, 'max_ref_videos':0, 'max_ref_audios':0, 'supports_audio_url':False},
                      't2v':{'max_ref_images':0, 'max_ref_videos':0, 'max_ref_audios':0, 'supports_audio_url':False}}
    return result


def require_video_capability(policy, mode, duration, resolution, aspect_ratio):
    settings = policy.get('generation_settings')
    if not settings:return
    model = settings['video']['model']
    spec = VIDEO[model]
    mode = '定妆图生视频' if mode == '文生视频' else mode
    duration_mode = (spec.get('duration_mode_by_gen') or {}).get(mode, spec['duration_mode'])
    if duration_mode == 'auto_minus_one':duration_mode = spec['duration_mode']
    bounds = re.fullmatch(r'round_clamp_(\d+)_(\d+)', duration_mode)
    if not bounds or not math.isfinite(duration) or duration <= 0 or duration > int(bounds[2]):
        raise ValueError('镜头时长超出所选模型能力，请先拆分或调整镜头：' + model)
    if aspect_ratio not in spec['aspect_ratios']:
        raise ValueError('所选模型不支持当前画幅：' + model)
    effective = spec.get('resolution_map', {}).get(resolution, resolution)
    # Case conversion is a wire spelling rule; a lower resolution is a new choice.
    numbers = {'480p':480, '540p':540, '720p':720, '768p':768, '1080p':1080, '2k':1440}
    if numbers.get(effective.lower(), 0) < numbers.get(resolution.lower(), 0):
        raise ValueError('所选模型不支持当前分辨率，请调整方案：' + model)


def bind(state, settings):
    from .loader import load_adapter_policy
    from .orchestrator import _resolve_video_routes
    settings = validate(settings)
    previous = state.get('generation_settings') or {}
    policy = load_adapter_policy(settings)
    if previous.get('image') != settings['image']:
        for item in state.get('design_image_stage', []):
            item['adapter_routes'] = chain(item.get('adapter_routes') or {}, image_route(settings['image']['model']))
    if previous.get('video') != settings['video']:
        for shot in state.get('video_shots', []):
            if shot.get('shot_state') != 'generate':continue
            sound = shot_sound_mode(shot, state.get('sound_mode', '纯音乐后期贴回'))
            shot['adapter_routes'] = _resolve_video_routes(policy, shot['generation_mode'],
                state.get('effective_safety_risk_tier', 'standard'), float(shot['duration_sec']),
                state['resolution'], state['aspect_ratio'], sound, low_credit=state.get('low_credit', False))
            if shot.get('prefer_route') and shot['prefer_route'] not in TIERS:
                shot['prefer_route'] = 'primary'
    from .design_settings import normalize_pending
    normalize_pending(state)
    state['generation_settings'] = settings

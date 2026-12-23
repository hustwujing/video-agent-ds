"""Pure plan capabilities. Neither an availability check nor authority to submit."""

from collections.abc import Iterable
from types import MappingProxyType

from .generation_profiles import IMAGE, VIDEO
from .media_routes import CANDIDATE_POLICIES


# Adapter contract for local validation only. No upstream prompt bound was inferred.
CANDIDATE_PROMPT_LIMIT = 4096
CANDIDATE_ROUTES = MappingProxyType({
    ('image', 'gpt-image-2'): 'openai-image',
    ('image', 'seedream-5.0-pro'): 'ark-image',
    ('video', 'sed2'): 'ark-video',
    ('video', 'happywan'): 'happywan',
    ('video', 'paiwo-v7'): 'pixverse-v7',
})
REQUIREMENT_FIELDS = (
    'mode', 'duration_sec', 'aspect_ratio', 'resolution', 'enable_audio', 'quality',
    'reference_images', 'reference_videos', 'reference_audios', 'prompt_length',
)
# Keep successful requests as rows. Taking a Cartesian product would invent combinations.
_IMAGE_SAMPLES = {
    'openai-image': (
        ('G1.1', '1024x1024', '1:1', 0),
        ('G1.2', '1024x1024', '1:1', 1),
        ('G1.3', '1344x576', '21:9', 0),
        ('G1.4', '1024x640', '8:5', 0),
        ('G1.5', '3840x2160', '16:9', 0),
    ),
    'ark-image': (
        ('A1-T1', '2048x2048', '1:1', 0),
        ('A1-T2', '960x960', '1:1', 0),
        ('A1-E1', '2048x2048', '1:1', 1),
        ('A1-J1', '2048x2048', '1:1', 1),
    ),
}
_VIDEO_SAMPLES = {'ark-video': ('A2-T1', 4), 'happywan': ('H1-T1', 2), 'pixverse-v7': ('PVT1', 3)}


# Explicit observed reference profiles. Audio means a separate reference, never preserved sound.
_CLIP_SAMPLES = {
    'ark-video': (('A2-J1', 'design_to_video', False), ('A2-IA', 'image_to_video', True), ('A2-I', 'image_to_video', False)),
    'happywan': (('H1-D1', 'reference_to_video', True), ('H1-D2', 'reference_to_video', False)),
}


def _bounds(low: int, high: int | None) -> dict:
    return {'min': low, 'max': high}


def _choices(values: Iterable) -> dict:
    return {'choices': list(dict.fromkeys(values))}


def _references(images: int | None = 0, videos: int = 0, audios: int = 0) -> dict:
    return {'reference_images': _bounds(0, images), 'reference_videos': _bounds(0, videos),
            'reference_audios': _bounds(0, audios)}


def _image(spec: dict) -> dict:
    # Plan choices from core.design_settings. Upstream limits vary by deployment.
    limits = {
        **_references(None), 'prompt_length': _bounds(1, None),
        'aspect_ratio': _choices(('1:1', '3:4', '4:3', '9:16', '16:9')),
        'resolution': _choices(('1K', '2K', '4K')),
    }
    defaults = {'resolution': spec['default_resolution']}
    if spec['supports_quality']:
        limits['quality'] = _choices(('medium', 'high'))
        defaults['quality'] = spec['default_quality']
    return {
        'limits': limits, 'defaults': defaults,
        'mode_limits': {'text_to_image': {'reference_images': _bounds(0, 0)},
                        'edit_image': {'reference_images': _bounds(1, None)}},
    }


def _duration(rule: str) -> dict:
    minimum, maximum = rule.removeprefix('round_clamp_').split('_')
    return _bounds(int(minimum), int(maximum))


def _video(model: str, spec: dict) -> dict:
    refs = spec['limits']
    resolutions = spec.get('resolution_map', {})
    # Match the exact choices offered by generation_settings.video_options.
    limits = {
        **_references(refs['max_ref_images'], refs['max_ref_videos'], refs['max_ref_audios']),
        'prompt_length': _bounds(1, spec['max_prompt_length']),
        'duration_sec': _duration(spec['duration_mode']),
        'aspect_ratio': _choices(spec['aspect_ratios']),
        'resolution': _choices(r for r in ('480p', '720p', '1080p')
                               if resolutions.get(r, r).lower() == r),
        'enable_audio': _choices((True, False)),
    }
    modes = {'文生视频': _references()}
    for mode in spec['generate_types']:
        if mode == '原片视觉换角' and not refs['max_ref_videos']:
            continue
        overrides = {}
        if mode == '原片视觉换角':
            overrides['reference_videos'] = _bounds(1, refs['max_ref_videos'])
        if mode == '定妆图生视频':
            overrides['reference_images'] = _bounds(1, refs['max_ref_images'])
        rule = spec.get('duration_mode_by_gen', {}).get(mode)
        # The confirmation card cannot promise a fixed duration for auto-length edits.
        if rule == 'auto_minus_one':
            overrides['duration_sec'] = {'choices': [], 'automatic': True}
        elif rule:
            overrides['duration_sec'] = _duration(rule)
        if spec.get('aspect_ratio_mode_by_gen', {}).get(mode) == 'adaptive':
            overrides['aspect_ratio'] = _choices(('adaptive',))
        modes[mode] = overrides
    conditions = []
    if model in ('wan-3.0', 'wan-3.0-enhanced'):
        # The original compiler selects ref2v instead of video_edit when sound is on.
        conditions.append({'when': {'mode': '原片视觉换角', 'enable_audio': False},
                           'limits': {'reference_videos': _bounds(1, 1), 'reference_audios': _bounds(0, 0)}})
    if model == 'kling-v3-omni':
        # The swap mode itself requires video, even if a partial query omits the count.
        modes['原片视觉换角']['reference_images'] = _bounds(0, 4)
        conditions.append({'when': {'reference_videos': 1}, 'limits': {'reference_images': _bounds(0, 4)}})
    return {'limits': limits, 'mode_limits': modes, 'conditions': conditions,
            'resolution_map': dict(resolutions)}


def _candidate(route: str) -> dict:
    samples = []
    if route in _VIDEO_SAMPLES:
        case, seconds = _VIDEO_SAMPLES[route]
        samples.append({'case': case, 'mode': 'text_to_video', 'duration_sec': seconds,
                        'aspect_ratio': '16:9', 'resolution': '480p', 'enable_audio': False,
                        'reference_images': 0})
    else:
        for case, size, ratio, count in _IMAGE_SAMPLES[route]:
            sample = {'case': case, 'mode': 'edit_image' if count else 'text_to_image',
                      'aspect_ratio': ratio, 'resolution': size, 'reference_images': count}
            if case == 'A1-J1':
                sample['mode'] = 'batch_edit_image'
            if route == 'openai-image':
                sample['quality'] = 'low'
            samples.append(sample)
    durations = {'ark-video': (('A2-T5', 5, False), ('A2-T5A', 5, True), ('A2-T8', 8, False)),
                 'happywan': (('H1-T22', 22, True), ('H1-T45', 45, False))}
    for tag, duration, audio in durations.get(route, ()):
        samples.append(dict(samples[0], case=tag, duration_sec=duration, enable_audio=audio))
    if route == 'ark-video':
        samples.append(dict(samples[0], case='A2-C5', mode='continuation_to_video', duration_sec=5, reference_images=1))
    for sample in samples:
        sample.update(reference_videos=0, reference_audios=0)
    for case, mode, audio in _CLIP_SAMPLES.get(route, ()):
        samples.append(dict(case=case, mode=mode, duration_sec=seconds, aspect_ratio='16:9', resolution='480p',
                            enable_audio=audio, reference_images=int(mode in ('image_to_video', 'design_to_video')),
                            reference_videos=int(mode == 'reference_to_video'), reference_audios=int(audio)))
    if route == 'happywan':
        from . import direct_gesture
        from .direct_clips import DUAL, DUAL_SAMPLES
        for case, duration in DUAL_SAMPLES:
            samples.append(dict(samples[0], case=case, mode=DUAL, duration_sec=duration,
                                reference_images=1, reference_videos=1))
        samples.append(dict(samples[0], case='H1-G1', mode=direct_gesture.MODE, duration_sec=5,
                            reference_images=1, reference_videos=1, aspect_ratio='9:16', resolution='720p'))
    return {**_sample_limits(samples), 'status': 'needs_review', **CANDIDATE_POLICIES[route].public()}


def _sample_limits(samples):
    limits = {name: _choices(row[name] for row in samples)
              for name in samples[0] if name not in ('case', 'mode')}
    limits['prompt_length'] = {**_bounds(1, CANDIDATE_PROMPT_LIMIT), 'source': 'adapter'}
    modes = {}
    for mode in dict.fromkeys(row['mode'] for row in samples):
        rows = [row for row in samples if row['mode'] == mode]
        modes[mode] = {}
        for key in ('reference_images', 'reference_videos', 'reference_audios'):
            counts = [row[key] for row in rows]
            modes[mode][key] = _bounds(min(counts), max(counts))
    return {'limits': limits, 'mode_limits': modes, 'samples': samples}


def upper_bound_unverified(rule: dict) -> bool:
    return 'max' in rule and (rule['max'] is None or rule.get('source') == 'adapter')


def capabilities(role: str, model: str, *, route: str | None = None, offer=None) -> dict:
    """Return a fresh JSON-safe description. Never echo unregistered identifiers."""
    result = {'role': None, 'model': None, 'route': None, 'known': False, 'candidate': route is not None,
              'modes': [], 'limits': {}, 'defaults': {}, 'mode_limits': {}, 'conditions': [],
              'unverified': []}
    if type(role) is not str or role not in ('image', 'video'):
        return result
    profiles = IMAGE if role == 'image' else VIDEO
    if type(model) is not str or len(model) > 128 or model not in profiles:
        return result
    if offer is not None:
        if route is not None or (role, model) != (offer.route.adapter.role, offer.route.model):
            return result
        # Only tested request fields are public. No evidence IDs or private bindings.
        samples = [{k: v for k, v in s.items() if k in REQUIREMENT_FIELDS} for s in offer.samples]
        detail = {**_sample_limits(samples), 'status': 'enabled', 'provider': offer.route.provider,
                  **offer.route.reconciliation.public()}
        route = offer.route.ref.route_id
    elif route is not None:
        if type(route) is not str or route != CANDIDATE_ROUTES.get((role, model)):
            return result
        detail = _candidate(route)
    else:
        detail = _image(profiles[model]) if role == 'image' else _video(model, profiles[model])
    result.update(role=role, model=model, route=route, known=True, **detail)
    if role == 'video' and route in _CLIP_SAMPLES:
        from .direct_clips import profiles as reference_profiles
        if inputs := reference_profiles(route, detail['samples']):
            result['reference_profiles'] = inputs
    result['modes'] = list(result['mode_limits'])
    kinds = {'image'} if 'edit_image' in result['modes'] else set()
    for mode, profile in result.get('reference_profiles', {}).items():
        if mode in ('image_to_video', 'reference_to_video', 'dual_reference_to_video'):
            kinds.update(('image', 'video') if mode == 'dual_reference_to_video' else (profile['visual']['kind'],))
            if 'audio' in profile:
                kinds.add('audio')
    if kinds:
        from .attachment_types import MEDIA_SUFFIXES
        result['reference_formats'] = {
            kind: [ext for ext, mime in MEDIA_SUFFIXES.items() if mime.startswith(kind + '/')]
            for kind in sorted(kinds)
        }
    result['limits']['mode'] = _choices(result['modes'])
    result['unverified'] = [key for key, rule in result['limits'].items() if upper_bound_unverified(rule)]
    return result

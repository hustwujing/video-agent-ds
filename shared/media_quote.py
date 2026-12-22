"""Read-only estimates and shared legacy approval arithmetic. Never authorizes a charge."""
from functools import lru_cache
import json
import math

from . import credit_pricing as money
from .errors import Failure, OperationError
from .settings import BUSINESS


def _missing():
    return OperationError(Failure('media_estimate_missing', '当前规格缺少有效的积分估算',
                                  'generation_quote', '请核对模型、分辨率和时长，或联系管理员检查计价配置'))


@lru_cache(maxsize=1)
def _rates():
    # Same immutable release overlay consumed by core.loader.load_adapter_policy.
    # Called after the SQL transaction. Never read user workspace pricing.
    try:
        with (BUSINESS / 'overlays/adapter_overrides.json').open('rb') as stream:
            raw = stream.read(1_048_577)
        if len(raw) <= 1_048_576:
            rates = json.loads(raw)['credit_estimates']
            if type(rates) is dict:
                return rates
    except (OSError, ValueError, KeyError, TypeError):
        pass
    raise _missing()


def _rate(rate):
    if type(rate) is not int or rate <= 0:
        raise _missing()
    return rate


def _direct(offer, role, model, requirements, count):
    from . import direct_clips, direct_gesture
    from .direct_media import MediaIntent
    from .media_capabilities import REQUIREMENT_FIELDS
    from .media_validation import matching_samples

    if (role, model) != (offer.route.adapter.role, offer.route.model):
        raise _missing()
    matches = matching_samples(offer.samples, requirements)
    if not matches:
        raise _missing()
    identity = dict(provider=offer.route.provider, source='direct_offer', price_version=offer.route.price_version)
    if len(matches) != 1:
        required = [k for k in REQUIREMENT_FIELDS if len({row.get(k) for row in matches}) > 1]
        return dict(**identity, available=False, required=required)
    row = matches[0]
    if row['mode'] == direct_gesture.MODE:
        if requirements.get('mode') != direct_gesture.MODE:
            return dict(**identity, available=False, required=['mode'])
        identity.update(template_id=direct_gesture.BLUEPRINT, original_audio_sent=True,
                        original_audio_consent_required=True, preserve_original=False)
    elif direct_clips.dual_original_audio(offer.route.ref.route_id, row):
        identity.update(original_audio_sent=True, original_audio_consent_required=True, preserve_original=False)
    # Planning takes no prompt or private input bytes. The synthetic text is local to profile validation.
    intent = MediaIntent(row['mode'], '估算', row['resolution'], row['aspect_ratio'],
                         quality=row.get('quality'), duration_sec=row.get('duration_sec'),
                         enable_audio=row.get('enable_audio'))
    policy = offer.policy_for(intent, reference_images=row['reference_images'])
    units = (money.price_image_units(policy, images=1, reference_images=row['reference_images'])
             if role == 'image' else money.price_video_units(policy, billable_seconds=intent.duration_sec))
    if units * count > money.MAX_CREDIT_UNITS:
        raise _missing()
    return dict(**identity, available=True, count=count, resolution=row['resolution'],
                specification={k: row[k] for k in REQUIREMENT_FIELDS if k in row},
                per_item_credits=money.format_credits(units), estimated_credits=money.format_credits(units * count))


def preview(role, model, requirements, count=1, *, offer=None):
    """Estimate identical independent items. No invented default duration or video resolution."""
    from .runtime_config import value
    if type(count) is not int or not 1 <= count <= value('GENERATION_SCOPE_TARGET_LIMIT'):
        raise _missing()
    if offer is not None:
        return _direct(offer, role, model, requirements, count)
    resolution = requirements.get('resolution')
    if role == 'image' and not resolution:
        from .generation_profiles import IMAGE
        resolution = IMAGE[model]['default_resolution']
    if role == 'video' and (not resolution or not requirements.get('duration_sec')):
        return dict(available=False, required=[key for key in ('resolution', 'duration_sec') if key not in requirements])
    rates = _rates()
    try:
        if role == 'image':
            default = rates.get('image_per_task_by_model', {}).get(model, rates.get('image_per_task'))
            sizes = rates.get('image_per_task_by_model_and_resolution', {}).get(model, {})
            rate = _rate(sizes.get(resolution, default))
            policy = money.CreditPolicy(unit_weight=rate, reference_weight=0, minimum=0)
            units = money.price_image_units(policy, images=1, reference_images=requirements.get('reference_images', 0))
        elif role == 'video':
            specific = rates.get('video_per_sec_by_model', {}).get(model, {})
            rate = _rate(specific.get(resolution, rates.get('video_per_sec_by_resolution', {}).get(resolution)))
            policy = money.CreditPolicy(unit_weight=rate, reference_weight=0, minimum=0)
            units = money.price_video_units(policy, billable_seconds=requirements['duration_sec'])
        else:
            raise _missing()
        return dict(available=True, source='plan_estimate', resolution=resolution, count=count,
                    per_item_credits=money.format_credits(units), estimated_credits=money.format_credits(units * count))
    except (AttributeError, ValueError, TypeError, KeyError):
        raise _missing() from None


def approval_items(state, videos, designs, phase):
    """Only for an already checked dry-run receipt with exact IDs and original plan data."""
    budget = state['budget']
    rate = _rate(budget.get('rate_per_video_sec')) if videos else None
    seconds = {shot['shot_id']: float(shot['duration_sec']) for shot in state['video_shots']}
    audio = {shot['shot_id']: bool((shot.get('shot_spec') or {}).get('audio_enabled',
             (shot.get('adapter_routes') or {}).get('primary', {}).get('params', {}).get('sound')))
             for shot in state['video_shots']}
    # Keep existing per-shot rounding for old, potentially fractional, plan seconds.
    items = []
    for item in videos:
        sid = item['shot_id']
        duration = seconds[sid]
        if not math.isfinite(duration) or duration <= 0:
            raise _missing()
        items.append(dict(id=sid, name='视频镜头', seconds=duration, enable_audio=audio[sid],
                          credits=_rate(round(duration * rate))))
    for item in designs:
        settings = item['image_settings']
        rate = budget.get('image_per_task_by_resolution', {}).get(settings['image_resolution'], budget.get('image_per_task'))
        items.append(dict(id=item['design_id'], name='参考图', credits=_rate(rate), image_settings=settings))
    return dict(estimated_credits=sum(item['credits'] for item in items), items=items,
                phase=phase, resolution=state.get('resolution'))

"""Compile the director's current V6 workspace outside SQL. No submission authority."""
from dataclasses import dataclass
import re

from . import credit_ledger, direct_design, direct_snapshot, direct_video_refs, generation_scope, generation_settings, run_state
from .credit_pricing import CreditPolicy
from .direct_media import DirectMediaAdapter, MediaIntent
from .direct_plan import Plan
from .media_capabilities import CANDIDATE_PROMPT_LIMIT
from .media_errors import Scope
from .media_routes import MediaRoute
from .runtime_config import OPTIONS, value


@dataclass(frozen=True, slots=True, repr=False)
class Story:
    plans: tuple[Plan, ...]
    asset_ids: dict[str, str | tuple[str, ...]]
    frozen: dict


_TARGET = re.compile('[A-Za-z0-9][A-Za-z0-9_.-]{0,95}')
_ID = re.compile('[0-9a-f]{32}')
_PENDING = ('pending', 'pending_repair')
# Size labels have no universal meaning. Only translate unambiguous profile pairs.
_SIZES = {('ark-image', '2K', '1:1'): '2048x2048',
          ('openai-image', '1K', '1:1'): '1024x1024',
          ('openai-image', '4K', '16:9'): '3840x2160'}
_REF_TAG = re.compile(r'[\[【]\s*参考(图像?|视频|音频)\s*(\d+)\s*[\]】]')
_SOURCE = re.compile(r'(?:按|沿用|延续|照搬|照着|复刻|参考|模仿|跟随|还原)(?:该|这段)?(?:原片|原视频|参考视频)')
_REF_FIELDS = (
    'source_refs', 'ref_images', 'ref_videos', 'ref_audios', 'reference_images', 'reference_videos',
    'reference_audios', 'reference_image', 'reference_video', 'reference_audio', 'audio_urls',
    'video_urls', 'image_urls', 'audio_url', 'image_url', 'video_url', 'source_clip_local',
    'source_clip_asset_id', 'uploaded_clip_url', 'preprocessed_clip_local', 'source_segment_sec',
    'continue_from_shot', 'continuation_binding', 'depends_on_design_id', 'depends_on_design_ids',
    'requires_source_video', 'explicit_ref_audios', 'slot_bindings', 'stage_ref', 'cloud_asset_id',
    'uploaded_url', 'upload_id', 'reference_png', 'first_frame', 'last_frame', 'source_ref_specs',
    'ref_video', 'ref_audio', 'ref_image', 'source_video', 'source_image', 'source_audio',
    'image', 'images', 'video', 'videos', 'audio', 'audios', 'asset_id', 'ref_token', 'audio_ids',
)


def _index(state, *, retained=False):
    if type(state) is not dict:
        raise ValueError('需要当前工作区的拍摄方案')
    generation_scope.require_run_protocol(state)
    limit = OPTIONS['GENERATION_SCOPE_TARGET_LIMIT'][2] if retained else value('GENERATION_SCOPE_TARGET_LIMIT')
    result = {}
    for role, group, key in (('image', 'design_image_stage', 'design_id'), ('video', 'video_shots', 'shot_id')):
        rows = state.get(group, [])
        if type(rows) is not list or len(rows) > limit:
            raise ValueError('方案生成对象清单无效或超过上限')
        for row in rows:
            name = row.get(key) if type(row) is dict else None
            if (type(name) is not str or not _TARGET.fullmatch(name) or name in result
                    or type(row.get('enabled', True)) is not bool):
                raise ValueError('方案生成对象编号重复或无效')
            result[name] = role, row
    return result


def _select(state, index, phase, ids):
    if phase not in ('design', 'batch', 'smoke', 'repair'):
        raise ValueError('请选择设计图、试拍、批量拍摄或返修阶段')
    allowed = {'design': ('image',), 'batch': ('video',), 'smoke': ('video',),
               'repair': ('image', 'video')}[phase]
    eligible = {name: role for name, (role, row) in index.items()
                if role in allowed and row.get('enabled', True)
                and (role == 'image' or row.get('shot_state') == 'generate')}
    if ids is None:
        if phase == 'smoke':
            summary = state.get('summary', {})
            if type(summary) is not dict:
                raise ValueError('请核对试拍镜头')
            hero = summary.get('hero_smoke_shot_id')
            ids = [hero if hero is not None else next(iter(eligible), None)]
        else:
            ids = [name for name in eligible if index[name][1].get('status') in (
                ('pending_repair',) if phase == 'repair' else _PENDING)]
    if (type(ids) is not list or not 1 <= len(ids) <= min(value('GENERATION_SCOPE_TARGET_LIMIT'), credit_ledger.MAX_ITEMS)
            or any(type(name) is not str or name not in eligible for name in ids)
            or len(set(ids)) != len(ids) or phase == 'smoke' and len(ids) != 1
            or len({eligible[name] for name in ids}) != 1):
        raise ValueError('请选择同一媒体类型下明确且不重复的待生成对象，试拍仅限一个镜头')
    for name in ids:
        row = index[name][1]
        if row.get('active_task_id') or row.get('status') not in _PENDING:
            raise ValueError('所选对象并非待生成状态，请先核对原任务或标记返修')
    return eligible[ids[0]], tuple(sorted(ids))


def select(state, phase, shot_ids):
    """Resolve the exact role and targets before choosing a route. None means stage defaults."""
    return _select(state, _index(state), phase, shot_ids)


def _unsupported():
    return ValueError('当前路线无法使用这组参考素材或接续关系，请核对模型能力和镜头绑定')


def _inputs(row, role):
    refs = row.get('ref_images', [])
    if type(refs) is not list or len(refs) > 1 or role != 'image' and refs:
        raise _unsupported()
    if (row.get('source_ref_specs', []) not in ([], refs) or row.get('require_source_refs') and not refs
            or any(row.get(k) for k in _REF_FIELDS if k not in ('ref_images', 'source_ref_specs'))):
        raise _unsupported()
    if role == 'video':
        return direct_video_refs.attachments(row) or None
    if direct_video_refs.FIELD in row:
        raise _unsupported()
    if not refs:
        return None
    asset = direct_design.attachment(refs)
    if not asset:
        raise _unsupported()
    return asset


def _prompt(row, asset_id, root):
    prompt = row.get('prompt')
    ids = asset_id if type(asset_id) is tuple else (asset_id,) if asset_id else ()
    allowed = set()
    if type(asset_id) is tuple:
        allowed.add('图' if direct_video_refs.IMAGE in row[direct_video_refs.FIELD] else '视频')
        if len(ids) == 2:
            allowed.add('音频')
    elif ids:
        allowed.add('图')
    if (type(prompt) is not str or not 0 < len(prompt) <= CANDIDATE_PROMPT_LIMIT or not prompt.strip()
            or '\x00' in prompt or direct_snapshot._PRIVATE.search(prompt) or str(root) + '/' in prompt
            or ids and (any(aid in prompt.lower() for aid in ids) or '【当前实绑参考索引】' in prompt)):
        raise ValueError('请核对方案中的生成描述，移除私有信息和链接，并控制在适配器长度范围内')
    if re.search(r'@(img|video|audio)\{|(?:^|\s)(?:runs/uploads/|/(?:tmp|data[0-9]*|workspace)/)', prompt):
        raise _unsupported()
    if any(kind not in allowed or index != '1' for kind, index in _REF_TAG.findall(prompt)):
        raise _unsupported()
    return prompt


def _image(row, route, prompt, asset_id):
    version = row.get('image_settings_version')
    if type(version) is not int or version != generation_settings.IMAGE_SETTINGS_VERSION:
        raise ValueError('请先刷新设计图规格')
    ratio, size = row.get('aspect_ratio'), row.get('image_resolution')
    if type(ratio) is not str or type(size) is not str:
        raise ValueError('请明确设计图画幅和分辨率')
    size = _SIZES.get((route.ref.route_id, size, ratio), size)
    quality = row.get('image_quality')
    # The V6 compiler fills an inert "high" marker even for profiles without quality.
    if row.get('uses_default_image_quality') is True:
        if route.ref.route_id != 'ark-image' or quality != 'high':
            raise ValueError('该图片质量默认档位没有对应的直连规格，请明确选择已验证的质量')
        quality = None
    return MediaIntent('edit_image' if asset_id else 'text_to_image', prompt, size, ratio, quality=quality)


def _video(state, row, prompt, *, retained=False):
    spec, summary = row.get('shot_spec', {}), state.get('summary', {})
    if type(spec) is not dict or type(summary) is not dict:
        raise ValueError('请刷新视频分镜规格')
    if any(item.get(k) for item in (row, spec) for k in (
            'dialogue_text', 'dialogue_lines', 'dialogue_goal', 'voice_direction', 'native_bgm')):
        raise ValueError('当前路线不支持指定对白、配音或原生配乐，请移除相关要求后重新确认')
    clips = direct_video_refs.attachments(row)
    mode = 'text_to_video'
    if clips:
        mode = 'image_to_video' if direct_video_refs.IMAGE in row[direct_video_refs.FIELD] else 'reference_to_video'
    modes = ('文生视频', '多图配干声重拍') if len(clips) == 2 else ('文生视频',)
    missing = summary.get('missing_reference_video_shot_ids', [])
    limit = OPTIONS['GENERATION_SCOPE_TARGET_LIMIT'][2] if retained else value('GENERATION_SCOPE_TARGET_LIMIT')
    if (type(missing) is not list or len(missing) > limit
            or row['shot_id'] in missing or row.get('generation_mode') not in modes
            or spec.get('mode', '文生视频') not in modes or any(spec.get(k) for k in _REF_FIELDS)
            or mode != 'reference_to_video' and row.get('custom_prompt_override') and row.get('requires_source_video') is None and _SOURCE.search(prompt)):
        raise _unsupported()
    seconds = row.get('duration_sec')
    if type(seconds) is float and seconds.is_integer():
        seconds = int(seconds)
    if type(seconds) is not int or not 0 < seconds < 2**31:
        raise ValueError('当前直连视频只支持准确的整秒时长，请修改分镜后重新确认')
    audio = spec.get('audio_enabled', row.get('enable_audio', state.get('enable_audio')))
    if type(audio) is not bool or row.get('enable_audio', audio) is not audio:
        raise ValueError('请明确镜头声音设置并核对分镜')
    return MediaIntent(mode, prompt, state.get('resolution'), state.get('aspect_ratio'),
                       duration_sec=seconds, enable_audio=audio)


def _check_routes(row, route, intent):
    """Legacy routing metadata cannot supply parameters, but conflicts must not disappear."""
    tiers = row.get('adapter_routes', {})
    if type(tiers) is not dict or set(tiers) - {'primary', 'fallback_1', 'fallback_2'}:
        raise ValueError('请刷新方案模型设置')
    for tier in tiers.values():
        params = tier.get('params', {}) if type(tier) is dict else None
        if type(params) is not dict or tier.get('model', route.model) != route.model:
            raise ValueError('请按当前选择的模型刷新方案')
        if any(params.get(key) for key in _REF_FIELDS):
            raise _unsupported()
        allowed = ('t2v', 'ref2v') if intent.mode in ('reference_to_video', 'image_to_video') else ('t2v',)
        if route.adapter.role == 'video' and (
                params.get('generate_type', 't2v') not in allowed
                or params.get('duration', intent.duration_sec) != intent.duration_sec
                or any(params.get(k, intent.enable_audio) is not intent.enable_audio
                       for k in ('sound', 'supports_audio', 'enable_audio', 'generate_audio'))
                or params.get('aspect_ratio', intent.aspect_ratio) != intent.aspect_ratio
                or params.get('resolution', intent.resolution) not in (intent.resolution, intent.resolution.upper())):
            raise ValueError('当前分镜与拍摄规格不一致，请更新方案')


def build(state, manifest, root, *, run_id, phase, shot_ids, owner_id, conversation_id,
          route, policy_for, ttl_seconds) -> Story:
    """Caller must fence the returned scope, workspace and revision before offering or consuming."""
    index = _index(state)
    role, targets = _select(state, index, phase, shot_ids)
    if (type(run_id) is not str or not re.fullmatch('[A-Za-z0-9_.-]{1,80}', run_id) or run_id != state.get('run_id')
            or state.get('conversation_id') not in (None, '', conversation_id)
            or state.get('owner_id') not in (None, '', owner_id)
            or type(route) is not MediaRoute or route.adapter.role != role or type(manifest) is not dict
            or type(ttl_seconds) is not int or not 0 < ttl_seconds < 2**31
            or not all(type(k) is str and _ID.fullmatch(k) for k in (owner_id, conversation_id))):
        raise ValueError('生成范围、身份或路线与当前方案不一致')
    try:
        run_state.measure(state, value('STORYBOARD_REVISION_STATE_BYTES'))
        prepared = generation_scope.prepare(state, manifest, root)
        frozen = generation_scope.freeze(prepared, role, phase, list(targets))
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ValueError('当前方案或依赖无效，请核对后重新确认') from None
    settings = frozen.get('generation_settings')
    if (not settings or settings['model'] != route.model
            or settings.get('provider', route.provider) != route.provider or type(settings['selection_revision']) is not int
            or not 0 <= settings['selection_revision'] < 2**64 or prepared['plan_version'] >= 2**63):
        raise ValueError('当前模型与方案不一致，请刷新生成设置后再确认')
    intents, assets = {}, {}
    for target in targets:
        row = index[target][1]
        asset = _inputs(row, role)
        prompt = _prompt(row, asset, root)
        intent = _image(row, route, prompt, asset) if role == 'image' else _video(state, row, prompt)
        scope = Scope(owner_id, 'preview', target, frozen['target_hashes'][target], 'preview', 'preview', route.ref.version)
        DirectMediaAdapter(route, scope).validate_profile(intent, reference_images=int(intent.mode in ('edit_image', 'image_to_video')))
        _check_routes(row, route, intent)
        intents[target] = intent
        if asset:
            assets[target] = asset
    plans = []
    for target, intent in intents.items():
        policy = policy_for(intent, reference_images=int(intent.mode in ('edit_image', 'image_to_video')))
        if type(policy) is not CreditPolicy:
            raise ValueError('当前规格缺少有效的积分计价策略')
        plans.append(Plan(owner_id=owner_id, conversation_id=conversation_id, run_id=run_id, target=target,
                          revision=prepared['plan_version'], route=route, selection_revision=settings['selection_revision'],
                          intent=intent, policy=policy, ttl_seconds=ttl_seconds))
    return Story(tuple(plans), assets, frozen)

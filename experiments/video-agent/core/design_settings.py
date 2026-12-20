"""Pure image settings compiled before the host publishes a paid scope."""
from copy import deepcopy
import re

from shared.runtime_config import value
from shared.generation_settings import IMAGE_SETTINGS_VERSION


CHARACTER_BACKDROP = '纯净单一中性浅色棚拍背景，无环境景物、无边框、无说明文字。'
CLEAN_BACKDROP = re.compile(
    r'纯底|纯色(?:背景|底|(?=[，,。；;\s]|$))|白底|灰底|深色底|黑底|暗底|透明底|'
    r'(?:透明|棚拍|深色|暗色|深暗|浅色|黑色|白色|灰色|纯[白灰黑深浅暗]色?|纯净.{0,6})背景|'
    r'背景[为是](?:纯净|纯色|纯[白灰黑深浅暗]|透明|棚拍|深色|暗色|深暗|浅色|黑色|白色|灰色)|'
    r'(?:solid|plain|white|black|dark|light|transparent|studio)\s+(?:background|backdrop)', re.I)
NON_CHARACTER = re.compile(
    r'场景|空镜|道具|首帧|关键帧|画风参考|风格参考|群像|伴舞|合图|合影|多人|双人'
    r'|(?<![a-z])(?:scene|prop|keyframe|style|crowd)(?![a-z])', re.I)
ALIASES = {'square': '1:1', 'portrait': '3:4', 'vertical': '9:16',
           'landscape': '16:9', 'horizontal': '16:9'}
CHOICES = {'aspect_ratio': ('1:1', '3:4', '4:3', '9:16', '16:9'),
           'image_resolution': ('1K', '2K', '4K'), 'image_quality': ('medium', 'high')}


def image_settings(payload):
    result = {}
    for key, allowed in CHOICES.items():
        if key not in payload:
            continue
        raw = payload[key]
        if not isinstance(raw, str):
            raise ValueError(f'{key} 必须为以下选项之一：' + '、'.join(allowed))
        selected = raw.strip().upper() if key == 'image_resolution' else raw.strip().lower()
        if key == 'aspect_ratio':
            selected = ALIASES.get(selected, selected.replace('：', ':'))
        if selected not in allowed:
            raise ValueError(f'{key} 必须为以下选项之一：' + '、'.join(allowed))
        result[key] = selected
    return result


def is_character(design):
    labels = ' '.join(str(design.get(key) or '') for key in ('kind', 'role_tag', 'title'))
    return (design.get('layer_role') in ('lead', 'supporting') and not NON_CHARACTER.search(labels))


def pure_backdrop(body):
    clean = re.sub(
        r'(?:背景[为是][^，,。；;\n]+|虚化的[^，,。；;\n]*(?:背景|草原|羊群|街景|室内)[^，,。；;\n]*)[，,。；;]?',
        lambda match: match[0] if CLEAN_BACKDROP.search(match[0]) else '', body)
    changed = clean != body
    if changed:
        clean = clean.strip(' ，,；;\n')
    authored = clean.removesuffix('\n' + CHARACTER_BACKDROP)
    if CLEAN_BACKDROP.search(authored):
        clean = authored
    elif not CLEAN_BACKDROP.search(clean):
        clean = (clean + '\n' + CHARACTER_BACKDROP).strip()
    warning = '已清除角色定妆中的实景背景描述；定妆采用纯净背景' if changed else None
    return clean, warning


def apply(design, payload, state, *, updating=False):
    from .orchestrator import _BINDING_HEADER, _sync_design_prompt_refs
    before = deepcopy(design)
    if 'ratio' in payload and 'aspect_ratio' not in payload:
        payload = {**payload, 'aspect_ratio': payload['ratio']}
    settings = image_settings(payload)
    design.update(settings)
    ratio = state.get('aspect_ratio') or '16:9'
    if is_character(design):
        body = _BINDING_HEADER.sub('', design.get('prompt') or '').strip()
        sheet = re.search(r'三视图|四视图|多视角|正、侧、背', str(design.get('title') or '') + ' ' + body)
        ratio = '16:9' if sheet else '3:4'
        clean, warning = pure_backdrop(body)
        if warning:
            design['backdrop_warning'] = warning
        elif payload.get('prompt'):
            design.pop('backdrop_warning', None)
        if clean != body:
            design['prompt'] = _sync_design_prompt_refs(clean, design.get('ref_images') or [])
        if updating and payload.get('prompt'):
            replaced = design.get('replaces_pack_id')
            for character in state.get('bound_characters') or []:
                if not str(character.get('pack_id')).startswith('adhoc_'):
                    continue
                name = character.get('canonical_name')
                matches = (character['pack_id'] == replaced if replaced else name and any(
                    str(design.get(key) or '').startswith(name) for key in ('title', 'role_tag')))
                if matches:
                    character['appearance_features'] = clean.removesuffix(CHARACTER_BACKDROP).strip()[:160]
                    break
    for key, default in (('aspect_ratio', ratio), ('image_resolution', '2K'), ('image_quality', 'high')):
        marker = 'uses_default_' + key
        if key in settings:
            design.pop(marker, None)
        elif key not in design or (key == 'aspect_ratio' and design.get(marker)):
            design[marker] = True
            design[key] = default
    design['image_settings_version'] = IMAGE_SETTINGS_VERSION
    return design != before


def pending(state):
    designs = state.get('design_image_stage') or []
    if len(designs) > value('GENERATION_SCOPE_TARGET_LIMIT'):
        raise ValueError('设计图数量超过本次计划上限')
    return [item for item in designs if item.get('enabled', True) and item.get('status') != 'completed'
            and not item.get('active_task_id')]


def normalize_pending(state):
    changed = False
    for design in pending(state):
        changed = apply(design, {}, state) or changed
    return changed


def patch(state, payload):
    settings = image_settings(payload)
    if not settings:
        raise ValueError('image_settings 请至少提供 aspect_ratio、image_resolution 或 image_quality')
    eligible = {item['design_id']: item for item in pending(state)}
    if 'design_ids' in payload:
        ids = payload['design_ids']
        if (not isinstance(ids, list) or len(ids) > value('GENERATION_SCOPE_TARGET_LIMIT')
                or any(not isinstance(ident, str) or ident not in eligible for ident in ids)
                or len(set(ids)) != len(ids)):
            raise ValueError('design_ids 只能包含当前未完成、已启用且没有原任务待核对的设计图')
        targets = [eligible[ident] for ident in dict.fromkeys(ids)]
    else:
        targets = list(eligible.values())
    if not targets:
        raise ValueError('没有可修改的设计图；请先添加设计图或核对原任务')
    for design in targets:
        apply(design, settings, state)


def route_params(design, route, policy, aspect_ratio, ref_urls):
    aliases = policy.get('image_model_frontend_aliases', {})
    fields = route.get('updream_field_map') or policy.get('updream_field_map', {}).get('image', {})
    model = aliases.get(route['model'], route['model'])
    params = {**route.get('params', {}),
              fields.get('aspect_ratio') or fields.get('aspect_ratio_field', 'ratio'):
                  design.get('aspect_ratio') or design.get('ratio') or aspect_ratio}
    resolution = None if design.get('uses_default_image_resolution') else design.get('image_resolution')
    quality = None if design.get('uses_default_image_quality') else design.get('image_quality')
    resolution_key = fields.get('resolution') or fields.get('resolution_field', 'image_resolution')
    params[resolution_key] = resolution or params.get(resolution_key) or '2K'
    if quality and ('quality' in fields or 'quality_field' in fields or 'image_quality' in params):
        params[fields.get('quality') or fields.get('quality_field') or 'image_quality'] = quality
    if ref_urls:
        params[fields.get('ref_images') or fields.get('ref_images_field', 'reference_images')] = ref_urls
    return model, params


def estimated_credits(design, policy, fallback):
    prices = policy.get('credit_estimates', {}).get('image_per_task_by_resolution')
    if not prices:
        return fallback
    route = (design.get('adapter_routes') or {}).get('primary')
    if not route:
        # A plan may still lack compiled routes while it is being assembled.
        from .generation_models import image_route
        route = image_route(policy['generation_settings']['image']['model'])
    size = quote_settings(design, route, policy, None)['image_resolution']
    return prices.get(size, fallback)


def quote_settings(design, route, policy, aspect_ratio):
    """Public settings come from the same frozen route used for submission."""
    _, params = route_params(design, route, policy, aspect_ratio, [])
    fields = route.get('updream_field_map') or policy.get('updream_field_map', {}).get('image', {})
    return {
        'aspect_ratio': params.get(fields.get('aspect_ratio') or fields.get('aspect_ratio_field', 'ratio')),
        'image_resolution': params.get(fields.get('resolution') or fields.get('resolution_field', 'image_resolution')),
        'image_quality': params.get(fields.get('quality') or fields.get('quality_field', 'image_quality')),
    }

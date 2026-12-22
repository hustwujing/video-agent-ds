"""Validate partial media requirements without reading prompts or contacting providers."""

from .media_capabilities import REQUIREMENT_FIELDS, capabilities, upper_bound_unverified


_FIELDS = {
    'mode': (str, '生成模式'),
    'duration_sec': (int, '时长（秒）'),
    'aspect_ratio': (str, '画幅比例'),
    'resolution': (str, '分辨率'),
    'quality': (str, '图片质量'),
    'enable_audio': (bool, '生成声音'),
    'reference_images': (int, '参考图片数量'),
    'reference_videos': (int, '参考视频数量'),
    'reference_audios': (int, '参考音频数量'),
    'prompt_length': (int, '提示词长度'),
}
_TYPES = {int: '整数', str: '字符串', bool: '布尔值'}


def _issue(code: str, message: str, field: str, actual=None, limit=None) -> dict:
    return {'code': code, 'message': message, 'field': field, 'actual': actual, 'limit': limit}


def _result(issues: list, unverified=()) -> dict:
    return {'valid': not issues, 'issues': issues, 'unverified': list(unverified)}


def _check(field: str, value, limit: dict | None, candidate: bool) -> dict | None:
    expected, title = _FIELDS[field]
    if type(value) is not expected:
        return _issue('invalid_type', f'{title}须为{_TYPES[expected]}', field, limit=limit)
    # JSON interoperable integer bounds also prevent enormous values in evidence or logs.
    if expected is int and not -(2**53 - 1) <= value <= 2**53 - 1:
        return _issue('invalid_integer', f'{title}超出安全整数范围', field, limit=limit)
    if limit is None:
        return _issue('unsupported_field', f'当前模型不支持设置{title}', field)
    if 'choices' in limit:
        if value in limit['choices']:
            return None
        reason = '尚无匹配的实测记录' if candidate else '不在可选范围内'
        # The input may contain arbitrary text or credentials instead of an enum.
        actual = None if expected is str else value
        return _issue('unverified_choice' if candidate else 'invalid_choice',
                      title + reason, field, actual, limit)
    low, high = limit['min'], limit['max']
    if value < low or (high is not None and value > high):
        bounds = f'至少为 {low}' if high is None else f'须在 {low} 到 {high} 之间'
        return _issue('out_of_range', f'{title}为 {value}，{bounds}', field, value, limit)
    return None


def _effective_limits(info: dict, values: dict) -> dict:
    limits = info['limits'].copy()
    mode = values.get('mode')
    if type(mode) is str and mode in info['modes']:
        limits.update(info['mode_limits'][mode])
    for condition in info['conditions']:
        if all(type(values.get(k)) is type(v) and values[k] == v for k, v in condition['when'].items()):
            limits.update(condition['limits'])
    return limits


def matching_samples(samples, requirements):
    """Only for validated fields. Never combine choices from different verified rows."""
    return [s for s in samples if all(s[key] == v for key, v in requirements.items() if key != 'prompt_length')]


def validate(role: str, model: str, requirements: dict, *, route: str | None = None, offer=None) -> dict:
    """Match only supplied fields. A match grants no execution or billing authority."""
    if type(requirements) is not dict or len(requirements) > len(REQUIREMENT_FIELDS):
        return _result([_issue('invalid_requirements', '请提供限定字段的参数对象', 'requirements',
                               limit={'max_fields': len(REQUIREMENT_FIELDS)})])
    if any(type(key) is not str or key not in REQUIREMENT_FIELDS for key in requirements):
        return _result([_issue('unknown_field', '包含未登记的生成参数', 'requirements',
                               limit={'fields': list(REQUIREMENT_FIELDS)})])
    info = capabilities(role, model, route=route, offer=offer)
    if not info['known']:
        return _result([_issue('unknown_binding', '媒体类型、模型或路线未登记或不匹配', 'model')])

    limits = _effective_limits(info, requirements)
    issues = []
    unverified = []
    for field, value in requirements.items():
        rule = limits.get(field)
        problem = _check(field, value, rule, info['candidate'])
        if problem:
            issues.append(problem)
        elif upper_bound_unverified(rule):
            unverified.append(field)

    if 'samples' in info and not issues:
        # A matching resolution and a matching ratio may come from different cases.
        samples = info['samples']
        if not matching_samples(samples, requirements):
            issues.append(_issue('unverified_combination', '尚无同时满足这些参数的实测样本',
                                 'requirements', limit={'samples': samples}))
    return _result(issues, unverified)

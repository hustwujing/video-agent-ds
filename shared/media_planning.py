"""Five transport-independent, read-only operations. Never submit or select on behalf of a user."""
from . import media_capabilities, media_quote, media_recommendation, media_validation
from .credit_pricing import credit_units
from .errors import Failure, OperationError
from .runtime_config import value


FIELDS = {
    'media_list_models': ('role',),
    'media_get_capabilities': ('role', 'model'),
    'media_validate': ('role', 'model', 'requirements'),
    'media_estimate_cost': ('role', 'model', 'requirements', 'count'),
    'media_recommend_models': ('role', 'model', 'requirements', 'count', 'preference', 'budget'),
}
PREFERENCES = ('balanced', 'economy', 'speed', 'quality')


def invalid(message):
    return OperationError(Failure('media_query_invalid', message, 'input_validation',
                                  '请检查模型、规格及数量。查询不提交生成任务。'))


def check(name, args):
    if (name not in FIELDS or type(args) is not dict or len(args) > len(FIELDS[name])
            or not args.keys() <= set(FIELDS[name]) or args.get('role') not in ('image', 'video')):
        raise invalid('请指定 image 或 video 并使用查询支持的字段')
    if 'model' in args and (type(args['model']) is not str or not 1 <= len(args['model']) <= 120):
        raise invalid('请从目录中选择模型')
    count = args.get('count', 1)
    if type(count) is not int or not 1 <= count <= value('GENERATION_SCOPE_TARGET_LIMIT'):
        raise invalid('单次生成数量超出计划限制')
    if args.get('preference', 'balanced') not in PREFERENCES:
        raise invalid('请选择综合、价格、速度或质量偏好')
    if 'budget' in args:
        try:
            if type(args['budget']) is not str:
                raise ValueError
            credit_units(args['budget'])
        except ValueError:
            raise invalid('预算须为非负积分，最多四位小数') from None
    requirements = args.get('requirements', {})
    if (type(requirements) is not dict or len(requirements) > len(media_capabilities.REQUIREMENT_FIELDS)
            or not requirements.keys() <= set(media_capabilities.REQUIREMENT_FIELDS)
            or any(type(v) not in (int, str, bool) or (isinstance(v, str) and len(v) > 80)
                   for v in requirements.values())):
        raise invalid('规格仅接受模型能力目录列出的参数，不要提交正文、凭据或素材链接')
    if name in ('media_validate', 'media_estimate_cost') and not requirements:
        raise invalid('请至少提供一项待核对的生成规格')


def query(catalog, name, args):
    check(name, args)
    if catalog.role != args['role']:
        raise invalid('模型目录与生成类型不同')
    result = catalog.summary()
    if name == 'media_list_models':
        return dict(result, models=list(catalog.models))
    fields = args.get('requirements', {})
    requirements = {key: fields[key] for key in media_capabilities.REQUIREMENT_FIELDS if key in fields}
    result['checked_fields'] = list(requirements)
    count = args.get('count', 1)
    if name == 'media_recommend_models':
        matches = media_recommendation.recommend(
            catalog, requirements, model=args.get('model'), preference=args.get('preference', 'balanced'),
            count=count, budget=credit_units(args['budget']) if 'budget' in args else None)
        return {**result, **matches}
    model = catalog.require(args.get('model'))
    result.update(model=model, requires_selection=model != catalog.current)
    offer = catalog.offer(model)
    if offer is not None:
        result['provider'] = offer.route.provider
    if name == 'media_get_capabilities':
        return dict(result, capabilities=media_capabilities.capabilities(catalog.role, model, offer=offer))
    checked = media_validation.validate(catalog.role, model, requirements, offer=offer)
    result.update(checked)
    if name == 'media_estimate_cost' and checked['valid']:
        result['estimate'] = media_quote.preview(catalog.role, model, requirements, count, offer=offer)
    return result

"""Director transport only. The shared planner cannot persist approvals or submit."""
from shared import db, media_catalog, media_planning, turns


NAMES = frozenset(media_planning.FIELDS)
_DESCRIPTIONS = {
    'media_list_models': '查可选模型。',
    'media_get_capabilities': '查规格限制。',
    'media_validate': '校验规格。',
    'media_estimate_cost': '预估同规格积分。',
    'media_recommend_models': '按需求推荐模型。',
}


def schemas(schema):
    fields = {'role': {'enum': ['image', 'video']}, 'model': {'type': 'string'},
              'requirements': {'type': 'object'}, 'count': {'type': 'integer'},
              'budget': {'type': 'string'}, 'preference': {'enum': list(media_planning.PREFERENCES)}}
    for name, keys in media_planning.FIELDS.items():
        required = ['role']
        if name in ('media_validate', 'media_estimate_cost'):
            required.append('requirements')
        yield schema(name, _DESCRIPTIONS[name], {key: fields[key] for key in keys}, required)


def call(context, name, args):
    media_planning.check(name, args)
    with db.tx() as cur:
        parent = turns.assert_running(cur, context.cid, context.turn, context.lease)
        catalog = media_catalog.read(cur, parent, args['role'])
    return media_planning.query(catalog, name, args)

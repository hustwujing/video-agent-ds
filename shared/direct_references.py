"""Host-only, version-bound reference attachments. No network while holding SQL locks."""
from dataclasses import replace
import re

from . import credit_ledger, db, direct_clips
from .direct_inputs import InputScope
from .reference_formats import INPUT_TYPES, source_limit, valid_original
from .direct_local import admitted_step, run_local, run_sql
from .direct_plan import Plan
from .errors import Failure, OperationError


MAX_REFERENCE_BYTES = 1_316_572


def changed():
    return OperationError(Failure('direct_input_changed', '参考素材已失效或版本发生变化',
                                  'input_validation', '请重新选择当前对话中的原件并确认生成方案'))


def sources(cur, owner, cid, ids, *, design_id=None, continuation=False):
    """The caller owns the parent lock. Take only bounded shared locks on completed assets."""
    if (not 1 <= len(ids) <= credit_ledger.MAX_ITEMS
            or any(type(i) is not str or not re.fullmatch('[a-f0-9]{32}', i) for i in ids)):
        raise changed()
    scope = InputScope.from_parent(dict(id=cid,owner_id=owner),owner_id=owner,conversation_id=cid)
    marks = ','.join(['%s'] * len(ids))
    cur.execute(f"""SELECT id,conversation_id,media_type,object_ref FROM assets FORCE INDEX(uk_asset_id)
                    WHERE conversation_id=%s AND id IN ({marks}) AND is_deleted=0
                    AND JSON_STORAGE_SIZE(object_ref)<=16384
                    ORDER BY id LIMIT %s FOR SHARE""", (cid,*ids,len(ids)))
    rows = cur.fetchall()
    for row in rows:
        if row['media_type'] not in INPUT_TYPES:
            raise OperationError(Failure('direct_input_format', '暂不支持此参考文件格式',
                                         'input_validation', '请改用常见图片、视频或音频文件'))
    bound = {row['id']:scope.asset(row,kind=row['media_type'].split('/')[0]) for row in rows}
    if continuation:
        from .direct_tail import MAX_SOURCE
        if design_id is not None or len(ids) != 1 or set(bound) != set(ids):
            raise changed()
        ref = bound[ids[0]].identity()
        if ref['media_type'] != 'video/mp4' or not ref['sha256'] or ref['size'] > MAX_SOURCE:
            raise changed()
        return scope,bound
    if set(bound) != set(ids):
        raise changed()
    for aid, source in bound.items():
        ref = source.identity()
        design = aid == design_id
        if ((design and ref['media_type'] != 'image/jpeg')
                or ref['size'] > (direct_clips.LIMITS['design'] if design else source_limit(ref['kind']))):
            raise changed()
    return scope,bound


def parts(entry):
    return entry if type(entry) in (tuple, list) else (entry,)


def verify(cur, owner, cid, selectors):
    if not selectors:
        return
    items = [ref for entry in selectors.values() for ref in parts(entry)]
    if any(item['source'] != 'asset' for item in items):
        raise changed()
    ids = sorted({item['asset_id'] for item in items})
    jpeg = {item['asset_id'] for item in items if item['media_type'] == 'image/jpeg'}
    if len(jpeg) > 1:
        raise changed()
    continuation = len(items) == 1 and 'continuation' in items[0]
    if continuation:
        from .direct_tail import validate
        validate(items[0], next(iter(selectors)))
        items = [{k: v for k, v in items[0].items() if k != 'continuation'}]
    scope, bound = sources(cur,owner,cid,ids,continuation=continuation, design_id=next(iter(jpeg), None))
    for item in items:
        original = bound[item['asset_id']].identity()
        if 'original' in item:
            if not valid_original(item['original'], item['kind']):
                raise changed()
            item = {**item, **item['original']}
            del item['original']
        # Completed direct uploads can have an ETag and no SHA until the first read.
        if original['sha256'] is None:
            original['sha256'] = item['sha256']
        if original != item:
            raise changed()
    return scope,bound


def _asset(plan, asset_id):
    with db.tx() as cur:
        cur.execute("""SELECT id FROM conversations WHERE id=%s AND owner_id=%s
                       AND is_deleted=0 AND deletion_state='active' FOR SHARE""",
                    (plan.conversation_id,plan.owner_id))
        if not cur.fetchone():
            raise changed()
        return sources(cur,plan.owner_id,plan.conversation_id,[asset_id])


@admitted_step
async def prepare_edit(plan, asset_id, *, store, deadline):
    """Before pricing. Host must supply an authorized owner and conversation."""
    if (type(plan) is not Plan or plan.reference is not None or plan.intent.reference_png is not None
            or plan.intent.mode != 'edit_image' or plan.route.adapter.role != 'image'):
        raise changed()
    scope,bound = await run_sql(_asset,plan,asset_id)
    loaded = await scope.async_load(bound[asset_id], store=store, max_bytes=source_limit('image'), normalize=True,
                                    deadline=deadline)
    result = replace(plan,reference=loaded)
    await run_local(result.compile)
    return result

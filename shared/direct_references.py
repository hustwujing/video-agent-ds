"""Host-only, version-bound reference attachments. No network while holding SQL locks."""
from dataclasses import replace
import re

from . import credit_ledger, db, direct_clips
from .direct_inputs import InputScope
from .direct_local import admitted_step, run_local, run_sql
from .direct_plan import Plan
from .errors import Failure, OperationError


MAX_REFERENCE_BYTES = 1_316_572


def changed():
    return OperationError(Failure('direct_input_changed', '参考素材已失效或版本发生变化',
                                  'input_validation', '请重新选择当前对话中的原件并确认生成方案'))


def sources(cur, owner, cid, ids):
    """The caller owns the parent lock. Take only bounded shared locks on completed assets."""
    if (not 1 <= len(ids) <= credit_ledger.MAX_ITEMS
            or any(type(i) is not str or not re.fullmatch('[a-f0-9]{32}', i) for i in ids)):
        raise changed()
    scope = InputScope.from_parent(dict(id=cid,owner_id=owner),owner_id=owner,conversation_id=cid)
    marks = ','.join(['%s'] * len(ids))
    cur.execute(f"""SELECT id,conversation_id,media_type,object_ref FROM assets FORCE INDEX(uk_asset_id)
                    WHERE conversation_id=%s AND id IN ({marks}) AND is_deleted=0
                    AND media_type IN ('image/png','video/mp4','audio/wav','audio/x-wav') AND JSON_STORAGE_SIZE(object_ref)<=16384
                    ORDER BY id LIMIT %s FOR SHARE""", (cid,*ids,len(ids)))
    bound = {row['id']:scope.asset(row,kind=row['media_type'].split('/')[0]) for row in cur.fetchall()}
    if set(bound) != set(ids) or any(x.identity()['size'] > direct_clips.LIMITS[x.identity()['kind']]
                                        for x in bound.values()):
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
    scope, bound = sources(cur,owner,cid,ids)
    for item in items:
        original = bound[item['asset_id']].identity()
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
    loaded = await scope.async_load(bound[asset_id], store=store, max_bytes=MAX_REFERENCE_BYTES,
                                    deadline=deadline)
    result = replace(plan,reference=loaded)
    await run_local(result.compile)
    return result

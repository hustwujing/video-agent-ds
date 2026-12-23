"""Bridge director tools to server-owned direct generation. Never accept routes from tool JSON."""
import asyncio
from dataclasses import replace
from threading import BoundedSemaphore
from time import monotonic

from shared import (db, direct_clips, direct_admission, direct_channel, direct_references,
                    direct_story, direct_takes, direct_workspace, generation_scope, turns, reference_formats, direct_gesture, direct_design)
from shared.business import checked_id, run_id
from shared.direct_local import CapacityBusy, admitted_step, run_local, run_sql
from shared.errors import Failure, OperationError
from shared.media_routes import RouteChoice
from shared.runtime_config import allocation, value


_SLOTS = BoundedSemaphore(allocation('CLUSTER_DIRECTOR_CONCURRENCY', 'DSH_WORKER_COUNT')
                          if value('DSH_WORKER_COUNT') else 0)


def _source(host, selected, args, approval):
    with db.tx() as cur:
        parent = turns.assert_running(cur, host.cid, host.turn, host.lease)
        if approval:
            cur.execute("""SELECT status,scope,consumed_job_id FROM approvals
                           WHERE id=%s AND conversation_id=%s AND run_id=%s AND phase=%s AND is_deleted=0""",
                        (approval, host.cid, selected, args['phase']))
            row = cur.fetchone()
            scope = db.decode(row['scope']) if row else None
            # Target order follows the frozen batch. Reference order inside each target is immutable.
            ids = args.get('shot_ids')
            if (type(scope) is not dict or 'direct_batch' not in scope
                    or type(scope.get('shot_ids')) is not list or type(ids) is not list
                    or not 0 < len(ids) == len(scope['shot_ids']) <= value('GENERATION_SCOPE_TARGET_LIMIT')
                    or any(type(name) is not str or not 1 <= len(name) <= 96 for name in ids)
                    or sorted(ids) != scope['shot_ids']):
                raise direct_admission._changed()
            if row['status'] == 'consumed':
                cur.execute("""SELECT id AS job_id,status FROM media_jobs WHERE id=%s
                               AND conversation_id=%s AND kind='run_generation' AND is_deleted=0""",
                            (row['consumed_job_id'], host.cid))
                receipt = cur.fetchone()
                if not receipt:
                    raise direct_admission._changed()
                return parent, receipt
            if row['status'] != 'approved':
                raise direct_admission._changed()
            direct_admission.require_open(cur, scope)
        return parent, None


def _sources(host, owner, story):
    with db.tx() as cur:
        parent = turns.assert_running(cur, host.cid, host.turn, host.lease)
        if parent['owner_id'] != owner:
            raise direct_references.changed()
        generation_scope.require_current(cur, host.cid, story.plans[0].run_id, story.frozen)
        ids = sorted({aid for entry in story.asset_ids.values() for aid in direct_references.parts(entry)})
        scope, bound = direct_references.sources(cur, owner, host.cid, ids,
                                                 continuation=bool(story.continuation),
                                                 design_id=story.design.asset if story.design else None)
        if story.continuation:
            source = story.continuation
            source.verify(cur, owner, host.cid, story.plans[0].run_id, bound[source.asset].identity())
        if story.design:
            story.design.verify(cur, owner, host.cid, story.plans[0].run_id, bound[story.design.asset].identity())
        return scope, bound


def _sale(plans, registry, choice, manifest, frozen, design=None, continuation=None):
    sale = direct_admission.Sale.from_plans(plans, registry, choice, design=design, continuation=continuation)
    return replace(sale, workspace_digest=db.fingerprint(manifest), expected_scope=db.fingerprint(frozen))


@admitted_step
async def _compile(host, parent, selected, args, offers, deadline):
    manifest = await run_local(db.decode, parent['workspace'])
    if type(manifest) is not dict or len(manifest) > value('CONVERSATION_WORKSPACE_MAX_FILES'):
        raise direct_admission._changed()
    owner = parent['owner_id']
    state = await direct_workspace.read_state(host.store, manifest.get(f'runs/{selected}/run_state.json'),
                                              deadline=deadline)
    phase, ids = args['phase'], args.get('shot_ids')
    role, targets = direct_story.select(state, phase, ids)
    if role == 'video':
        host.require_filled_script(state, dict(args, shot_ids=list(targets), phase='batch'))
    choices = state.get('generation_settings')
    if type(choices) is not dict or type(choices.get(role)) is not dict:
        raise direct_admission._changed()
    settings = choices[role]
    offer = offers.resolve(role, settings.get('model'), settings.get('provider'))
    story = await run_local(direct_story.build, state, manifest, host.root, run_id=selected, phase=phase,
                            shot_ids=ids, owner_id=owner, conversation_id=host.cid, route=offer.route,
                            policy_for=offer.policy_for, ttl_seconds=offer.ttl_seconds)
    await run_local(direct_takes.reserve, state, manifest, targets)
    plans = story.plans
    if story.asset_ids:
        scope, bound = await run_sql(_sources, host, owner, story)
        # Each authorized asset is fetched once, even when several designs share it.
        reference_limit = max(reference_formats.source_limit(s.identity()['kind']) for s in bound.values())
        if story.continuation:
            from shared import direct_tail
            reference_limit = direct_tail.MAX_SOURCE
        limit = min(value('MAX_UPLOAD_BYTES'), max(reference_limit, value('STORYBOARD_REVISION_STATE_BYTES')))
        if sum(source.identity()['size'] for source in bound.values()) > limit:
            raise ValueError('本批参考素材超过读取上限，请分批确认')
        decoders = {}
        if role == 'video':
            for plan in plans:
                profile = direct_clips.decoder(offer.route.ref.route_id, plan.intent)
                for aid in story.asset_ids.get(plan.target, ()):
                    if decoders.setdefault(aid, profile) != profile:
                        raise ValueError('同一附件不能用于不兼容的原片规格，请核对时长和参考素材')
        loaded = {}
        for aid, source in bound.items():
            if story.continuation:
                loaded[aid] = await direct_tail.load(scope, source, story.continuation, store=host.store, deadline=deadline)
                continue
            route = decoders.get(aid)
            normalize = not story.design and route != direct_gesture.MODE
            kind = source.identity()['kind']
            loaded[aid] = await scope.async_load(
                source, store=host.store, deadline=deadline, normalize=normalize,
                max_bytes=(reference_formats.source_limit(kind) if normalize
                           else direct_clips.LIMITS['design' if story.design else kind]),
                clip_route=route)

        def attach(plan):
            selected = story.asset_ids.get(plan.target)
            if not selected:
                return plan
            if type(selected) is tuple:
                return replace(plan, reference=tuple(loaded[aid] for aid in selected))
            return replace(plan, reference=loaded[selected])
        plans = tuple(attach(plan) for plan in plans)
    choice = RouteChoice(role=role, selection_revision=settings['selection_revision'], explicit=offer.route.ref)
    sale = await run_local(_sale, plans, offers.registry, choice, manifest, story.frozen, story.design, story.continuation)
    notice = direct_design.plan_notice(state, targets) if role == 'image' else ''
    return sale, offer.valid_seconds, notice


async def _load(*args):
    seconds = value('TRANSFER_SECONDS')
    async with asyncio.timeout(seconds):
        return await _compile(*args, monotonic() + seconds)


def prepare(host, selected, args, *, preview=False, submit=False):
    selected = run_id(selected)
    approval = checked_id(args.get('approval_id')) if submit else None
    parent, receipt = _source(host, selected, args, approval)
    if receipt:
        return receipt
    if not _SLOTS.acquire(blocking=False):
        raise OperationError(Failure('direct_input_busy', '生成报价暂时繁忙', 'input_validation', '请稍后重试'))
    try:
        sale, valid, notice = asyncio.run(_load(host, parent, selected, args, direct_channel.current()))
    except direct_design.ReferenceCombinationError as error:
        raise OperationError(Failure('video_reference_combination', str(error), 'input_validation',
                                     '当前组合未进入试拍报价，请先核对平台支持的参考组合')) from error
    except CapacityBusy as error:
        raise OperationError(Failure('direct_input_busy', '生成报价暂时繁忙', 'input_validation', '请稍后重试')) from error
    except TimeoutError as error:
        raise OperationError(Failure('direct_input_timeout', '读取生成方案超时', 'input_validation',
                                     '请稍后重试，未提交新任务')) from error
    finally:
        _SLOTS.release()
    if preview:
        with db.tx() as cur:
            current = turns.assert_running(cur, host.cid, host.turn, host.lease)
            prepared = generation_scope.read(cur, host.cid, selected)
            if prepared['plan_version'] != sale.batch.revision:
                raise direct_admission._changed()
            frozen = generation_scope.freeze(prepared, sale.batch.domain, args['phase'], list(sale.batch.targets))
            sale.verify(cur, current, frozen)
        quote = direct_admission.public_quote(sale, None, args['phase'])
        if notice:
            quote['video_preflight_notice'] = notice
        return quote
    if submit:
        return direct_admission.enqueue(host.cid, host.lease, host.turn, approval, args['phase'], sale)
    return direct_admission.request(host.cid, host.lease, host.turn, args['phase'], sale, valid_seconds=valid, video_notice=notice)

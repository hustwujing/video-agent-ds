"""Bridge director tools to server-owned direct generation. Never accept routes from tool JSON."""
import asyncio
from contextlib import ExitStack
from dataclasses import replace
from threading import BoundedSemaphore
from time import monotonic

from shared import (db, direct_admission, direct_channel, direct_inputs, direct_references,
                    direct_story, generation_scope, run_state, turns)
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
            if (type(scope) is not dict or 'direct_batch' not in scope
                    or type(scope.get('shot_ids')) is not list or scope['shot_ids'] != args.get('shot_ids')):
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
        return direct_references.sources(cur, owner, host.cid, sorted(set(story.asset_ids.values())))


async def _state(ref, store, deadline):
    if (type(ref) is not dict or type(ref.get('size')) is not int or not 0 < ref['size'] <= run_state.HARD_BYTES
            or not direct_inputs._digest(ref.get('sha256')) or ref.get('storage') is not None):
        raise OperationError(Failure('direct_input_invalid', '当前方案文件缺失或版本无效',
                                     'input_validation', '请重新读取已保存的方案后重试'))
    stack = ExitStack()
    try:
        path = await run_local(direct_inputs._temporary_path, stack, ref['size'])
        await direct_inputs._fetch_input(store, ref, path, deadline)
        _, _, data, _ = await run_local(direct_inputs._read_input, stack, path, ref, ref['sha256'])
        return await run_local(run_state.decode, data)
    except (CapacityBusy, TimeoutError):
        raise
    except OSError as error:
        raise OperationError(Failure('direct_input_read', '当前方案文件暂不可读',
                                     'input_validation', '请稍后重试，未提交新任务')) from error
    except (ValueError, RecursionError) as error:
        raise OperationError(Failure('direct_input_invalid', '方案文件格式无效',
                                     'input_validation', '请核对原方案版本后重新确认')) from error
    finally:
        await run_local(stack.close)


def _sale(plans, registry, choice, manifest, frozen):
    sale = direct_admission.Sale.from_plans(plans, registry, choice)
    return replace(sale, workspace_digest=db.fingerprint(manifest), expected_scope=db.fingerprint(frozen))


@admitted_step
async def _compile(host, parent, selected, args, offers, deadline):
    manifest = await run_local(db.decode, parent['workspace'])
    if type(manifest) is not dict or len(manifest) > value('CONVERSATION_WORKSPACE_MAX_FILES'):
        raise direct_admission._changed()
    owner = parent['owner_id']
    state = await _state(manifest.get(f'runs/{selected}/run_state.json'), host.store, deadline)
    phase, ids = args['phase'], args.get('shot_ids')
    role, targets = direct_story.select(state, phase, ids)
    if role == 'video':
        host.require_filled_script(state, dict(args, shot_ids=list(targets), phase='batch'))
    choices = state.get('generation_settings')
    if type(choices) is not dict or type(choices.get(role)) is not dict:
        raise direct_admission._changed()
    settings = choices[role]
    offer = offers.resolve(role, settings.get('model'))
    story = await run_local(direct_story.build, state, manifest, host.root, run_id=selected, phase=phase,
                            shot_ids=ids, owner_id=owner, conversation_id=host.cid, route=offer.route,
                            policy_for=offer.policy_for, ttl_seconds=offer.ttl_seconds)
    plans = story.plans
    if story.asset_ids:
        scope, bound = await run_sql(_sources, host, owner, story)
        # Each authorized asset is fetched once, even when several designs share it.
        limit = min(value('MAX_UPLOAD_BYTES'), max(direct_references.MAX_REFERENCE_BYTES,
                                                   value('STORYBOARD_REVISION_STATE_BYTES')))
        if sum(source.identity()['size'] for source in bound.values()) > limit:
            raise ValueError('本批参考图超过读取上限，请分批确认')
        loaded = {}
        for aid, source in bound.items():
            loaded[aid] = await scope.async_load(source, store=host.store, deadline=deadline,
                                                max_bytes=direct_references.MAX_REFERENCE_BYTES)
        plans = tuple(replace(p, reference=loaded.get(story.asset_ids.get(p.target))) for p in plans)
    choice = RouteChoice(role=role, selection_revision=settings['selection_revision'], explicit=offer.route.ref)
    sale = await run_local(_sale, plans, offers.registry, choice, manifest, story.frozen)
    return sale, offer.valid_seconds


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
        sale, valid = asyncio.run(_load(host, parent, selected, args, direct_channel.current()))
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
        return direct_admission.public_quote(sale, None, args['phase'])
    if submit:
        return direct_admission.enqueue(host.cid, host.lease, host.turn, approval, args['phase'], sale)
    return direct_admission.request(host.cid, host.lease, host.turn, args['phase'], sale, valid_seconds=valid)

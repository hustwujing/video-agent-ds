"""Attach settled assets to a V6 plan. No provider operation or credit write here."""
import asyncio
from dataclasses import dataclass
import logging
from time import monotonic

from shared import (db, direct_takes, direct_workspace, generation_scope, media,
                    media_workspace, workspace_projection)
from shared.direct_local import CapacityBusy, admitted_step, run_local
from shared.errors import OperationError
from shared.error_diagnostics import exception_details, report
from shared.runtime_config import value


@dataclass(frozen=True, repr=False)
class Source:
    key: str
    workspace: dict
    scope: dict
    assets: dict
    original: dict


@dataclass(frozen=True, repr=False)
class Prepared:
    source: Source
    generation: dict
    encoded: str
    changes: dict


@dataclass(frozen=True)
class Unavailable:
    code: str
    retry: bool = False
    busy: bool = False


def capture(cur, job, args, assets):
    """Under the conversation and job fences. Values are bounded by original admission."""
    cid, rid = job['conversation_id'], job['run_id']
    key = f'runs/{rid}/run_state.json'
    draft = db.decode(job['draft_workspace']) or {}
    if not draft.get(key):
        return Unavailable('direct_plan_missing')
    cur.execute('SELECT workspace FROM conversations WHERE id=%s AND owner_id=%s AND is_deleted=0',
                (cid, job['owner_id']))
    workspace = db.decode(cur.fetchone()['workspace']) or {}
    cur.execute("""SELECT scope FROM approvals WHERE id=%s AND conversation_id=%s AND run_id=%s
                   AND consumed_job_id=%s AND status='consumed' AND is_deleted=0""",
                (args['approval_id'], cid, rid, job['id']))
    row = cur.fetchone()
    scope = db.decode(row['scope']) if row else {}
    try:
        generation = generation_scope.read(cur, cid, rid)
    except ValueError:
        return Unavailable('direct_plan_changed')
    if (draft[key] != workspace.get(key) or 'direct_batch' not in scope
            or scope.get('quote_digest') != args['quote_digest']
            or scope.get('shot_ids') != args['shot_ids'] or scope.get('phase') != args['phase']
            or scope.get('domain') != job['generation_domain']
            or not generation_scope.matches(generation, scope)):
        return Unavailable('direct_plan_changed')
    return Source(key, workspace, scope, assets, draft[key])


def _apply(job, source, state, root):
    # V6 templates may serialize an absent conversation as null. direct_takes
    # rechecks the original batch, job, run and all authored owner IDs together.
    if not generation_scope.matches(generation_scope.prepare(
            state, source.workspace, retained=True), source.scope):
        raise ValueError('直连结果与原计划不一致')
    updated, manifest = direct_takes.apply(state, dict(source.workspace), root, job, source.assets)
    if (updated.get('plan_version') != source.scope['direct_plan_version']
            or updated.get('run_id') != job['run_id']
            or any(manifest.get(k) != v for k, v in source.workspace.items())):
        raise ValueError('不能覆盖既有计划版本')
    return updated, manifest


def _compile(source, updated, manifest, ref):
    manifest[source.key] = ref
    encoded = media_workspace.bounded(manifest)
    changes = {k: v for k, v in manifest.items() if source.workspace.get(k) != v}
    if len(changes) > value('MEDIA_WORKSPACE_WRITE_LIMIT'):
        raise ValueError('直连计划变更超出发布上限')
    generation = generation_scope.prepare(updated, manifest, retained=True)
    return Prepared(source, generation, encoded, changes)


@admitted_step
async def _prepare(job, source, runtime):
    seconds = value('TRANSFER_SECONDS')
    deadline = monotonic() + seconds
    async with asyncio.timeout(seconds):
        state = await direct_workspace.read_state(runtime.store, source.original, deadline=deadline)
        updated, manifest = await run_local(_apply, job, source, state, runtime.root)
        ref = await direct_workspace.write_state(runtime.store, updated, deadline=deadline)
        return await run_local(_compile, source, updated, manifest, ref)


async def prepare(job, source, runtime):
    try:
        if runtime is None:
            return Unavailable('direct_plan_storage', retry=True)
        return await _prepare(job, source, runtime)
    except CapacityBusy:
        return Unavailable('direct_plan_busy', busy=True)
    except (ValueError, KeyError, TypeError, RecursionError, OperationError, OSError) as exc:
        code = exc.failure.code if isinstance(exc, OperationError) else 'direct_plan_publish'
        report('media.direct.plan_update_failed', level=logging.ERROR, error_type=type(exc).__name__,
               error_code=code, **exception_details(exc))
        return Unavailable(code, retry=isinstance(exc, (OperationError, OSError)))


def commit(cur, job, current, prepared):
    """Return 'waiting' for a durable retry, otherwise the public outcome."""
    if isinstance(current, Unavailable):
        prepared = current
    elif isinstance(prepared, Prepared) and prepared.source != current:
        prepared = Unavailable('direct_plan_race', retry=True)
    if isinstance(prepared, Unavailable):
        if prepared.busy or (prepared.retry and job['collection_retries'] < value('MEDIA_COLLECTION_RETRIES')):
            media.pause_owned(cur, job, value('MEDIA_COLLECTION_RETRY_SECONDS'), 'await_provider',
                              collection_retry=not prepared.busy, event_stage='archive_retry')
            return 'waiting'
        return prepared
    cid = job['conversation_id']
    cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s AND owner_id=%s AND is_deleted=0',
                (prepared.encoded, cid, job['owner_id']))
    workspace_projection.apply_changes(cur, cid, prepared.changes)
    generation_scope.sync(cur, cid, prepared.generation, source_job_id=job['id'],
                          source_targets=list(current.assets) if job['generation_domain'] == 'image' else [])
    return 'attached'

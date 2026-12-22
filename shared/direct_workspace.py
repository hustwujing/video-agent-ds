"""One immutable portable Take snapshot. The caller owns authorization and the final workspace CAS."""
import asyncio
from contextlib import ExitStack
import json
import math
import os
import stat
from time import monotonic

from . import direct_inputs, run_state, storyboard_storage
from .business import run_id
from .direct_local import CapacityBusy, limit_io, run_local, run_storage
from .direct_storage import transfer
from .error_diagnostics import exception_details, report
from .errors import Failure, OperationError
from .objects import ObjectStore, digest
from .runtime_config import value
from .transfers import remaining


def _require(condition):
    if not condition:
        raise ValueError('invalid workspace snapshot')


def _reference(ref):
    # Never forward optional manifest metadata or let it select another origin.
    _require(type(ref) is dict and ref.get('storage') is None and 'prefix' not in ref
             and 'object_id' not in ref and 'etag' not in ref
             and type(ref.get('size')) is int and 0 < ref['size'] <= run_state.HARD_BYTES
             and direct_inputs._digest(ref.get('sha256')))
    return dict(sha256=ref['sha256'], size=ref['size'])


def _unique(pairs):
    row = dict(pairs)
    _require(len(row) == len(pairs))
    return row


def _finite(token):
    number = float(token)
    _require(math.isfinite(number))
    return number


def _verify(path, ref, original):
    with ExitStack() as stack:
        _, _, data, _ = direct_inputs._read_input(stack, path, ref, ref['sha256'])
    # Same envelope as run_state.decode, with no ambiguous key or nonfinite value.
    run_state.check_structure(data)
    state = json.loads(data.decode('utf-8'), object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite)
    _require(type(state) is dict)
    run_id(state.get('run_id'))
    if original is not None:
        _require(state == original)
        return ref
    return state


def _prepare(path, state):
    _require(type(state) is dict and 'generation_auth' not in state and 'generation_execution' not in state)
    run_id(state.get('run_id'))
    # This is recovery of an already admitted result. Retain the protocol hard
    # bound even after the limit for new approvals has been lowered.
    run_state.write(path, state, recovery=True)
    return _reference(digest(path))


def _private(store):
    _require(type(store) is ObjectStore and store.profile is None and not store.prefix
             and store.bucket == os.getenv('XIAOBAI_BOS_BUCKET'))


def _fixture(store, method, ref, path, end):
    """No-bucket tests only. Keep the existing killable transfer helper off the event loop."""
    _private(store)
    _require(not store.bucket)
    source = store.local / store.key(ref)
    if method == 'GET':
        info = source.lstat()
        _require(stat.S_ISREG(info.st_mode) and info.st_size == ref['size'])
    elif source.exists():
        # Preserve a conflicting object. A fresh GET must prove the old content.
        return
    returned = storyboard_storage.run(store, method.lower(), path, deadline=end, purpose='plan_upload',
                                      ref=ref if method == 'GET' else None)
    _require(returned == ref)


async def _exchange(store, method, ref, path, end):
    remaining(end)
    _private(store)
    if store.bucket:
        await transfer(store, method, ref, path, end)
    else:
        await run_storage(_fixture, store, method, ref, path, end)
    remaining(end)


async def _snapshot(store, data, deadline, *, writing):
    stage = 'prepare'
    try:
        _private(store)
        _require(type(deadline) in (float, int) and math.isfinite(deadline))
        end = min(deadline, monotonic() + value('TRANSFER_SECONDS'))
        ref = None if writing else _reference(data)
        async with asyncio.timeout(end - monotonic()), limit_io('storage', end):
            stack = ExitStack()
            try:
                size = 2 * run_state.HARD_BYTES if writing else ref['size']
                path = await run_local(direct_inputs._temporary_path, stack, size)
                if writing:
                    ref = await run_local(_prepare, path, data)
                    stage = 'upload'
                    await _exchange(store, 'PUT', ref, path, end)
                    await run_local(path.unlink)
                stage = 'readback' if writing else 'download'
                await _exchange(store, 'GET', ref, path, end)
                stage = 'verify'
                result = await run_local(_verify, path, ref, data if writing else None)
            finally:
                await run_local(stack.close)
            remaining(end)
            return result
    except (TimeoutError, CapacityBusy):
        raise
    except (OSError, RuntimeError, ValueError, TypeError, OverflowError) as error:
        report('media.workspace_failed', operation='write' if writing else 'read', transport_phase=stage,
               cause=error.failure.code if isinstance(error, OperationError) else type(error).__name__,
               **exception_details(error))
        if writing:
            raise OperationError(Failure('artifact_collection_failed', '已生成，方案归档或回读未能核实',
                                         'collection', '请保留排查编号核对原任务，避免重复生成',
                                         False, 'completed')) from None
        if isinstance(error, OperationError) and error.failure.code in ('storage_capacity', 'run_state_limit'):
            raise
        if isinstance(error, (ValueError, TypeError, OverflowError, RecursionError)):
            raise OperationError(Failure('direct_input_invalid', '当前方案文件缺失或版本无效',
                                         'input_validation', '请核对原方案版本和任务记录')) from None
        raise OperationError(Failure('direct_input_read', '当前方案文件暂不可读',
                                     'input_validation', '请保留排查编号，稍后核对原任务')) from None


async def read_state(store: ObjectStore, ref: dict, *, deadline: float) -> dict:
    """Read a manifest-bound plan outside SQL. The caller checks the expected run and owner."""
    return await _snapshot(store, ref, deadline, writing=False)


async def write_state(store: ObjectStore, state: dict, *, deadline: float) -> dict:
    """Archive an already portable compiled result. Return a reference only after full readback."""
    return await _snapshot(store, state, deadline, writing=True)

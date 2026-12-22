"""Bounded blocking *local* steps. Provider requests never run in this pool."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from time import monotonic
from contextvars import ContextVar, copy_context
from functools import partial, wraps
from threading import BoundedSemaphore

from .runtime_config import allocation, direct_slots, media_slots, value


# One local operation per admitted step. Reserve no unbounded executor queue,
# including when a task is cancelled while a transaction or a write is active.
_BUDGET = direct_slots()
_LIMIT = (min(_BUDGET["network"], allocation("PROVIDER_INFLIGHT_LIMIT", "MEDIA_WORKER_COUNT"))
          if value("MEDIA_WORKER_COUNT") else 0)
_SLOTS = BoundedSemaphore(_LIMIT)
# Keep admission and the return to the scheduler possible when every
# provider operation is busy. At most one such call per leased category slot.
_CONTROL = BoundedSemaphore(sum(sum(media_slots(role)) for role in ('generation','image_generation'))
                            if value("MEDIA_WORKER_COUNT") else 0)
_POOLS = {
    name: ThreadPoolExecutor(max_workers=_BUDGET[name], thread_name_prefix="media-" + name)
    for name in ("file", "sql", "storage") if _BUDGET[name]
}
_IO = {name: BoundedSemaphore(_BUDGET[name]) for name in ("verify", "storage")}

# Runtime snapshots also run on API/director hosts without any media worker.
# One local operation per held workspace slot, independent of provider quotas.
_WORKSPACE = value("OBJECT_TRANSFER_CONCURRENCY")
_IO["workspace"] = BoundedSemaphore(_WORKSPACE)
_WORKSPACE_FILES = ThreadPoolExecutor(max_workers=_WORKSPACE, thread_name_prefix="workspace-file")


@asynccontextmanager
async def workspace_io(deadline):
    async with limit_io("workspace", deadline):
        yield partial(_submit, _WORKSPACE_FILES)


@asynccontextmanager
async def limit_io(kind, deadline):
    """Cross-loop permits. Wait only within a leased step and its original deadline."""
    slots = _IO[kind]
    while True:
        left = deadline - monotonic()
        if left <= 0:
            raise TimeoutError()
        if slots.acquire(blocking=False):
            break
        await asyncio.sleep(min(.05, left))
    try:
        yield
    finally:
        slots.release()


_OWNER = ContextVar("direct_step", default=None)


class CapacityBusy(OSError):
    """No original intent has been created for this step."""


def admitted_step(func):
    """Reserve one slot, not a thread. No queue before intent or after response."""
    @wraps(func)
    async def invoke(*args, **kwargs):
        if not _SLOTS.acquire(blocking=False):
            raise CapacityBusy("media local capacity exhausted")
        token = _OWNER.set(asyncio.current_task())
        try:
            return await func(*args, **kwargs)
        finally:
            _OWNER.reset(token)
            _SLOTS.release()
    return invoke


async def finish_receipt(func, /, *args):
    """Drain a received upstream fact within the calling step's reserved slot."""
    async def record():
        token = _OWNER.set(asyncio.current_task())
        try:
            return await func(*args)
        finally:
            _OWNER.reset(token)
    if _OWNER.get() is not asyncio.current_task():
        raise RuntimeError("Receipt without admission")
    task = asyncio.create_task(record())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


async def run_local(func, /, *args, **kwargs):
    return await _run("file", func, *args, **kwargs)


async def run_sql(func, /, *args, **kwargs):
    return await _run("sql", func, *args, **kwargs)


async def run_storage(func, /, *args, **kwargs):
    return await _run("storage", func, *args, **kwargs)


async def _run(kind, func, /, *args, **kwargs):
    """Keep a transaction or a file operation wholly within one thread."""
    standalone = _OWNER.get() is not asyncio.current_task()
    pool = _POOLS.get(kind)
    slots = _CONTROL if kind == "sql" else _SLOTS
    if not pool or (standalone and not slots.acquire(blocking=False)):
        raise OSError("media local capacity exhausted")
    try:
        return await _submit(pool, func, *args, **kwargs)
    finally:
        if standalone:
            slots.release()


async def _submit(pool, func, /, *args, **kwargs):
    future = asyncio.wrap_future(pool.submit(copy_context().run, func, *args, **kwargs))
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        # A thread cannot be interrupted safely. Preserve its resources
        # through repeated shutdown signals, then propagate cancellation.
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not future.cancelled():
            future.exception()
        raise

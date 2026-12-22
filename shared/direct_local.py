"""Bounded blocking *local* steps. Provider requests never run in this pool."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from functools import wraps
from threading import BoundedSemaphore

from .runtime_config import allocation, value


# One local operation per admitted step. Reserve no unbounded executor queue,
# including when a task is cancelled while a transaction or a write is active.
_LIMIT = (allocation("PROVIDER_INFLIGHT_LIMIT", "MEDIA_WORKER_COUNT")
          if value("MEDIA_WORKER_COUNT") else 0)
_SLOTS = BoundedSemaphore(_LIMIT)
_POOL = ThreadPoolExecutor(max_workers=_LIMIT, thread_name_prefix="media-local") if _LIMIT else None


_OWNER = ContextVar("direct_step", default=None)


def admitted_step(func):
    """Reserve one slot, not a thread. No queue before intent or after response."""
    @wraps(func)
    async def invoke(*args, **kwargs):
        if not _SLOTS.acquire(blocking=False):
            raise OSError("media local capacity exhausted")
        token = _OWNER.set(asyncio.current_task())
        try:
            return await func(*args, **kwargs)
        finally:
            _OWNER.reset(token)
            _SLOTS.release()
    return invoke


async def run_local(func, /, *args, **kwargs):
    """Keep a transaction or a file operation wholly within one thread."""
    standalone = _OWNER.get() is not asyncio.current_task()
    if not _POOL or (standalone and not _SLOTS.acquire(blocking=False)):
        raise OSError("media local capacity exhausted")
    try:
        future = asyncio.wrap_future(_POOL.submit(copy_context().run, func, *args, **kwargs))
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
    finally:
        if standalone:
            _SLOTS.release()

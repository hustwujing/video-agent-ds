"""A single network event loop per media worker, inside the category budgets."""
import asyncio
import logging
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from contextvars import copy_context
from threading import BoundedSemaphore, Event, Lock, Thread

from shared.error_diagnostics import exception_details, report
from shared.lease import Renewal
from shared.runtime_config import direct_slots, media_slots, value


_CAPACITY = (sum(sum(media_slots(role)) for role in ('generation', 'image_generation'))
             if value('MEDIA_WORKER_COUNT') else 0)
_GRACE_SECONDS = 3
# run_local can be fully reserved while steps await provider I/O. Renewal SQL
# must remain independent, with at most one outstanding tick per leased slot.
_RENEW_SLOTS = BoundedSemaphore(_CAPACITY)
_RENEW_POOL = (ThreadPoolExecutor(max_workers=direct_slots()['renew'], thread_name_prefix='media-renew')
               if _CAPACITY and direct_slots()['renew'] else None)


async def _renew(renewal: Renewal) -> None:
    try:
        while True:
            await asyncio.sleep(renewal.interval)
            if not _RENEW_POOL or not _RENEW_SLOTS.acquire(blocking=False):
                raise RuntimeError('Direct renewal capacity exhausted')
            try:
                pulse = _RENEW_POOL.submit(copy_context().run, renewal.tick)
            except BaseException:
                _RENEW_SLOTS.release()
                raise
            # Keep the physical queue bounded even when the caller disappears.
            pulse.add_done_callback(lambda _, slots=_RENEW_SLOTS: slots.release())
            if not await asyncio.shield(asyncio.wrap_future(pulse)):
                return
    except Exception as error:
        renewal.lost.set()
        report('media.direct.renew_failed', level=logging.ERROR, job_id=renewal.resource_id,
               error_type=type(error).__name__, **exception_details(error))


@asynccontextmanager
async def keep_lease(job):
    """Loss fences new work. Let an in-flight receipt reach its original intent."""
    renewal = Renewal('media_jobs', job['id'], job['lease'])
    timer = asyncio.create_task(_renew(renewal))
    try:
        yield renewal.check
    finally:
        renewal.stop.set()
        timer.cancel()
        await asyncio.gather(timer, return_exceptions=True)


class DirectLoop:
    def __init__(self, runtime):
        self.runtime = runtime
        self._thread = Thread(target=self._run, daemon=True, name='media-direct')
        self._ready = Event()
        self._lock = Lock()
        self._loop = None
        self._startup_aborted = False
        self._accepting = False
        self._pending = set()

    async def _serve(self):
        with self._lock:
            if self._startup_aborted:
                return
            self._loop = asyncio.get_running_loop()
            self._stop = asyncio.Event()
            self._accepting = True
            self._ready.set()
        await self._stop.wait()
        # asyncio.run cancels all remaining tasks after the grace period.
        pending = asyncio.all_tasks() - {asyncio.current_task()}
        if pending:
            await asyncio.wait(pending, timeout=_GRACE_SECONDS)

    def _run(self):
        try:
            asyncio.run(self._serve())
        except Exception as error:
            report('media.direct.loop_failed', level=logging.ERROR,
                   error_type=type(error).__name__, **exception_details(error))
        finally:
            with self._lock:
                self._accepting = False
            self._ready.set()

    def __enter__(self):
        self._thread.start()
        self._ready.wait(timeout=5)
        with self._lock:
            if not self._accepting:
                self._startup_aborted = True
                raise RuntimeError('Direct event loop startup failed')
        return self

    def submit(self, job: dict) -> Future:
        from direct_dispatch import execute
        with self._lock:
            # Reaping can race the Future callback that frees a full loop.
            if len(self._pending) >= _CAPACITY:
                self._pending = {item for item in self._pending if not item.done()}
            if not self._accepting or len(self._pending) >= _CAPACITY:
                raise RuntimeError('Direct event loop unavailable')
            task = execute(job, self.runtime)
            try:
                future = asyncio.run_coroutine_threadsafe(task, self._loop)
            except BaseException:
                task.close()
                raise
            self._pending.add(future)
        future.add_done_callback(self._done)
        return future

    def _done(self, future):
        with self._lock:
            self._pending.discard(future)

    def __exit__(self, exc_type, exc, traceback):
        with self._lock:
            self._accepting = False
            if not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(timeout=_GRACE_SECONDS + 10)
        if self._thread.is_alive():
            report('media.direct.stop_timeout', level=logging.ERROR)
            if exc_type is None:
                raise RuntimeError('Direct event loop shutdown timed out')

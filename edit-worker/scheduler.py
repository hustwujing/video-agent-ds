"""Independent bounded category schedulers inside one media service process."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import logging

from shared import media, telemetry as obs
from shared.errors import safe_reason
from shared.media_ready import Waiter
from shared.runtime_config import media_slots


log = logging.getLogger('xiaobai.media.scheduler')


def reap(futures):
    for future in tuple(futures):
        if not future.done():
            continue
        futures.remove(future)
        try:
            future.result()
        except Exception:
            log.exception('Media execution ended outside its task error handler')


def run_category(category, stopping, execute):
    """One scheduler thread per category; a slow claim cannot block other domains.

    Each execution pool has its own bound. A future is submitted only after a
    slot is free, so ThreadPoolExecutor's internal queue cannot grow unbounded.
    Continuations never compete for a new-admission execution thread.
    """
    admission_slots, poll_slots = media_slots(category)
    with ExitStack() as stack:
        pools = []
        for slots, admission in ((poll_slots, False), (admission_slots, True)):
            executor = (stack.enter_context(ThreadPoolExecutor(
                max_workers=slots, thread_name_prefix=f'media-{category}-{admission}'
            )) if slots else None)
            pools.append((executor, set(), slots, admission))
        wakeups = Waiter()
        stack.callback(wakeups.close)
        obs.event('media.category.ready', category=category,
                  admission_slots=admission_slots, poll_slots=poll_slots)
        failures = 0
        while not stopping.is_set():
            claimed = False
            try:
                for pool, active, limit, admission in pools:
                    reap(active)
                    while len(active) < limit and not stopping.is_set():
                        job = media.claim(category, admission=admission)
                        if not job:
                            break
                        active.add(pool.submit(execute, job))
                        claimed = True
                failures = 0
            except Exception as error:
                failures = min(failures + 1, 5)
                obs.event('media.category.queue_failed', level=logging.ERROR,
                          category=category, error_type=type(error).__name__,
                          reason=safe_reason(str(error)))
                stopping.wait(min(30, 2 ** failures))
            if not claimed and not stopping.is_set():
                wakeups.wait()

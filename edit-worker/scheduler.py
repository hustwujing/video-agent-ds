"""Independent bounded category schedulers inside one media service process."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import logging

from shared import media, telemetry as obs
from shared.error_diagnostics import exception_details, report
from shared.scheduler_diagnostics import reap
from shared.media_ready import Waiter
from shared.runtime_config import media_slots


def run_category(category, stopping, execute, direct_loop=None):
    """One scheduler thread per category; a slow claim cannot block other domains.

    A claimed job occupies one category slot until its Future completes.
    Direct jobs use the shared event loop, legacy jobs use the execution pool.
    Continuations never compete for a new-admission slot.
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
            phase = 'reap'
            claimed = False
            try:
                for pool, active, limit, admission in pools:
                    reap(active,'media_execution',category=category)
                    while len(active) < limit and not stopping.is_set():
                        phase = 'claim'
                        job = media.claim(category, admission=admission)
                        if not job:
                            break
                        phase = 'dispatch'
                        if job['kind'] == 'run_generation':
                            if direct_loop is None:
                                raise RuntimeError('Direct media scheduler unavailable')
                            active.add(direct_loop.submit(job))
                        else:
                            active.add(pool.submit(execute, job))
                        claimed = True
                failures = 0
            except Exception as error:
                failures = min(failures + 1, 5)
                report('media.category.queue_failed', level=logging.ERROR,
                          category=category, error_type=type(error).__name__,
                          error_phase=phase, **exception_details(error))
                stopping.wait(min(30, 2 ** failures))
            if not claimed and not stopping.is_set():
                wakeups.wait()

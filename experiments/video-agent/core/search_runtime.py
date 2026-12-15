"""Bounded discovery waves: inherit context, serialize nested work, drain siblings."""
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar, copy_context
from itertools import islice
import os

from shared import db
from shared.discovery_contract import HTTP_WORKERS, MAX_CANDIDATES
from shared.errors import Cancelled, Failure, OperationError
from shared.runtime_config import value

_nested = ContextVar('search_wave_nested', default=False)


def check_wave():
    """One indexed row per wave; model reservation remains the submit fence."""
    job = os.getenv('XIAOBAI_MEDIA_JOB_ID')
    if not job:
        return
    with db.tx() as cur:
        cur.execute('SELECT cancel_requested,kind,TIMESTAMPDIFF(MICROSECOND,started_at,NOW(6))/1000000 AS elapsed '
                    'FROM media_jobs WHERE id=%s AND lease=%s AND lease_until>NOW(6) '
                    "AND status='running' AND is_deleted=0",
                    (job, os.getenv('XIAOBAI_MEDIA_JOB_LEASE', '')))
        row = cur.fetchone()
    if row is None:
        raise db.LeaseLost()
    if row['cancel_requested']:
        raise Cancelled()
    limit = value('REFERENCE_ANALYSIS_TIMEOUT_SECONDS' if row['kind'] == 'reference_analyze' else 'DISCOVERY_TIMEOUT_SECONDS')
    if row['elapsed'] is None or row['elapsed'] >= limit:
        raise OperationError(Failure('discovery_timeout', '本次检索已达到执行期限',
                                     'reference_research', '请查看原任务与已返回结果'))


class SearchPool:
    """Nested work executes inline; no orphaned wait=False provider threads."""
    def __init__(self, max_workers=HTTP_WORKERS):
        check_wave()
        self.pool = None if _nested.get() else ThreadPoolExecutor(max_workers=min(HTTP_WORKERS, max_workers))
        self.count = 0
        self.futures = []
        self.completed = set()

    def submit(self, fn, *args, **kwargs):
        return self.submit_many([(fn,args,kwargs)])[0]

    def submit_many(self, calls):
        """Admit one independent wave; observed completions require a fresh fence.

        A caller may use a completed B to construct A only after this check.
        Already admitted siblings keep their original futures and are drained.
        """
        calls=list(islice(calls,MAX_CANDIDATES+1))
        if self.count + len(calls) > MAX_CANDIDATES:
            raise ValueError('检索扇出超过服务端边界')
        if not calls:
            return []
        completed={future for future in self.futures if future.done()}
        if completed-self.completed:
            check_wave()
            self.completed=completed
        self.count+=len(calls)
        futures=[self._enqueue(fn,args,kwargs) for fn,args,kwargs in calls]
        self.futures.extend(futures)
        return futures

    def _enqueue(self, fn, args, kwargs):
        def invoke():
            token = _nested.set(True)
            try:
                return fn(*args, **kwargs)
            finally:
                _nested.reset(token)
        if self.pool:
            return self.pool.submit(copy_context().run, invoke)
        future = Future()
        try:
            future.set_result(invoke())
        except BaseException as error:
            future.set_exception(error)
        return future

    def map(self, fn, items):
        futures = self.submit_many((fn,(item,),{}) for item in items)
        return (future.result() for future in futures)

    def shutdown(self, wait=True, cancel_futures=False):
        if self.pool:
            self.pool.shutdown(wait=True, cancel_futures=cancel_futures)

    def __enter__(self):
        return self

    def __exit__(self, kind, error, traceback):
        self.shutdown(cancel_futures=error is not None)

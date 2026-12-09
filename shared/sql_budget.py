"""Bound API-owned SQL connections; SQL remains authoritative for worker leases."""
from contextvars import ContextVar
from threading import BoundedSemaphore, Lock

from .errors import Failure, OperationError
from .runtime_config import allocation

control_request = ContextVar('control_request', default=False)


class Budget:
    def __init__(self):
        self.total = BoundedSemaphore(allocation('CLUSTER_API_DB_CONNECTION_LIMIT','API_INSTANCE_COUNT'))
        ordinary = allocation('CLUSTER_API_DB_CONNECTION_LIMIT','API_INSTANCE_COUNT') - allocation('CLUSTER_API_DB_CONTROL_RESERVED','API_INSTANCE_COUNT')
        self.ordinary = BoundedSemaphore(max(0, ordinary))

    def acquire(self):
        acquired = []
        for semaphore in ([self.total] if control_request.get() else [self.ordinary, self.total]):
            if not semaphore.acquire(blocking=False):
                for held in acquired: held.release()
                raise OperationError(Failure('database_busy','查询较多，请稍后重试','infrastructure',
                                             '已有任务继续处理，稍后刷新查看状态', True))
            acquired.append(semaphore)
        lock = Lock()
        def release():
            with lock:
                while acquired: acquired.pop().release()
        return release

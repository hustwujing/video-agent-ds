"""Equal per-process shares of cluster catalog search CPU budgets."""

from contextlib import contextmanager
from threading import BoundedSemaphore,Lock
from time import monotonic

from .runtime_config import value


class Busy(RuntimeError):pass


class Gate:
    def __init__(self):
        processes=value('API_INSTANCE_COUNT')+value('DSH_WORKER_COUNT')
        self.rate=max(0,value('CLUSTER_LIBRARY_SEARCH_RPS')//processes)
        capacity=max(0,value('CLUSTER_LIBRARY_SEARCH_CONCURRENCY')//processes)
        self.slots=BoundedSemaphore(capacity) if capacity else None;self.lock=Lock();self.next=0.0
    @contextmanager
    def acquire(self):
        if not self.slots or not self.slots.acquire(blocking=False):raise Busy('素材检索正在处理较多请求，请稍后重试')
        try:
            with self.lock:
                now=monotonic()
                if not self.rate or now<self.next:raise Busy('素材检索请求较多，请稍后重试')
                self.next=max(now,self.next)+1/self.rate
            yield
        finally:self.slots.release()


gate=Gate()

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
        self.burst=max(0,value('CLUSTER_LIBRARY_SEARCH_BURST')//processes)
        capacity=max(0,value('CLUSTER_LIBRARY_SEARCH_CONCURRENCY')//processes)
        self.slots=BoundedSemaphore(capacity) if capacity else None;self.lock=Lock()
        self.tokens=float(self.burst);self.updated=monotonic()
    @contextmanager
    def acquire(self):
        if not self.slots or not self.slots.acquire(blocking=False):raise Busy('素材检索正在处理较多请求，请稍后重试')
        try:
            with self.lock:
                now=monotonic()
                self.tokens=min(float(self.burst),self.tokens+max(0.,now-self.updated)*self.rate);self.updated=now
                if not self.rate or self.tokens<1:raise Busy('素材检索请求较多，请稍后重试')
                self.tokens-=1
            yield
        finally:self.slots.release()


gate=Gate()

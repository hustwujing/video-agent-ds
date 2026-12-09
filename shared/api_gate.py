"""Process-local admission before authentication; no database or Redis access."""
from dataclasses import dataclass
from math import ceil
import re
from threading import Lock
from time import monotonic

from .runtime_config import allocation, api_capacity, value


@dataclass
class Bucket:
    tokens: float
    updated: float


class Gate:
    def __init__(self, *, clock=monotonic):
        self.clock = clock
        self.capacity = api_capacity()
        self.reserved = allocation('CLUSTER_API_RESERVED_REQUESTS', 'API_INSTANCE_COUNT')
        self.ordinary_limit = self.capacity - self.reserved
        if self.ordinary_limit < 1:
            raise ValueError('API budget must provide at least one ordinary slot per process')
        self.rates = {name: allocation(option, 'API_INSTANCE_COUNT') for name, option in (
            ('submit', 'CLUSTER_SUBMIT_RPS'), ('login', 'CLUSTER_LOGIN_RPS'),
            ('register', 'CLUSTER_REGISTER_RPS'), ('sse', 'CLUSTER_SSE_CONNECT_RPS'))}
        # One immediate request; optional *extra* burst is divided equally.
        self.burst = 1 + allocation('CLUSTER_API_RATE_BURST', 'API_INSTANCE_COUNT')
        self.buckets = {}
        self.inflight = self.ordinary = 0
        self.lock = Lock()

    @staticmethod
    def category(method, path):
        if method == 'POST':
            if path == '/api/login': return 'login'
            if path == '/api/register': return 'register'
            if path == '/api/library/uploads':return 'submit'
            if path == '/api/conversations' or re.fullmatch(r'/api/conversations/[^/]+/(messages|studio-actions)', path):
                return 'submit'
        if method == 'GET' and re.fullmatch(r'/api/conversations/[^/]+/events', path):
            return 'sse'
        return None

    @staticmethod
    def priority(method, path):
        if method in {'GET','HEAD'} and path.startswith('/api/library/items/') and path.endswith('/download'):return True
        return ('/cancel' in path or '/turns/' in path or '/events' in path
                or (method in {'GET', 'HEAD'} and any(part in path for part in ('/assets/', '/files', '/runs/'))))

    def acquire(self, method, path):
        """Return (accepted, retry_seconds); rejected requests consume no slot/token."""
        category = self.category(method, path)
        priority = self.priority(method, path)
        with self.lock:
            if self.inflight >= self.capacity or (not priority and self.ordinary >= self.ordinary_limit):
                return False, value('QUEUE_RETRY_SECONDS')
            if category:
                rate = self.rates[category]
                if rate == 0:
                    return False, value('QUEUE_RETRY_SECONDS')
                now = self.clock()
                bucket = self.buckets.setdefault(category, Bucket(self.burst, now))
                bucket.tokens = min(self.burst, bucket.tokens + max(0, now - bucket.updated) * rate)
                bucket.updated = now
                if bucket.tokens + 1e-9 < 1:
                    return False, max(1, ceil((1 - bucket.tokens) / rate))
                bucket.tokens = max(0, bucket.tokens - 1)
            self.inflight += 1
            self.ordinary += int(not priority)
            return True, 0

    def release(self, method, path):
        with self.lock:
            self.inflight -= 1
            self.ordinary -= int(not self.priority(method, path))

    def available(self):
        """Legacy waiting hint only; actual submission must acquire a token."""
        with self.lock:
            if self.inflight >= self.capacity or self.ordinary >= self.ordinary_limit:
                return False
            rate = self.rates['submit']
            if not rate:
                return False
            bucket = self.buckets.get('submit')
            return bucket is None or bucket.tokens + max(0, self.clock() - bucket.updated) * rate + 1e-9 >= 1

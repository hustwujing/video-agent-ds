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
        self.control_reserved = allocation("CLUSTER_API_CONTROL_RESERVED", "API_INSTANCE_COUNT")
        self.upload_limit = allocation("CLUSTER_LIBRARY_UPLOAD_CONCURRENCY", "API_INSTANCE_COUNT")
        self.ordinary_limit = self.capacity - self.reserved
        if self.ordinary_limit < 1:
            raise ValueError('API budget must provide at least one ordinary slot per process')
        self.rates = {name: allocation(option, 'API_INSTANCE_COUNT') for name, option in (
            ('read', 'CLUSTER_READ_RPS'), ('resource', 'CLUSTER_RESOURCE_RPS'),
            ('control', 'CLUSTER_CONTROL_RPS'), ('write', 'CLUSTER_WRITE_RPS'),
            ('submit', 'CLUSTER_SUBMIT_RPS'), ('login', 'CLUSTER_LOGIN_RPS'),
            ('register', 'CLUSTER_REGISTER_RPS'), ('sse', 'CLUSTER_SSE_CONNECT_RPS'))}
        # One immediate request; optional *extra* burst is divided equally.
        self.burst = 1 + allocation('CLUSTER_API_RATE_BURST', 'API_INSTANCE_COUNT')
        self.submit_burst = 1 + allocation('CLUSTER_SUBMIT_RATE_BURST', 'API_INSTANCE_COUNT')
        self.write_burst = 1 + allocation('CLUSTER_WRITE_RATE_BURST', 'API_INSTANCE_COUNT')
        self.read_burst = 1 + allocation("CLUSTER_READ_RATE_BURST", "API_INSTANCE_COUNT")
        self.buckets = {}
        self.inflight = self.ordinary = self.noncontrol = self.uploads = 0
        self.lock = Lock()

    @staticmethod
    def category(method, path):
        if method == 'POST':
            if path == '/api/login': return 'login'
            if path == '/api/register': return 'register'
            if path in {'/api/library/uploads', '/api/library/exports'}:return 'submit'
            if '/approvals/' in path or '/interactions/' in path and path.endswith('/responses'): return 'submit'
            if re.fullmatch(r'/api/conversations/[^/]+/(messages|studio-actions)', path):
                return 'submit'
        if method == 'GET' and re.fullmatch(r'/api/conversations/[^/]+/events', path):
            return 'sse'
        if Gate.control(method, path): return 'control'
        if method in {'GET','HEAD'}: return 'resource' if Gate.priority(method,path) else 'read'
        return 'write'

    @staticmethod
    def control(method, path):
        if path.startswith('/api/credits/'):
            return False  # An order key can be named "cancel". It grants no control reserve.
        return (path.endswith('/cancel') or '/turns/' in path
                or (method in {'GET', 'HEAD'} and path.startswith('/api/library/exports') and not path.endswith('/download')))

    @staticmethod
    def priority(method, path):
        if path.startswith('/api/credits/'):
            return False
        if method in {'GET','HEAD'} and path == '/api/studio/library':return True
        if path.startswith('/api/library/exports') and (method in {'GET','HEAD'} or path.endswith('/cancel')):return True
        if method in {'GET','HEAD'} and path.startswith(('/api/library/items/', '/api/library/examples/')) and path.endswith('/download'):return True
        return ('/cancel' in path or '/turns/' in path or '/events' in path
                or (method in {'GET', 'HEAD'} and any(part in path for part in ('/assets/', '/files', '/runs/'))))

    def acquire(self, method, path, *, rejection=None):
        """Return (accepted, retry_seconds); rejected requests consume no slot/token."""
        if rejection is not None:
            rejection.clear()
        category = self.category(method, path)
        priority = self.priority(method, path)
        control = self.control(method, path)
        upload = method == 'POST' and path == '/api/library/uploads'
        def deny(reason, retry):
            if rejection is not None:
                rejection.update(category=category, reason=reason)
            return False, retry
        with self.lock:
            if upload and self.uploads >= self.upload_limit:
                return deny('upload_capacity', value('QUEUE_RETRY_SECONDS'))
            if not control and self.noncontrol >= self.capacity - self.control_reserved:
                return deny('control_reserve', value('QUEUE_RETRY_SECONDS'))
            if self.inflight >= self.capacity:
                return deny('request_capacity', value('QUEUE_RETRY_SECONDS'))
            if not priority and self.ordinary >= self.ordinary_limit:
                return deny('ordinary_capacity', value('QUEUE_RETRY_SECONDS'))
            reason, retry = self._take_rate(category)
            if reason:
                return deny(reason, retry)
            self.inflight += 1
            self.ordinary += int(not priority)
            self.noncontrol += int(not control)
            self.uploads += int(upload)
            return True, 0

    def _take_rate(self, category):
        # Caller holds self.lock. No I/O or concurrent slot allocation here.
        rate = self.rates[category]
        if rate == 0:
            return 'rate_disabled', value('QUEUE_RETRY_SECONDS')
        now = self.clock()
        burst = self.read_burst if category in {"read","resource","control"} else self.burst
        if category == 'submit':
            burst = self.submit_burst
        elif category == 'write':
            burst = self.write_burst
        bucket = self.buckets.setdefault(category, Bucket(burst, now))
        bucket.tokens = min(burst, bucket.tokens + max(0, now - bucket.updated) * rate)
        bucket.updated = now
        if bucket.tokens + 1e-9 < 1:
            return 'rate', max(1, ceil((1 - bucket.tokens) / rate))
        bucket.tokens = max(0, bucket.tokens - 1)
        return None, 0

    def copy_submission(self):
        # The conversation request already holds one ordinary write slot.
        with self.lock:
            return self._take_rate('submit')

    def release(self, method, path):
        with self.lock:
            self.inflight -= 1
            self.ordinary -= int(not self.priority(method, path))
            self.noncontrol -= int(not self.control(method, path))
            self.uploads -= int(method == "POST" and path == "/api/library/uploads")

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

"""Best-effort media worker wakeups; MySQL remains the durable queue."""

import logging
import os
from functools import lru_cache
from time import monotonic, sleep

from redis import Redis, RedisCluster
from redis.exceptions import RedisError

from . import telemetry as obs
from .runtime_config import value
from .error_diagnostics import exception_details, report

last_warning = {}


def warning(operation, error):
    now = monotonic()
    if now - last_warning.get(operation, float("-inf")) >= 30:
        last_warning[operation] = now
        report("redis.media_ready." + operation, level=logging.WARNING, error_type=type(error).__name__, **exception_details(error))


def client(url, timeout):
    factory = RedisCluster if value("REDIS_CLUSTER_MODE") else Redis
    return factory.from_url(url, decode_responses=True, socket_timeout=timeout,
                            socket_connect_timeout=value("REDIS_WAKE_IO_SECONDS"), retry_on_timeout=False)


def stream_key():
    return os.getenv("XIAOBAI_REDIS_PREFIX", "xiaobai:") + "ready:media"


@lru_cache(maxsize=1)
def writer(url):
    return client(url, value("REDIS_WAKE_IO_SECONDS"))


def publish(job_ids):
    url = os.getenv("XIAOBAI_REDIS_URL")
    if not url or not job_ids:
        return
    try:
        key = stream_key()
        writer(url).eval("for i=3,#ARGV do redis.call('XADD',KEYS[1],'MAXLEN','~',ARGV[1],'*','job_id',ARGV[i]) end; "
                         "redis.call('EXPIRE',KEYS[1],ARGV[2]); return 1", 1, key,
                         value("REDIS_WAKE_STREAM_MAX"), value("REDIS_WAKE_STREAM_TTL_SECONDS"), *job_ids)
    except (RedisError, ValueError) as error:
        warning("publish_failed", error)


class Waiter:
    def __init__(self):
        self.delay = value("MEDIA_CLAIM_SECONDS")
        self.key = stream_key()
        self.cursor = "0-0"
        self.redis = None
        url = os.getenv("XIAOBAI_REDIS_URL")
        if not url:
            return
        try:
            self.redis = client(url, self.delay + value("REDIS_WAKE_IO_SECONDS"))
            rows = self.redis.xrevrange(self.key, count=1)
            if rows:
                self.cursor = rows[0][0]
        except (RedisError, ValueError) as error:
            warning("cursor_failed", error)

    def wait(self):
        if self.redis is not None:
            try:
                rows = self.redis.xread({self.key: self.cursor}, count=100,
                                        block=max(1, int(self.delay * 1000)))
                if rows:
                    _, entries = rows[0]
                    self.cursor = entries[-1][0]
                    obs.event("redis.media_ready.received", notification_count=len(entries))
                    return True
                return False
            except RedisError as error:
                warning("wait_failed", error)
        sleep(self.delay)
        return False

    def close(self):
        if self.redis is not None:
            self.redis.close()

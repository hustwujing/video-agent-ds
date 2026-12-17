"""Redis caches for lightweight activity checks; SQL remains authoritative."""
from shared.error_diagnostics import exception_details
import json
import os
import secrets

from redis.exceptions import RedisError
from .runtime_config import value
from .turn_ready import writer
from . import telemetry as obs


class ActivityRefreshPending(RedisError):
    """Cache coordination could not admit a bounded SQL snapshot read."""
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def client():
    url = os.getenv('XIAOBAI_REDIS_URL')
    if not url:
        raise RedisError('Redis unavailable')
    return writer(url)


def key(kind, ident):
    # Every multi-key script stays within one native Redis Cluster hash slot.
    family='session' if kind in {'session','revoked'} else 'conversation'
    return os.getenv('XIAOBAI_REDIS_PREFIX','xiaobai:')+'live:{'+family+':'+ident+'}:'+kind


def activity(cid, uid, load, min_cursor=0):
    redis = client()
    cached = redis.get(key('state', cid))
    if cached:
        result = json.loads(cached)
        if result['owner_id'] != uid:
            raise PermissionError()
        if result['cursor'] >= min_cursor:
            return result
    token = secrets.token_hex(12)
    lock = key('lock', cid)
    if not redis.set(lock, token, nx=True, ex=value('LIVE_CACHE_LOCK_SECONDS')):
        raise ActivityRefreshPending('lock_busy')
    try:
        version = redis.get(key('version', cid)) or '0'
        # load must return one consistent SQL snapshot. A later commit may
        # prevent caching it, but does not invalidate this completed read.
        result = load()
        if result['cursor'] < min_cursor:
            raise ActivityRefreshPending('cursor_behind')
        try:
            stored = redis.eval("if redis.call('get',KEYS[3])~=ARGV[4] then return -1 end; "
                "if (redis.call('get',KEYS[1]) or '0')~=ARGV[1] then return 0 end; "
                "redis.call('set',KEYS[2],ARGV[2],'EX',ARGV[3]); return 1", 3,
                key('version', cid), key('state', cid), lock, version, json.dumps(result),
                value('LIVE_CACHE_SECONDS'), token)
            if stored != 1:
                obs.event('activity.snapshot.uncached', conversation_id=cid,
                          reason='lock_lost' if stored == -1 else 'changed_during_load', cursor=result['cursor'])
        except RedisError as error:
            obs.event('activity.snapshot.cache_write_failed', conversation_id=cid, error_type=type(error).__name__, **exception_details(error))
        return result
    finally:
        try:
            redis.eval("if redis.call('get',KEYS[1])==ARGV[1] then return redis.call('del',KEYS[1]) end", 1, lock, token)
        except RedisError as error:
            # The finite lock TTL still bounds recovery. Do not replace either
            # the completed read or its original authorization/SQL failure.
            obs.event('activity.snapshot.cache_release_failed', conversation_id=cid, error_type=type(error).__name__, **exception_details(error))


def cache_session(token_hash, uid, ttl):
    if ttl > 0:
        client().eval("if redis.call('exists',KEYS[1])==0 then redis.call('set',KEYS[2],ARGV[1],'EX',ARGV[2]) end",
                      2, key('revoked', token_hash), key('session', token_hash), uid,
                      min(ttl, value('LIVE_AUTH_CACHE_SECONDS')))


def session(token_hash):
    return client().eval("if redis.call('exists',KEYS[1])==1 then return false end; return redis.call('get',KEYS[2])",
                         2, key('revoked', token_hash), key('session', token_hash))


def revoke(token_hash):
    client().eval("redis.call('SET',KEYS[1],'1','EX',ARGV[1]); redis.call('DEL',KEYS[2]); return 1",
                  2,key('revoked',token_hash),key('session',token_hash),value('LOGIN_SESSION_SECONDS'))

"""Redis caches for lightweight activity checks; SQL remains authoritative."""
import json
import os
import secrets

from redis.exceptions import RedisError
from .runtime_config import value
from .turn_ready import writer


def client():
    url = os.getenv('XIAOBAI_REDIS_URL')
    if not url:
        raise RedisError('Redis unavailable')
    return writer(url)


def key(kind, ident):
    return os.getenv('XIAOBAI_REDIS_PREFIX', 'xiaobai:') + 'live:' + kind + ':' + ident


def activity(cid, uid, load):
    redis = client()
    cached = redis.get(key('state', cid))
    if cached:
        result = json.loads(cached)
        if result['owner_id'] != uid:
            raise PermissionError()
        return result
    token = secrets.token_hex(12)
    lock = key('lock', cid)
    if not redis.set(lock, token, nx=True, ex=value('LIVE_CACHE_LOCK_SECONDS')):
        raise RedisError('Activity snapshot being refreshed')
    try:
        version = redis.get(key('version', cid)) or '0'
        result = load()
        # An event committed during SQL loading must invalidate this snapshot.
        stored = redis.eval("if (redis.call('get',KEYS[1]) or '0')==ARGV[1] then "
                            "redis.call('set',KEYS[2],ARGV[2],'EX',ARGV[3]); return 1 end; return 0", 2,
                            key('version', cid), key('state', cid), version, json.dumps(result), value('LIVE_CACHE_SECONDS'))
        if not stored:
            raise RedisError('Activity changed while loading')
        return result
    finally:
        redis.eval("if redis.call('get',KEYS[1])==ARGV[1] then return redis.call('del',KEYS[1]) end", 1, lock, token)


def cache_session(token_hash, uid, ttl):
    if ttl > 0:
        client().eval("if redis.call('exists',KEYS[1])==0 then redis.call('set',KEYS[2],ARGV[1],'EX',ARGV[2]) end",
                      2, key('revoked', token_hash), key('session', token_hash), uid,
                      min(ttl, value('LIVE_AUTH_CACHE_SECONDS')))


def session(token_hash):
    return client().eval("if redis.call('exists',KEYS[1])==1 then return false end; return redis.call('get',KEYS[2])",
                         2, key('revoked', token_hash), key('session', token_hash))


def revoke(token_hash):
    with client().pipeline(transaction=True) as pipe:
        pipe.set(key('revoked', token_hash), '1', ex=value('LOGIN_SESSION_SECONDS'))
        pipe.delete(key('session', token_hash))
        pipe.execute()

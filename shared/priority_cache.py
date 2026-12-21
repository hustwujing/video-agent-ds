"""Derived priority hints. Message reads NEVER query or populate MySQL.

User grades and conversation activity have independent keys and lifecycles.
Only authenticated domain state changes and bounded background refreshes write
hints. Cache failure always reduces scheduling preference, never permissions.
"""
from __future__ import annotations
from shared.error_diagnostics import exception_details, infrastructure_warning

import json
import os
import secrets
import time
from contextvars import ContextVar
from threading import Event, Thread

from redis.exceptions import RedisError

from . import live_state, telemetry as obs
from .runtime_config import value


request_hint = ContextVar("priority_request_hint", default=None)

PUT = """
local old=redis.call('GET',KEYS[1])
if old then
 local ok,previous=pcall(cjson.decode,old)
 if ok and tonumber(previous.version or -1)>tonumber(ARGV[1]) then return 0 end
end
redis.call('SET',KEYS[1],ARGV[2],'EX',ARGV[3]); return 1
"""
ADVANCE = "if redis.call('get',KEYS[1])==ARGV[1] then redis.call('set',KEYS[2],ARGV[2]); return 1 end; return 0"
RELEASE = "if redis.call('get',KEYS[1])==ARGV[1] then return redis.call('del',KEYS[1]) end; return 0"


def key(kind, identity):
    return os.getenv('XIAOBAI_REDIS_PREFIX', 'xiaobai:') + 'priority:{' + kind + ':' + identity + '}'


def put_user(client, uid, priority, version):
    payload = json.dumps({'priority': int(priority), 'version': int(version)})
    return client.eval(PUT, 1, key('user', uid), int(version), payload,
                       value('PRIORITY_USER_CACHE_SECONDS'))


def stage_user(cur, uid, priority, version):
    cur.priority_users[uid] = (int(priority), int(version))


ACTIVITY = """
local old=redis.call('GET',KEYS[2])
local closed=tonumber(redis.call('GET',KEYS[3]) or '-1')
local incoming=tonumber(ARGV[1])
if closed>=incoming and ARGV[4]=='1' then return 0 end
if old then
 local ok,previous=pcall(cjson.decode,old)
 if ok and tonumber(previous.version or -1)>incoming then return 0 end
end
if ARGV[4]=='1' then
 local t=redis.call('TIME'); local now=tonumber(t[1])+tonumber(t[2])/1000000
 redis.call('SET',KEYS[2],ARGV[2],'EX',ARGV[3])
 redis.call('ZADD',KEYS[1],now+tonumber(ARGV[3]),ARGV[5])
 redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',now)
 redis.call('EXPIRE',KEYS[1],ARGV[3])
else
 if closed>incoming then return 0 end
 redis.call('SET',KEYS[3],ARGV[1],'EX',tonumber(ARGV[3])*2)
 redis.call('DEL',KEYS[2]); redis.call('ZREM',KEYS[1],ARGV[5])
 if redis.call('ZCARD',KEYS[1])==0 then redis.call('DEL',KEYS[1]) end
end
return 1
"""
READ_ACTIVITY = """
local t=redis.call('TIME'); local now=tonumber(t[1])+tonumber(t[2])/1000000
local members=redis.call('ZRANGEBYSCORE',KEYS[1],'('..now,'+inf','LIMIT',0,1)
return members[1] or false
"""


def stage_activity(cur, cid, uid, version, active, member):
    identity = uid + '|' + member
    cur.priority_activity[(cid, identity)] = {'owner_id': uid, 'version': int(version), 'active': bool(active)}


def stage_event(cur, cid, uid, version, kind, turn_id, payload):
    # Each running round/job owns exactly one independent flag. No query of
    # other tasks is needed, and ending a round cannot clear a running video.
    if kind.startswith('turn.') and turn_id:
        stage_activity(cur, cid, uid, version, kind == 'turn.started', 'director:' + turn_id)
    elif payload.get('job_id'):
        jid = payload['job_id']
        active = kind == 'job.started' or jid in cur.priority_cleanup
        stage_activity(cur, cid, uid, version, active, 'media:' + jid)


def publish(users, activities):
    if not users and not activities:
        return
    try:
        client = live_state.client()
        pipeline = client.pipeline(transaction=False)
        for uid, (priority, version) in users.items():
            put_user(pipeline, uid, priority, version)
        for (cid, member), payload in activities.items():
            base = key('conversation', cid)
            pipeline.eval(ACTIVITY, 3, base, base + ':flag:' + member, base + ':closed:' + member,
                          payload['version'], json.dumps(payload), value('PRIORITY_ACTIVE_CACHE_SECONDS'),
                          int(payload['active']), member)
        pipeline.execute()
    except (RedisError, OSError, ValueError) as error:
        infrastructure_warning('priority_publish',error)


def candidate(cookie, cid):
    """Only Redis reads; no DB import, read-through or refresh on a miss."""
    try:
        client = live_state.client()
        uid = None
        if cookie and len(cookie) < 100:
            from .accounts import token_hash
            uid = live_state.session(token_hash(cookie))
            if isinstance(uid, bytes):
                uid = uid.decode()
        if uid:
            raw = client.get(key('user', uid))
            if raw and json.loads(raw).get('priority') == 1:
                return uid, 1, 'user_priority'
        raw = client.eval(READ_ACTIVITY, 1, key('conversation', cid))
        if raw:
            member = raw.decode() if isinstance(raw, bytes) else raw
            owner_id = member.split('|', 1)[0]
            if len(owner_id) == 32:
                return owner_id, 1, 'active_conversation'
    except (RedisError, OSError, ValueError, TypeError, AttributeError) as error:
        infrastructure_warning('priority_read',error)
    return None, 0, 'normal'


def queued_class(cid, uid):
    snapshot = request_hint.get()
    if not snapshot:
        return 0, 'normal'
    original_cid, hint = snapshot
    if hint[2] == 'active_conversation' and cid != original_cid:
        return 0, 'normal'
    return resolve(hint, uid)


def resolve(hint, authenticated_uid):
    return (hint[1], hint[2]) if hint and hint[0] == authenticated_uid else (0, 'normal')


class Refresher:
    """API replicas share a short Redis refresh lease; SQL stays authoritative."""
    def __init__(self):
        self.stop = Event()
        self.thread = None

    def start(self):
        self.thread = Thread(target=self.run, name='user-priority-refresh', daemon=True)
        self.thread.start()
        return self

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join(value('PRIORITY_REFRESH_WALL_SECONDS') + 2)

    def refresh(self):
        client = live_state.client()
        token = secrets.token_hex(16)
        lock = key('refresh', 'users')
        if not client.set(lock + ':cycle', token, nx=True, ex=value('PRIORITY_REFRESH_SECONDS')):
            return
        ttl = value('PRIORITY_REFRESH_WALL_SECONDS') + 2
        if not client.set(lock, token, nx=True, ex=ttl):
            return
        try:
            from . import db
            cursor_key = lock + ':cursor'
            after = int(client.get(cursor_key) or 0)
            deadline = time.monotonic() + value('PRIORITY_REFRESH_WALL_SECONDS')
            while not self.stop.is_set() and time.monotonic() < deadline:
                if client.get(lock) not in (token, token.encode()):
                    return
                with db.tx() as cur:
                    cur.execute('SELECT pk_id,id,message_priority,priority_version FROM accounts '
                                'FORCE INDEX(idx_account_priority_refresh) WHERE message_priority=1 '
                                'AND is_deleted=0 AND pk_id>%s ORDER BY pk_id LIMIT %s',
                                (after, value('PRIORITY_REFRESH_BATCH_SIZE')))
                    rows = cur.fetchall()
                pipeline = client.pipeline(transaction=False)
                for row in rows:
                    put_user(pipeline, row['id'], row['message_priority'], row['priority_version'])
                pipeline.execute()
                if not rows:
                    client.eval(ADVANCE, 2, lock, cursor_key, token, 0)
                    return
                after = rows[-1]['pk_id']
                client.eval(ADVANCE, 2, lock, cursor_key, token, after)
        finally:
            client.eval(RELEASE, 1, lock, token)

    def run(self):
        while not self.stop.is_set():
            try:
                self.refresh()
            except Exception as error:
                obs.event('priority.refresh_failed', error_type=type(error).__name__, **exception_details(error))
            if self.stop.wait(value('PRIORITY_REFRESH_SECONDS')):
                return

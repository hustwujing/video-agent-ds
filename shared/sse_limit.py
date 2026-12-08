"""SSE lifetime admission with expiring Redis leases shared by all API instances."""
import threading
import time
import uuid
import os

from redis.exceptions import RedisError
from .live_state import client
from .runtime_config import value, allocation


ACQUIRE = """
local t=redis.call('TIME'); local now=t[1]*1000+math.floor(t[2]/1000)
for i=1,3 do redis.call('ZREMRANGEBYSCORE',KEYS[i],'-inf',now) end
for i=1,3 do
  if redis.call('ZCARD',KEYS[i])>=tonumber(ARGV[i+2]) then return i end
end
for i=1,3 do
  redis.call('ZADD',KEYS[i],now+tonumber(ARGV[2]),ARGV[1])
  redis.call('PEXPIRE',KEYS[i],tonumber(ARGV[2])+1000)
end
return 0
"""
RENEW = """
local t=redis.call('TIME'); local now=t[1]*1000+math.floor(t[2]/1000)
for i=1,3 do
  local expiry=redis.call('ZSCORE',KEYS[i],ARGV[1])
  if not expiry or tonumber(expiry)<=now then return 0 end
end
for i=1,3 do
  redis.call('ZADD',KEYS[i],now+tonumber(ARGV[2]),ARGV[1])
  redis.call('PEXPIRE',KEYS[i],tonumber(ARGV[2])+1000)
end
return 1
"""
RELEASE = """
for i=1,3 do
  redis.call('ZREM',KEYS[i],ARGV[1])
  if redis.call('ZCARD',KEYS[i])==0 then redis.call('DEL',KEYS[i]) end
end
return 1
"""


class Rejected(Exception):
    def __init__(self, reason):
        self.reason=reason
        self.status=429 if reason in ('owner','conversation') else 503
        self.message={'owner':'当前账号的实时连接已满，请稍后重试',
                      'conversation':'当前对话已有实时连接，请稍后重试',
                      'local':'当前服务实时连接较多，请稍后重试',
                      'cluster':'系统实时连接较多，请稍后重试',
                      'redis':'实时连接暂不可用，请稍后重试'}[reason]


class Limiter:
    def __init__(self, *, cluster=None, owner=None, conversation=None, local=None, ttl=None):
        self.cluster=value('CLUSTER_SSE_CONNECTION_LIMIT') if cluster is None else cluster
        self.owner=value('SSE_OWNER_CONNECTION_LIMIT') if owner is None else owner
        self.conversation=value('SSE_CONVERSATION_CONNECTION_LIMIT') if conversation is None else conversation
        self.local=allocation('CLUSTER_SSE_CONNECTION_LIMIT','API_INSTANCE_COUNT') if local is None else local
        self.ttl=value('SSE_LEASE_SECONDS') if ttl is None else ttl
        self.prefix=os.getenv('XIAOBAI_REDIS_PREFIX','xiaobai:')+'sse:{connections}:'
        self.lock=threading.Lock()
        self.active={}

    def keys(self, owner, conversation):
        return [self.prefix+'global',self.prefix+'owner:'+owner,self.prefix+'conversation:'+conversation]

    def acquire(self, owner, conversation):
        token=uuid.uuid4().hex
        with self.lock:
            now=time.monotonic()
            self.active={k:v for k,v in self.active.items() if v>now}
            if len(self.active)>=self.local:
                raise Rejected('local')
            self.active[token]=now+self.ttl
        keys=self.keys(owner,conversation)
        try:
            code=client().eval(ACQUIRE,3,*keys,token,self.ttl*1000,self.cluster,self.owner,self.conversation)
            if code:
                raise Rejected({1:'cluster',2:'owner',3:'conversation'}[code])
            return Lease(self,keys,token)
        except BaseException as error:
            with self.lock: self.active.pop(token,None)
            # An IO failure may follow a successful server-side acquire. The
            # unknown lease expires automatically; never retry with a new token.
            if isinstance(error,RedisError): raise Rejected('redis') from error
            raise


class Lease:
    def __init__(self, limiter, keys, token):
        self.limiter,self.keys,self.token=limiter,keys,token
        self.lock=threading.Lock()
        self.closed=False

    def renew(self):
        with self.lock:
            if self.closed: return False
            with self.limiter.lock:
                if self.limiter.active.get(self.token,0)<=time.monotonic(): return False
            try:
                valid=client().eval(RENEW,3,*self.keys,self.token,self.limiter.ttl*1000)==1
            except RedisError:
                return False
            if valid:
                with self.limiter.lock: self.limiter.active[self.token]=time.monotonic()+self.limiter.ttl
            return valid

    def close(self):
        with self.lock:
            if self.closed: return
            self.closed=True
            try: client().eval(RELEASE,3,*self.keys,self.token)
            except RedisError: pass  # Process/Redis failure is reclaimed by expiry.
            finally:
                with self.limiter.lock: self.limiter.active.pop(self.token,None)

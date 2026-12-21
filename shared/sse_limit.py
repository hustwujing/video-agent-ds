"""Fixed SSE connection reservations in SQL; Redis eviction cannot change quotas.

One transaction to admit, one to release. No periodic SQL renewals. The response
lifetime is shorter than its reservation, including blocked downstream sends.
"""
from shared.error_diagnostics import exception_details
from collections import Counter
import os
import threading
import time
import uuid
from . import db,telemetry as obs
from .runtime_config import value,allocation


class Rejected(Exception):
    def __init__(self,reason):
        self.reason=reason
        self.status=429 if reason in ('owner','conversation') else 503
        self.message={'owner':'当前账号的实时连接已满，请稍后重试',
                      'conversation':'当前对话已有实时连接，请稍后重试',
                      'local':'当前服务实时连接较多，请稍后重试',
                      'cluster':'系统实时连接较多，请稍后重试',
                      'database':'实时连接登记暂不可用，请稍后重试'}[reason]


class ShardFull(Exception):
    """Internal capacity signal; another fixed shard may still have room."""


class Limiter:
    def __init__(self,*,cluster=None,owner=None,conversation=None,local=None,ttl=None):
        self.cluster=value('CLUSTER_SSE_CONNECTION_LIMIT') if cluster is None else cluster
        self.owner=value('SSE_OWNER_CONNECTION_LIMIT') if owner is None else owner
        self.conversation=value('SSE_CONVERSATION_CONNECTION_LIMIT') if conversation is None else conversation
        self.local=allocation('CLUSTER_SSE_CONNECTION_LIMIT','API_INSTANCE_COUNT') if local is None else local
        self.ttl=(value('EVENT_RECONNECT_SECONDS')+value('EVENT_HEARTBEAT_SECONDS')+value('SSE_RESERVATION_GRACE_SECONDS')) if ttl is None else ttl
        # Explicit lower limits are used by isolated probes; never create a
        # zero-capacity shard. Formal configuration validation still requires
        # the real cluster limit to be at least the configured shard count.
        self.shards=min(value('SSE_QUOTA_SHARDS'),self.cluster)
        self.namespace=os.getenv('XIAOBAI_REDIS_PREFIX','xiaobai:')
        if len(self.namespace)>160:raise ValueError('Redis/SQL namespace prefix must fit 160 characters')
        self.lock=threading.Lock();self.active={}

    def scopes(self,owner,conversation,shard):
        # Every quota transaction follows this order. The fixed shard row is
        # the first mutex, before dynamically keyed owner/conversation rows.
        return (('shard',str(shard),self.cluster//self.shards),
                ('owner',owner,self.owner),
                ('conversation',conversation,self.conversation))

    def ensure_scope(self,scope_type,scope_key):
        # Create exactly one quota key in a standalone transaction. No quota
        # mutex or second dynamic key is held, so concurrent first use cannot
        # form a wait cycle. Offline projection rebuilds tombstone keys with
        # no authoritative reservations; those archived counters are no longer
        # current. Revive them at zero, preserving every live row's count.
        # Admission/release transactions only lock existing rows and therefore
        # have one fixed lock order.
        with db.tx() as cur:
            cur.execute('INSERT INTO sse_quota_usage(namespace,scope_type,scope_key) VALUES(%s,%s,%s) '
                        'ON DUPLICATE KEY UPDATE active_count=IF(is_deleted=1,0,active_count),is_deleted=0',
                        (self.namespace,scope_type,str(scope_key)))

    def lock_scopes(self,cur,owner,conversation,shard):
        rows=[]
        for scope_type,scope_key,limit in self.scopes(owner,conversation,shard):
            cur.execute('SELECT id,active_count FROM sse_quota_usage WHERE namespace=%s AND scope_type=%s AND scope_key=%s AND is_deleted=0 FOR UPDATE',
                        (self.namespace,scope_type,scope_key));row=cur.fetchone()
            if not row:raise RuntimeError('Missing SSE quota scope')
            rows.append((scope_type,limit,row))
        return rows

    def reap(self,owner,conversation,shard):
        with db.tx() as cur:
            budget=value('SSE_REAP_BATCH_SIZE')
            probes=[];args=[]
            for column,index,scope in (('quota_shard','ix_sse_active_scope',shard),('owner_id','ix_sse_active_owner',owner),
                                       ('conversation_id','ix_sse_active_conversation',conversation)):
                probes.append('(SELECT pk_id,expires_at,token,owner_id,conversation_id,quota_shard FROM sse_connections FORCE INDEX('+index+') '
                              'WHERE namespace=%s AND is_deleted=0 AND '+column+'=%s AND expires_at<=NOW(6) ORDER BY expires_at,pk_id LIMIT %s)')
                args.extend((self.namespace,scope,budget))
            cur.execute(' UNION ALL '.join(probes),args)
            candidates={row['token']:row for row in cur.fetchall()}
            expired=sorted(candidates.values(),key=lambda row:(row['expires_at'],row['pk_id']))[:budget]
            if not expired:return
            # Lock all fixed shard mutexes first, then every dynamic owner key,
            # then every conversation key. Release and admission use the same
            # type order, so no transaction can hold a dynamic row while
            # waiting for a shard row.
            shards=Counter(str(row['quota_shard']) for row in expired)
            owners=Counter(row['owner_id'] for row in expired)
            conversations=Counter(row['conversation_id'] for row in expired)
            locked={}
            for scope_type,counts in (('shard',shards),('owner',owners),('conversation',conversations)):
                for scope_key in sorted(counts):
                    cur.execute('SELECT id,active_count FROM sse_quota_usage WHERE namespace=%s AND scope_type=%s AND scope_key=%s AND is_deleted=0 FOR UPDATE',
                                (self.namespace,scope_type,scope_key));row=cur.fetchone()
                    if not row:raise RuntimeError('Missing SSE quota scope')
                    locked[scope_type,scope_key]=row
            tokens=[row['token'] for row in expired];marks=','.join(['%s']*len(tokens))
            cur.execute('SELECT token,owner_id,conversation_id,quota_shard FROM sse_connections WHERE namespace=%s '
                        'AND is_deleted=0 AND expires_at<=NOW(6) AND token IN ('+marks+') FOR UPDATE',(self.namespace,*tokens))
            expired=cur.fetchall()
            if not expired:return
            shards=Counter(str(row['quota_shard']) for row in expired)
            owners=Counter(row['owner_id'] for row in expired)
            conversations=Counter(row['conversation_id'] for row in expired)
            tokens=[row['token'] for row in expired];marks=','.join(['%s']*len(tokens))
            cur.execute('DELETE FROM sse_connections WHERE namespace=%s AND token IN ('+marks+')',(self.namespace,*tokens))
            for scope_type,counts in (('shard',shards),('owner',owners),('conversation',conversations)):
                for scope_key,count in counts.items():
                    row=locked[scope_type,scope_key]
                    if not cur.execute('UPDATE sse_quota_usage SET active_count=active_count-%s WHERE id=%s AND active_count>=%s',
                                       (count,row['id'],count)):
                        raise RuntimeError('SSE quota projection underflow')

    def available(self):
        with self.lock:return len(self.active)<self.local

    def candidates(self, owner, conversation, first):
        # A snapshot can only skip a busy shard. All grants still use lock_scopes.
        with db.tx() as cur:
            cur.execute("SELECT scope_type,scope_key,active_count FROM sse_quota_usage "
                        "FORCE INDEX(uk_sse_quota_scope) WHERE namespace=%s AND is_deleted=0 AND "
                        "(scope_type='shard' OR (scope_type='owner' AND scope_key=%s) OR "
                        "(scope_type='conversation' AND scope_key=%s)) LIMIT %s",
                        (self.namespace, owner, conversation, self.shards + 2))
            counts = {(r['scope_type'], r['scope_key']): r['active_count'] for r in cur.fetchall()}
            order = [(first + i) % self.shards for i in range(self.shards)]
            free = [n for n in order if counts.get(('shard', str(n)), 0) < self.cluster // self.shards]
            full = [n for n in order if counts.get(('shard', str(n)), 0) >= self.cluster // self.shards]
            if not free:
                # At most one indexed endpoint per shard, no writes on a full
                # cluster without expired reservations.
                for start in range(0, len(full), 16):
                    group = full[start:start + 16]
                    probe = ("(SELECT quota_shard FROM sse_connections FORCE INDEX(ix_sse_active_scope) "
                             "WHERE namespace=%s AND is_deleted=0 AND quota_shard=%s AND expires_at<=NOW(6) "
                             "ORDER BY expires_at,pk_id LIMIT 1)")
                    cur.execute(' UNION ALL '.join([probe] * len(group)),
                                tuple(v for n in group for v in (self.namespace, n)))
                    free.extend(r['quota_shard'] for r in cur.fetchall())
        return free, counts

    def acquire(self,owner,conversation):
        token=uuid.uuid4().hex;deadline=time.monotonic()+self.ttl
        first_shard=int(token[:8],16)%self.shards
        with self.lock:
            if len(self.active)>=self.local:raise Rejected('local')
            self.active[token]=deadline
        try:
            candidates, counts = self.candidates(owner, conversation, first_shard)
            if not candidates:
                raise Rejected('cluster')
            for kind, key in (('owner', owner), ('conversation', conversation)):
                if (kind, key) not in counts:
                    self.ensure_scope(kind, key)
            for shard in candidates:
                if ('shard', str(shard)) not in counts:
                    self.ensure_scope('shard', shard)
                # No old reservation can belong to three entirely new scopes.
                if any((kind, key) in counts for kind, key, _ in self.scopes(owner, conversation, shard)):
                    self.reap(owner, conversation, shard)
                try:
                    with db.tx() as cur:
                        scopes=self.lock_scopes(cur,owner,conversation,shard)
                        for scope_type,limit,row in scopes:
                            if row['active_count']>=limit:
                                if scope_type=='shard':raise ShardFull()
                                raise Rejected(scope_type)
                        cur.execute('INSERT INTO sse_connections(token,namespace,owner_id,conversation_id,quota_shard,expires_at) VALUES(%s,%s,%s,%s,%s,NOW(6)+INTERVAL %s MICROSECOND)',
                                    (token,self.namespace,owner,conversation,shard,int(self.ttl*1000000)))
                        for _,_,row in scopes:cur.execute('UPDATE sse_quota_usage SET active_count=active_count+1 WHERE id=%s',(row['id'],))
                    return Reservation(self,token,deadline)
                except ShardFull:
                    continue
            raise Rejected('cluster')
        except BaseException as error:
            with self.lock:self.active.pop(token,None)
            if isinstance(error,Rejected):raise
            if isinstance(error,Exception):
                from .errors import exception_site,from_exception
                obs.event('sse.reservation.admission_failed',error_type=type(error).__name__, **exception_details(error),error_code=from_exception(error).code,error_site=exception_site(error))
                raise Rejected('database') from error
            raise


class Reservation:
    def __init__(self,limiter,token,deadline):
        self.limiter,self.token,self.deadline=limiter,token,deadline
        self.lock=threading.Lock();self.closed=False

    def valid(self):
        # Deliberately no Redis or SQL; the fixed reservation never extends.
        return not self.closed and time.monotonic()<self.deadline

    def close(self):
        with self.lock:
            if self.closed:return
            self.closed=True
            try:
                with db.tx() as cur:
                    cur.execute('SELECT owner_id,conversation_id,quota_shard FROM sse_connections WHERE token=%s AND namespace=%s',(self.token,self.limiter.namespace));reservation=cur.fetchone()
                    if reservation:
                        scopes=self.limiter.lock_scopes(cur,reservation['owner_id'],reservation['conversation_id'],reservation['quota_shard'])
                        if cur.execute('DELETE FROM sse_connections WHERE token=%s AND namespace=%s',(self.token,self.limiter.namespace)):
                            for _,_,row in scopes:
                                if not cur.execute('UPDATE sse_quota_usage SET active_count=active_count-1 WHERE id=%s AND active_count>0',(row['id'],)):
                                    raise RuntimeError('SSE quota projection underflow')
            except Exception as error:
                obs.event('sse.reservation.release_failed',error_type=type(error).__name__, **exception_details(error))
                # SQL continues reserving this slot until its absolute expiry.
            finally:
                with self.limiter.lock:self.limiter.active.pop(self.token,None)

"""Fixed SSE connection reservations in SQL; Redis eviction cannot change quotas.

One transaction to admit, one to release. No periodic SQL renewals. The response
lifetime is shorter than its reservation, including blocked downstream sends.
"""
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


class Limiter:
    def __init__(self,*,cluster=None,owner=None,conversation=None,local=None,ttl=None):
        self.cluster=value('CLUSTER_SSE_CONNECTION_LIMIT') if cluster is None else cluster
        self.owner=value('SSE_OWNER_CONNECTION_LIMIT') if owner is None else owner
        self.conversation=value('SSE_CONVERSATION_CONNECTION_LIMIT') if conversation is None else conversation
        self.local=allocation('CLUSTER_SSE_CONNECTION_LIMIT','API_INSTANCE_COUNT') if local is None else local
        self.ttl=(value('EVENT_RECONNECT_SECONDS')+value('EVENT_HEARTBEAT_SECONDS')+value('SSE_RESERVATION_GRACE_SECONDS')) if ttl is None else ttl
        self.namespace=os.getenv('XIAOBAI_REDIS_PREFIX','xiaobai:')
        if len(self.namespace)>160:raise ValueError('Redis/SQL namespace prefix must fit 160 characters')
        self.lock=threading.Lock();self.active={}

    def available(self):
        with self.lock:return len(self.active)<self.local

    def acquire(self,owner,conversation):
        token=uuid.uuid4().hex;deadline=time.monotonic()+self.ttl
        with self.lock:
            if len(self.active)>=self.local:raise Rejected('local')
            self.active[token]=deadline
        try:
            with db.tx() as cur:
                # Admission is serialized; only tiny, bounded connection records
                # are counted, never the durable conversation/event history.
                cur.execute("INSERT INTO media_admission(resource) VALUES('sse') ON DUPLICATE KEY UPDATE resource=resource,is_deleted=0")
                cur.execute("SELECT resource FROM media_admission WHERE resource='sse' AND is_deleted=0 FOR UPDATE")
                cur.execute('DELETE FROM sse_connections WHERE expires_at<=NOW(6) LIMIT %s',(value('EVENT_BATCH_SIZE'),))
                cur.execute('SELECT COUNT(*) AS total,COALESCE(SUM(owner_id=%s),0) AS owner,COALESCE(SUM(conversation_id=%s),0) AS conversation FROM sse_connections WHERE namespace=%s AND expires_at>NOW(6) AND is_deleted=0',(owner,conversation,self.namespace))
                counts=cur.fetchone()
                for field,limit in (('cluster',self.cluster),('owner',self.owner),('conversation',self.conversation)):
                    if counts['total' if field=='cluster' else field]>=limit:raise Rejected(field)
                cur.execute('INSERT INTO sse_connections(token,namespace,owner_id,conversation_id,expires_at) VALUES(%s,%s,%s,%s,NOW(6)+INTERVAL %s MICROSECOND)',
                            (token,self.namespace,owner,conversation,int(self.ttl*1000000)))
            return Reservation(self,token,deadline)
        except BaseException as error:
            with self.lock:self.active.pop(token,None)
            if isinstance(error,Rejected):raise
            if isinstance(error,Exception):
                from .errors import exception_site,from_exception
                obs.event('sse.reservation.admission_failed',error_type=type(error).__name__,error_code=from_exception(error).code,error_site=exception_site(error))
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
                with db.tx() as cur:cur.execute('DELETE FROM sse_connections WHERE token=%s AND namespace=%s',(self.token,self.limiter.namespace))
            except Exception as error:
                obs.event('sse.reservation.release_failed',error_type=type(error).__name__)
                # SQL continues reserving this slot until its absolute expiry.
            finally:
                with self.limiter.lock:self.limiter.active.pop(self.token,None)

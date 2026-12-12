"""SQL fixed reservation races and SSE response cleanup; no model/provider calls."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
import time
import uuid
from unittest.mock import patch

from pymysql.err import OperationalError
from redis.exceptions import RedisError
from shared import sse_limit,db
from shared.live_state import client


def expect_rejected(limiter, owner, conversation, reason):
    try: limiter.acquire(owner,conversation)
    except sse_limit.Rejected as error:
        assert error.reason==reason,(error.reason,reason)
    else: raise AssertionError('Over-limit stream admitted')


async def check_response_cleanup(limiter):
    from api.main import SSEStream
    from shared.event_wakeup import broker
    lease=limiter.acquire('response-owner','response-conversation')
    wake=broker.subscribe('response-conversation')
    async def content():
        yield 'data: test\n\n'
        await asyncio.Event().wait()
    messages=[]
    sent=asyncio.Event()
    async def send(message):
        messages.append(message)
        if message['type']=='http.response.body': sent.set()
    async def receive():
        await sent.wait()
        return {'type':'http.disconnect'}
    response=SSEStream(content(),lease,'response-conversation',wake,asyncio.Event())
    await response({'type':'http','asgi':{'spec_version':'2.0'}},receive,send)
    assert not limiter.active,'client disconnect leaked local connection'
    with db.tx() as cur:
        cur.execute('SELECT COUNT(*) n FROM sse_connections WHERE namespace=%s',(limiter.namespace,));assert cur.fetchone()['n']==0
    blocked=limiter.acquire('blocked-owner','blocked-conversation')
    blocked_wake=broker.subscribe('blocked-conversation')
    async def blocked_send(message):
        if message['type']=='http.response.body': await asyncio.Event().wait()
    async def no_disconnect(): await asyncio.Event().wait()
    with patch.dict(os.environ,{'XIAOBAI_EVENT_RECONNECT_SECONDS':'5','XIAOBAI_EVENT_HEARTBEAT_SECONDS':'1'}):
        response=SSEStream(content(),blocked,'blocked-conversation',blocked_wake,asyncio.Event())
        await asyncio.wait_for(response({'type':'http','asgi':{'spec_version':'2.0'}},no_disconnect,blocked_send),8)
    assert not limiter.active,'stalled sender bypassed lifetime cleanup'
    # Renewal failure must wake the stream and terminate it; release still runs.
    from api.main import events
    from api.auth import owner
    from api.main import app
    from fastapi.testclient import TestClient
    with patch('api.main.activity_snapshot',return_value={'cursor':0,'running':True,'queued':False}), \
         patch('api.main.event_page',return_value=[]), \
         patch('api.main.sse_limiter',limiter), \
         patch('shared.sse_limit.Reservation.valid',return_value=False), \
         patch.dict(os.environ,{'XIAOBAI_EVENT_HEARTBEAT_SECONDS':'1'}):
        app.dependency_overrides[owner]=lambda:'renewal-owner'
        try:
            # Run a fresh test event loop outside this coroutine's loop.
            def request():
                with TestClient(app) as test:
                    response=test.get('/api/conversations/renewal-conversation/events')
                    assert response.status_code==200
                    assert 'event: retry_later' in response.text
            await asyncio.to_thread(request)
        finally: app.dependency_overrides.pop(owner,None)
    assert not limiter.active,'reservation validity failure leaked local connection'
    from fastapi import HTTPException
    app.dependency_overrides[owner]=lambda:'permission-owner'
    try:
        def errors():
            with TestClient(app) as test:
                with patch('api.main.activity_snapshot',side_effect=HTTPException(404,'foreign')), \
                     patch.object(limiter,'acquire',wraps=limiter.acquire) as acquire:
                    assert test.get('/api/conversations/foreign/events').status_code==404
                    acquire.assert_not_called()
                with patch('api.main.activity_snapshot',return_value={'cursor':0,'running':True,'queued':False}), \
                     patch('api.main.sse_limiter',limiter), \
                     patch('api.main.event_page',side_effect=HTTPException(404,'deleted')):
                    assert test.get('/api/conversations/deleted/events').status_code==404
        await asyncio.to_thread(errors)
    finally: app.dependency_overrides.pop(owner,None)
    assert not limiter.active,'initial history failure leaked a connection'


def main():
    namespace='sse-test-'+uuid.uuid4().hex+':'
    # This suite isolates lease/cleanup behavior; rate smoothing has its own suite.
    with patch.dict(os.environ,{'XIAOBAI_REDIS_PREFIX':namespace,'XIAOBAI_CLUSTER_API_RATE_BURST':'32',
                                'XIAOBAI_SSE_QUOTA_SHARDS':'4'}):
        try:
            first=sse_limit.Limiter(cluster=4,owner=10,conversation=10,local=4)
            second=sse_limit.Limiter(cluster=4,owner=10,conversation=10,local=4)
            def acquire(i):
                try: return (first if i%2 else second).acquire('owner-'+str(i),'conversation-'+str(i))
                except sse_limit.Rejected as error: return error
            with ThreadPoolExecutor(max_workers=12) as pool:
                results=list(pool.map(acquire,range(12)))
            leases=[result for result in results if isinstance(result,sse_limit.Reservation)]
            rejected=[(result.reason,getattr(result.__cause__,'args',None)) for result in results if isinstance(result,sse_limit.Rejected)]
            assert len(leases)==4,(len(leases),rejected)
            for lease in leases: lease.close(); lease.close()
            assert not first.active and not second.active
            owner1=sse_limit.Limiter(cluster=4,owner=1,conversation=4,local=4)
            owner2=sse_limit.Limiter(cluster=4,owner=1,conversation=4,local=4)
            lease=owner1.acquire('same-owner','c1')
            expect_rejected(owner2,'same-owner','c2','owner'); lease.close()
            conv=sse_limit.Limiter(cluster=4,owner=4,conversation=1,local=4)
            lease=conv.acquire('a','same-conversation')
            expect_rejected(conv,'b','same-conversation','conversation'); lease.close()
            local=sse_limit.Limiter(cluster=4,owner=4,conversation=4,local=1)
            lease=local.acquire('a','c1'); expect_rejected(local,'b','c2','local'); lease.close()
            expiring=sse_limit.Limiter(cluster=1,owner=1,conversation=1,local=1,ttl=.15)
            abandoned=expiring.acquire('crashed-owner','crashed-conversation')
            time.sleep(.2)
            replacement=sse_limit.Limiter(cluster=1,owner=1,conversation=1,local=1,ttl=1).acquire('crashed-owner','crashed-conversation')
            assert not abandoned.valid(),'expired lease resurrected'
            abandoned.close()
            assert replacement.valid(),'old release deleted replacement'
            replacement.close()
            with patch('shared.sse_limit.db.tx',side_effect=RuntimeError('offline')):
                expect_rejected(first,'offline-owner','offline-conversation','database')
            with patch('shared.sse_limit.db.tx',side_effect=OperationalError(1213,'deadlock')) as transaction:
                expect_rejected(first,'deadlock-owner','deadlock-conversation','database')
                transaction.assert_called_once()
            assert not first.active,'SQL failure leaked local quota'
            asyncio.run(check_response_cleanup(first))
            print('PASS: cross-instance cluster/account/conversation/local caps, expiry, no resurrection, idempotent release, SQL fail-closed without Redis, disconnect cleanup and renewal loss')
        finally:
            with db.tx() as cur:
                cur.execute('DELETE FROM sse_connections WHERE namespace=%s',(namespace,))
                cur.execute('DELETE FROM sse_quota_usage WHERE namespace=%s',(namespace,))


if __name__=='__main__': main()

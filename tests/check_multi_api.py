"""Two real API processes: B commits, A pushes, reconnect to B replays MySQL history."""
import asyncio
import os
from pathlib import Path
import socket
import subprocess
import sys
from unittest.mock import patch

import httpx

from shared import accounts, db, live_state


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        return sock.getsockname()[1]


async def read_id(lines):
    async for line in lines:
        if line.startswith('id: '): return int(line[4:])
    raise AssertionError('SSE closed before expected event')


async def check(a,b,cid,account):
    async with httpx.AsyncClient(timeout=5) as client:
        for base in (a,b):
            for _ in range(100):
                try:
                    if (await client.get(base+'/healthz')).status_code==200:break
                except httpx.TransportError:pass
                await asyncio.sleep(.05)
            else:raise AssertionError('API did not start')
        (await client.post(a+'/api/login',json=account)).raise_for_status()
        path='/api/conversations/'+cid
        async with client.stream('GET',a+path+'/events') as stream:
            stream.raise_for_status()
            lines=stream.aiter_lines()
            first=await asyncio.wait_for(read_id(lines),3)
            assert first==1,first
            # This short status request is deliberately sent to B while A owns SSE.
            state=(await client.get(b+path+'/activity')).raise_for_status().json()
            assert state['running'] and state['cursor']==1,state
            async with client.stream('GET',b+path+'/events') as second:
                second.raise_for_status()
                second_lines=second.aiter_lines()
                assert await asyncio.wait_for(read_id(second_lines),3)==1
                # Keep the real connection-rate gate: quota probe waits for its next token.
                await asyncio.sleep(.25)
                blocked=await client.get(b+path+'/events')
                assert blocked.status_code==429,blocked.text
                submitted=(await client.post(b+path+'/messages',json={
                    'text':'cross API event delivery check','request_id':db.ident()})).raise_for_status().json()
                pushed=await asyncio.wait_for(asyncio.gather(read_id(lines),read_id(second_lines)),3)
                assert pushed==[2,2],pushed  # EVENT_POLL_SECONDS=30: Redis must wake both APIs.
                history=(await client.get(b+path+'/history?after=1')).raise_for_status().json()
                assert history['events'][0]['turn_id']==submitted['turn_id']
        # A releases its cluster lease on disconnect; the same user can reconnect at B.
        for _ in range(20):
            await asyncio.sleep(.25)
            async with client.stream('GET',b+path+'/events?after=1') as replacement:
                if replacement.status_code in (429,503):continue
                replacement.raise_for_status()
                replay=await asyncio.wait_for(read_id(replacement.aiter_lines()),3)
                assert replay==2,replay
                break
        else:raise AssertionError('SSE lease was not released across APIs')
    print('PASS: two actual APIs share login/state, B commit wakes SSE at A within 3s, third stream rejects while both streams receive events, reconnect at B replays cursor')


def main():
    uid,cid,tid=(db.ident() for _ in range(3))
    account={'username':'multi-api-'+cid[:10],'password':db.ident()}
    uid=accounts.create(**account)
    processes=[]
    namespace='multi-api-test-'+cid+':'
    try:
        with db.tx() as cur:
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,lease,lease_until) VALUES(%s,%s,'cross API test',%s,%s,NOW(6)+INTERVAL 1 HOUR)",(cid,uid,cid,db.ident()))
            cur.execute("INSERT INTO turns(id,conversation_id,source,dedupe_key,payload,status,owner_id) SELECT %s,%s,'media',%s,'{}','running',c.owner_id FROM conversations c WHERE c.id=%s",(tid,cid,tid,cid))
            db.event(cur,cid,'assistant.message',{'text':'initial fixture'},tid)
        with patch.dict(os.environ,{'XIAOBAI_REDIS_PREFIX':namespace,'XIAOBAI_API_INSTANCE_COUNT':'2',
                'XIAOBAI_SSE_CONVERSATION_CONNECTION_LIMIT':'2','XIAOBAI_SSE_OWNER_CONNECTION_LIMIT':'2',
                'XIAOBAI_CLUSTER_API_REQUEST_LIMIT':'0','XIAOBAI_CLUSTER_API_RATE_BURST':'0',
                'XIAOBAI_EVENT_POLL_SECONDS':'30','XIAOBAI_COOKIE_PATH':'/','XIAOBAI_SECURE_COOKIE':'0'}):
            bases=[]
            for label in ('a','b'):
                number=port();bases.append(f'http://127.0.0.1:{number}')
                log=Path(os.environ['XIAOBAI_DATA'])/'tmp'/f'multi-api-{cid}-{label}.log'
                with log.open('w') as out:
                    processes.append(subprocess.Popen([sys.executable,'-m','tests.owned_api','api.main:app',
                        '--host','127.0.0.1','--port',str(number),'--no-access-log'],stdout=out,stderr=out))
            asyncio.run(check(*bases,cid,account))
    finally:
        for process in processes:process.terminate()
        for process in processes:
            try:process.wait(timeout=10)
            except subprocess.TimeoutExpired:process.kill();process.wait()
        with db.tx() as cur:
            cur.execute('DELETE FROM sse_connections WHERE namespace=%s',(namespace,))
            for table in ('conversation_events','turns'):cur.execute('DELETE FROM '+table+' WHERE conversation_id=%s',(cid,))
            cur.execute('DELETE FROM conversations WHERE id=%s',(cid,))
            cur.execute('DELETE FROM login_sessions WHERE owner_id=%s',(uid,))
            cur.execute('DELETE FROM accounts WHERE id=%s',(uid,))
        redis=live_state.client()
        keys=list(redis.scan_iter(match=namespace+'*'))
        if keys:redis.delete(*keys)


if __name__=='__main__':main()

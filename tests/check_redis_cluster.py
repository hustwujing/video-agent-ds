"""An isolated three-node native Redis Cluster; never modifies managed Redis."""
import asyncio
import os
from pathlib import Path
import random
import socket
import subprocess
import tempfile
import time
from unittest.mock import patch
from redis import Redis
from shared import live_state,event_wakeup,turn_ready,sse_limit,db
from shared.settings import DATA


def ports():
    chosen=[]
    while len(chosen)<3:
        port=random.randrange(20000,40000)
        if any(abs(port-other)<100 for other in chosen):continue
        sockets=[]
        try:
            for number in (port,port+10000):
                sock=socket.socket();sock.bind(('127.0.0.1',number));sockets.append(sock)
            chosen.append(port)
        except OSError:pass
        finally:
            for sock in sockets:sock.close()
    return chosen


async def notification():
    broker=event_wakeup.Broker();wake=broker.subscribe('cluster-conversation')
    try:
        await asyncio.wait_for(wake.wait(),5);wake.clear()
        await asyncio.to_thread(event_wakeup.publish,{'cluster-conversation'})
        await asyncio.wait_for(wake.wait(),5)
    finally:
        broker.task.cancel()
        try:await broker.task
        except asyncio.CancelledError:pass
        broker.unsubscribe('cluster-conversation',wake)


def main():
    processes=[];numbers=ports();namespace='native-cluster-'+db.ident()+':'
    with tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='native-redis-cluster-') as directory:
        root=Path(directory)
        try:
            for number in numbers:
                node=root/str(number);node.mkdir()
                with (node/'redis.log').open('w') as out:
                    processes.append(subprocess.Popen(['/usr/bin/redis-server','--bind','127.0.0.1','--port',str(number),
                        '--cluster-enabled','yes','--cluster-config-file','nodes.conf','--dir',str(node),
                        '--save','','--appendonly','no','--maxmemory','8mb','--maxmemory-policy','allkeys-lru'],stdout=out,stderr=out))
            nodes=[Redis(host='127.0.0.1',port=number,socket_timeout=.3,decode_responses=True) for number in numbers]
            for client in nodes:
                for _ in range(100):
                    try:
                        if client.ping():
                            expected=processes[nodes.index(client)].pid
                            assert int(client.info('server')['process_id'])==expected,'port belongs to another process'
                            break
                    except Exception:pass
                    time.sleep(.02)
                else:raise AssertionError('isolated Redis failed to start')
            created=subprocess.run(['/usr/bin/redis-cli','--cluster','create',*[f'127.0.0.1:{number}' for number in numbers],'--cluster-replicas','0','--cluster-yes'],stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=20)
            assert created.returncode==0,created.stdout
            for _ in range(100):
                if all(node.cluster('info')['cluster_state']=='ok' for node in nodes):break
                time.sleep(.1)
            else:raise AssertionError('isolated Redis Cluster did not become ready')
            with patch.dict(os.environ,{'XIAOBAI_REDIS_URL':f'redis://127.0.0.1:{numbers[0]}','XIAOBAI_REDIS_PREFIX':namespace,'XIAOBAI_REDIS_CLUSTER_MODE':'1'}):
                turn_ready.writer.cache_clear()
                calls=[]
                load=lambda:(calls.append(1) or {'owner_id':'owner','cursor':1,'queued':False,'running':False})
                assert live_state.activity('cluster-conversation','owner',load)['cursor']==1
                assert live_state.activity('cluster-conversation','owner',load)['cursor']==1 and len(calls)==1
                event_wakeup.publish({'cluster-conversation','another-slot'})
                assert live_state.activity('cluster-conversation','owner',load)['cursor']==1 and len(calls)==2
                live_state.cache_session('hash','owner',60);assert live_state.session('hash')=='owner'
                live_state.revoke('hash');assert not live_state.session('hash')
                turn_ready.publish({'test-turn'})
                assert turn_ready.writer(os.environ['XIAOBAI_REDIS_URL']).xlen(turn_ready.stream_key())==1
                asyncio.run(notification())
                # Quota correctness is independent of every Redis key disappearing.
                limiter=sse_limit.Limiter(cluster=1,owner=1,conversation=1,local=1)
                reservation=limiter.acquire('cluster-owner','cluster-conversation')
                try:
                    for node in nodes:node.flushdb()
                    other=sse_limit.Limiter(cluster=1,owner=1,conversation=1,local=1)
                    try:other.acquire('another-owner','another-conversation')
                    except sse_limit.Rejected as error:assert error.reason=='cluster'
                    else:raise AssertionError('cache loss reset SQL SSE capacity')
                    with patch('shared.sse_limit.db.tx',side_effect=AssertionError('periodic SQL query')):
                        for _ in range(1000):assert reservation.valid()
                finally:reservation.close()
                print('PASS: native 3-node cluster routes MOVED, same-slot state/session Lua, wake stream, cross-node Pub/Sub, Redis data loss preserves SQL SSE quota, 1000 validity checks perform zero SQL')
        finally:
            turn_ready.writer.cache_clear()
            for process in processes:
                if process.poll() is None:process.terminate()
            for process in processes:
                try:process.wait(timeout=5)
                except subprocess.TimeoutExpired:process.kill();process.wait()
            with db.tx() as cur:cur.execute('DELETE FROM sse_connections WHERE namespace=%s',(namespace,))


if __name__=='__main__':main()

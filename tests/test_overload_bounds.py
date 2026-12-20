"""Isolated overload/fault checks: no live SQL, Redis, BOSS or generation calls."""
import asyncio
from collections import Counter
import errno
import json
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import tracemalloc
import unittest
from unittest.mock import patch
import zipfile

import httpx
from shared.api_gate import Gate
from shared.errors import from_exception,OperationError
from shared.sql_budget import Budget,control_request
from shared import storage_budget, materials


class Bounds(unittest.TestCase):
    def setUp(self):
        self.env=patch.dict('os.environ',{'XIAOBAI_API_INSTANCE_COUNT':'1','XIAOBAI_CLUSTER_API_REQUEST_LIMIT':'36',
            'XIAOBAI_CLUSTER_API_RESERVED_REQUESTS':'16','XIAOBAI_CLUSTER_API_CONTROL_RESERVED':'4',
            'XIAOBAI_CLUSTER_READ_RATE_BURST':'32','XIAOBAI_CLUSTER_API_RATE_BURST':'0',
            'XIAOBAI_CLUSTER_SUBMIT_RATE_BURST':'0',
            'XIAOBAI_CLUSTER_API_DB_CONNECTION_LIMIT':'16','XIAOBAI_CLUSTER_API_DB_CONTROL_RESERVED':'2'})
        self.env.start();self.addCleanup(self.env.stop)

    def test_read_flood_rate_bounded_with_completed_requests(self):
        now=0.;gate=Gate(clock=lambda:now);accepted=0
        for n in range(100000):
            now=n/100000
            ok,_=gate.acquire('GET','/api/conversations')
            if ok:accepted+=1;gate.release('GET','/api/conversations')
        self.assertEqual(accepted,132) # 33 initial + floor(99.999) replenished
        self.assertEqual(gate.inflight,0)

    def test_images_cannot_take_control_reserve(self):
        gate=Gate()
        for _ in range(32):self.assertTrue(gate.acquire('GET','/api/conversations/c/files/file')[0])
        diagnostic = {}
        self.assertFalse(gate.acquire('GET','/api/conversations/c/files/file',rejection=diagnostic)[0])
        self.assertEqual(diagnostic,{'category':'resource','reason':'control_reserve'})
        for _ in range(4):self.assertTrue(gate.acquire('POST','/api/conversations/c/jobs/j/cancel')[0])
        self.assertFalse(gate.acquire('POST','/api/conversations/c/jobs/j/cancel')[0])
        self.assertEqual(gate.inflight,36)

    def test_uploads_and_approval_budget(self):
        now=0.;gate=Gate(clock=lambda:now)
        self.assertTrue(gate.acquire('POST','/api/library/uploads')[0]);now=1
        self.assertTrue(gate.acquire('POST','/api/library/uploads')[0]);now=2
        diagnostic = {}
        self.assertFalse(gate.acquire('POST','/api/library/uploads',rejection=diagnostic)[0])
        self.assertEqual(diagnostic,{'category':'submit','reason':'upload_capacity'})
        gate.release('POST','/api/library/uploads')
        self.assertTrue(gate.acquire('POST','/api/library/uploads')[0])
        self.assertFalse(gate.acquire('POST','/api/conversations/c/approvals/a/approved')[0])

    def test_sql_reserve_and_release(self):
        budget=Budget();ordinary=[budget.acquire() for _ in range(14)]
        with self.assertRaises(OperationError):budget.acquire()
        token=control_request.set(True)
        try:
            control=[budget.acquire() for _ in range(2)]
            with self.assertRaises(OperationError):budget.acquire()
        finally:control_request.reset(token)
        for release in ordinary+control:release();release() # double-close safe
        releases=[budget.acquire() for _ in range(14)]
        for release in releases:release()

    def test_disk_and_archive_faults(self):
        self.assertEqual(from_exception(OSError(errno.ENOSPC,'details')).code,'storage_capacity')
        with patch('shared.storage_budget.shutil.disk_usage',return_value=type('Usage',(),{'free':0})()):
            with self.assertRaises(OperationError):storage_budget.require_space(Path('.'))
        with patch('shared.storage_budget.DATA',Path('/')):
            with self.assertRaises(RuntimeError):storage_budget.require_data_disk()
        with self.assertRaises(materials.MaterialError):materials.safe_name('a'*513)
        with tempfile.TemporaryDirectory(dir=storage_budget.DATA/'tmp') as root:
            root=Path(root);archive=root/'bad.zip'
            # Deceiving directory count: rejected before zipfile parses/allocates entries.
            archive.write_bytes(struct.pack('<4s4H2IH',b'PK\x05\x06',0,0,10001,10001,0,0,0))
            with patch('shared.materials.zipfile.ZipFile',side_effect=AssertionError('parsed oversized directory')):
                with self.assertRaises(materials.MaterialError):materials.unpack(archive,root/'out')

    def test_body_limit_and_thousand_requests(self):
        from api.main import app
        from api.auth import owner
        async def check():
            transport=httpx.ASGITransport(app=app,raise_app_exceptions=False)
            async with httpx.AsyncClient(transport=transport,base_url='http://test') as client:
                with patch('api.main.request_gate',Gate()),patch('shared.db.connect',side_effect=AssertionError('SQL reached')) as sql:
                    response=await client.post('/api/conversations/c/messages',content=b'x'*(1024**2+1))
                    self.assertEqual(response.status_code,413,response.text);sql.assert_not_called()
                with patch('api.main.request_gate',Gate()),patch('shared.db.connect',side_effect=AssertionError('SQL reached')) as sql:
                    async def chunks():
                        for _ in range(17):yield b'x'*65536
                    response=await client.post('/api/conversations/c/messages',content=chunks())
                    self.assertEqual(response.status_code,413,response.text);sql.assert_not_called()
                with patch('api.main.request_gate',Gate()),patch('api.main.configured',side_effect=lambda name:.01 if name=='API_BODY_READ_SECONDS' else __import__('shared.runtime_config',fromlist=['value']).value(name)):
                    async def slow():
                        yield b'{';await asyncio.sleep(.1);yield b'}'
                    response=await client.post('/api/conversations/c/messages',content=slow())
                    self.assertEqual(response.status_code,408,response.text)
                # Fill 20 ordinary slots behind a synthetic authentication delay.
                # The same real ASGI middleware rejects the remaining flood before auth/SQL.
                entered=0
                async def delayed_owner():
                    nonlocal entered
                    entered+=1
                    await asyncio.sleep(.5)
                    from fastapi import HTTPException
                    raise HTTPException(401,'test fixture')
                app.dependency_overrides[owner]=delayed_owner
                gate=Gate()
                try:
                    with patch('api.main.request_gate',gate),patch('shared.db.connect',side_effect=AssertionError('SQL reached')) as sql:
                        tracemalloc.start();started=time.monotonic()
                        responses=await asyncio.gather(*(client.get('/api/conversations') for _ in range(1000)))
                        _,peak=tracemalloc.get_traced_memory();tracemalloc.stop()
                        counts=Counter(r.status_code for r in responses)
                        self.assertEqual(counts,{503:980,401:20});self.assertEqual(entered,20)
                        self.assertEqual(gate.inflight,0);sql.assert_not_called()
                        self.assertLess(peak,160*1024**2)
                        print(json.dumps({'isolated_asgi_requests':1000,'status_counts':counts,
                            'authentication_calls':entered,'SQL_calls':0,'python_peak_bytes':peak,
                            'elapsed_seconds':round(time.monotonic()-started,3)}))
                finally:app.dependency_overrides.pop(owner,None)
        with patch('shared.telemetry.event'):asyncio.run(check())

    def test_resource_slot_lasts_until_stream_disconnect(self):
        from api.resource_limit import ResourceLimit
        from api.observability import TraceMiddleware
        async def check():
            started=asyncio.Event();finish=asyncio.Event()
            async def streaming(scope,receive,send):
                await send({'type':'http.response.start','status':200,'headers':[]})
                started.set();await finish.wait()
            with patch.dict('os.environ',{'XIAOBAI_CLUSTER_RESOURCE_CONNECTION_LIMIT':'1'}):limit=ResourceLimit(streaming)
            trace=TraceMiddleware(limit)
            scope={'type':'http','method':'GET','path':'/api/conversations/c/files/f','headers':[]}
            messages=[]
            async def send(message):messages.append(message)
            async def receive():return {'type':'http.disconnect'}
            first=asyncio.create_task(limit(scope,receive,send));await started.wait()
            self.assertEqual(limit.active,1)
            await trace(dict(scope),receive,send)
            self.assertEqual([m['status'] for m in messages if m['type']=='http.response.start'],[200,503])
            self.assertEqual(trace.rejection_reasons,{'resource.resource_connections':1})
            self.assertEqual(trace.rejected,{503:1})
            body = json.loads(messages[-1]['body'])
            self.assertTrue(body['waiting'])
            self.assertEqual(body['error']['code'],'api_resource_capacity')
            self.assertEqual(body['error']['phase'],'admission')
            self.assertEqual(body['error']['side_effect_state'],'none')
            self.assertTrue(body['error']['reference'])
            # A storm of distinct paths does not create one diagnostic label per URL.
            for index in range(1000):
                rejected_scope={**scope,'path':f'/api/conversations/private-{index}/files/private-file-{index}'}
                await trace(rejected_scope,receive,send)
            self.assertEqual(trace.rejection_reasons,{'resource.resource_connections':1001})
            self.assertEqual(len(trace.rejection_reasons),1)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):await first
            self.assertEqual(limit.active,0)
        with patch('api.observability.value',return_value=3600):asyncio.run(check())

    def test_transport_connection_flood_stops_before_asgi_and_samples_logs(self):
        import os
        with tempfile.TemporaryDirectory(dir=storage_budget.DATA/'tmp') as tmp:
            root=Path(tmp)
            with socket.socket() as probe:probe.bind(('127.0.0.1',0));port=probe.getsockname()[1]
            env={**os.environ,'XIAOBAI_API_PORT':str(port),'XIAOBAI_API_BIND':'127.0.0.1','XIAOBAI_DATA':str(root),
                 'XIAOBAI_LIBRARY_SYNC_ENABLED':'0','XIAOBAI_CLUSTER_HTTP_CONNECTION_LIMIT':'4',
                 'XIAOBAI_CLUSTER_API_REQUEST_LIMIT':'1','XIAOBAI_CLUSTER_API_RESERVED_REQUESTS':'0',
                 'XIAOBAI_CLUSTER_API_CONTROL_RESERVED':'0','XIAOBAI_CLUSTER_SSE_CONNECTION_LIMIT':'1','XIAOBAI_SSE_QUOTA_SHARDS':'1'}
            # This test proves the transport rejects before ASGI. A tiny
            # sentinel avoids making this transport-only test depend on DB
            # schema startup; real API admission is tested separately above.
            (root/'transport_sentinel.py').write_text("""async def app(scope, receive, send):
    if scope['type']=='lifespan':
        while True:
            event=await receive()
            if event['type']=='lifespan.startup':await send({'type':'lifespan.startup.complete'})
            else:
                await send({'type':'lifespan.shutdown.complete'});return
    else:
        await send({'type':'http.response.start','status':200,'headers':[(b'content-length',b'2')]})
        await send({'type':'http.response.body','body':b'ok'})
""")
            env['PYTHONPATH']=str(root)+os.pathsep+str(Path(__file__).resolve().parents[1])
            with (root/'server.log').open('w') as log:
                process=subprocess.Popen([sys.executable,'-c',"from api.server import main;main('transport_sentinel:app')"],env=env,stdout=log,stderr=log)
            sockets=[]
            try:
                for _ in range(100):
                    try:
                        response=httpx.get(f'http://127.0.0.1:{port}/api/limits',timeout=1)
                        if response.status_code==200:break
                    except httpx.TransportError:pass
                    time.sleep(.02)
                else:self.fail('isolated API transport did not start')
                for _ in range(3):sockets.append(socket.create_connection(('127.0.0.1',port),timeout=1))
                time.sleep(.05)
                with httpx.Client(timeout=2,headers={'Connection':'close'}) as client:
                    responses=[client.get(f'http://127.0.0.1:{port}/healthz') for _ in range(50)]
                self.assertTrue(all(r.status_code==503 and 'x-request-id' not in r.headers for r in responses))
            finally:
                for sock in sockets:sock.close()
                process.terminate()
                try:process.wait(timeout=5)
                except subprocess.TimeoutExpired:process.kill();process.wait()
            logs=(root/'server.log').read_text()
            self.assertGreaterEqual(logs.count('Exceeded concurrency limit'),1)
            self.assertLessEqual(logs.count('Exceeded concurrency limit'),2,'transport flood produced one warning per rejected connection')

    def test_supervisor_rotation_and_signal(self):
        with tempfile.TemporaryDirectory(dir=storage_budget.DATA/'tmp') as root:
            root=Path(root)
            env={**__import__('os').environ,'XIAOBAI_DATA':str(root),'XIAOBAI_SERVICE':'test-unit',
                 'XIAOBAI_LOG_MAX_BYTES':'65536','XIAOBAI_LOG_BACKUP_COUNT':'2'}
            command=[sys.executable,'scripts/service_runner.py',sys.executable,'-u','-c',
                     "import time;print('hello bearer super-secret');print('x'*300000);time.sleep(30)"]
            runner=subprocess.Popen(command,env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                for _ in range(100):
                    if (root/'logs/test-unit.log.2').exists():break
                    time.sleep(.02)
                else:self.fail('log rotation not reached')
                runner.terminate();runner.wait(timeout=5)
                files=[path for path in (root/'logs').glob('*') if path.suffix!='.lock'];self.assertLessEqual(len(files),3)
                self.assertTrue(all(p.stat().st_size<=65537 for p in files))
                self.assertFalse(list((root/'runtime').glob('test-unit-*.json')))
            finally:
                if runner.poll() is None:runner.kill();runner.wait()


if __name__=='__main__':unittest.main()

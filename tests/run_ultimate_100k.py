"""终极 10 万压力测试: real HTTP/SQL/Redis, bounded turnover, sampled Chromium.

Owns a disposable database, Redis, ingress and child processes. No production
traffic, paid model, cloud sandbox or production object storage is contacted.
Controlled executors use actual subprocesses/files and an HTTP provider double;
this is explicitly NOT 100000 Chromium pages or a cloud throughput certificate.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time
from urllib.request import Request,ProxyHandler,build_opener
from urllib.parse import urlsplit

import pymysql

from ultimate_memory import cgroup_location, cgroup_sample, pss_bytes

ROOT=Path(__file__).resolve().parents[1]
PYTHON=Path(sys.executable)


def atomic(path: Path,value):
    pending=path.with_suffix('.'+secrets.token_hex(4)+'.tmp')
    pending.write_text(json.dumps(value,ensure_ascii=False,default=str)+'\n')
    pending.replace(path)


def identity(nonce,index):
    def key(kind):
        return hashlib.sha256(f'{nonce}:{kind}:{index}'.encode()).hexdigest()[:32]
    return key('owner'),key('conversation'),key('request'),f'ultimate-{nonce}-{index:x}'


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0))
        return sock.getsockname()[1]


def until(check,seconds,message):
    deadline=time.monotonic()+seconds
    while time.monotonic()<deadline:
        lab=os.getenv('ULTIMATE_WORK')
        failures=list(Path(lab).glob('executor-error-*.json')) if lab else []
        if failures:
            raise AssertionError('Controlled executor failed: '+failures[0].read_text()[:1200])
        result=check()
        if result:
            return result
        time.sleep(.1)
    raise AssertionError(message)


def request(base,path,*,cookie=None,body=None):
    headers={'Content-Type':'application/json'}
    if cookie:
        headers['Cookie']='xiaobai_session='+cookie
    call=Request(base+path,data=json.dumps(body).encode() if body is not None else None,headers=headers)
    with build_opener(ProxyHandler({})).open(call,timeout=8) as response:
        return response.read()


class ProviderHTTP:
    """Metered HTTP external-service substitute, separate from real SQL budgets."""
    def __init__(self):
        self.keys=[]
        self.lock=threading.Lock()
        owner=self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass
            def do_POST(self):
                self.connection.settimeout(5)
                size=int(self.headers.get('Content-Length',0))
                assert 0<size<4096
                value=json.loads(self.rfile.read(size))
                key=self.headers['X-Fixture-Key']
                assert len(key)==64
                with owner.lock:
                    owner.keys.append(key)
                if self.path=='/images/generations':
                    assert value['prompt']=='蓝色色块' and value['size']=='2048x2048'
                    data=dict(data=[dict(url='https://output.invalid/fixture/image',size=value['size'],output_format='jpeg')])
                else:
                    assert self.path=='/contents/generations/tasks'
                    assert value['duration']==4 and value['content'][0]['text']=='蓝色色块'
                    data=dict(id='ultimate-'+key[:24])
                self.reply(json.dumps(data).encode(),'application/json')
            def do_GET(self):
                from test_direct_outputs import generated
                self.connection.settimeout(15)
                key=self.headers['X-Fixture-Key']
                with owner.lock:
                    assert key in owner.keys
                if self.path=='/fixture/image':
                    self.reply(generated('mjpeg','2048x2048'),'image/jpeg')
                elif self.path=='/fixture/video':
                    self.reply(generated('mp4','864x496',frames=97),'video/mp4')
                else:
                    task='ultimate-'+key[:24]
                    assert self.path=='/contents/generations/tasks/'+task
                    data=dict(id=task,status='succeeded',content=dict(video_url='https://output.invalid/fixture/video'))
                    self.reply(json.dumps(data).encode(),'application/json')
            def reply(self,data,mime):
                self.send_response(200)
                self.send_header('Content-Type',mime)
                self.send_header('Content-Length',str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        self.server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        self.server.daemon_threads=True
        self.thread=threading.Thread(target=self.server.serve_forever,daemon=True)
        self.thread.start()
        self.url='http://127.0.0.1:'+str(self.server.server_port)
    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)


class Telemetry:
    """One-second bounded sampling; host/global DB values are explicitly shared."""
    def __init__(self,work,processes,redis_client,name,environment):
        self.work,self.processes,self.redis,self.name,self.environment=work,processes,redis_client,name,environment
        self.done=threading.Event()
        self.samples=[]
        self.errors=[]
        self.previous={}
        self.thread=threading.Thread(target=self.run,daemon=True)
    def start(self):
        self.thread.start()
    def close(self):
        self.done.set()
        self.thread.join(5)
    def process(self,pid):
        statline=Path(f'/proc/{pid}/stat').read_text().split(') ',1)[1].split()
        ticks=int(statline[11])+int(statline[12])
        now=time.monotonic()
        old=self.previous.get(pid)
        cpu=(ticks-old[0])/os.sysconf('SC_CLK_TCK')/(now-old[1])*100 if old else 0
        self.previous[pid]=(ticks,now)
        pss = pss_bytes(pid)
        return {'threads':int(statline[17]), 'processes':1, 'pss_bytes':pss or 0,
            'pss_readers':int(pss is not None), 'cpu_percent_one_core':round(cpu,2),'rss_bytes':int(statline[21])*os.sysconf('SC_PAGE_SIZE'),
            'fds':len(list(Path(f'/proc/{pid}/fd').iterdir()))}
    def run(self):
        connection=None
        try:
            connection=pymysql.connect(host=self.environment.get('XIAOBAI_DB_HOST','127.0.0.1'),port=int(self.environment.get('XIAOBAI_DB_PORT','13307')),
                user='root',password=self.environment['XIAOBAI_DB_PASSWORD'],autocommit=True,
                connect_timeout=3,read_timeout=3,write_timeout=3)
            location = cgroup_location(Path('/proc/self/cgroup').read_text())
            while not self.done.is_set():
                sample={'at':time.time(),'groups':{},'shared_cgroup':cgroup_sample(location)}
                seen=set()
                for process in tuple(self.processes):
                    command=' '.join(map(str,process.args))
                    role='browser' if 'check_ultimate_arrival_client' in command else 'clients' if '--actors' in command else 'executors' if '--executor' in command else 'redis' if 'redis-server' in command else 'nginx' if 'nginx' in command else 'api'
                    pending=[process.pid]
                    totals=sample['groups'].setdefault(role,{'cpu_percent_one_core':0,'rss_bytes':0,'fds':0,
                        'threads':0, 'processes':0, 'pss_bytes':0, 'pss_readers':0})
                    while pending:
                        pid=pending.pop()
                        if pid in seen:
                            continue
                        seen.add(pid)
                        try:
                            values=self.process(pid)
                            for key,value_ in values.items():
                                totals[key]+=value_
                            pending.extend(map(int,Path(f'/proc/{pid}/task/{pid}/children').read_text().split()))
                        except (OSError,ValueError,IndexError):
                            pass
                memory={key:int(value_.split()[0])*1024 for key,value_ in (line.split(':',1) for line in Path('/proc/meminfo').read_text().splitlines())}
                sample['host_memory']={key:memory[key] for key in ('MemTotal','MemAvailable')}
                cpu=list(map(int,Path('/proc/stat').read_text().splitlines()[0].split()[1:]))
                old=self.previous.get('host_cpu')
                total=sum(cpu)
                idle=cpu[3]+cpu[4]
                sample['host_cpu_percent']=round(100*(1-(idle-old[1])/max(1,total-old[0])),2) if old else 0
                self.previous['host_cpu']=(total,idle)
                info=self.redis.info()
                sample['redis']={key:info.get(key,0) for key in ('used_memory','connected_clients','total_commands_processed','evicted_keys','rejected_connections','instantaneous_ops_per_sec','keyspace_hits','keyspace_misses')}
                before=time.perf_counter()
                self.redis.ping()
                sample['redis']['ping_ms']=round((time.perf_counter()-before)*1000,3)
                with connection.cursor(pymysql.cursors.DictCursor) as cur:
                    probe_started=time.perf_counter()
                    cur.execute("SHOW GLOBAL STATUS WHERE Variable_name IN ('Threads_connected','Threads_running','Questions','Slow_queries','Handler_read_rnd_next','Handler_read_next','Select_scan','Innodb_row_lock_current_waits','Innodb_row_lock_waits','Innodb_row_lock_time','Innodb_buffer_pool_bytes_data','Innodb_buffer_pool_bytes_dirty','Connections','Aborted_connects','Max_used_connections')")
                    sample['mysql_global']={row['Variable_name']:int(row['Value']) for row in cur.fetchall()}
                    cur.execute('SELECT COUNT(*) AS n FROM information_schema.PROCESSLIST WHERE DB=%s',(self.name,))
                    sample['mysql_test_connections']=cur.fetchone()['n']
                    sample['mysql_probe_ms']=round((time.perf_counter()-probe_started)*1000,3)
                if len(self.samples)<600:
                    self.samples.append(sample)
                with (self.work/'telemetry.ndjson').open('a') as out:
                    out.write(json.dumps(sample)+'\n')
                self.done.wait(1)
        except Exception as error:
            self.errors.append(type(error).__name__+': '+str(error)[:200])
        finally:
            if connection:
                connection.close()
    def summary(self):
        if not self.samples:
            return {'samples':0,'errors':self.errors}
        groups={}
        for name in {name for row in self.samples for name in row['groups']}:
            rows=[row['groups'][name] for row in self.samples if name in row['groups']]
            groups[name]={'baseline':rows[0],'peak':{key:max(row[key] for row in rows) for key in rows[0]},'end':rows[-1]}
        return {'samples':len(self.samples),'errors':self.errors,'process_groups':groups,'host_shared':True,'mysql_global_shared':True,
            'shared_cgroup':{'baseline':self.samples[0]['shared_cgroup'], 'end':self.samples[-1]['shared_cgroup'],
                'peak':{key:max(row['shared_cgroup'][key] for row in self.samples) for key in self.samples[0]['shared_cgroup']}},
            'host_cpu_peak_percent':max(row['host_cpu_percent'] for row in self.samples),
            'host_available_memory_min_bytes':min(row['host_memory']['MemAvailable'] for row in self.samples),
            'mysql_probe_peak_ms':max(row['mysql_probe_ms'] for row in self.samples),
            'mysql_test_connections_peak':max(row['mysql_test_connections'] for row in self.samples),
            'mysql_global':{'baseline':self.samples[0]['mysql_global'],'end':self.samples[-1]['mysql_global'],
                'peak':{key:max(row['mysql_global'][key] for row in self.samples) for key in self.samples[0]['mysql_global']}},
            'redis':{'baseline':self.samples[0]['redis'],'end':self.samples[-1]['redis'],
                'peak':{key:max(row['redis'][key] for row in self.samples) for key in self.samples[0]['redis']}}}


def execute_canary(conversation,turn,kind,directory):
    """Record actual domain calls, not an Agent's tool-selection claim."""
    from scripts.real_machine_hooks import DirectToolEvidence
    from shared import db
    from shared.objects import digest
    selector='ultimate_capacity_'+kind
    identities={'execution_id':os.environ['ULTIMATE_EXECUTION_ID'],
                'conversation_id':conversation['id'],'turn_id':turn['id'],'run_id':'ultimate'}
    with DirectToolEvidence(selector,identities) as evidence:
        result=_execute_canary(conversation,turn,kind,directory,evidence)
        with db.tx() as cur:
            cur.execute('SELECT id,conversation_id,turn_id,status,phase FROM media_jobs WHERE id=%s',
                        (result['job_id'],))
            job=cur.fetchone()
            cur.execute('SELECT job_id,conversation_id,request_key,task_id,state FROM provider_attempts '
                        'WHERE job_id=%s AND is_deleted=0 LIMIT 3',(result['job_id'],))
            attempts=cur.fetchall()
            cur.execute('SELECT conversation_id,name,object_ref FROM assets '
                        'WHERE conversation_id=%s AND name=%s AND is_deleted=0 LIMIT 2',
                        (conversation['id'],result['file']))
            assets=cur.fetchall()
        def route():
            names=[call['name'] for call in evidence.calls]
            expected=(['media.submit','media.claim','sandbox.local_process','objects.put','media.finish']
                      if kind=='sandbox' else ['workspace.publish_fixture','direct.approve','direct.enqueue',
                                               'media.claim','direct.dispatch','objects.get'])
            assert names==expected,(names,expected)
            return {'matched_count':len(names),'expected_count':len(expected)}
        evidence.assertion('dedicated_tools_first',route)
        def unique():
            count=0 if kind=='sandbox' else 1
            assert len(attempts)==count and len({row['request_key'] for row in attempts})==count
            if count:
                attempt, = attempts
                assert attempt['state']=='completed' and attempt['request_key']==result['request_key']
                if kind=='video':
                    assert attempt['task_id']=='ultimate-'+result['request_key'][:24]
                else:
                    assert attempt['task_id'] is None
            assert len(assets)==1 and job['status']=='completed' and job['phase']=='done'
            return {'submit_count':len(attempts),'expected_count':count,'resource_count':len(assets)}
        evidence.assertion('no_duplicate_side_effects',unique)
        def original():
            assert (job['id'],job['conversation_id'],job['turn_id'])==(result['job_id'],conversation['id'],turn['id'])
            assert all(row['job_id']==job['id'] and row['conversation_id']==conversation['id'] for row in attempts)
            assert db.decode(assets[0]['object_ref'])==result['ref']
            actual=digest(directory/result['file'])
            assert (actual['size'],actual['sha256'])==(result['ref']['size'],result['ref']['sha256'])
            return {'matched_count':1+len(attempts)+len(assets),'actual_bytes':actual['size']}
        evidence.assertion('original_identity_preserved',original)
        result['tool_operations']=[call['name'] for call in evidence.calls]
        result['evidence_selector']=selector
    return result


def _execute_canary(conversation,turn,kind,directory,evidence):
    """Exercise real domain submission/claims/receipt/asset/cleanup transactions."""
    from shared import db,media,media_queue,direct_admission
    from shared.objects import ObjectStore
    cid=conversation['id']
    lease=conversation['lease']
    tid=turn['id']
    if kind=='sandbox':
        args={'title':'压力 CSV','instruction':'Compute CSV total','input_mode':'none','result_mode':'files',
              'expected_artifacts':['result.csv'],'harness':'deepseek'}
        accepted=evidence.call('media.submit',lambda:media.submit(cid,lease,tid,'agent_edit',None,args),
                               lambda result:{'result_category':'accepted','result_count':int(bool(result.get('job_id')))})
    else:
        import ultimate_direct
        phase='design' if kind=='image' else 'batch'
        shot='shot_01'
        # Publish a real current-protocol plan before any browser can discover the run.
        # This explicit approval is confined to the disposable lab, never a user grant.
        def publish_fixture():
            from shared import script_confirmation,generation_scope,generation_settings,workspace_projection,materials
            from shared import run_state
            # The browser resolves immutable conversation pins, including the
            # two real runtime packages, even with the test Indexer disabled.
            with db.tx() as cur:
                cur.execute("SELECT id,slug FROM material_items WHERE kind='shared' "
                            "AND slug IN ('platform','shared_assets') AND is_deleted=0 LIMIT 3")
                runtime=cur.fetchall()
            if not runtime:
                store = materials.store()
                assert store.bucket is None and store.local == Path(os.environ['ULTIMATE_WORK'])/'objects'
                for slug in ('platform','shared_assets'):
                    archive=directory/(slug+'.zip')
                    archive.parent.mkdir(parents=True,exist_ok=True)
                    descriptor=materials.package_folder(ROOT/'templates'/slug,archive,kind='shared',slug=slug)
                    descriptor=materials.upload_files(descriptor,archive,ROOT/'templates'/slug)
                    materials.publish_item(descriptor,None,bootstrap=True)
                with db.tx() as cur:
                    cur.execute("SELECT id,slug FROM material_items WHERE kind='shared' "
                                "AND slug IN ('platform','shared_assets') AND is_deleted=0 LIMIT 3")
                    runtime=cur.fetchall()
            assert len(runtime)==2 and {row['slug'] for row in runtime}=={'platform','shared_assets'}
            workspace=directory/'workspace'/cid
            run=workspace/'runs'/'ultimate'
            run.mkdir(parents=True)
            state=ultimate_direct.plan(kind,cid,shot)
            with db.tx() as cur:
                db.fence(cur,cid,lease)
                state['generation_settings']=generation_settings.resolve(cur,conversation)
            atomic(run/'run_state.json',state)
            model=run_state.read(run/'run_state.json')
            assert model['run_id']=='ultimate' and model['plan_version']==1
            manifest=ObjectStore().snapshot(workspace,portable=True)
            prepared=script_confirmation.prepare(state)
            generation=generation_scope.prepare(state,manifest,workspace)
            with db.tx() as cur:
                cur.execute('SELECT DATABASE() AS name')
                assert cur.fetchone()['name'].startswith('xiaobai_claim_check_ultimate_')
                db.fence(cur,cid,lease)
                cur.execute('UPDATE conversations SET workspace=%s,active_run=%s WHERE id=%s',
                            (db.encode(manifest),'ultimate',cid))
                workspace_projection.replace(cur,cid,manifest)
                # Fixture pins explicitly use the domain primitive: background
                # discovery is disabled, while browser exact-version reads remain real.
                for item in runtime:
                    cur.execute('SELECT id,current_version FROM material_items WHERE id=%s FOR UPDATE',(item['id'],))
                    materials._pin_item(cur,cid,None,None,cur.fetchone())
                script_confirmation.sync(cur,cid,prepared)
                cur.execute('UPDATE creative_plans SET confirmed_hash=content_hash '
                            'WHERE conversation_id=%s AND run_id=%s',(cid,'ultimate'))
                generation_scope.sync(cur,cid,generation)
            return state,manifest,workspace
        fixture=evidence.call('workspace.publish_fixture',publish_fixture,
                              lambda result:{'result_category':'published_plan','resource_count':len(result[1])})
        sale,aid=evidence.call('direct.approve',lambda:ultimate_direct.approve(conversation,turn,kind,phase,shot,*fixture),
                               lambda result:{'result_category':'approved','result_count':len(result[0].batch.targets)})
        accepted=evidence.call('direct.enqueue',lambda:direct_admission.enqueue(cid,lease,tid,aid,phase,sale),
                               lambda result:{'result_category':'accepted','result_count':int(bool(result.get('job_id')))})
    role={'sandbox':'editing','image':'image_generation','video':'generation'}[kind]
    # Each controlled executor has only its own eligible job of this role while
    # creation/claim is serialized by the owned lab lock (never an app lock).
    job=evidence.call('media.claim',lambda:until(lambda:media.claim(role,admission=True),10,'Media job was not claimable'),
                      lambda result:{'result_category':'claimed','result_count':int(bool(result.get('lease')))})
    assert job['id']==accepted['job_id'],'Controlled executor claimed another actor job'
    if kind!='sandbox':
        def claim_next():
            return until(lambda:media.claim(role,admission=False),10,'Direct continuation not claimable')
        result=evidence.call('direct.dispatch',lambda:ultimate_direct.execute(job,sale,directory,claim_next),
                             lambda r:{'result_category':'delivered','result_count':r['steps'],
                                       'actual_bytes':r['ref']['size']})
        output=directory/result['file']
        evidence.call('objects.get',lambda:ObjectStore().get(result['ref'],output),
                      lambda r:{'result_category':'verified_object','actual_bytes':output.stat().st_size})
        return result
    media.started(job)
    media.progress(job,'agent_running')
    directory.mkdir(parents=True,exist_ok=True)
    output=directory/'result.csv'
    evidence.call('sandbox.local_process',lambda:subprocess.run([str(PYTHON),'-c',"import csv,sys;from pathlib import Path;Path(sys.argv[1]).write_text('owner,total\\n'+sys.argv[2]+',6\\n')",str(output),cid],check=True,timeout=10),
                  lambda result:{'result_category':'local_artifact','result_count':int(output.is_file()),'actual_bytes':output.stat().st_size})
    mime='text/csv'
    ref=evidence.call('objects.put',lambda:ObjectStore().put(output),
                      lambda result:{'result_category':'stored_object','actual_bytes':result['size']})
    with db.tx() as cur:
        media.owned(cur,job,lock=True)
        cur.execute('UPDATE media_jobs SET allocation_deadline=UNIX_TIMESTAMP()+60 WHERE id=%s AND is_deleted=0',(job['id'],))
    terminal=evidence.call('media.finish',lambda:media.finish(job,result={'title':'终极压力测试产物','controlled_executor':True},outputs=[(output.name,mime,ref)]),
                           lambda result:{'result_category':result,'result_count':int(result=='completed')})
    assert terminal=='completed'
    with db.tx() as cur:
        cur.execute('SELECT * FROM media_jobs WHERE id=%s AND is_deleted=0 FOR UPDATE',(job['id'],))
        row=cur.fetchone()
        cur.execute("SELECT SUM(active_count) AS active_count FROM media_resource_usage WHERE resource='sandbox' AND is_deleted=0")
        before=cur.fetchone()['active_count']
        assert row['phase']=='cleanup' and before>0,'Completed sandbox released capacity before cleanup'
        # The local execution process has exited. Preserve published artifacts
        # while releasing the same domain cleanup projection.
        media_queue.cleanup_done(cur,row)
        cur.execute("UPDATE media_jobs SET phase='done' WHERE id=%s AND is_deleted=0",(job['id'],))
        cur.execute("SELECT SUM(active_count) AS active_count FROM media_resource_usage WHERE resource='sandbox' AND is_deleted=0")
        after=cur.fetchone()['active_count']
        assert after==before-1
        db.event(cur,row['conversation_id'],'job.cleanup.completed',{'job_id':row['id']},row['turn_id'])
        cleanup={'before':before,'after':after,'finished_at':time.time()}
    return {'job_id':job['id'],'kind':kind,'ref':ref,'file':output.name,'cleanup':cleanup}


def executor_child(path):
    from shared import db,turns,lease
    from shared.runtime_config import value
    import random
    work=Path(path)
    stop=work/'stop'
    initial=work/'initial.json'
    release=work/'release.json'
    while not stop.exists():
        claimed=turns.claim(priority_first=random.randrange(100)<value('DSH_PRIORITY_PICK_PERCENT'))
        if not claimed:
            time.sleep(.15)
            continue
        conversation,turn=claimed
        tid=turn['id']
        with lease.heartbeat('conversations',conversation['id'],conversation['lease']):
            if turn['source']=='media':
                turns.finish(conversation,turn)
                continue
            atomic(work/('claimed-'+tid+'.json'),{'turn_id':tid,'conversation_id':conversation['id'],'at':time.time()})
            if initial.exists() and tid not in json.loads(initial.read_text()):
                atomic(work/('replacement-'+tid+'.json'),{'turn_id':tid,'conversation_id':conversation['id'],'at':time.time()})
            while not stop.exists():
                selected=json.loads(release.read_text()) if release.exists() else {}
                if tid in selected:
                    kind=selected[tid]
                    # A subprocess owns provider environment and execution
                    # identity; no cross-thread os.environ mutations.
                    import fcntl
                    with (work/'canary.lock').open('a') as lock:
                        fcntl.flock(lock,fcntl.LOCK_EX)
                        result=execute_canary(conversation,turn,kind,work/'executions'/tid)
                    with db.tx() as cur:
                        db.fence(cur,conversation['id'],conversation['lease'])
                        db.event(cur,conversation['id'],'assistant.message',{'text':'已完成 '+conversation['id']},tid)
                    result['resource_released_at']=time.time()
                    turns.finish(conversation,turn)
                    atomic(work/('completed-'+tid+'.json'),{**result,'turn_id':tid,'conversation_id':conversation['id'],'at':time.time()})
                    break
                time.sleep(.1)
            if stop.exists():
                with db.tx() as cur:
                    turns.cancel(cur,conversation['id'],tid)
                turns.finish(conversation,turn)


async def one_actor(index,nonce,base,deadline,start,local_ip):
    uid,cid,rid,cookie=identity(nonce,index)
    await asyncio.sleep(max(0,start+index%1000/1000*7-time.time()))
    body=json.dumps({'text':'终极压力任务 '+cid,'request_id':rid},ensure_ascii=False).encode()
    endpoint=urlsplit(base);host=endpoint.hostname or '127.0.0.1';number=endpoint.port
    if number is None:raise ValueError('Ultimate ingress URL must include a port')
    prefix=endpoint.path.rstrip('/')
    sent=time.time()
    writer=None
    try:
        async with asyncio.timeout(deadline):
            reader,writer=await asyncio.open_connection(host,number,local_addr=(local_ip,0))
            writer.write((f'POST {prefix}/api/conversations/{cid}/messages HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nContent-Type: application/json\r\nCookie: xiaobai_session={cookie}\r\nContent-Length: {len(body)}\r\n\r\n').encode()+body)
            await writer.drain()
            submitted=time.time()
            headers=await reader.readuntil(b'\r\n\r\n')
            code=int(headers.split(b' ',2)[1])
            import re
            length=re.search(br'(?im)^content-length: *(\d+)',headers)
            data=await reader.readexactly(int(length[1])) if length else await reader.read(65536)
            parsed=json.loads(data) if data.startswith(b'{') else {}
            assert code in (202,429,503),(code,data[:100])
            if code==202:
                assert isinstance(parsed.get('turn_id'),str),parsed
            retry=re.search(br'(?im)^retry-after: *(\d+)',headers)
            return {'index':index,'status':code,'sent':submitted,'done':time.time(),'turn_id':parsed.get('turn_id'),
                    'retry_after':int(retry[1]) if retry else 30, 'retry_header':bool(retry)}
    except Exception as error:
        return {'index':index,'status':0,'sent':sent,'done':time.time(),'error':type(error).__name__}
    finally:
        if writer:
            writer.close()


def actors_child(directory,first,count,base,nonce,start,local_ip):
    async def run():
        tasks=[one_actor(index,nonce,base,30,start,local_ip) for index in range(first,first+count)]
        return await asyncio.gather(*tasks)
    rows=asyncio.run(run())
    atomic(Path(directory)/f'actors-{first}.json',rows)


def server_process(argv,environment,path):
    log=path.open('a')
    process=subprocess.Popen(argv,env=environment,cwd=ROOT,stdout=log,stderr=log,start_new_session=True)
    log.close()
    return process


def wait_owned_redis(process, client, seconds=10):
    """Accept only the original live child; a free-port race is not readiness."""
    import redis
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError('Owned Redis exited before readiness')
        try:
            if client.ping() is True:
                actual_pid = client.info('server').get('process_id')
                if type(actual_pid) is not int or actual_pid != process.pid:
                    raise AssertionError('Redis endpoint does not belong to original child')
                cluster = client.info('cluster').get('cluster_enabled')
                if type(cluster) is not int or cluster != 0:
                    raise AssertionError('Owned Redis must use standalone mode')
                if process.poll() is not None:
                    raise AssertionError('Owned Redis exited during readiness')
                return {'pid': actual_pid, 'cluster_enabled': cluster}
        except redis.RedisError:
            pass
        time.sleep(.05)
    raise AssertionError('Owned Redis readiness timed out')


from capacity_acceptance_policy import CAPACITY_POLICY

def collect_process_evidence(collector,capture,report,work):
    """Aggregate exact child claims and independently collected distributed sources.

    API processes inherit the real execution identity before serving requests;
    no captured record is rewritten to invent ownership or suppress an error.
    """
    from copy import deepcopy
    from scripts.real_machine_acceptance import evaluate_collected,REQUIRED_CHECKS
    capture.finish()
    collection=collector.report()
    atomic(work/'process-collection.json',collection)
    reviews={};claims=[]
    for kind in ('sandbox','image','video'):
        selector='ultimate_capacity_'+kind
        claim=deepcopy(collector.claims.get(selector))
        source_ids={row['source_id'] for row in collection['observations'] if row.get('case')==selector}
        subset={**collection,'sources':[row for row in collection['sources'] if row['source_id'] in source_ids],
                'observations':[row for row in collection['observations'] if row['source_id'] in source_ids]}
        if claim:
            for part in ('process_logs','tool_routing'):
                claim[part]['sources']=[{'source_id':key} for key in sorted(source_ids)]
            claims.append(claim)
        case={'selector':selector,'acceptance_policy':{'schema_version':1,'log_phases':['execution'],
                                                      'expected_errors':[],'agent_required':False}}
        reviews[kind]=evaluate_collected(case,claim,subset,single_selector=True)
    errors=[row for row in collection['observations'] if row['signals']]
    # Keep the original full-capacity proof AND validate any bucket contention.
    rejects = [row['data'] for row in errors if row.get('error_code') == 'queue_admission_rejected'
               and row['event'] == 'admission.rejected']
    if not any(r.get('total') == r.get('used') == 3 and r.get('locked_slots') == 0 for r in rejects):
        collection['missing'].append('no_committed_full_queue')
    for r in rejects:
        if (any(type(r.get(k)) is not int or not 0 <= r[k] <= 3
                for k in ('total', 'used', 'locked_slots'))
                or r['used'] + r['locked_slots'] != 3):
            collection['missing'].append('unproven_bucket_pressure')
            break
    report['bucket_pressure'] = {'full': sum(r.get('total') == 3 for r in rejects),
                                 'busy': sum(bool(r.get('locked_slots')) for r in rejects)}
    recovery=[row['sha256'] for row in collection['observations']
              if row['event']=='capacity.recovered' and row.get('outcome')=='passed'
              and row['data'].get('result_count')==3 and row['data'].get('request_sent')==report['users']
              and row['data'].get('resource_count',0)>0 and row['data'].get('submit_count')==2
              and row['data'].get('expected_count')==0]
    grouped={}
    for row in errors:
        error={'code':row.get('error_code'),'phase':row.get('error_phase',row.get('phase')),
               'reason':row.get('reason'),'data':row['data'],'injection_point':row.get('injection_point')}
        key=json.dumps(error,sort_keys=True)
        if key not in grouped:
            grouped[key]={**error,'count':0,'observation_refs':[],
                          'recovery_asserted':bool(recovery),'recovery_refs':recovery}
        grouped[key]['count']+=1
        grouped[key]['observation_refs'].append(row['sha256'])
    sources=[{'source_id':row['source_id']} for row in collection['sources']]
    complete=(len(claims)==3 and bool(recovery) and not collection['missing'] and
              all(row['status']=='passed' for row in reviews.values()))
    evidence={'schema_version':1,'collection_scope':'distributed',
        'identities':{'execution_id':work.name},
        'process_logs':{'complete':complete,'sources':sources,'phases':['execution'],
            'phase_refs':{'execution':[ref for claim in claims
                for ref in claim['process_logs']['phase_refs'].get('execution',[])]},
            'errors':list(grouped.values())},
        'tool_routing':{'complete':complete,'sources':sources,'mode':'direct_tools',
            'calls':[call for claim in claims for call in claim['tool_routing']['calls']],
            'checks':{name:{'passed':complete,'evidence':'three_executed_child_assertions_and_capacity_recovery',
                'observation_refs':[ref for claim in claims
                    for ref in claim['tool_routing']['checks'].get(name,{}).get('observation_refs',[])]}
                for name in REQUIRED_CHECKS}}}
    case={'selector':'ultimate_100k_arrival_turnover','acceptance_policy':CAPACITY_POLICY}
    gate=evaluate_collected(case,evidence,collection)
    known={rule['code'] for rule in CAPACITY_POLICY['expected_errors']}
    other=[row for row in errors if row.get('error_code') not in known]
    result={'scope':'owned_two_api_three_executors_and_capacity_assertions',
            'collection_file':'process-collection.json','policy':CAPACITY_POLICY,
            'sources':len(collection['sources']),'captured_bytes':sum(row['bytes'] for row in collection['sources']),
            'max_total_read_bytes':4*1024*1024,'missing':collection['missing'],
            'canary_reviews':reviews,'capacity_backpressure_observations':len(errors)-len(other),
            'other_error_observations':len(other),'unexplained_errors':other,
            'status':gate['status'],'gate':gate}
    report['process_evidence']=result
    report['release_ready']=gate['status']=='passed' and report['status']=='passed'
    atomic(work/'process-evidence.json',result)
    atomic(work/'process-claim.json',evidence)
    print(json.dumps({'case':case['selector'],'passed':report['release_ready'],'acceptance':evidence}),flush=True)


def run(preflight=False, *, mixed=None):
    from shared import db,turns
    from shared.runtime_config import value
    from scripts.ultimate_session import start as start_session
    work, log_paths = start_session(os.environ)
    nonce = work.name
    users=mixed.users if mixed else 1000 if preflight else 100000
    report={'case_id':'RM-ULTIMATE-100K-001','title':'终极 10 万压力测试','users':users,
        'status':'running','preflight':preflight,'scope':'real HTTP users; sampled Chromium; controlled executors/provider; no paid cloud calls'}
    if mixed:
        report.update(case_id=mixed.case_id, title='混合活动与资源回收',scope=mixed.selector)
    atomic(work/'report.json',report)
    print(json.dumps({'event':'ultimate.start','users':users,'output':str(work)},ensure_ascii=False),flush=True)
    previous=dict(os.environ)
    processes=[]
    provider_http=None
    admin=None
    created=False
    monitor=None
    process_collector=None
    process_capture=None
    redis_client=None
    name='xiaobai_claim_check_ultimate_'+nonce
    try:
        environment={key:val for key,val in os.environ.items() if key in {'PATH','LANG','LC_ALL','TZ','CHROME_PATH','NODE_PATH'}
                     or key.startswith('XIAOBAI_DB_')}
        environment.update(PYTHONPATH=str(ROOT),XIAOBAI_DATA=str(work),XIAOBAI_DB_HOST='127.0.0.1',XIAOBAI_DB_NAME=name,
            XIAOBAI_DB_USER='root',XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'],
            XIAOBAI_LIBRARY_SYNC_ENABLED='0',XIAOBAI_API_INSTANCE_COUNT='2',XIAOBAI_API_DEPLOYMENT_COUNT='1',
            XIAOBAI_REDIS_PREFIX='ultimate:'+nonce+':',XIAOBAI_DSH_WORKER_COUNT='3',
            XIAOBAI_REDIS_CLUSTER_MODE='0',
            XIAOBAI_CLUSTER_DIRECTOR_CONCURRENCY='3',XIAOBAI_CLUSTER_DSH_HARNESS_COUNT='3',XIAOBAI_QUEUE_DIALOGUE_LIMIT='3',
            XIAOBAI_SECURE_COOKIE='0',XIAOBAI_COOKIE_PATH='/',XIAOBAI_SERVICE='ultimate-test',
            XIAOBAI_IMAGE_MODEL='seedream-5.0-pro',XIAOBAI_IMAGE_ALLOWED_MODELS='seedream-5.0-pro',
            XIAOBAI_VIDEO_MODEL='sed2',XIAOBAI_VIDEO_ALLOWED_MODELS='sed2',
            XIAOBAI_SANDBOX_MODEL_DEEPSEEK='controlled',XIAOBAI_SANDBOX_HARNESSES='deepseek',
            ULTIMATE_WORK=str(work),ULTIMATE_EXECUTION_ID=nonce)
        environment.setdefault('NODE_PATH',str(ROOT/'.data/browser-test/node_modules'))
        environment.setdefault('CHROME_PATH','/data3/wujing02/sandbox-harness-platform-parallel-ali/.data/playwright-browsers/chromium_headless_shell-1234/chrome-headless-shell-linux64/chrome-headless-shell')
        redis_port=port()
        environment['XIAOBAI_REDIS_URL']=f'redis://127.0.0.1:{redis_port}/0'
        os.environ.update(environment)
        for folder in ('tmp','objects'):
             (work/folder).mkdir()
        admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),port=int(os.getenv('XIAOBAI_DB_PORT','13307')),
                              user='root',password=previous['MYSQL_ROOT_PASSWORD'],autocommit=True,
                              connect_timeout=5,read_timeout=30,write_timeout=10)
        with admin.cursor() as cur:
            cur.execute('CREATE DATABASE `'+name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        created=True
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for file in ('shared/schema.sql','shared/material_schema.sql','shared/credit_schema.sql',
                         'shared/direct_execution_schema.sql','shared/provider_cost_schema.sql'):
                for statement in (ROOT/file).read_text().split(';'):
                    if statement.strip():
                        cur.execute(statement)
        started=time.monotonic()
        for first in range(0,users,1000):
            rows=[identity(nonce,index) for index in range(first,min(users,first+1000))]
            with db.tx() as cur:
                cur.executemany("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",[(uid,'ultimate-'+uid) for uid,_,_,_ in rows])
                cur.executemany("INSERT INTO conversations(id,owner_id,title,session_id,workspace) VALUES(%s,%s,'压力会话',%s,'{}')",[(cid,uid,cid) for uid,cid,_,_ in rows])
                cur.executemany('INSERT INTO login_sessions(token_hash,owner_id,expires) VALUES(%s,%s,NOW(6)+INTERVAL 1 HOUR)',[(hashlib.sha256(token.encode()).hexdigest(),uid) for uid,_,_,token in rows])
        report['test_profile']={'api_processes':2,'director_slots':3,'admitted_dialogue_limit':3,'same_role_configuration':'identical','ingress_workers':4,'ingress_connections_per_worker':65536,'external_calls':'controlled HTTP/local subprocess only'}
        report['fixture_seconds']=round(time.monotonic()-started,3)
        print(json.dumps({'event':'ultimate.fixture','seconds':report['fixture_seconds']},ensure_ascii=False),flush=True)
        redis_process=server_process(['redis-server','--dir',str(work),'--bind','127.0.0.1','--port',str(redis_port),'--save','','--appendonly','no','--maxmemory','128mb','--maxmemory-policy','noeviction'],environment,work/'redis.log')
        processes.append(redis_process)
        import redis
        redis_client=redis.Redis.from_url(environment['XIAOBAI_REDIS_URL'],
                                         socket_connect_timeout=.5,socket_timeout=.5)
        report['owned_redis']=wait_owned_redis(redis_process,redis_client)
        atomic(work/'report.json',report)
        monitor=Telemetry(work,processes,redis_client,name,environment)
        monitor.start()
        provider_http=ProviderHTTP()
        environment['ULTIMATE_PROVIDER_URL']=provider_http.url
        api_ports=[port(),port()]
        from scripts.real_machine_acceptance import ProcessCollector,FileLogCapture
        process_collector=ProcessCollector()
        report['process_log_paths']=[path.name for path in log_paths]
        process_capture=FileLogCapture(log_paths,process_collector)
        for index, number in enumerate(api_ports):
            env={**environment,'XIAOBAI_SERVICE':'api'}
            processes.append(server_process([str(PYTHON),str(Path(__file__).resolve()),'--api',str(number)],env,log_paths[index]))
        def api_ready(number):
            try:
                return json.loads(request('http://127.0.0.1:'+str(number),'/healthz'))['status']=='ok'
            except Exception:
                return False
        for number in api_ports:
            until(lambda:api_ready(number),20,'API startup')
        ingress=port()
        nginx=work/'nginx'
        nginx.mkdir()
        from scripts.render_ingress import render
        import re
        for folder in ('http-cache','static','logs','http-tmp'):
            (nginx/folder).mkdir()
        for suffix,folder in (('FRONTEND_ROOT',str(ROOT/'frontend')),('CACHE_ROOT',str(nginx/'http-cache')),
                              ('WAITING_ROOT',str(nginx/'static')),('LOG_ROOT',str(nginx/'logs')),('TEMP_ROOT',str(nginx/'http-tmp'))):
            os.environ['XIAOBAI_INGRESS_'+suffix]=folder
        http,server=render()
        # Keep the real shared-zone/keepalive/fallback implementation. Only
        # bind the two owned API endpoints and the isolated public URL prefix.
        http=re.sub(r'server 127\.0\.0\.1:3458 max_conns=(\d+);',
            lambda match:' '.join(f'server 127.0.0.1:{number} max_conns={int(match[1])//2};' for number in api_ports),http)
        endpoints=re.findall(r'(?m)\bserver 127\.0\.0\.1:(\d+) max_conns=\d+;',http)
        if endpoints!=[str(number) for number in api_ports] or '127.0.0.1:3458 ' in http:
            raise RuntimeError('Ingress must point exclusively to the owned APIs')
        server=server.replace('access_log off;',f'access_log {nginx}/access.log ultimate;')
        config=(f'user root;\nworker_processes 4;\npid {nginx}/nginx.pid;\nerror_log {nginx}/error.log warn;\n'
                'events { worker_connections 65536; }\nhttp { include /etc/nginx/mime.types;\n'
                f"log_format ultimate '$msec $request_time $status $uri';\naccess_log {nginx}/access.log ultimate;\n"
                +http+f'\nserver {{ listen 127.0.0.1:{ingress} backlog=8192;\n'+server+'\n} }\n')
        (nginx/'nginx.conf').write_text(config)
        processes.append(server_process(['nginx','-p',str(nginx),'-c',str(nginx/'nginx.conf'),'-g','daemon off;'],environment,work/'nginx.log'))
        base=f'http://127.0.0.1:{ingress}/updream-video-agent-ds'
        until(lambda:json.loads(request(base,'/healthz'))['status']=='ok',10,'Ingress startup')
        if mixed:
            mixed.exercise(base,api_ports,environment,processes,log_paths,api_ready,report)
            report['provider_requests']=len(provider_http.keys)
            report['status']='workload_completed'
            return
        executors=[]
        for index in range(3):
            child=server_process([str(PYTHON),str(Path(__file__).resolve()),'--executor',str(work)],environment,work/f'executor-{index}.log')
            executors.append(child)
            processes.append(child)
        groups=32 if not preflight else 4
        size=math.ceil(users/groups)
        start=time.time()+3
        actor_processes=[]
        for group,first in enumerate(range(0,users,size)):
            argv=[str(PYTHON),str(Path(__file__).resolve()),'--actors',str(work),str(first),str(min(size,users-first)),base,nonce,str(start),f'127.0.{group+1}.1']
            child=server_process(argv,environment,work/f'load-{group}.log')
            processes.append(child)
            actor_processes.append(child)
        if not preflight:
            from credit_arrival import run_credit_load, verify_overlap
            credit_results = run_credit_load(work, previous, start)
            atomic(work/'ledger-review.json', credit_results)
        for child in actor_processes:
            child.wait(timeout=45)
            assert child.returncode==0,'Load child failed'
        rows=[]
        for path in work.glob('actors-*.json'):
            rows.extend(json.loads(path.read_text()))
        assert len(rows)==users and len({row['index'] for row in rows})==users
        counts={str(code):sum(row['status']==code for row in rows) for code in sorted({row['status'] for row in rows})}
        report['http_status']=counts
        report['transport_errors']=[row for row in rows if not row['status']][:20]
        print(json.dumps({'event':'ultimate.arrived','statuses':counts},ensure_ascii=False),flush=True)
        assert not report['transport_errors'],'Not all offered users received HTTP response'
        sent=[row['sent'] for row in rows]
        report['arrival_window_seconds']=round(max(sent)-min(sent),3)
        assert report['arrival_window_seconds']<=10,'Offered HTTP arrivals missed the 10-second window'
        observed=[]
        for line in (nginx/'access.log').read_text().splitlines():
            parts=line.split(' ',3)
            match=re.search(r'/api/conversations/([0-9a-f]{32})/messages$',parts[3]) if len(parts)==4 else None
            if match:
                observed.append((float(parts[0])-float(parts[1]),int(parts[2]),match.group(1)))
        assert len(observed)==users and len({row[2] for row in observed})==users,'Ingress did not observe every unique actor'
        report['ingress_arrival_window_seconds']=round(max(row[0] for row in observed)-min(row[0] for row in observed),3)
        assert report['ingress_arrival_window_seconds']<=10,'Actual ingress arrival window exceeded 10 seconds'
        if not preflight:
            arrivals = [stamp for stamp, _, _ in observed]
            report['credit_work_in_ingress_window'] = verify_overlap(credit_results, min(arrivals), max(arrivals))
        seeded=[]
        for candidate in (row for row in rows if row['status'] in (429,503)):
            if len(list(work.glob('claimed-*.json')))>=3:
                break
            time.sleep(max(0,candidate['done']+candidate['retry_after']-time.time()))
            _,cid,rid,cookie=identity(nonce,candidate['index'])
            retry=json.loads(request(base,'/api/conversations/'+cid+'/messages',cookie=cookie,
                body={'text':'终极压力任务 '+cid,'request_id':rid}))
            seeded.append(candidate['index'])
            until(lambda:list(work.glob('claimed-*.json')) if len(list(work.glob('claimed-*.json')))>=len(seeded)+sum(row['status']==202 for row in rows) else None,5,'Waiting retry was not claimed')
        report['initial_backoff_retries']=seeded
        initial=until(lambda:list(work.glob('claimed-*.json')) if len(list(work.glob('claimed-*.json')))>=3 else None,40,'First three director slots did not fill')
        initial_rows=[json.loads(path.read_text()) for path in initial]
        initial_rows.sort(key=lambda row:row['at'])
        initial_rows=initial_rows[:3]
        atomic(work/'initial.json',[row['turn_id'] for row in initial_rows])
        with db.tx() as cur:
            cur.execute('SELECT running_count FROM director_queue_usage WHERE is_deleted=0')
            running=sum(row['running_count'] for row in cur.fetchall())
        assert running==3,'Director pool was not saturated'
        report['saturated_directors']=running
        waiting=next(row for row in rows if row['status'] in (429,503) and row['index'] not in seeded)
        browser_waiting=next(row for row in rows if row['status'] in (429,503) and row['index'] not in seeded and row['index']!=waiting['index'])
        atomic(work/'browser-input.json',{'base':base,'nonce':nonce,'waiting':browser_waiting['index'],'completed':[]})
        browser_env={**environment,'ULTIMATE_BROWSER_INPUT':str(work/'browser-input.json')}
        browser=server_process(['node',str(ROOT/'tests/check_ultimate_arrival_client.cjs'),'waiting'],browser_env,work/'browser-waiting.log')
        processes.append(browser)
        browser.wait(timeout=25)
        assert browser.returncode==0,(work/'browser-waiting.log').read_text()[-2000:]
        atomic(work/'release.json',{row['turn_id']:kind for row,kind in zip(initial_rows,('sandbox','image','video'))})
        completed=until(lambda:list(work.glob('completed-*.json')) if len(list(work.glob('completed-*.json')))>=3 else None,60,'Three canaries did not complete')
        report['completed']=[json.loads(path.read_text()) for path in completed]
        # Retry one actually rejected actor after its original Retry-After,
        # using the original body and request ID, as the product client does.
        time.sleep(max(0,waiting['done']+waiting['retry_after']-time.time()))
        _,cid,rid,cookie=identity(nonce,waiting['index'])
        from scripts.set_user_priority import set_priority
        from shared import live_state,accounts
        waiting_uid,_,_,_=identity(nonce,waiting['index'])
        set_priority(waiting_uid,1)
        live_state.cache_session(accounts.token_hash(cookie),waiting_uid,600)
        reply=json.loads(request(base,'/api/conversations/'+cid+'/messages',cookie=cookie,body={'text':'终极压力任务 '+cid,'request_id':rid}))
        report['replacement_accepted_turn']=reply['turn_id']
        with db.tx() as cur:
            cur.execute('SELECT queue_class,priority_reason FROM turns WHERE id=%s',(reply['turn_id'],))
            report['replacement_class']=cur.fetchone()
        assert report['replacement_class']=={'queue_class':1,'priority_reason':'user_priority'}
        replacements=until(lambda:list(work.glob('replacement-*.json')),20,'No waiting user entered released director slot')
        report['replacement']=[json.loads(path.read_text()) for path in replacements]
        assert all(row['conversation_id'] not in {entry['conversation_id'] for entry in initial_rows} for row in report['replacement'])
        assert min(row['at'] for row in report['replacement'])>=min(row['resource_released_at'] for row in report['completed'])
        report['provider_requests']=len(provider_http.keys)
        assert len(provider_http.keys)==len(set(provider_http.keys))==2
        assert set(provider_http.keys)=={r['request_key'] for r in report['completed'] if r['kind']!='sandbox'}
        report['redis']={key:redis_client.info().get(key) for key in ('used_memory','connected_clients','total_commands_processed','evicted_keys')}
        assert report['redis']['evicted_keys']==0
        report['http_users']=users
        report['browser_pages']=0
        atomic(work/'browser-input.json',{'base':base,'nonce':nonce,'completed':report['completed'],
            'waiting':next(row['index'] for row in rows if row['status'] in (429,503))})
        browser_env={**environment,'ULTIMATE_BROWSER_INPUT':str(work/'browser-input.json')}
        browser=server_process(['node',str(ROOT/'tests/check_ultimate_arrival_client.cjs')],browser_env,work/'browser.log')
        processes.append(browser)
        browser.wait(timeout=45)
        assert browser.returncode==0,(work/'browser.log').read_text()[-2000:]
        report['browser_pages']=4
        atomic(work/'stop',{'reason':'three completed and next users entered'})
        for process in executors:
            process.wait(timeout=15)
        with db.tx() as cur:
            cur.execute("SELECT id,conversation_id FROM turns WHERE status='queued' AND is_deleted=0")
            queued=cur.fetchall()
        for row in queued:
            with db.tx() as cur:
                turns.cancel(cur,row['conversation_id'],row['id'])
        with db.tx() as cur:
            for table,field in [('director_queue_usage','running_count'),('media_queue_usage','running_count'),('media_resource_usage','active_count'),('queue_admission_usage','active_count')]:
                cur.execute('SELECT SUM('+field+') AS n FROM '+table+' WHERE is_deleted=0')
                assert not cur.fetchone()['n'],table+' leaked'
            cur.execute("SELECT COUNT(*) AS n FROM turns WHERE status IN ('queued','running') AND is_deleted=0")
            assert cur.fetchone()['n']==0
            cur.execute("SELECT COUNT(*) AS n FROM media_jobs WHERE status<>'completed' OR phase<>'done'")
            assert cur.fetchone()['n']==0
            cur.execute("SELECT COUNT(*) AS n FROM provider_attempts WHERE state<>'completed'")
            assert cur.fetchone()['n']==0
            cur.execute("SELECT COUNT(*) AS n FROM assets WHERE is_deleted=0")
            assert cur.fetchone()['n']==3
        assert all(process.poll() is None for process in processes[:4]),'Service crashed'
        from shared import priority_cache
        active_indexes=list(redis_client.scan_iter(match=environment['XIAOBAI_REDIS_PREFIX']+'priority:{conversation:*}'))
        assert all(not redis_client.eval(priority_cache.READ_ACTIVITY,1,key) for key in active_indexes),'Active task flags leaked after cleanup'
        report['active_task_flags_after_cleanup']=0
        report['cleanup']={'active_turns':0,'queue_and_resource_counters':0,'assets':3,'scope':'owned test resources only'}
        admission_events=0;admission_counts={}
        for path in log_paths[:2]:
            with path.open('rb') as log:
                raw=log.read(2*1024*1024+1)
            assert len(raw)<=2*1024*1024,'API diagnostic log exceeded test read budget'
            for line in raw.decode(errors='replace').splitlines():
                try:record=json.loads(line)
                except ValueError:continue
                if record.get('event')!='http.admission.rejected':continue
                admission_events+=1
                reasons=record.get('rejection_counts')
                assert isinstance(reasons,dict) and 0<len(reasons)<=72,'Missing/bloated admission reasons'
                for label,count in reasons.items():
                    category,reason=label.split('.')
                    assert category in ('read','resource','control','write','submit','login','register','sse')
                    assert reason in ('upload_capacity','control_reserve','request_capacity','ordinary_capacity',
                                      'rate_disabled','rate','resource_connections')
                    assert isinstance(count,int) and count>0
                    admission_counts[label]=admission_counts.get(label,0)+count
        assert 0<admission_events<100,'Admission diagnostic sampling missing or amplified'
        assert sum(admission_counts.values())>0
        report['admission_diagnostics']={'events':admission_events,'rejection_counts':admission_counts,
                                         'max_labels':72,'max_read_bytes_per_api':2*1024*1024}
        monitor.close()
        report['telemetry']=monitor.summary()
        monitor=None
        assert report['telemetry']['samples']>0 and not report['telemetry']['errors'],'Telemetry collection incomplete'
        for role in ('api', 'executors', 'nginx', 'redis'):
            peak = report['telemetry']['process_groups'][role]['peak']
            assert peak['pss_readers'] > 0 and peak['pss_bytes'] > 0, 'Process memory evidence missing'
        group = report['telemetry']['shared_cgroup']
        assert group['end']['oom_kills'] == group['baseline']['oom_kills'], 'Shared cgroup OOM requires investigation'
        # Actual recovery assertion, persisted before independent log capture.
        assert len(report['completed'])==3 and report['replacement'] and report['provider_requests']==2
        with (work/'capacity-events.log').open('a') as stream:
            stream.write(json.dumps({'event':'capacity.recovered','phase':'execution','outcome':'passed',
                'execution_id':nonce,'case':'ultimate_100k_arrival_turnover','result_count':len(report['completed']),
                'request_sent':users,'resource_count':len(report['replacement']),
                'submit_count':report['provider_requests'],'expected_count':0})+'\n')
        report['status']='passed'
        report['elapsed_seconds']=round(time.monotonic()-started,3)
        atomic(work/'report.json',report)
        print(json.dumps({'event':'ultimate.pass','users':users,'http_status':counts,'completed':3,'replacement':len(replacements),'browser_pages':4,'output':str(work)},ensure_ascii=False),flush=True)
    except BaseException as error:
        report.update(status='failed',error_type=type(error).__name__,error=str(error)[:3000])
        atomic(work/'report.json',report)
        raise
    finally:
        if monitor:
            monitor.close()
            report['telemetry']=monitor.summary()
            atomic(work/'report.json',report)
        atomic(work/'stop',{'reason':'test teardown'})
        for process in reversed(processes):
            if process.poll() is None:
                import signal
                try:
                    os.killpg(process.pid,signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid,signal.SIGKILL)
                    process.wait()
        if process_capture and mixed:
            try:
                process_capture.finish()
                mixed.collection = process_collector.report()
                atomic(work/'process-collection.json',mixed.collection)
            except Exception as error:
                report['collection_error'] = type(error).__name__
                mixed.collection = None
            mixed.report = report
        elif process_capture:
            try:
                collect_process_evidence(process_collector,process_capture,report,work)
            except Exception as error:
                report['process_evidence']={'status':'needs_review','collection_error':type(error).__name__}
                report['release_ready']=False
            atomic(work/'report.json',report)
            print(json.dumps({'event':'ultimate.process_review','status':report['process_evidence']['status'],
                              'release_ready':report.get('release_ready',False),'output':str(work)}),flush=True)
        if provider_http:
            provider_http.close()
        if redis_client:
            redis_client.close()
        if created:
            assert name.startswith('xiaobai_claim_check_ultimate_')
            with admin.cursor() as cur:
                cur.execute('DROP DATABASE `'+name+'`')
        if admin:
            admin.close()
        os.environ.clear()
        os.environ.update(previous)
    if not report.get('release_ready'):
        raise AssertionError('Capacity business/process gate did not pass; inspect retained process evidence')


if __name__=='__main__':
    if len(sys.argv)>1 and sys.argv[1]=='--api':
        import uvicorn
        from shared import telemetry
        # A real common test execution identity, inherited by API request contexts.
        from distributed_lab import owned_files
        assert os.environ['XIAOBAI_DB_NAME'].startswith('xiaobai_claim_check_ultimate_')
        with owned_files(os.environ['ULTIMATE_WORK'], api=True), telemetry.bind(execution_id=os.environ['ULTIMATE_EXECUTION_ID']):
            uvicorn.run('api.main:app',host='127.0.0.1',port=int(sys.argv[2]),
                        access_log=False,limit_concurrency=128,backlog=8192)
    elif len(sys.argv)>1 and sys.argv[1]=='--executor':
        try:
            from distributed_lab import owned_files
            with owned_files(os.environ['ULTIMATE_WORK']):
                executor_child(sys.argv[2])
        except Exception as error:
            atomic(Path(sys.argv[2])/('executor-error-'+str(os.getpid())+'.json'),{'type':type(error).__name__,'message':str(error)[:1000]})
            raise
    elif len(sys.argv)>1 and sys.argv[1]=='--actors':
        actors_child(sys.argv[2],int(sys.argv[3]),int(sys.argv[4]),sys.argv[5],sys.argv[6],float(sys.argv[7]),sys.argv[8])
    else:
        parser=argparse.ArgumentParser(description=__doc__)
        parser.add_argument('--preflight',action='store_true')
        args=parser.parse_args()
        run(args.preflight)

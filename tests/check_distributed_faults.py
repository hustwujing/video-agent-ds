"""Multiprocess/TCP fault tests against an owned MySQL DB and loopback services.

No business database writes, paid generation, cloud sandbox, or managed Redis
mutation. Nodes have different data roots and connect through independent TCP
proxies. This exercises node boundaries on one physical host, not two hosts.
"""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile

import pymysql
from distributed_lab import Child,HTTPServices,TCPProxy

ROOT=Path(__file__).resolve().parents[1]
REPORTS=[]


def emit(event,**fields):print(json.dumps({'test_event':event,**fields}),flush=True)


def worker(mode,args):
    assert os.getenv('XIAOBAI_DB_NAME','').startswith('xiaobai_claim_check_faultnodes_')
    from shared import db,media,provider,turns,maintenance
    if mode=='director':
        claim=turns.claim();assert claim
        conversation,turn=claim;emit('claimed',turn_id=turn['id'],lease=conversation['lease'],pid=os.getpid())
        for command in sys.stdin:
            if command.strip()=='probe':
                try:
                    with db.tx() as cur:cur.execute('SELECT 1')
                    emit('probe',connected=True)
                except Exception as error:emit('probe',connected=False,error_type=type(error).__name__)
            elif command.strip()=='finish':
                try:turns.finish(conversation,turn);emit('finished',accepted=True)
                except db.LeaseLost:emit('finished',accepted=False,error_type='LeaseLost')
                break
    elif mode=='director_recover':
        deadline=time.monotonic()+12
        while time.monotonic()<deadline:
            claim=turns.claim()
            if claim:
                conversation,turn=claim;turns.finish(conversation,turn)
                emit('recovered',turn_id=turn['id'],pid=os.getpid());return
            time.sleep(.05)
        raise AssertionError('Recovery timed out')
    elif mode=='provider_budget':
        import urllib.request
        job=media.claim('generation',admission=True);assert job
        os.environ.update(XIAOBAI_MEDIA_JOB_ID=job['id'],XIAOBAI_MEDIA_JOB_LEASE=job['lease'])
        media.phase(job,'await_provider')
        emit('budget_ready',job_id=job['id'],lease=job['lease'])
        def runner(command):
            if 'generate' in command:
                key=command[command.index('--idempotency-key')+1]
                request=urllib.request.Request(args[0]+'/submit',data=json.dumps({'key':key}).encode(),headers={'Content-Type':'application/json'})
            else:request=urllib.request.Request(args[0]+'/task/'+command[-1])
            with urllib.request.urlopen(request,timeout=10) as response:return json.load(response)
        command=['updream','generate','video','--wait','--idempotency-key','placeholder','--model','paiwo-v7']
        for line in sys.stdin:
            items=json.loads(line);assert isinstance(items,list) and len(items)<=32
            results=[provider.submit_and_wait(command,str(item),'primary',runner) for item in items]
            emit('budget_results',results=results)
    elif mode in {'provider_submit','provider_recover','provider_submit_landlock'}:
        import urllib.request
        endpoint=args[0]
        job=media.claim('generation',admission=mode!='provider_recover');assert job
        os.environ.update(XIAOBAI_MEDIA_JOB_ID=job['id'],XIAOBAI_MEDIA_JOB_LEASE=job['lease'])
        if mode!='provider_recover':media.phase(job,'await_provider')
        emit('claimed',job_id=job['id'],lease=job['lease'],pid=os.getpid())
        if mode=='provider_submit_landlock':
            workspace=Path(os.environ['XIAOBAI_DATA'])/'workspaces'/job['conversation_id'];workspace.mkdir(parents=True)
            private=Path(os.environ['XIAOBAI_DATA'])/'private-credential.txt';private.write_text('fake-private-value')
            os.environ.update(VIDEO_AGENT_OWNER_ID=job['conversation_id'],VIDEO_AGENT_WORKSPACES_DIR=str(workspace.parent),VIDEO_AGENT_TEMPLATES_ROOT=str(ROOT/'templates'))
            code='''
import json,os,sys,urllib.request
from pathlib import Path
from shared import provider
try:
 try:Path(os.environ['XIAOBAI_DATA'],'private-credential.txt').read_text();denied=False
 except PermissionError:denied=True
 def runner(command):
  if 'generate' in command:
   request=urllib.request.Request(sys.argv[1]+'/submit',data=json.dumps({'key':command[command.index('--idempotency-key')+1]}).encode(),headers={'Content-Type':'application/json'})
  else:request=urllib.request.Request(sys.argv[1]+'/task/lab-original-task')
  with urllib.request.urlopen(request,timeout=10) as response:return json.load(response)
 from shared.generation_inputs import restore
 params=Path(os.environ['TMPDIR'])/'params.json'
 params.write_text('{"duration":5}')
 command=['updream','generate','video','--project','lab','--wait','--idempotency-key','placeholder',
          '--model','paiwo-v7','--prompt','landlock','--params-json',str(params)]
 result=provider.submit_and_wait(command,'shot_01','primary',runner)
 jid=os.environ['XIAOBAI_MEDIA_JOB_ID']
 key=provider.request_key(jid,'video','shot_01','primary')
 saved=restore(result['data']['generation_input_ref'],jid,key,'video','shot_01','primary')
 assert saved['prompt']=='landlock' and saved['params']=={'duration':5}
 assert not list(params.parent.glob('generation-input-*'))
 print(json.dumps({'test_event':'landlock_result','ok':result.get('ok'),'private_file_denied':denied}),flush=True)
except Exception as error:
 print(json.dumps({'test_event':'landlock_result','ok':False,'error_type':type(error).__name__,'private_file_denied':denied}),flush=True)
'''
            os.environ['PYTHONPATH']=os.pathsep.join((str(ROOT/'experiments/video-agent'),str(ROOT),str(ROOT/'edit-worker')))
            from shared import process
            from shared.generation_channel import archive_channel
            env = dict(os.environ)
            with archive_channel(job, env, None) as options:
                result = process.run([sys.executable,'-m','core.owner_exec',sys.executable,'-c',code,endpoint],
                                     env=env, timeout=20, on_stderr=lambda line: print(line.decode(), flush=True),
                                     output_limit=65536, **options)
            assert result.returncode == 0
            print(result.stdout.decode(),flush=True)
            return
        if mode=='provider_recover':assert sys.stdin.readline().strip()=='poll'
        def runner(command):
            if 'generate' in command:
                key=command[command.index('--idempotency-key')+1]
                request=urllib.request.Request(endpoint+'/submit',data=json.dumps({'key':key}).encode(),headers={'Content-Type':'application/json'})
            else:request=urllib.request.Request(endpoint+'/task/lab-original-task')
            with urllib.request.urlopen(request,timeout=18) as response:return json.load(response)
        command=['updream','generate','video','--project','lab','--wait','--idempotency-key','placeholder','--model','paiwo-v7']
        try:
            result=provider.submit_and_wait(command,'shot_01','primary',runner)
            if mode=='provider_recover':
                if result.get('ok'):media.finish(job,result={'task_id':result['data']['task_id']})
                else:
                    from shared.errors import provider_failure
                    failure=provider_failure(result['error']['code'])
                    media.finish(job,result={'error':failure.public()},failed=True)
            emit('provider_result',ok=result.get('ok'),error=(result.get('error') or {}).get('code'),task_id=(result.get('data') or {}).get('task_id'))
        except db.LeaseLost:emit('provider_result',stale=True)
    elif mode=='material_write':
        from shared import library_paths,material_cache
        from shared.objects import ObjectStore
        cid=args[0];material_cache.initialize()
        with library_paths.pinned_conversation(cid) as view:
            physical=(view/'characters/lab/ref.txt').resolve()
            root=Path(os.environ['XIAOBAI_DATA'])/'workspace';root.mkdir()
            (root/'state.json').write_text(json.dumps({'local_path':str(physical)}))
            manifest=ObjectStore().snapshot(root,portable=True)
            with db.tx() as cur:cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode(manifest),cid))
            emit('stored',manifest=manifest,physical=str(physical),pid=os.getpid())
            sys.stdin.readline()
    elif mode=='material_read':
        from shared import library_paths,material_cache,task_inputs
        from shared.objects import ObjectStore
        cid=args[0];material_cache.initialize()
        with db.tx() as cur:
            cur.execute('SELECT workspace FROM conversations WHERE id=%s',(cid,));manifest=db.decode(cur.fetchone()['workspace'])
        with library_paths.pinned_conversation(cid):
            root=Path(os.environ['XIAOBAI_DATA'])/'workspace';root.mkdir()
            ObjectStore().hydrate(manifest,root,portable=True)
            path=Path(json.loads((root/'state.json').read_text())['local_path'])
            selected=task_inputs.material_file('characters/lab/ref.txt')
            assert path.resolve()==selected
            emit('material_read',sha256=hashlib.sha256(path.read_bytes()).hexdigest(),path=str(path),pid=os.getpid())
    elif mode=='waiter':
        from shared.turn_ready import Waiter
        waiter=Waiter();emit('waiting',pid=os.getpid())
        try:
            assert sys.stdin.readline().strip()=='go'
            started=time.monotonic();deadline=started+8
            waiter.wait()
            while time.monotonic()<deadline:
                claim=turns.claim()
                if claim:
                    conversation,turn=claim;turns.finish(conversation,turn)
                    emit('claimed_fallback',turn_id=turn['id'],seconds=time.monotonic()-started);return
                waiter.wait()
            raise AssertionError('SQL fallback failed')
        finally:waiter.close()
    elif mode=='maintenance':
        with maintenance.offline(test_database=True):
            emit('maintenance_entered');assert sys.stdin.readline().strip()=='release'
        emit('maintenance_released')
    elif mode=='maintenance_late_write':
        with maintenance.offline(test_database=True):
            emit('maintenance_entered');assert sys.stdin.readline().strip()=='write'
            try:
                with db.tx() as cur:cur.execute("UPDATE conversations SET title='stale maintenance write' WHERE id=%s",(args[0],))
                emit('maintenance_write',accepted=True)
            except Exception as error:emit('maintenance_write',accepted=False,error_type=type(error).__name__)
    elif mode=='reader':
        with db.connect() as connection:
            emit('reader_held');assert sys.stdin.readline().strip()=='release'
        emit('reader_released')
    elif mode=='uncommitted':
        with db.connect() as connection,connection.cursor() as cur:
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s",(args[0],))
            emit('uncommitted');sys.stdin.readline()
    elif mode=='read_turn':
        with db.tx() as cur:
            cur.execute('SELECT status FROM turns WHERE id=%s FOR UPDATE NOWAIT',(args[0],));status=cur.fetchone()['status']
            cur.execute("SELECT SUM(active_count) AS active_count FROM queue_admission_usage WHERE category='dialogue' AND owner_id LIKE '#%' FOR UPDATE NOWAIT");count=cur.fetchone()['active_count']
        emit('read_turn',status=status,active_count=int(count))
    elif mode=='probe':
        emit('probe_ready')
        for command in sys.stdin:
            if command.strip()!='connect':break
            try:
                with db.tx() as cur:cur.execute('SELECT 1')
                emit('connected',allowed=True)
            except Exception as error:emit('connected',allowed=False,error_type=type(error).__name__)
    else:raise ValueError('Unknown worker mode')


class DistributedFaults(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ddl=[(ROOT/file).read_text() for file in ('shared/schema.sql','shared/material_schema.sql')]

    def setUp(self):
        from shared import db
        self.original=dict(os.environ);self.cleanups=[];self.children=[];self.created=False
        self.temp=tempfile.TemporaryDirectory(dir=Path(os.environ.get('XIAOBAI_DATA',ROOT/'.data'))/'tmp',prefix='distributed-faults-')
        self.root=Path(self.temp.name);self.name='xiaobai_claim_check_faultnodes_'+db.ident()[:10]
        self.admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),port=int(os.getenv('XIAOBAI_DB_PORT','13307')),
            user='root',password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
        with self.admin.cursor() as cur:cur.execute('CREATE DATABASE `'+self.name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        self.created=True
        os.environ.update(XIAOBAI_DB_NAME=self.name,XIAOBAI_DB_USER='root',XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'],XIAOBAI_REDIS_URL='',XIAOBAI_LIBRARY_SYNC_ENABLED='0')
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for source in self.ddl:
                for sql in source.split(';'):
                    if sql.strip():cur.execute(sql)
        from run_pagination_check import owned_redis
        self.cache = owned_redis()
        self.cache.__enter__()
        self.cleanups.append(lambda: self.cache.__exit__(None, None, None))
        self.http=HTTPServices();self.cleanups.append(self.http.close)
        self.proxy_a=TCPProxy(os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),int(os.getenv('XIAOBAI_DB_PORT','13307')))
        self.proxy_b=TCPProxy(os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),int(os.getenv('XIAOBAI_DB_PORT','13307')))
        self.cleanups.extend((self.proxy_a.close,self.proxy_b.close))
        self.started=time.monotonic()

    def tearDown(self):
        for child in reversed(self.children):child.close()
        for cleanup in reversed(self.cleanups):cleanup()
        if self.created:
            with self.admin.cursor() as cur:cur.execute('DROP DATABASE `'+self.name+'`')
        self.admin.close();self.temp.cleanup();os.environ.clear();os.environ.update(self.original)

    def report(self,**fields):
        item={'case':self._testMethodName,'passed':True,'elapsed_seconds':round(time.monotonic()-self.started,3),**fields}
        REPORTS.append(item);print(json.dumps(item),flush=True)

    def environment(self,node,**extra):
        data=self.root/node;data.mkdir(exist_ok=True);(data/'tmp').mkdir(exist_ok=True)
        proxy=self.proxy_a if node=='node-a' else self.proxy_b
        env={k:v for k,v in os.environ.items() if k in {'PATH','LANG','LC_ALL','TZ','SSL_CERT_FILE','SSL_CERT_DIR'}}
        env.update(PYTHONPATH=str(ROOT),PYTHONUNBUFFERED='1',XIAOBAI_DATA=str(data),
            XIAOBAI_DB_HOST='127.0.0.1',XIAOBAI_DB_PORT=str(proxy.port),XIAOBAI_DB_NAME=self.name,
            XIAOBAI_DB_USER='root',XIAOBAI_DB_PASSWORD=self.original['MYSQL_ROOT_PASSWORD'],XIAOBAI_SERVICE='fault-test',
            XIAOBAI_REDIS_URL=os.environ['XIAOBAI_REDIS_URL'], XIAOBAI_REDIS_CLUSTER_MODE='0',
            XIAOBAI_REDIS_PREFIX=os.environ['XIAOBAI_REDIS_PREFIX'],
            XIAOBAI_LIBRARY_SYNC_ENABLED='0',XIAOBAI_DSH_WORKER_COUNT='2',
            XIAOBAI_CLUSTER_DSH_HARNESS_COUNT='2',XIAOBAI_CLUSTER_DIRECTOR_CONCURRENCY='2',XIAOBAI_DIRECTOR_OWNER_CONCURRENCY='1',
            XIAOBAI_DSH_LEASE_SECONDS='3',XIAOBAI_MEDIA_LEASE_SECONDS='3',XIAOBAI_LEASE_HEARTBEAT_SECONDS='1',
            XIAOBAI_DSH_CLAIM_SECONDS='.2',XIAOBAI_MEDIA_CLAIM_SECONDS='.2',XIAOBAI_DB_CONNECT_TIMEOUT='1',XIAOBAI_DB_READ_TIMEOUT='2',XIAOBAI_DB_WRITE_TIMEOUT='2')
        env.update(XIAOBAI_DB_MAINTENANCE_LEASE_SECONDS='30',XIAOBAI_DB_MAINTENANCE_HEARTBEAT_SECONDS='1',XIAOBAI_DB_MAINTENANCE_DRAIN_SECONDS='1')
        env.update(extra);return env

    def _callTestMethod(self, method):
        if self._testMethodName == 'test_provider_ledger_operates_through_real_landlock_boundary':
            return super()._callTestMethod(method)
        from distributed_fault_capture import run
        run(self, method)

    def node(self,name,mode,*args,**extra):
        if hasattr(self, 'trace'):
            from distributed_fault_capture import start
            return start(self, Path(__file__), self.environment(name, **extra), mode, *args)
        child=Child(Path(__file__),self.environment(name,**extra),mode,*args);self.children.append(child);return child

    def conversation(self):
        from shared import db
        uid,cid=db.ident(),db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'fault-'+uid))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace) VALUES(%s,%s,'fault',%s,'{}')",(cid,uid,cid))
        return uid,cid

    def dialogue(self):
        from shared import db
        uid,cid=self.conversation()
        with db.tx() as cur:
            first=db.enqueue(cur,cid,'user:first','user',{'text':'first'})
            second=db.enqueue(cur,cid,'user:second','user',{'text':'second'})
        return cid,first,second

    def wait_expired(self,table,identifier):
        from shared import db
        self.assertIn(table,{'conversations','media_jobs'})
        deadline=time.monotonic()+8
        while time.monotonic()<deadline:
            with db.tx() as cur:
                cur.execute('SELECT lease_until<=NOW(6) AS expired FROM '+table+' WHERE id=%s',(identifier,))
                if cur.fetchone()['expired']:return
            time.sleep(.05)
        raise AssertionError('Real lease clock did not expire')

    def director_result(self,cid,first,second):
        from shared import db
        with db.tx() as cur:
            cur.execute('SELECT id,status FROM turns WHERE conversation_id=%s',(cid,));states={r['id']:r['status'] for r in cur.fetchall()}
            self.assertEqual(states,{first:'interrupted',second:'completed'})
            cur.execute("SELECT SUM(running_count) AS running_count FROM director_queue_usage WHERE is_deleted=0");self.assertEqual(cur.fetchone()['running_count'],0)
            cur.execute("SELECT SUM(active_count) AS active_count FROM queue_admission_usage WHERE category='dialogue' AND owner_id LIKE '#%'");self.assertEqual(cur.fetchone()['active_count'],0)
            cur.execute("SELECT turn_id,COUNT(*) AS n FROM conversation_events WHERE conversation_id=%s AND kind='turn.started' GROUP BY turn_id",(cid,))
            self.assertEqual({r['turn_id']:r['n'] for r in cur.fetchall()},{first:1,second:1})

    def test_killed_worker_recovers_without_replaying_unknown_turn(self):
        cid,first,second=self.dialogue();a=self.node('node-a','director');a.receive('claimed');a.kill()
        self.assertEqual(a.process.returncode,-signal.SIGKILL)
        self.wait_expired('conversations',cid)
        b=self.node('node-b','director_recover');self.assertEqual(b.receive('recovered')['turn_id'],second)
        self.director_result(cid,first,second);self.report(sigkill=True,unknown_turn_replayed=False,quota_drift=False)

    def test_database_partition_and_late_old_worker_finish(self):
        cid,first,second=self.dialogue();a=self.node('node-a','director');a.receive('claimed')
        self.proxy_a.partition();a.send('probe');self.assertFalse(a.receive('probe')['connected'])
        self.wait_expired('conversations',cid)
        b=self.node('node-b','director_recover');b.receive('recovered')
        self.proxy_a.heal();a.send('finish');self.assertFalse(a.receive('finished')['accepted'])
        self.director_result(cid,first,second);self.report(real_tcp_partition=True,late_old_finish_rejected=True,quota_drift=False)

    def generation(self):
        from shared import db,media_queue
        uid,cid=self.conversation();tid,jid=db.ident(),db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) VALUES(%s,%s,%s,%s,'user','{}','completed')",(tid,cid,uid,tid))
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,created_at,root_turn_id,root_queued_at) VALUES(%s,%s,%s,%s,'run_fault','run_generation',%s,'{}',NOW(6),%s,1)",(jid,cid,uid,tid,jid,tid))
            from generation_fixtures import authorize
            authorize(cur,jid,['shot_01','new-after-full','next-batch',*[str(i) for i in range(16)]])
            cur.execute('SELECT id,owner_id,kind,generation_domain,status,phase,next_at,queue_deadline,execution_bucket,sandbox_bucket FROM media_jobs WHERE id=%s AND is_deleted=0',(jid,));media_queue.enqueue(cur,cur.fetchone())
        return jid

    def provider_budget_case(self,limit):
        from shared import db
        self.http.pending_provider=True
        self.generation();self.generation()
        settings={'XIAOBAI_PROVIDER_INFLIGHT_LIMIT':str(limit),'XIAOBAI_PROVIDER_REQUESTS_PER_MINUTE':'100',
                  'XIAOBAI_PROVIDER_VIDEO_INFLIGHT_LIMIT':str(limit),'XIAOBAI_PROVIDER_IMAGE_INFLIGHT_LIMIT':'0',
                  'XIAOBAI_PROVIDER_VIDEO_REQUESTS_PER_MINUTE':'100','XIAOBAI_PROVIDER_IMAGE_REQUESTS_PER_MINUTE':'0',
                  'XIAOBAI_MEDIA_LEASE_SECONDS':'120'}
        a=self.node('node-a','provider_budget',self.http.url,**settings)
        b=self.node('node-b','provider_budget',self.http.url,**settings)
        owned_a=a.receive('budget_ready');owned_b=b.receive('budget_ready')
        a.send(json.dumps(list(range(16))));b.send(json.dumps(list(range(16))))
        results=a.receive('budget_results')['results']+b.receive('budget_results')['results']
        codes=[r['error']['code'] for r in results]
        self.assertEqual(codes.count('PROVIDER_PENDING'),limit)
        self.assertEqual(codes.count('PROVIDER_CAPACITY'),32-limit)
        self.assertEqual(self.http.posts,limit)
        with db.tx() as cur:
            cur.execute('SELECT pk_id,item_id FROM provider_attempts WHERE job_id=%s ORDER BY pk_id LIMIT 2',(owned_a['job_id'],));records=cur.fetchall()
            if len(records)<2:
                a=b
                cur.execute('SELECT pk_id,item_id FROM provider_attempts WHERE job_id=%s ORDER BY pk_id LIMIT 2',(owned_b['job_id'],));records=cur.fetchall()
            self.assertEqual(len(records),2)
            cur.execute("UPDATE provider_attempts SET state='unknown',task_id=NULL WHERE pk_id=%s",(records[0]['pk_id'],))
        a.send(json.dumps([records[0]['item_id'],'new-after-full']))
        results=a.receive('budget_results')['results']
        self.assertEqual([r['error']['code'] for r in results],['SUBMISSION_UNKNOWN','PROVIDER_CAPACITY'])
        self.assertEqual(self.http.posts,limit)
        with db.tx() as cur:
            cur.execute("UPDATE provider_attempts SET state='completed' WHERE pk_id=%s",(records[1]['pk_id'],))
        b.send(json.dumps(['next-batch']))
        self.assertEqual(b.receive('budget_results')['results'][0]['error']['code'],'PROVIDER_PENDING')
        b.send(json.dumps(['next-batch']))
        self.assertEqual(b.receive('budget_results')['results'][0]['error']['code'],'PROVIDER_PENDING')
        self.assertEqual(self.http.posts,limit+1)
        with db.tx() as cur:
            cur.execute("SELECT pk_id FROM provider_attempts WHERE state IN ('submitting','accepted','unknown') LIMIT 33")
            self.assertEqual(len(cur.fetchall()),limit)
        self.report(cluster_limit=limit,concurrent_requests=32,initial_submissions=limit,
                    controlled_waits=32-limit,next_batch_admitted=True,unknown_not_resubmitted=True,
                    repeated_accepted_request_polled_only=True)

    def test_provider_global_budget_8_baseline(self):
        self.provider_budget_case(8)

    def test_provider_global_budget_30_and_release(self):
        self.provider_budget_case(30)

    def test_http_acceptance_arrives_after_real_lease_takeover(self):
        from shared import db
        jid=self.generation();self.http.release.clear()
        a=self.node('node-a','provider_submit',self.http.url);a.receive('claimed');self.assertTrue(self.http.accepted.wait(5))
        self.wait_expired('media_jobs',jid)
        b=self.node('node-b','provider_recover',self.http.url);b.receive('claimed')
        self.http.release.set();self.assertTrue(a.receive('provider_result')['stale'])
        b.send('poll');self.assertTrue(b.receive('provider_result')['ok'])
        with db.tx() as cur:
            cur.execute('SELECT task_id,state FROM provider_attempts WHERE job_id=%s',(jid,));self.assertEqual(cur.fetchone(),{'task_id':'lab-original-task','state':'completed'})
            cur.execute('SELECT status FROM media_jobs WHERE id=%s',(jid,));self.assertEqual(cur.fetchone()['status'],'completed')
        self.assertEqual(self.http.posts,1);self.assertEqual(self.http.polls,1)
        self.report(real_delayed_http=True,submissions=1,recovery_polls=1,original_task_retained=True)

    def test_kill_after_upstream_acceptance_does_not_submit_again(self):
        from shared import db
        jid=self.generation();self.http.release.clear()
        a=self.node('node-a','provider_submit',self.http.url);a.receive('claimed');self.assertTrue(self.http.accepted.wait(5));a.kill()
        self.wait_expired('media_jobs',jid)
        b=self.node('node-b','provider_recover',self.http.url);b.receive('claimed');b.send('poll')
        result=b.receive('provider_result');self.assertEqual(result['error'],'SUBMISSION_UNKNOWN');self.assertEqual(self.http.posts,1)
        with db.tx() as cur:
            cur.execute('SELECT task_id,state FROM provider_attempts WHERE job_id=%s',(jid,));record=cur.fetchone()
        self.assertIsNone(record['task_id']);self.assertIn(record['state'],{'submitting','unknown'})
        self.http.release.set();self.report(submissions=1,unknown_submission_retried=False,manual_reconciliation_required=True)

    def test_deleted_origin_node_restores_material_via_http_store(self):
        from shared import db
        from shared.objects import ObjectStore
        _,cid=self.conversation();content=b'exact immutable version one';archive=self.root/'package.zip'
        with zipfile.ZipFile(archive,'w') as package:package.writestr('files/ref.txt',content)
        storage={'XIAOBAI_S3_BUCKET':'fault-lab','XIAOBAI_S3_ENDPOINT':self.http.url,'AWS_ACCESS_KEY_ID':'lab-only',
            'AWS_SECRET_ACCESS_KEY':'lab-only','AWS_DEFAULT_REGION':'us-east-1','AWS_EC2_METADATA_DISABLED':'true',
            'AWS_REQUEST_CHECKSUM_CALCULATION':'when_required','AWS_RESPONSE_CHECKSUM_VALIDATION':'when_required'}
        from unittest.mock import patch
        with patch.dict(os.environ,storage):ref=ObjectStore().put(archive)
        # Runtime views now pin the two shared foundations as exact packages.
        # Publish real owned fixture archives rather than relying on a live
        # deployment's catalog or bypassing the runtime dependency check.
        from shared import materials
        for slug in materials.RUNTIME_SHARED_SLUGS:
            shared_archive=self.root/(slug+'.zip')
            shared=materials.package_folder(ROOT/'templates'/slug,shared_archive,kind='shared',slug=slug)
            with patch.dict(os.environ,storage):shared['package_ref']=ObjectStore().put(shared_archive)
            materials.publish_item(shared,None,bootstrap=True)
        descriptor={'kind':'character','slug':'lab','package_ref':ref,'size_bytes':len(content)}
        with db.tx() as cur:
            cur.execute("INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,file_index,file_count,size_bytes,revision) VALUES(%s,'character','lab','lab','lab','','[]','ready','{}',%s,'[]',1,%s,1)",(db.ident(),db.encode(ref),len(content)))
            item=cur.lastrowid
            cur.execute('INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor,content_sha256) VALUES(%s,1,1,%s,%s)',(item,db.encode(descriptor),ref['sha256']))
            cur.execute('INSERT INTO conversation_material_refs(conversation_id,item_id,item_version) VALUES(%s,%s,1)',(cid,item))
            cur.execute('INSERT INTO material_version_usage(item_id,item_version,retained_count) VALUES(%s,1,1)',(item,))
        a=self.node('node-a','material_write',cid,XIAOBAI_LIBRARY_SYNC_ENABLED='1',**storage);stored=a.receive('stored')
        self.assertIn('process-',stored['physical']);a.kill();shutil.rmtree(self.root/'node-a')
        b=self.node('node-b','material_read',cid,XIAOBAI_LIBRARY_SYNC_ENABLED='1',**storage);restored=b.receive('material_read')
        self.assertEqual(restored['sha256'],hashlib.sha256(content).hexdigest());self.assertNotIn('/node-a/',restored['path'])
        self.report(origin_sigkilled_and_deleted=True,independent_data_roots=True,real_http_object_transfer=True,restored_bytes_exact=True)

    def test_lost_redis_notification_still_discovers_sql_task(self):
        from shared import db
        from redis import Redis
        log=(self.root/'redis.log').open('w');port_socket=__import__('socket').socket();port_socket.bind(('127.0.0.1',0));port=port_socket.getsockname()[1];port_socket.close()
        process=subprocess.Popen(['/usr/bin/redis-server','--bind','127.0.0.1','--port',str(port),'--save','','--appendonly','no','--dir',str(self.root)],stdout=log,stderr=log)
        def stop():
            if process.poll() is None:process.terminate();process.wait(timeout=5)
            log.close()
        self.cleanups.append(stop);redis=Redis(host='127.0.0.1',port=port,socket_timeout=1)
        for _ in range(100):
            try:
                if redis.ping():break
            except Exception:time.sleep(.02)
        self.assertEqual(int(redis.info('server')['process_id']),process.pid)
        proxy=TCPProxy('127.0.0.1',port);self.cleanups.append(proxy.close)
        b=self.node('node-b','waiter',XIAOBAI_REDIS_URL='redis://127.0.0.1:'+str(proxy.port),XIAOBAI_REDIS_CLUSTER_MODE='0')
        b.receive('waiting');proxy.partition()
        uid,cid=self.conversation()
        from unittest.mock import patch
        with patch.dict(os.environ,{'XIAOBAI_REDIS_URL':'redis://127.0.0.1:'+str(proxy.port),'XIAOBAI_REDIS_CLUSTER_MODE':'0'}):
            with db.tx() as cur:tid=db.enqueue(cur,cid,'user:lost-notification','user',{'text':'fixture'})
        b.send('go');claimed=b.receive('claimed_fallback');self.assertEqual(claimed['turn_id'],tid);self.assertLess(claimed['seconds'],5)
        self.assertGreaterEqual(claimed['seconds'],.15)
        self.report(real_redis_tcp_partition=True,sql_committed=True,notification_lost=True,sql_fallback_seconds=round(claimed['seconds'],3))

    def test_offline_maintenance_blocks_node_with_independent_data_root(self):
        a=self.node('node-a','maintenance');a.receive('maintenance_entered')
        b=self.node('node-b','probe');b.receive('probe_ready');b.send('connect')
        blocked=b.receive('connected');a.send('release');a.receive('maintenance_released')
        self.assertFalse(blocked['allowed'],'Node with another local filesystem bypassed the maintenance barrier')
        b.send('connect');self.assertTrue(b.receive('connected')['allowed'])
        self.report(independent_data_roots=True,new_connections_blocked_during_maintenance=True,released_after_maintenance=True)

    def test_offline_maintenance_refuses_existing_remote_reader(self):
        b=self.node('node-b','reader');b.receive('reader_held')
        a=self.node('node-a','maintenance');failure=a.receive('error')
        self.assertIn('Other SQL clients',failure['message'])
        b.send('release');b.receive('reader_released')
        self.report(existing_remote_reader_detected=True,maintenance_refused=True)

    def test_killed_maintenance_owner_releases_database_barrier(self):
        a=self.node('node-a','maintenance');a.receive('maintenance_entered');a.kill()
        b=self.node('node-b','probe');b.receive('probe_ready');started=time.monotonic();deadline=started+33
        while time.monotonic()<deadline:
            b.send('connect')
            if b.receive('connected')['allowed']:break
            time.sleep(.2)
        else:raise AssertionError('Dead maintenance owner did not release within its configured lease')
        self.report(maintenance_owner_sigkilled=True,barrier_automatically_released=True,release_seconds=round(time.monotonic()-started,3),configured_lease_seconds=30)

    def test_kill_during_transaction_rolls_back_task_and_counter(self):
        cid,first,second=self.dialogue()
        a=self.node('node-a','uncommitted',first);a.receive('uncommitted');a.kill()
        b=self.node('node-b','read_turn',first);row=b.receive('read_turn')
        self.assertEqual(row['status'],'queued');self.assertEqual(row['active_count'],2)
        self.report(uncommitted_worker_sigkilled=True,task_status_rolled_back=True,counter_rolled_back=True,no_stale_row_lock=True)

    def test_provider_ledger_operates_through_real_landlock_boundary(self):
        from scripts.real_machine_hooks import DirectToolEvidence
        from shared import db, provider
        jid = self.generation()
        key = provider.request_key(jid, 'video', 'shot_01', 'primary')
        events = []
        with DirectToolEvidence(self._testMethodName, {'execution_id': db.ident(), 'job_id': jid}) as evidence:
            def execute():
                node = self.node('node-a', 'provider_submit_landlock', self.http.url)
                self.assertEqual(node.receive('claimed')['job_id'], jid)
                result = node.receive('landlock_result')
                self.assertEqual(node.process.wait(timeout=5), 0)
                node.thread.join(timeout=2)
                self.assertFalse(node.thread.is_alive())
                self.assertLess(len(node.lines), 200)
                for line in node.lines:
                    self.assertLess(len(line), 4000)
                    if not line.strip():
                        continue
                    entry = json.loads(line)
                    if entry.get('test_event') in ('claimed', 'landlock_result'):
                        continue
                    events.append(entry)
                    print(line, end='', flush=True)
                    evidence.collector.feed('process_output', line.encode())
                self.assertTrue(result['private_file_denied'], 'Host credential-like file became readable')
                self.assertTrue(result['ok'], result)
                return result
            evidence.call('owner_exec.provider_submit_and_wait', execute,
                          lambda result: dict(result_category='provider_receipt', result_count=int(result['ok'])))

            def routing():
                steps = [r for r in events if r.get('event', '').startswith(('provider.submit.', 'provider.wait.'))]
                self.assertEqual([s['event'] for s in steps], ['provider.submit.start','provider.submit.end',
                                                               'provider.wait.start','provider.wait.end'])
                self.assertTrue(all(s['job_id'] == jid and s['request_key'] == key for s in steps))
                transfers = [r for r in events if r.get('event') == 'generation_input.storage_result']
                self.assertEqual([r['action'] for r in transfers], ['put', 'get'])
                self.assertFalse(any(r.get('error_code') for r in events))
                return {'result_count':len(steps), 'resource_count':len(transfers)}

            def duplicates():
                self.assertEqual((self.http.posts, self.http.polls), (1, 1))
                self.assertEqual(self.http.requests, [{'key':key}])
                return {'submit_count':self.http.posts, 'result_count':self.http.polls}

            def identity():
                with db.tx() as cur:
                    cur.execute('SELECT request_key,task_id,state,receipt FROM provider_attempts '
                                'WHERE job_id=%s LIMIT 2', (jid,))
                    rows = cur.fetchall()
                self.assertEqual(len(rows), 1)
                row = rows[0]
                self.assertEqual((row['request_key'], row['task_id'], row['state']),
                                 (key, 'lab-original-task', 'completed'))
                saved = db.decode(row['receipt'])['generation_input_ref']
                restored = [r['sha256'] for r in events if r.get('event') == 'generation_input.storage_result'
                            and r.get('action') == 'get']
                self.assertEqual(restored, [saved['sha256']])
                return {'matched_count':len(rows), 'actual_bytes':saved['size']}

            evidence.assertion('dedicated_tools_first', routing)
            evidence.assertion('no_duplicate_side_effects', duplicates)
            evidence.assertion('original_identity_preserved', identity)
        self.report(real_landlock=True,provider_receipt_persisted=True,private_host_file_denied=True)

    def test_partitioned_maintenance_cannot_resume_writes_after_losing_authority(self):
        _,cid=self.conversation()
        a=self.node('node-a','maintenance_late_write',cid);a.receive('maintenance_entered')
        self.proxy_a.partition();time.sleep(3.2);self.proxy_a.heal();a.send('write')
        self.assertFalse(a.receive('maintenance_write')['accepted'],'Old maintenance resumed SQL after its owner connection was lost')
        with self.admin.cursor() as cur:
            cur.execute('SELECT title FROM `'+self.name+'`.conversations WHERE id=%s',(cid,));self.assertEqual(cur.fetchone()[0],'fault')
        self.report(real_tcp_partition=True,old_maintenance_write_rejected=True,original_data_unchanged=True)

    def test_paused_maintenance_cannot_revive_an_expired_lease(self):
        _,cid=self.conversation()
        a=self.node('node-a','maintenance_late_write',cid);a.receive('maintenance_entered')
        os.kill(a.process.pid,signal.SIGSTOP)
        try:
            time.sleep(30.5)
            b=self.node('node-b','probe');b.receive('probe_ready');b.send('connect')
            self.assertTrue(b.receive('connected')['allowed'])
        finally:os.kill(a.process.pid,signal.SIGCONT)
        a.send('write');self.assertFalse(a.receive('maintenance_write')['accepted'],'Paused owner revived an expired maintenance lease')
        with self.admin.cursor() as cur:
            cur.execute('SELECT title FROM `'+self.name+'`.conversations WHERE id=%s',(cid,));self.assertEqual(cur.fetchone()[0],'fault')
        self.report(real_sigstop_sigcont=True,configured_lease_seconds=30,expired_owner_write_rejected=True,original_data_unchanged=True)


if __name__=='__main__':
    if len(sys.argv)>2 and sys.argv[1]=='--worker':
        try:worker(sys.argv[2],sys.argv[3:])
        except BaseException as error:
            mode = sys.argv[2]
            if (mode == 'maintenance' and isinstance(error, RuntimeError)
                    and str(error) == 'Other SQL clients remain connected; maintenance drain timed out'):
                emit('error', error_type=type(error).__name__, message=str(error))
            elif mode == 'maintenance_late_write' and (
                    isinstance(error, RuntimeError) and str(error) == 'Database maintenance barrier lease was lost'
                    or isinstance(error, pymysql.err.OperationalError) and error.args[0] == 2013):
                emit('maintenance_exit', error_type=type(error).__name__, message=str(error)[:250])
            else:
                emit('error',error_type=type(error).__name__,message=str(error)[:250])
                raise
    else:
        output=None
        if '--output' in sys.argv:
            position=sys.argv.index('--output');output=Path(sys.argv[position+1]);del sys.argv[position:position+2]
        result=unittest.main(verbosity=2,exit=False).result
        if output:
            output.parent.mkdir(parents=True,exist_ok=True)
            output.write_text(json.dumps({'physical_hosts':1,'independent_node_processes':True,'real_mysql_and_tcp_faults':True,
                'paid_provider_calls':0,'cases':REPORTS,'tests_run':result.testsRun,'failures':len(result.failures),'errors':len(result.errors)},indent=2)+'\n')
        raise SystemExit(0 if result.wasSuccessful() else 1)

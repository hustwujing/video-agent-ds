"""Owned MySQL/Redis regressions for cache-only input and FIFO priority dispatch."""
import asyncio
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from threading import BoundedSemaphore
from unittest.mock import patch

import pymysql
import redis

from shared import accounts, db, lease, live_state, media, priority_cache, turns
from scripts.set_user_priority import set_priority
from distributed_lab import owned_files

ROOT = Path(__file__).resolve().parents[1]


def wait_owned_redis(process, client):
    deadline = time.monotonic() + 5
    while True:
        if process.poll() is not None:
            raise RuntimeError('Owned priority Redis exited before readiness')
        if time.monotonic() >= deadline:
            raise RuntimeError('Owned priority Redis readiness deadline exceeded')
        try:
            if client.ping():
                if client.info('server')['process_id'] != process.pid:
                    raise RuntimeError('Priority Redis port belongs to a different process')
                if process.poll() is not None:
                    raise RuntimeError('Owned priority Redis exited during readiness')
                return
        except redis.RedisError:
            if time.monotonic() >= deadline:
                raise
        time.sleep(.03)


def stop_owned_redis(process):
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)


class PriorityDispatch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.original = dict(os.environ)
        cls.addClassCleanup(cls.restore_environment)
        cls.temp = tempfile.TemporaryDirectory(dir=os.getenv('XIAOBAI_DATA', str(ROOT/'.data')))
        cls.addClassCleanup(cls.temp.cleanup)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            number = sock.getsockname()[1]
        cls.redis_process = subprocess.Popen(['redis-server','--bind','127.0.0.1','--port',str(number),
            '--save','','--appendonly','no','--maxmemory','64mb','--maxmemory-policy','noeviction',
            '--dir',cls.temp.name], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.addClassCleanup(stop_owned_redis, cls.redis_process)
        cls.url = f'redis://127.0.0.1:{number}/0'
        cls.client = redis.Redis.from_url(cls.url, socket_timeout=.5, socket_connect_timeout=.5)
        cls.addClassCleanup(cls.client.close)
        wait_owned_redis(cls.redis_process, cls.client)

    @classmethod
    def restore_environment(cls):
        os.environ.clear();os.environ.update(cls.original)

    def setUp(self):
        self.env = patch.dict(os.environ, {'XIAOBAI_REDIS_URL':self.url,
            'XIAOBAI_REDIS_CLUSTER_MODE':'0',
            'XIAOBAI_REDIS_PREFIX':'priority-test:'+secrets.token_hex(8)+':',
            'XIAOBAI_LIBRARY_SYNC_ENABLED':'0','XIAOBAI_DSH_WORKER_COUNT':'1',
            'XIAOBAI_CLUSTER_DIRECTOR_CONCURRENCY':'2','XIAOBAI_CLUSTER_DSH_HARNESS_COUNT':'1',
            'XIAOBAI_QUEUE_OWNER_LIMIT':'10','XIAOBAI_SANDBOX_HARNESSES':'deepseek',
            'XIAOBAI_SANDBOX_MODEL_DEEPSEEK':'controlled'})
        self.env.start();self.addCleanup(self.env.stop)
        self.enterContext(owned_files(self.temp.name,api=True))
        storage = patch('botocore.endpoint.Endpoint.make_request',
                        side_effect=AssertionError('Priority fixture must not call object storage'))
        blocked_storage = storage.start()
        self.addCleanup(storage.stop)
        self.addCleanup(blocked_storage.assert_not_called)
        self.name = 'xiaobai_claim_check_priority_'+db.ident()[:10]
        self.admin = pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),
            port=int(os.getenv('XIAOBAI_DB_PORT','13307')),user='root',password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
        with self.admin.cursor() as cur:cur.execute('CREATE DATABASE `'+self.name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        self.addCleanup(self.drop_database)
        os.environ.update(XIAOBAI_DB_NAME=self.name,XIAOBAI_DB_USER='root',XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'])
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            files = ['shared/schema.sql', 'shared/material_schema.sql']
            if self._testMethodName in {
                'test_running_video_survives_director_round_completion',
                'test_fast_failure_matrix_renews_active_jobs_and_clears_terminal_jobs',
            }:
                files += ['shared/credit_schema.sql', 'shared/direct_execution_schema.sql',
                          'shared/provider_cost_schema.sql']
            for file in files:
                for statement in (ROOT/file).read_text().split(';'):
                    if statement.strip():cur.execute(statement)
        if self._testMethodName == 'test_running_video_survives_director_round_completion':
            self.video = self.video_fixture()
            self.uid, self.cid, self.token = self.video.uid, self.video.cid, secrets.token_hex(16)
            with db.tx() as cur:
                accounts.create_session(cur, self.uid, self.token)
            live_state.cache_session(accounts.token_hash(self.token), self.uid, 600)
        else:
            self.uid,self.cid,self.token = self.conversation()

    def drop_database(self):
        with self.admin.cursor() as cur:cur.execute('DROP DATABASE `'+self.name+'`')
        self.admin.close()

    def conversation(self):
        uid,cid,token = db.ident(),db.ident(),secrets.token_hex(16)
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'prio-'+uid))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace) VALUES(%s,%s,'priority',%s,'{}')",(cid,uid,cid))
            accounts.create_session(cur,uid,token)
        live_state.cache_session(accounts.token_hash(token),uid,600)
        return uid,cid,token

    def enqueue(self,cid=None,high=0,key=None):
        cid = cid or self.cid
        with db.tx() as cur:
            cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
            return db.enqueue(cur,cid,'user:'+(key or db.ident()),'user',{'text':'priority fixture'},
                              queue_class=high,priority_reason='fixture' if high else 'normal')

    def classification(self):
        return priority_cache.resolve(priority_cache.candidate(self.token,self.cid),self.uid)

    def _callTestMethod(self, method):
        if self._testMethodName == 'test_fast_failure_matrix_renews_active_jobs_and_clears_terminal_jobs':
            return method()
        from priority_process_evidence import observe
        observe(self, method)

    def test_cache_miss_and_unavailable_never_read_database(self):
        self.client.delete(priority_cache.key('user',self.uid))
        with patch('shared.db.connect',side_effect=AssertionError('Message classification read SQL')):
            self.assertEqual(self.classification()[0],0)
            with patch('shared.priority_cache.live_state.client',side_effect=redis.RedisError('down')):
                self.assertEqual(self.classification()[0],0)
        self.assertIsNone(self.client.get(priority_cache.key('user',self.uid)))

    def test_user_grade_update_refresh_demotion_and_version_guard(self):
        updated = set_priority(self.uid,1)
        self.assertEqual(self.classification(),(1,'user_priority'))
        self.client.delete(priority_cache.key('user',self.uid))
        priority_cache.Refresher().refresh()
        self.assertEqual(self.classification()[0],1)
        set_priority(self.uid,0)
        priority_cache.put_user(self.client,self.uid,1,updated['priority_version'])
        self.assertEqual(self.classification()[0],0)

    def test_priority_behind_normal_promotes_conversation_without_reordering(self):
        first = self.enqueue(high=0);second = self.enqueue(high=1)
        with db.tx() as cur:
            cur.execute('SELECT head_turn_id,is_priority FROM director_conversation_queue WHERE conversation_id=%s',(self.cid,))
            self.assertEqual(cur.fetchone(),{'head_turn_id':first,'is_priority':1})
        conversation,turn = turns.claim(priority_first=True)
        self.assertEqual(turn['id'],first)
        self.assertIsNone(turns.claim(priority_first=True))
        turns.finish(conversation,turn)
        conversation,turn = turns.claim(priority_first=True)
        self.assertEqual(turn['id'],second)
        turns.finish(conversation,turn)
        self.assertEqual(self.classification()[0],0)

    def test_cancelling_priority_tail_restores_normal_projection(self):
        first = self.enqueue();second = self.enqueue(high=1)
        with db.tx() as cur:turns.cancel(cur,self.cid,second)
        with db.tx() as cur:
            cur.execute('SELECT is_priority,head_turn_id FROM director_conversation_queue WHERE conversation_id=%s',(self.cid,))
            self.assertEqual(cur.fetchone(),{'is_priority':0,'head_turn_id':first})
            cur.execute('SELECT priority_ready_count,normal_eligible FROM director_owner_queue WHERE owner_id=%s',(self.uid,))
            self.assertEqual(cur.fetchone(),{'priority_ready_count':0,'normal_eligible':1})
        from scripts.audit_db_projections import audit
        from shared import maintenance
        with maintenance.offline(test_database=True):self.assertEqual(audit()['error_count'],0)
        with db.tx() as cur:
            cur.execute('UPDATE director_owner_queue SET priority_ready_count=1 WHERE owner_id=%s',(self.uid,))
        with maintenance.offline(test_database=True):self.assertIn('owner_priority_count_mismatch',audit()['issue_counts'])

    def test_duplicate_message_does_not_upgrade_or_double_count(self):
        first = self.enqueue(key='same')
        self.assertEqual(self.enqueue(key='same',high=1),first)
        with db.tx() as cur:
            cur.execute('SELECT queue_class FROM turns WHERE id=%s',(first,));self.assertEqual(cur.fetchone()['queue_class'],0)
            cur.execute('SELECT ready_count,priority_ready_count FROM director_owner_queue WHERE owner_id=%s',(self.uid,))
            self.assertEqual(cur.fetchone(),{'ready_count':1,'priority_ready_count':0})

    def test_preferred_lane_and_empty_lane_fallback(self):
        _,other,_ = self.conversation()
        low = self.enqueue();high = self.enqueue(other,high=1)
        conversation,turn = turns.claim(priority_first=True)
        self.assertEqual(turn['id'],high);turns.finish(conversation,turn)
        conversation,turn = turns.claim(priority_first=True)
        self.assertEqual(turn['id'],low);turns.finish(conversation,turn)
        low = self.enqueue();high = self.enqueue(other,high=1)
        conversation,turn = turns.claim(priority_first=False)
        self.assertEqual(turn['id'],low);turns.finish(conversation,turn)
        conversation,turn = turns.claim(priority_first=False)
        self.assertEqual(turn['id'],high)

    def test_skip_locked_does_not_reset_ready_counts(self):
        first = self.enqueue(high=1)
        with db.connect() as connection,connection.cursor() as lock:
            lock.execute('SELECT id FROM director_conversation_queue WHERE conversation_id=%s FOR UPDATE',(self.cid,))
            self.assertIsNone(turns.claim(priority_first=True))
            connection.rollback()
        with db.tx() as cur:
            cur.execute('SELECT ready_count,priority_ready_count FROM director_owner_queue WHERE owner_id=%s',(self.uid,))
            self.assertEqual(cur.fetchone(),{'ready_count':1,'priority_ready_count':1})
        self.assertEqual(turns.claim(priority_first=True)[1]['id'],first)

    def video_fixture(self):
        # Reuse the real plan, Director, approval, and paid queue. Only the catalog,
        # provider transport and output bytes are fixtures in our own database.
        self.enterContext(patch.object(sys, 'path', list(sys.path)))
        from check_direct_director import Director
        video = Director()
        self.addCleanup(video.doCleanups)
        video.arrange('video')
        # owned_files binds bucket=None. Keep its exact environment identity.
        os.environ.pop('XIAOBAI_BOS_BUCKET', None)
        return video

    def video_submission(self, video, *, accept):
        from test_direct_media_adapters import fake
        from direct_dispatch import execute
        video.approve()
        video.enqueue(40_000)
        job = media.claim('generation', admission=True)
        self.assertEqual(job['id'], video.jid)
        self.assertTrue(media.is_direct(job))
        video.transport = fake(dict(id='remote-' + video.jid))
        if accept:
            asyncio.run(execute(job, video))
            video.transport.send.assert_awaited_once()
            self.assertEqual(video.transport.send.await_args.args[1].method, 'POST')
            self.assertEqual(video.inspect(), ('running', 0, 60_000, 40_000))
        turns.finish(video.conv, video.turn)
        return job

    def test_running_video_survives_director_round_completion(self):
        from test_direct_media_adapters import fake, URL
        from test_direct_outputs import generated, response
        video = self.video
        job = self.video_submission(video, accept=True)
        self.assertEqual(self.classification(),(1,'active_conversation'))
        member=self.uid+'|media:'+job['id'];base=priority_cache.key('conversation',self.cid)
        self.assertIsNotNone(self.client.get(base+':flag:'+member))
        # Exact user scenario: a new HTTP message is accepted as high priority,
        # is consumed by DSH, and finishes while this video still runs.
        from fastapi.testclient import TestClient
        from api.main import app
        with TestClient(app) as client:
            client.cookies.set('xiaobai_session',self.token)
            reply=client.post('/api/conversations/'+self.cid+'/messages',
                json={'text':'视频到哪一步了','request_id':'video-status-message'})
            self.assertEqual(reply.status_code,202,reply.text)
            with db.tx() as cur:
                cur.execute('SELECT queue_class,priority_reason FROM turns WHERE id=%s',(reply.json()['turn_id'],))
                self.assertEqual(cur.fetchone(),{'queue_class':1,'priority_reason':'active_conversation'})
            next_conversation,next_turn=turns.claim(priority_first=True)
            self.assertEqual(next_turn['id'],reply.json()['turn_id'])
            turns.finish(next_conversation,next_turn)
        self.assertEqual(self.classification(),(1,'active_conversation'))
        self.assertIsNotNone(self.client.get(base+':flag:'+member))
        # Waiting upstream has no Worker lease. A fenced continuation must
        # refresh its own flag immediately, not depend on another start event.
        self.client.zadd(base,{member:time.time()-1})
        video.transport = fake(dict(id='remote-' + video.jid, status='succeeded', content=dict(video_url=URL)))
        video.step()
        self.assertEqual(self.classification(), (1, 'active_conversation'))
        self.assertGreater(self.client.zscore(base, member), time.time())
        raw = generated('mp4', '864x496', frames=97)
        response(video.download, raw, 'video/mp4')
        video.delivered(40_000, raw, 'video/mp4')
        video.transport.send.assert_awaited_once()
        request = video.transport.send.await_args.args[1]
        self.assertEqual((request.method, request.path), ('GET', '/contents/generations/tasks/remote-' + video.jid))
        self.assertEqual(self.classification()[0],0)
        self.assertIsNone(self.client.get(base+':flag:'+member))

    def test_fast_failure_matrix_renews_active_jobs_and_clears_terminal_jobs(self):
        from scripts.real_machine_hooks import DirectToolEvidence
        with DirectToolEvidence(self._testMethodName,{'execution_id':db.ident()}) as evidence:
            self.fast_failure_matrix(evidence)

    def video_failure(self, label, evidence):
        from direct_dispatch import execute
        from shared import telemetry
        from test_direct_media_adapters import fake
        video = self.video_fixture()
        accepted = label != 'provider-capacity'
        job = self.video_submission(video, accept=accepted)
        if accepted:
            # Reclaim the original accepted request, with a deliberately stale
            # Redis score. No other director or job can renew this member.
            self.client.zadd(priority_cache.key('conversation', video.cid),
                             {video.uid+'|media:'+video.jid:time.time()-1})
            job = video.claim()
            self.assertEqual(job['id'], video.jid)
        if label == 'capacity-in-recovery':
            with db.tx() as cur:
                cur.execute("UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s AND lease=%s",
                            (video.jid, job['lease']))
                self.assertEqual(cur.rowcount, 1)
                cur.execute("UPDATE media_job_queue SET lease_until=NOW(6)-INTERVAL 1 SECOND "
                            "WHERE job_id=%s AND lease_token=%s", (video.jid, job['lease']))
                self.assertEqual(cur.rowcount, 1)
            stale, job = job, media.claim('generation', admission=False)
            self.assertEqual(job['id'], video.jid)
            self.assertTrue(job['recovering'])
            self.assertNotEqual(job['lease'], stale['lease'])
            with self.assertRaises(db.LeaseLost):
                media.started(stale)
        if accepted:
            video.transport = fake(dict(error=dict(code='Unavailable')), status=503)
        # Only fresh requests use the upstream submission budget. Original
        # queries can instead be deferred by the local bounded worker pool.
        capacity = (patch('shared.direct_local._SLOTS', BoundedSemaphore(0))
                    if label.startswith('capacity-') else
                    patch.dict(os.environ, XIAOBAI_PROVIDER_VIDEO_INFLIGHT_LIMIT='0'))

        def check_step(_):
            expected = 'provider_status_unavailable' if label == 'provider-observation' else 'provider_capacity_wait'
            self.assertEqual(video.inspect(), ('running', 0, 60_000, 40_000))
            with db.tx() as cur:
                cur.execute("SELECT payload FROM conversation_events WHERE conversation_id=%s AND ref_type='job' "
                            "AND ref_id=%s AND kind='job.progress' AND is_deleted=0 ORDER BY seq DESC LIMIT 1",
                            (video.cid, video.jid))
                stage = db.decode(cur.fetchone()['payload'])['stage']
                if label == 'provider-observation':
                    cur.execute("SELECT diagnostics FROM direct_execution_bindings "
                                "WHERE job_id=%s AND target=%s AND is_deleted=0", (video.jid, video.target))
                    incident = db.decode(cur.fetchone()['diagnostics'])['latest']
                    self.assertEqual((incident['http_status'], incident['outcome'], incident['phase']),
                                     (503, 'pending', 'status'))
                    self.assertEqual(incident['causes'][0]['code'], 'Unavailable')
                    self.assertFalse(incident['allow_resubmit'])
            self.assertEqual(stage, expected)
            if label == 'provider-observation':
                video.transport.send.assert_awaited_once()
                request = video.transport.send.await_args.args[1]
                self.assertEqual((request.method, request.path), ('GET', '/contents/generations/tasks/remote-' + video.jid))
            else:
                video.transport.send.assert_not_awaited()
            return dict(result_category=stage, request_sent=video.transport.send.await_count,
                        matched_count=int(job['id']==video.jid))

        with capacity, telemetry.bind(resource_count=int(accepted), reason='controlled_worker_failure',
                                      error_phase='status' if label=='provider-observation' else None):
            evidence.call('direct_dispatch.execute', lambda:asyncio.run(execute(job, video)), check_step,
                          injection_point=label)
        return job

    def fast_failure_matrix(self, evidence):
        from contextlib import nullcontext
        import importlib.util
        from shared import media_queue
        from shared.errors import Failure,OperationError
        sys.path.insert(0,str(ROOT/'edit-worker'))
        sys.path.insert(0,str(ROOT/'experiments/video-agent'))
        spec=importlib.util.spec_from_file_location('priority_media_main',ROOT/'edit-worker/main.py')
        worker=importlib.util.module_from_spec(spec);spec.loader.exec_module(worker)
        cases=[
            ('provider-capacity','run_generation',None,None,False,False,'await_provider'),
            ('capacity-with-accepted','run_generation',None,None,False,True,'await_provider'),
            ('capacity-in-recovery','run_generation',None,None,False,True,'await_provider'),
            ('provider-observation','run_generation',None,None,False,True,'await_provider'),
            ('collection-retry','agent_edit','artifact_collection_failed','sandbox_collection',True,False,'await_sandbox'),
            ('allocation-pending','agent_edit','sandbox_allocation_pending','sandbox_allocation',True,False,'executing'),
            ('retired-script','edit_script','storage_unavailable','storage_write',True,False,'cleanup'),
            ('terminal-failure','edit_script','invalid_script','execution',False,False,'cleanup'),
            ('cancel-cleanup','edit_script',None,None,False,False,'cancel_cleanup'),
        ]
        observed = []
        for label,kind,code,phase,retryable,accepted,expected_phase in cases:
            with self.subTest(label=label):
                if kind == 'run_generation':
                    job = self.video_failure(label, evidence)
                    uid, cid, jid = job['owner_id'], job['conversation_id'], job['id']
                else:
                    uid, cid, _ = self.conversation()
                    tid = self.enqueue(cid)
                    jid = db.ident()
                    initial_phase='cancel_cleanup' if label=='cancel-cleanup' else 'executing'
                    with db.tx() as cur:
                        cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,execution_deadline,allocation_deadline,sandbox_id) "
                                    "VALUES(%s,%s,%s,%s,'',%s,%s,'{}','running',%s,%s,%s,'controlled')",
                                    (jid,cid,uid,tid,kind,jid,initial_phase,int(time.time())+600,int(time.time())+600))
                        cur.execute('SELECT id,owner_id,kind,generation_domain,status,next_at,queue_deadline,execution_bucket,sandbox_bucket FROM media_jobs WHERE id=%s',(jid,))
                        media_queue.enqueue(cur,cur.fetchone())
                    job=media.claim('editing',admission=False)
                    self.assertEqual(job['id'],jid)
                    failure=OperationError(Failure(code,'controlled fast failure',phase,'controlled',retryable)) if code else None
                    with patch('shared.library_paths.pinned_task',return_value=nullcontext(None)), \
                         patch.object(worker,'recover_expired_preparation',return_value=False), \
                         patch.object(worker,'recover_failed_preparation',return_value=False), \
                         patch.object(worker,'ObjectStore'),patch.object(worker,'process',side_effect=failure), \
                         patch.object(worker,'retire',return_value=False), \
                         patch.object(worker.agent_job,'retryable_observation',return_value=False):
                        with worker.obs.bind(resource_count=int(accepted), reason='controlled_worker_failure' if code else None,
                                             error_phase=phase if label=='collection-retry' else None):
                            evidence.call('media.execute',lambda:worker.execute(job),
                                          lambda _: {'result_category':'worker_returned','matched_count':int(job['id']==jid)},
                                          injection_point=label)
                member=uid+'|media:'+jid;base=priority_cache.key('conversation',cid)
                self.assertGreater(self.client.zscore(base,member),time.time())
                with db.tx() as cur:
                    cur.execute('SELECT id,phase,status,lease FROM media_jobs WHERE id=%s',(jid,))
                    current=cur.fetchone()
                    cur.execute('SELECT task_id,state,request_key FROM provider_attempts WHERE job_id=%s LIMIT 2',(jid,))
                    attempts=cur.fetchall()
                observed.append((job['id'],current,attempts,accepted))
                self.assertEqual(current['phase'],expected_phase)
                self.assertEqual(current['status'],'failed' if label in {'retired-script','terminal-failure'} else 'running')
                # Terminal failure keeps its marker ONLY for physical cleanup.
                # Its own completed cleanup removes it, unrelated members stay.
                if label in {'retired-script','terminal-failure'}:
                    import aliyun
                    with patch.object(aliyun,'cleanup_attempts'),patch.object(aliyun,'retire',return_value=True):
                        aliyun.cleanup()
                    self.assertIsNone(self.client.get(base+':flag:'+member))
                else:
                    # Prevent this subcase from being selected by the next one.
                    with db.tx() as cur:
                        cur.execute('UPDATE media_jobs SET next_at=NOW(6)+INTERVAL 1 DAY WHERE id=%s',(jid,))
                        cur.execute('UPDATE media_job_queue SET next_at=NOW(6)+INTERVAL 1 DAY WHERE job_id=%s',(jid,))
                        cur.execute('UPDATE media_owner_queue SET continuation_head_next_at=NOW(6)+INTERVAL 1 DAY '
                                    'WHERE owner_id=%s AND continuation_head_job_id=%s', (uid,jid))

        def route():
            self.assertEqual([call['name'] for call in evidence.calls],[
                'direct_dispatch.execute' if case[1]=='run_generation' else 'media.execute' for case in cases])
            self.assertEqual([row['phase'] for _,row,_,_ in observed],[case[-1] for case in cases])
            return {'matched_count':len(observed)}

        def identities():
            self.assertEqual(len({job_id for job_id,_,_,_ in observed}),len(cases))
            for job_id,row,_,_ in observed:
                self.assertEqual(row['id'],job_id)
                self.assertIsNone(row['lease'])
            return {'matched_count':len(observed)}

        def receipts():
            from shared.direct_execution import request_key
            for job_id, _, rows, accepted in observed:
                expected = dict(task_id='remote-' + job_id, state='accepted', request_key=request_key(job_id, 's'))
                self.assertEqual(list(rows), [expected] if accepted else [])
            return {'result_count':sum(len(rows) for _,_,rows,_ in observed)}

        evidence.assertion('dedicated_tools_first',route)
        evidence.assertion('original_identity_preserved',identities)
        evidence.assertion('no_duplicate_side_effects',receipts)

    def test_fast_cleanup_retries_renew_only_their_own_flag(self):
        sys.path.insert(0,str(ROOT/'edit-worker'))
        sys.path.insert(0,str(ROOT/'experiments/video-agent'))
        import aliyun
        tid=self.enqueue();jid=db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,sandbox_id,allocation_deadline) "
                        "VALUES(%s,%s,%s,%s,'','edit_script',%s,'{}','completed','cleanup','controlled',%s)",
                        (jid,self.cid,self.uid,tid,jid,int(time.time())+600))
            cur.execute("UPDATE media_resource_usage SET active_count=active_count+1 WHERE resource='sandbox' AND bucket=0 AND is_deleted=0")
            cur.priority_cleanup.add(jid)
            db.event(cur,self.cid,'job.completed',{'job_id':jid},tid)
            priority_cache.stage_activity(cur,self.cid,self.uid,1,True,'director:other')
        base=priority_cache.key('conversation',self.cid);member=self.uid+'|media:'+jid
        self.client.zadd(base,{member:time.time()-1})
        with patch.object(aliyun,'cleanup_attempts'),patch.object(aliyun,'retire',side_effect=OSError('controlled retry')):
            aliyun.cleanup()
        self.assertGreater(self.client.zscore(base,member),time.time())
        with db.tx() as cur:
            cur.execute("SELECT phase FROM media_jobs WHERE id=%s",(jid,));self.assertEqual(cur.fetchone()['phase'],'cleanup')
            cur.execute('UPDATE media_jobs SET next_at=NOW(6) WHERE id=%s',(jid,))
        with patch.object(aliyun,'cleanup_attempts'),patch.object(aliyun,'retire',return_value=True):
            aliyun.cleanup()
        self.assertIsNone(self.client.get(base+':flag:'+member))
        self.assertEqual(self.classification()[0],1)
        self.assertIsNotNone(self.client.get(base+':flag:'+self.uid+'|director:other'))
        with db.tx() as cur:
            cur.execute("SELECT phase FROM media_jobs WHERE id=%s",(jid,));self.assertEqual(cur.fetchone()['phase'],'done')
            cur.execute("SELECT SUM(active_count) AS active_count FROM media_resource_usage WHERE resource='sandbox' AND is_deleted=0")
            self.assertEqual(cur.fetchone()['active_count'],0)

    def test_two_flags_end_in_reverse_order_and_old_updates_cannot_resurrect(self):
        def update(member,version,active):
            with db.tx() as cur:priority_cache.stage_activity(cur,self.cid,self.uid,version,active,member)
        update('media:one',1,True);update('director:two',2,True)
        update('director:two',3,False)
        self.assertEqual(self.classification()[0],1)
        update('media:one',4,False)
        self.assertEqual(self.classification()[0],0)
        update('director:two',2,True)
        self.assertEqual(self.classification()[0],0)
        update('director:two',5,True);update('director:two',3,False)
        self.assertEqual(self.classification()[0],1)

    def test_fenced_heartbeat_renews_its_flag_without_message_reads_renewing(self):
        with patch.dict(os.environ,{'XIAOBAI_LEASE_HEARTBEAT_SECONDS':'1','XIAOBAI_PRIORITY_ACTIVE_CACHE_SECONDS':'10'}):
            self.enqueue();conversation,turn=turns.claim()
            from shared import director_inbox
            with db.tx() as cur: appended=db.enqueue(cur,self.cid,'user:heartbeat-append','user',{'text':'补充要求'})
            child=director_inbox.reserve(conversation,turn);director_inbox.acknowledge(conversation,turn,child)
            self.assertEqual(child['id'],appended)
            base=priority_cache.key('conversation',self.cid);member=self.uid+'|director:'+appended
            before=self.client.pttl(base+':flag:'+member)
            with lease.heartbeat('conversations',self.cid,conversation['lease']):
                time.sleep(1.2)
                after=self.client.pttl(base+':flag:'+member)
                self.assertGreater(after,before-500)
                self.assertEqual(self.classification()[0],1)
                ttl=self.client.pttl(base+':flag:'+member)
                for _ in range(5):self.classification()
                self.assertLessEqual(self.client.pttl(base+':flag:'+member),ttl)
            turns.finish(conversation,turn)
            self.assertEqual(self.classification()[0],0)

    def test_expired_flag_is_normal_without_sql_or_cache_repopulation(self):
        with db.tx() as cur:priority_cache.stage_activity(cur,self.cid,self.uid,1,True,'media:expired')
        base=priority_cache.key('conversation',self.cid)
        member=self.uid+'|media:expired'
        self.client.zadd(base,{member:time.time()-1})
        with patch('shared.db.connect',side_effect=AssertionError('expired cache read SQL')):
            self.assertEqual(self.classification()[0],0)
        self.assertLess(self.client.zscore(base,member),time.time())

    def test_transaction_rollback_does_not_activate_or_publish_priority(self):
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:
                priority_cache.stage_activity(cur,self.cid,self.uid,1,True,'director:rollback')
                priority_cache.stage_user(cur,self.uid,1,1)
                raise RuntimeError('rollback')
        self.assertEqual(self.classification()[0],0)


    def test_missing_worker_flag_expires_but_does_not_release_sql_quota(self):
        self.enqueue();conversation,turn=turns.claim()
        base=priority_cache.key('conversation',self.cid);member=self.uid+'|director:'+turn['id']
        # Simulate the final second of a crashed producer's TTL. No read or
        # signal renews it; real Redis expiry is checked rather than mocked.
        self.client.expire(base+':flag:'+member,1)
        self.client.zadd(base,{member:time.time()+1})
        time.sleep(1.2)
        self.assertIsNone(self.client.get(base+':flag:'+member))
        with patch('shared.db.connect',side_effect=AssertionError('expired activity penetrated SQL')):
            self.assertEqual(self.classification()[0],0)
        with db.tx() as cur:
            cur.execute("SELECT SUM(running_count) AS running_count FROM director_queue_usage WHERE is_deleted=0")
            self.assertEqual(cur.fetchone()['running_count'],1)
        turns.finish(conversation,turn)

    def test_cache_update_failure_does_not_rollback_committed_task_or_counts(self):
        tid=self.enqueue(high=1)
        with patch('shared.priority_cache.live_state.client',side_effect=redis.RedisError('unavailable')):
            conversation,turn=turns.claim(priority_first=True)
            self.assertEqual(turn['id'],tid)
            turns.finish(conversation,turn)
        with db.tx() as cur:
            cur.execute('SELECT status FROM turns WHERE id=%s',(tid,));self.assertEqual(cur.fetchone()['status'],'completed')
            cur.execute("SELECT SUM(running_count) AS running_count FROM director_queue_usage WHERE is_deleted=0")
            self.assertEqual(cur.fetchone()['running_count'],0)

    def test_http_only_cached_hints_classify_and_client_cannot_elevate(self):
        from fastapi.testclient import TestClient
        from api.main import app
        with TestClient(app) as client:
            client.cookies.set('xiaobai_session', self.token)
            path='/api/conversations/'+self.cid+'/messages'
            first=client.post(path,json={'text':'normal','request_id':'normal-fixture','queue_class':1})
            self.assertEqual(first.status_code,202)
            tid=first.json()['turn_id']
            with db.tx() as cur:
                cur.execute('SELECT queue_class FROM turns WHERE id=%s',(tid,))
                self.assertEqual(cur.fetchone()['queue_class'],0)
            set_priority(self.uid,1)
            time.sleep(.25)
            again=client.post(path,json={'text':'normal','request_id':'normal-fixture'})
            self.assertEqual(again.json()['turn_id'],tid)
            time.sleep(.25)
            high=client.post(path,json={'text':'high','request_id':'high-fixture'})
            self.assertEqual(high.status_code,202,high.text)
            with db.tx() as cur:cur.execute("UPDATE conversations SET active_run='priority' WHERE id=%s",(self.cid,))
            time.sleep(.25)
            studio=client.post('/api/conversations/'+self.cid+'/studio-actions',json={
                'request_id':'priority-studio-action','action':'plan_patch',
                'args':{'run_id':'priority','stage':'subtitles','payload':{}}})
            self.assertEqual(studio.status_code,202,studio.text)
            with db.tx() as cur:
                cur.execute('SELECT queue_class FROM turns WHERE id=%s',(studio.json()['turn_id'],))
                self.assertEqual(cur.fetchone()['queue_class'],1)
            with db.tx() as cur:
                cur.execute('SELECT queue_class,priority_reason FROM turns WHERE id=%s',(high.json()['turn_id'],))
                self.assertEqual(cur.fetchone(),{'queue_class':1,'priority_reason':'user_priority'})

    def test_additive_migration_preserves_original_rows_and_is_idempotent(self):
        from scripts import migrate_priority_dispatch as migration
        from shared import maintenance
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for table,indexes in migration.INDEXES.items():
                for name in indexes:cur.execute('ALTER TABLE `'+table+'` DROP INDEX `'+name+'`')
            for table,columns in migration.COLUMNS.items():
                for name in columns:cur.execute('ALTER TABLE `'+table+'` DROP COLUMN `'+name+'`')
        with maintenance.offline(test_database=True):
            before=maintenance.data_fingerprints()
            migration.apply();migration.apply()
            after=maintenance.data_fingerprints(columns={table:row['columns'] for table,row in before.items()},
                order_by={table:row['order'] for table,row in before.items()})
            self.assertEqual(before,after)
        self.enqueue(high=1)
        self.assertIsNotNone(turns.claim(priority_first=True))

    def child_claim(self):
        child=subprocess.Popen([sys.executable,str(Path(__file__).resolve()),'--claim-worker'],
            env=dict(os.environ),stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
        def close_child():
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            for stream in (child.stdin, child.stdout, child.stderr):
                stream.close()
        self.addCleanup(close_child)
        import select
        self.assertTrue(select.select([child.stdout],[],[],8)[0],'claim child did not respond')
        value=json.loads(child.stdout.readline())
        return child,value['claim']

    def test_sigkill_recovery_preserves_counts_and_old_lease_is_fenced(self):
        with patch.dict(os.environ,{'XIAOBAI_DSH_LEASE_SECONDS':'3','XIAOBAI_LEASE_HEARTBEAT_SECONDS':'1'}):
            first=self.enqueue();second=self.enqueue(high=1)
            child,old=self.child_claim()
            self.assertEqual(old[1]['id'],first)
            child.kill();child.wait(5)
            time.sleep(3.3)
            self.assertIsNone(turns.claim(priority_first=True))
            conversation,turn=turns.claim(priority_first=True)
            self.assertEqual(turn['id'],second)
            with self.assertRaises(db.LeaseLost):turns.finish(*old)
            turns.finish(conversation,turn)
            with db.tx() as cur:
                cur.execute("SELECT SUM(running_count) AS running_count FROM director_queue_usage WHERE is_deleted=0")
                self.assertEqual(cur.fetchone()['running_count'],0)
                cur.execute('SELECT ready_count,running_count,priority_ready_count FROM director_owner_queue WHERE owner_id=%s',(self.uid,))
                self.assertEqual(cur.fetchone(),{'ready_count':0,'running_count':0,'priority_ready_count':0})

    def test_independent_processes_respect_one_global_slot(self):
        with patch.dict(os.environ,{'XIAOBAI_CLUSTER_DIRECTOR_CONCURRENCY':'1'}):
            self.enqueue(high=1)
            for _ in range(2):
                _,cid,_=self.conversation();self.enqueue(cid,high=1)
            children=[self.child_claim() for _ in range(3)]
            winners=[(child,claim) for child,claim in children if claim]
            self.assertEqual(len(winners),1)
            with db.tx() as cur:
                cur.execute("SELECT SUM(running_count) AS running_count FROM director_queue_usage WHERE is_deleted=0")
                self.assertEqual(cur.fetchone()['running_count'],1)
            for child,claim in children:
                if claim:child.stdin.write('finish\n');child.stdin.flush()
                child.wait(5)
                self.assertEqual(child.returncode,0,child.stderr.read())

    def test_active_user_grade_survives_all_task_flags_removal(self):
        set_priority(self.uid,1)
        with db.tx() as cur:priority_cache.stage_activity(cur,self.cid,self.uid,1,True,'media:one')
        with db.tx() as cur:priority_cache.stage_activity(cur,self.cid,self.uid,2,False,'media:one')
        self.assertEqual(self.classification(),(1,'user_priority'))


if __name__=='__main__':
    if '--claim-worker' in sys.argv:
        claim=turns.claim(priority_first=True)
        print(json.dumps({'claim':claim},default=str),flush=True)
        if claim:
            with lease.heartbeat('conversations',claim[0]['id'],claim[0]['lease']):
                sys.stdin.readline()
                turns.finish(*claim)
    else:
        unittest.main(verbosity=2)

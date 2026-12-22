"""Additional real-machine cases using owned MySQL/files/loopback HTTP.

No paid model, cloud sandbox, production database, managed Redis or production
Milvus object is touched. User-visible failures are asserted as product text.
"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock,patch
import zipfile

import pymysql
from fastapi import HTTPException

from shared import telemetry
from shared.errors import OperationError
from shared import (conversation_deletion,db,material_cache,material_indexer,material_search,materials,media,media_queue,
                    sse_limit,turns,workspace_projection)


ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tests'))
sys.path.insert(0,str(ROOT/'dsh-worker'))
sys.path.insert(0,str(ROOT/'edit-worker'))
sys.path.insert(0,str(ROOT/'experiments'/'video-agent'))
import aliyun
from distributed_lab import owned_files
from v6_milvus_hooks import owned_milvus_evidence
from scripts.real_machine_hooks import DirectToolEvidence


def execute_schema(cur):
    for file in ('shared/schema.sql','shared/material_schema.sql'):
        for statement in (ROOT/file).read_text().split(';'):
            if statement.strip():cur.execute(statement)


def confirmed_script(cur, cid, run_id, state=None):
    """Explicit creative-consent prerequisite for independent paid-gate tests."""
    from shared import script_confirmation
    state = state or {'run_id': run_id, 'plan_version': 1,
                      'script_doc': {'title': 'Owned test script', 'shots_outline': []}}
    script_confirmation.sync(cur, cid, script_confirmation.prepare(state))
    cur.execute('UPDATE creative_plans SET confirmed_hash=content_hash WHERE conversation_id=%s AND run_id=%s',
                (cid, run_id))


class RealMySQL(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.previous=dict(os.environ)
        cls.admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),port=int(os.getenv('XIAOBAI_DB_PORT','13307')),
                                  user='root',password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
        cls.name='xiaobai_claim_check_expand_'+cls.__name__.lower()[:20]+'_'+db.ident()[:8]
        with cls.admin.cursor() as cur:cur.execute('CREATE DATABASE `'+cls.name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        os.environ.update(XIAOBAI_DB_NAME=cls.name,XIAOBAI_DB_USER='root',XIAOBAI_DB_PASSWORD=os.environ['MYSQL_ROOT_PASSWORD'],
                          XIAOBAI_REDIS_URL='',XIAOBAI_LIBRARY_SYNC_ENABLED='1',XIAOBAI_SSE_QUOTA_SHARDS='1')
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:execute_schema(cur)

    @classmethod
    def tearDownClass(cls):
        with cls.admin.cursor() as cur:cur.execute('DROP DATABASE IF EXISTS `'+cls.name+'`')
        cls.admin.close();os.environ.clear();os.environ.update(cls.previous)

    def conversation(self,*,workspace=None,lease=False):
        uid,cid,tid=(db.ident() for _ in range(3));token=db.ident() if lease else None
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'expand-'+uid))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace,lease,lease_until) VALUES(%s,%s,'expand',%s,%s,%s,IF(%s IS NULL,NULL,NOW(6)+INTERVAL 1 HOUR))",
                        (cid,uid,cid,db.encode(workspace or {}),token,token))
        return uid,cid,tid,token

    def raw_turn(self,uid,cid,tid,status='completed'):
        with db.tx() as cur:
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status,root_turn_id,root_queued_at) VALUES(%s,%s,%s,%s,'user','{}',%s,%s,UNIX_TIMESTAMP(NOW(6))*1000)",
                        (tid,cid,uid,tid,status,tid))
            if status == 'running':
                cur.execute('UPDATE conversations SET director_turn_id=%s WHERE id=%s AND lease IS NOT NULL',
                            (tid,cid))

    def raw_job(self,uid,cid,tid,*,kind='video_read',status='queued',phase='queued'):
        jid=db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,created_at,queue_deadline) "
                        "VALUES(%s,%s,%s,%s,'run',%s,%s,'{}',%s,%s,NOW(6),NOW(6)+INTERVAL 1 HOUR)",(jid,cid,uid,tid,kind,jid,status,phase))
            cur.execute('SELECT id,owner_id,kind,generation_domain,status,phase,next_at,queue_deadline,execution_bucket,sandbox_bucket FROM media_jobs WHERE id=%s',(jid,));media_queue.enqueue(cur,cur.fetchone())
        return jid


class PriorityQueueCases(RealMySQL):
    @classmethod
    def setUpClass(cls):
        from run_pagination_check import owned_redis
        cls.enterClassContext(owned_redis())
        url = os.environ['XIAOBAI_REDIS_URL']
        super().setUpClass()
        os.environ['XIAOBAI_REDIS_URL'] = url


class NormalComplexCases(PriorityQueueCases):
    def test_root_chain_survives_user_media_and_approval_turns(self):
        _,cid,_ ,_=self.conversation()
        with db.tx() as cur:
            root=db.enqueue(cur,cid,'user:root','user',{'text':'完整创作'})
            media_turn=db.enqueue(cur,cid,'media:one','media',{'job_id':db.ident(),'origin_turn_id':root})
            approval_id=db.ident();db.event(cur,cid,'approval.required',{'id':approval_id},media_turn)
            approval_turn=db.enqueue(cur,cid,'approval:one','approval',{'id':approval_id})
            cur.execute('SELECT id,root_turn_id,origin_turn_id FROM turns WHERE id IN (%s,%s,%s)',(root,media_turn,approval_turn));rows={row['id']:row for row in cur.fetchall()}
        self.assertEqual(rows[media_turn]['root_turn_id'],root);self.assertEqual(rows[approval_turn]['root_turn_id'],root)

    def test_idempotent_message_replay_keeps_one_turn_and_event(self):
        _,cid,_,_=self.conversation()
        with db.tx() as cur:first=db.enqueue(cur,cid,'user:stable','user',{'text':'同一消息'})
        with db.tx() as cur:second=db.enqueue(cur,cid,'user:stable','user',{'text':'同一消息'})
        self.assertEqual(first,second)
        with db.tx() as cur:
            cur.execute("SELECT COUNT(*) n FROM turns WHERE conversation_id=%s AND dedupe_key='user:stable'",(cid,));self.assertEqual(cur.fetchone()['n'],1)
            cur.execute("SELECT COUNT(*) n FROM conversation_events WHERE conversation_id=%s AND kind='turn.queued'",(cid,));self.assertEqual(cur.fetchone()['n'],1)

    def test_background_job_and_new_user_message_remain_independent(self):
        uid,cid,tid,_=self.conversation();self.raw_turn(uid,cid,tid);jid=self.raw_job(uid,cid,tid,kind='run_generation')
        job=media.claim('generation',admission=True);self.assertEqual(job['id'],jid)
        self.assertEqual(media.finish(job,result={'ok':True,'task_id':'controlled-provider'}),'completed')
        with db.tx() as cur:new_turn=db.enqueue(cur,cid,'user:while-background','user',{'text':'继续讨论'})
        with db.tx() as cur:
            cur.execute('SELECT status FROM media_jobs WHERE id=%s',(jid,));self.assertEqual(cur.fetchone()['status'],'completed')
            cur.execute('SELECT status FROM turns WHERE id=%s',(new_turn,));self.assertEqual(cur.fetchone()['status'],'queued')
            cur.execute("SELECT COUNT(*) n FROM turns WHERE conversation_id=%s AND source='media' AND status='queued'",(cid,));self.assertEqual(cur.fetchone()['n'],1)

    def test_approval_dedupe_conflict_is_rejected_by_business_key(self):
        _,cid,_,_=self.conversation();key='a'*64
        with db.tx() as cur:cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope) VALUES(%s,%s,'r','smoke',%s,'确认','{}')",(db.ident(),cid,key))
        with self.assertRaises(pymysql.err.IntegrityError):
            with db.tx() as cur:cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope) VALUES(%s,%s,'r','smoke',%s,'重复','{}')",(db.ident(),cid,key))

    def test_conversation_copy_keeps_workspace_assets_and_exact_material_refs(self):
        uid,cid,_,_=self.conversation(workspace={'runs/a/run_state.json':{'size':1,'sha256':'a'*64}})
        with db.tx() as cur:
            workspace_projection.replace(cur,cid,{'runs/a/run_state.json':{'size':1,'sha256':'a'*64}})
            cur.execute("UPDATE conversations SET active_run='a' WHERE id=%s",(cid,))
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'a.png','image/png',%s)",(db.ident(),cid,db.encode({'size':1,'sha256':'b'*64})))
            cur.execute('INSERT INTO material_version_usage(item_id,item_version,retained_count) VALUES(999,1,1)')
            cur.execute('INSERT INTO conversation_material_refs(conversation_id,item_id,item_version) VALUES(%s,999,1)',(cid,))
        from api.main import create,Conversation
        copied=create(Conversation(title='copy',copy_from=cid),uid=uid)
        with db.tx() as cur:
            cur.execute('SELECT COUNT(*) n FROM conversation_workspace_files WHERE conversation_id=%s AND is_deleted=0',(copied['id'],));self.assertEqual(cur.fetchone()['n'],1)
            cur.execute('SELECT COUNT(*) n FROM assets WHERE conversation_id=%s AND is_deleted=0',(copied['id'],));self.assertEqual(cur.fetchone()['n'],1)
            cur.execute('SELECT item_version FROM conversation_material_refs WHERE conversation_id=%s',(copied['id'],));self.assertEqual(cur.fetchone()['item_version'],1)

    def test_long_event_window_reads_tail_without_loading_full_history(self):
        _,cid,tid,_=self.conversation()
        with db.tx() as cur:
            cur.executemany("INSERT INTO conversation_events(conversation_id,seq,turn_id,kind,payload) VALUES(%s,%s,%s,'turn.progress','{}')",[(cid,index,tid) for index in range(1,1001)])
            cur.execute('UPDATE conversations SET next_seq=1001 WHERE id=%s',(cid,))
            cur.execute('SELECT seq FROM conversation_events WHERE conversation_id=%s AND is_deleted=0 AND seq>950 ORDER BY seq LIMIT 20',(cid,));rows=cur.fetchall()
        self.assertEqual([row['seq'] for row in rows],list(range(951,971)))

    def test_workspace_authority_and_projection_switch_atomically(self):
        _,cid,_,_=self.conversation(workspace={'old':{'size':1}})
        with self.assertRaises(RuntimeError):
            with db.tx() as cur:
                cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s',(db.encode({'new':{'size':2}}),cid));workspace_projection.replace(cur,cid,{'new':{'size':2}});raise RuntimeError('rollback')
        with db.tx() as cur:
            cur.execute('SELECT workspace FROM conversations WHERE id=%s',(cid,));self.assertEqual(db.decode(cur.fetchone()['workspace']),{'old':{'size':1}})
            cur.execute('SELECT COUNT(*) n FROM conversation_workspace_files WHERE conversation_id=%s AND is_deleted=0',(cid,));self.assertEqual(cur.fetchone()['n'],0)

    def test_terminal_job_event_carries_structured_reference(self):
        from shared.errors import Failure
        from shared.workflow import generation_publish_ready
        self.assertFalse(generation_publish_ready({'accepted':1}));self.assertFalse(generation_publish_ready({},'provider_capacity'));self.assertTrue(generation_publish_ready({}))
        uid,cid,tid,_=self.conversation();self.raw_turn(uid,cid,tid);jid=self.raw_job(uid,cid,tid,kind='run_generation');job=media.claim('generation',admission=True)
        with db.tx() as cur:
            cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,state,conversation_id) VALUES(%s,%s,'video','shot_01','accepted',%s)",(jid,db.ident(),cid))
            cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,state,conversation_id) VALUES(%s,%s,'video','shot_02','accepted',%s)",(jid,db.ident(),cid))
            db.event(cur,cid,'job.completed',{'job_id':jid,'status':'completed'},tid)
            cur.execute("SELECT ref_type,ref_id FROM conversation_events WHERE conversation_id=%s AND kind='job.completed'",(cid,));structured=cur.fetchone()
        for item_id in ('shot_01','shot_02','shot_01','shot_02'):media.progress(job,'provider_waiting',item_id=item_id,percent=25)
        with db.tx() as cur:
            cur.execute("SELECT COUNT(*) n FROM conversation_events WHERE conversation_id=%s AND ref_type='job' AND ref_id=%s AND kind='job.progress'",(cid,jid));progress_count=cur.fetchone()['n']
            cur.execute('SELECT * FROM media_jobs WHERE id=%s',(jid,));row=cur.fetchone();media._event_progress(cur,row,'archive_retry');media._event_progress(cur,row,'archive_retry')
            cur.execute("SELECT COUNT(*) n FROM conversation_events WHERE conversation_id=%s AND ref_type='job' AND ref_id=%s AND kind='job.progress' AND JSON_UNQUOTE(JSON_EXTRACT(payload,'$.stage'))='archive_retry'",(cid,jid));retry_count=cur.fetchone()['n']
        self.assertEqual(structured,{'ref_type':'job','ref_id':jid});self.assertEqual(progress_count,2);self.assertEqual(retry_count,1)
        retry_uid,retry_cid,retry_tid,_=self.conversation();self.raw_turn(retry_uid,retry_cid,retry_tid)
        retry_jid=self.raw_job(retry_uid,retry_cid,retry_tid,kind='agent_edit');retry_job=media.claim('editing',admission=True)
        with db.tx() as cur:
            cur.execute('INSERT INTO sandbox_agent_jobs(job_id,conversation_id) VALUES(%s,%s)',(retry_jid,retry_cid))
            cur.execute("UPDATE media_jobs SET phase='allocating',sandbox_id='sandbox-first',allocation_deadline=UNIX_TIMESTAMP()+60 WHERE id=%s",(retry_jid,))
        retry_failure=Failure('sandbox_capabilities_failed','依赖检查失败','sandbox_capabilities',retryable=True)
        with patch.object(aliyun,'retire',return_value=True),patch.object(aliyun,'configured',side_effect=lambda key:{'SANDBOX_PREPARATION_RETRIES':1,'MEDIA_RETRY_SECONDS':0}[key]):
            self.retry_job = retry_jid
            with telemetry.bind(injection_point=self._testMethodName, job_id=retry_jid,
                                error_phase='sandbox_capabilities', reason=retry_failure.code):
                self.assertTrue(aliyun.recover_failed_preparation(retry_job,retry_failure))
        with db.tx() as cur:
            cur.execute('SELECT status,phase,sandbox_id,sandbox_retries,lease FROM media_jobs WHERE id=%s',(retry_jid,));retry_state=cur.fetchone()
            cur.execute('SELECT state,phase_class,lease_token FROM media_job_queue WHERE job_id=%s AND is_deleted=0',(retry_jid,));queue_state=cur.fetchone()
        self.assertEqual(retry_state,{'status':'running','phase':'queued','sandbox_id':None,'sandbox_retries':1,'lease':None})
        self.assertEqual(queue_state,{'state':'ready','phase_class':'continuation','lease_token':None})
        reclaimed=media.claim('editing',admission=False);self.assertEqual(reclaimed['id'],retry_jid);self.assertEqual(reclaimed['sandbox_retries'],1)


class MultiInstanceCases(PriorityQueueCases):
    def setUp(self):
        with db.tx() as cur:
            for table in ('media_job_queue','media_owner_queue','media_owner_usage','media_jobs','turns','conversation_activity_state','conversations','accounts'):
                cur.execute('DELETE FROM '+table)
            cur.execute('UPDATE media_queue_usage SET running_count=0,is_deleted=0')
            cur.execute('UPDATE media_resource_usage SET active_count=0,is_deleted=0')
            cur.execute('UPDATE queue_admission_usage SET active_count=0,is_deleted=0')

    def test_two_connections_claim_one_media_job_once(self):
        uid,cid,tid,_=self.conversation();self.raw_turn(uid,cid,tid);jid=self.raw_job(uid,cid,tid)
        barrier=threading.Barrier(2)
        def claim(_):barrier.wait();return media.claim('editing',admission=True)
        with ThreadPoolExecutor(max_workers=2) as pool:rows=list(pool.map(claim,range(2)))
        self.assertEqual([row['id'] for row in rows if row],[jid])

    def test_cross_category_owner_limit_is_global(self):
        uid,cid,tid,_=self.conversation();self.raw_turn(uid,cid,tid);generation=self.raw_job(uid,cid,tid,kind='run_generation');editing=self.raw_job(uid,cid,tid)
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_OWNER_CONCURRENCY':'1'}):
            self.assertEqual(media.claim('generation',admission=True)['id'],generation);self.assertIsNone(media.claim('editing',admission=True))

    def test_cancel_and_claim_race_has_one_authoritative_outcome(self):
        uid,cid,tid,_=self.conversation();self.raw_turn(uid,cid,tid);jid=self.raw_job(uid,cid,tid)
        barrier=threading.Barrier(2)
        def cancel():
            barrier.wait()
            with db.tx() as cur:return media.cancel(cur,cid,jid)
        def claim():barrier.wait();return media.claim('editing',admission=True)
        with ThreadPoolExecutor(max_workers=2) as pool:a=pool.submit(cancel);b=pool.submit(claim);outcomes=(a.result(),b.result())
        with db.tx() as cur:cur.execute('SELECT status,cancel_requested FROM media_jobs WHERE id=%s',(jid,));row=cur.fetchone()
        self.assertTrue(row['status']=='cancelled' or row['cancel_requested'] is not None or outcomes[1] is not None)

    def test_expired_queue_never_waits_job_to_conversation_against_cancel(self):
        uid,cid,tid,_=self.conversation();self.raw_turn(uid,cid,tid);jid=self.raw_job(uid,cid,tid)
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET queue_deadline=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(jid,))
            cur.execute('UPDATE media_job_queue SET deadline=NOW(6)-INTERVAL 1 SECOND WHERE job_id=%s',(jid,))
        conversation_locked=threading.Event();claim_started=threading.Event()
        def cancel():
            with db.tx() as cur:
                cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(cid,));cur.fetchone()
                conversation_locked.set();self.assertTrue(claim_started.wait(3));time.sleep(.05)
                return media.cancel(cur,cid,jid)
        def claim():
            self.assertTrue(conversation_locked.wait(3));claim_started.set()
            return media.claim('editing',admission=True)
        with ThreadPoolExecutor(max_workers=2) as pool:
            cancelling=pool.submit(cancel);claiming=pool.submit(claim)
            self.assertIsNone(claiming.result(timeout=3));self.assertEqual(cancelling.result(timeout=3),'cancelled')
        with db.tx() as cur:
            cur.execute('SELECT status FROM media_jobs WHERE id=%s',(jid,));self.assertEqual(cur.fetchone()['status'],'cancelled')

    def test_projection_missing_fails_closed_instead_of_recreating_online(self):
        uid,cid,tid,_=self.conversation();self.raw_turn(uid,cid,tid);jid=self.raw_job(uid,cid,tid)
        with db.tx() as cur:cur.execute('UPDATE media_owner_usage SET is_deleted=1 WHERE owner_id=%s',(uid,))
        with self.assertRaises(RuntimeError):media.claim('editing',admission=True)
        with db.tx() as cur:cur.execute('SELECT is_deleted FROM media_owner_usage WHERE owner_id=%s',(uid,));self.assertEqual(cur.fetchone()['is_deleted'],1)


class SSEExpansionCases(RealMySQL):
    def quota(self, namespace):
        with db.tx() as cur:
            cur.execute("SELECT active_count FROM sse_quota_usage WHERE namespace=%s ORDER BY id LIMIT 12",
                        (namespace,))
            return [row['active_count'] for row in cur.fetchall()]

    def test_namespaces_have_independent_cluster_quotas(self):
        first=sse_limit.Limiter(cluster=1,owner=1,conversation=1,local=1,ttl=30);first.namespace='a:'
        second=sse_limit.Limiter(cluster=1,owner=1,conversation=1,local=1,ttl=30);second.namespace='b:'
        one = first.acquire('1'*32, '2'*32)
        two = second.acquire('1'*32, '2'*32)
        try:
            self.assertEqual(self.quota(first.namespace), [1, 1, 1])
            self.assertEqual(self.quota(second.namespace), [1, 1, 1])
        finally:
            one.close()
            two.close()
        self.assertEqual(self.quota(first.namespace), [0, 0, 0])
        self.assertEqual(self.quota(second.namespace), [0, 0, 0])

    def test_expired_crash_reservation_is_reaped_before_admission(self):
        limiter=sse_limit.Limiter(cluster=1,owner=1,conversation=1,local=2,ttl=30)
        with db.tx() as cur:
            cur.execute("INSERT INTO sse_connections(token,namespace,owner_id,conversation_id,quota_shard,expires_at) VALUES(%s,%s,%s,%s,0,NOW(6)-INTERVAL 1 SECOND)",('a'*32,limiter.namespace,'1'*32,'2'*32))
            for scope,key in (('shard','0'),('owner','1'*32),('conversation','2'*32)):
                cur.execute('INSERT INTO sse_quota_usage(namespace,scope_type,scope_key,active_count) VALUES(%s,%s,%s,1) ON DUPLICATE KEY UPDATE active_count=1,is_deleted=0',(limiter.namespace,scope,key))
        reservation = limiter.acquire('3'*32, '4'*32)
        try:
            with db.tx() as cur:
                cur.execute("SELECT token FROM sse_connections WHERE namespace=%s ORDER BY pk_id LIMIT 2",
                            (limiter.namespace,))
                self.assertEqual([row['token'] for row in cur.fetchall()], [reservation.token])
        finally:
            reservation.close()
        self.assertFalse(any(self.quota(limiter.namespace)))

    def test_close_and_reap_race_never_underflows_quota(self):
        limiter=sse_limit.Limiter(cluster=4,owner=4,conversation=4,local=4,ttl=.01);reservation=limiter.acquire('5'*32,'6'*32);time.sleep(.02)
        with ThreadPoolExecutor(max_workers=2) as pool:list(pool.map(lambda fn:fn(),(reservation.close,lambda:limiter.reap('5'*32,'6'*32,0))))
        with db.tx() as cur:cur.execute('SELECT MIN(active_count) n FROM sse_quota_usage');self.assertGreaterEqual(cur.fetchone()['n'],0)

    def test_conversation_quota_applies_across_limiter_objects(self):
        one=sse_limit.Limiter(cluster=4,owner=4,conversation=1,local=4,ttl=30);two=sse_limit.Limiter(cluster=4,owner=4,conversation=1,local=4,ttl=30)
        held=one.acquire('7'*32,'8'*32)
        try:
            with self.assertRaises(sse_limit.Rejected) as caught:two.acquire('9'*32,'8'*32)
            self.assertEqual(caught.exception.reason,'conversation')
        finally:held.close()


class MaterialVersionCases(RealMySQL):
    def descriptor(self,title='X'):
        return {'kind':'character','slug':'char-'+db.ident()[:8],'entity_id':'char-'+db.ident()[:8],'title':title,'description':'','tags':[],
                'readiness':'ready','metadata':{'pack_id':'p','canonical_name':title,'entry_type':'单角色','visual_domain':'真人','retrieval':{}},
                'package_ref':{'sha256':'0'*64,'size':1},'preview_ref':None,'file_index':[],'file_count':0,'size_bytes':0}

    def item_id(self,result):
        with db.tx() as cur:
            cur.execute('SELECT id FROM material_items WHERE item_key=%s',(result['id'],));return cur.fetchone()['id']

    def test_old_conversation_keeps_x_after_y_publish(self):
        uid,cid,tid,_=self.conversation();descriptor=self.descriptor('X');result=materials.publish_item(descriptor,uid);item_id=self.item_id(result)
        with db.tx() as cur:bound=materials.pin_current(cur,cid,'turn',tid,item_id)
        materials.publish_item({**descriptor,'title':'Y','metadata':{**descriptor['metadata'],'canonical_name':'Y'}},uid)
        with db.tx() as cur:cur.execute('SELECT item_version FROM conversation_material_refs WHERE conversation_id=%s',(cid,));version=cur.fetchone()['item_version']
        self.assertEqual(bound['bound_version'],1);self.assertEqual(version,1)
        shared_ids=[]
        for slug in materials.RUNTIME_SHARED_SLUGS:
            shared={'kind':'shared','slug':slug,'entity_id':slug,'title':slug,'description':'','tags':[],'readiness':'ready',
                    'metadata':{},'package_ref':{'sha256':db.fingerprint(slug),'size':1},'preview_ref':None,'file_index':[],'file_count':0,'size_bytes':0}
            shared_ids.append(self.item_id(materials.publish_item(shared,None,bootstrap=True)))
        with db.tx() as cur:
            self.assertEqual(materials.pin_runtime_dependencies(cur,cid,'turn',tid),[1,1])
            self.assertEqual(materials.pin_runtime_dependencies(cur,cid,'turn',tid),[1,1])
            cur.execute("SELECT i.slug,r.item_version FROM conversation_material_refs r JOIN material_items i ON i.id=r.item_id WHERE r.conversation_id=%s AND i.kind='shared' AND r.is_deleted=0 ORDER BY i.slug",(cid,));runtime_refs=cur.fetchall()
            cur.execute("SELECT item_id,active_count,retained_count FROM material_version_usage WHERE item_id IN (%s,%s) ORDER BY item_id",tuple(shared_ids));usage=cur.fetchall()
        self.assertEqual(runtime_refs,[{'slug':'platform','item_version':1},{'slug':'shared_assets','item_version':1}])
        self.assertTrue(all(row['active_count']==1 and row['retained_count']==1 for row in usage))
        blueprint={'kind':'blueprint','slug':'bp-'+db.ident()[:8],'entity_id':'bp-'+db.ident()[:8],'title':'依赖蓝图','description':'','tags':[],
                   'readiness':'ready','metadata':{'blueprint_id':'bp','template_category':'测试','source_video_mode':'无原片','sound_mode':'纯音乐',
                   'base_visual_style':'测试','default_aspect_ratio':'16:9','slots':[],'variants':{},'referenced_character_ids':[descriptor['entity_id']],
                   'retrieval':{}},'package_ref':{'sha256':'b'*64,'size':1},'preview_ref':None,'file_index':[],'file_count':0,'size_bytes':0}
        blueprint_id=self.item_id(materials.publish_item(blueprint,uid))
        dependency_turn=db.ident();self.raw_turn(uid,cid,dependency_turn)
        with db.tx() as cur:
            materials.pin_current(cur,cid,'turn',dependency_turn,blueprint_id)
            cur.execute("SELECT i.kind,i.entity_id FROM material_task_refs r JOIN material_items i ON i.id=r.item_id WHERE r.task_id=%s AND r.active=1 AND r.is_deleted=0 ORDER BY i.kind,i.entity_id",(dependency_turn,));closure=cur.fetchall()
        self.assertIn({'kind':'blueprint','entity_id':blueprint['entity_id']},closure);self.assertIn({'kind':'character','entity_id':descriptor['entity_id']},closure)

    def test_soft_delete_keeps_immutable_bound_version(self):
        uid,cid,tid,_=self.conversation();descriptor=self.descriptor();result=materials.publish_item(descriptor,uid);item_id=self.item_id(result)
        with db.tx() as cur:materials.pin_current(cur,cid,'turn',tid,item_id)
        materials.remove(result['id'],uid)
        with db.tx() as cur:cur.execute('SELECT COUNT(*) n FROM material_item_versions WHERE item_id=%s AND is_deleted=0',(item_id,));self.assertEqual(cur.fetchone()['n'],1)

    def test_revocation_blocks_exact_version_cache_resolution(self):
        uid,_,_,_=self.conversation();descriptor=self.descriptor();result=materials.publish_item(descriptor,uid);item_id=self.item_id(result)
        with db.tx() as cur:cur.execute("INSERT INTO material_revocations(item_id,item_version,reason) VALUES(%s,1,'安全撤销')",(item_id,))
        with self.assertRaisesRegex(materials.MaterialError,'强制下架'):material_cache.ensure(item_id,1)

    def test_media_to_turn_reference_handoff_preserves_usage(self):
        uid,cid,tid,_=self.conversation();descriptor=self.descriptor();result=materials.publish_item(descriptor,uid);item_id=self.item_id(result)
        with db.tx() as cur:
            materials.pin_current(cur,cid,'media','m'*32,item_id);materials.inherit(cur,'media','m'*32,'turn',tid,cid);materials.release(cur,'media','m'*32)
            cur.execute('SELECT active_count FROM material_version_usage WHERE item_id=%s AND item_version=1',(item_id,));count=cur.fetchone()['active_count']
        self.assertEqual(count,1)

    def test_reference_cleanup_and_terminal_release_use_ref_then_usage_order(self):
        uid,cid,tid,_=self.conversation();result=materials.publish_item(self.descriptor(),uid);item_id=self.item_id(result)
        with db.tx() as cur:
            materials.pin_current(cur,cid,'turn',tid,item_id)
            cur.execute("SELECT id FROM material_task_refs WHERE ref_type='turn' AND task_id=%s AND active=1",(tid,));ref_id=cur.fetchone()['id']
        reference_locked=threading.Event();usage_locked=threading.Event()
        def terminal_release():
            with db.tx() as cur:
                execute=cur.execute
                def ordered(sql,args=None):
                    result=execute(sql,args)
                    if sql.startswith('SELECT item_id,item_version FROM material_task_refs') and 'FOR UPDATE' in sql:
                        reference_locked.set();usage_locked.wait(.15)
                    return result
                with patch.object(cur,'execute',side_effect=ordered):materials.release(cur,'turn',tid)
        def deletion_release():
            self.assertTrue(reference_locked.wait(3))
            with db.tx() as cur:
                execute=cur.execute
                def observed(sql,args=None):
                    result=execute(sql,args)
                    if sql.startswith('UPDATE material_version_usage'):usage_locked.set()
                    return result
                with patch.object(cur,'execute',side_effect=observed):conversation_deletion._release_material_batch(cur,'material_task_refs',[ref_id])
        with ThreadPoolExecutor(max_workers=2) as pool:
            terminal=pool.submit(terminal_release);deletion=pool.submit(deletion_release)
            terminal.result(timeout=3);deletion.result(timeout=3)
        with db.tx() as cur:
            cur.execute('SELECT active_count FROM material_version_usage WHERE item_id=%s AND item_version=1',(item_id,));self.assertEqual(cur.fetchone()['active_count'],0)
            cur.execute('SELECT active,is_deleted FROM material_task_refs WHERE id=%s',(ref_id,));self.assertEqual(cur.fetchone(),{'active':0,'is_deleted':1})

    @owned_milvus_evidence
    def test_two_indexers_and_real_milvus_candidate_publish(self):
        first=material_indexer.Indexer();second=material_indexer.Indexer()
        collection='xiaobai_case_'+db.ident();alias='xiaobai_case_alias_'+db.ident()
        try:
            self.assertTrue(first.acquire());self.assertFalse(second.acquire())
            with patch.dict(os.environ,{'XIAOBAI_MILVUS_URI':'http://127.0.0.1:19530','XIAOBAI_MILVUS_DATABASE':'default','XIAOBAI_MILVUS_ALIAS':alias}):
                material_search.reset_client()
                descriptor=self.descriptor('Milvus 真机角色')
                uid,_,_,_=self.conversation()
                item=self.item_id(materials.publish_item(descriptor,uid))
                base,projection=first.snapshot()
                try:
                    first.start_build(collection,base)
                    first.build_encoder(collection,projection)
                finally:
                    projection.close()
                material_search.create_collection(collection)
                documents=material_search.index_documents(descriptor,item,1,base['current_revision'])
                material_search.insert(collection,documents);material_search.flush(collection)
                self.assertEqual(material_search.collection_count(collection),len(documents))
                self.assertEqual(len(material_search.get_documents(collection,[documents[0]['doc_key']])),1)
                material_search.switch_alias(collection)
        finally:
            # The exact resource owner hook always cleans and verifies Milvus,
            # including failures; never swallow a cleanup error here.
            try:first.close()
            finally:second.close()

    def test_cache_state_corruption_is_quarantined_and_rebuilt(self):
        with tempfile.TemporaryDirectory(dir=ROOT/'.data') as folder,patch('shared.material_cache.cache_root',return_value=Path(folder)):
            Path(folder,'cache-state.sqlite').write_bytes(b'not sqlite');material_cache.initialize()
            self.assertTrue(Path(folder,'cache-state.sqlite').is_file());self.assertTrue(list(Path(folder).glob('cache-state.corrupt-*')))


class ReferenceWorkflowCases(RealMySQL):
    def test_candidate_requires_later_user_turn_and_cancel_releases_it(self):
        from shared.objects import ObjectStore

        from run_pagination_check import owned_redis
        self.enterContext(owned_redis())
        folder = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT / '.data')))
        self.enterContext(owned_files(folder))
        store = ObjectStore()
        store.local = folder / 'objects'
        record = folder / 'ref_bv_BVTEST.json'
        record.write_text(json.dumps({'ref_id': record.stem, 'platform': 'bilibili', 'bvid': 'BVTEST'}))
        path = 'runs/_research/' + record.name
        ref = store.put(record)
        uid, cid, discovery, lease = self.conversation(lease=True, workspace={path: ref})
        self.raw_turn(uid, cid, discovery)
        with db.tx() as cur:
            workspace_projection.replace(cur, cid, {path: ref})
            cur.execute("INSERT INTO reference_candidates(conversation_id,ref_id,discovery_job_id,discovery_turn_id,state,ctime) "
                        "VALUES(%s,%s,%s,%s,'available',NOW(6)-INTERVAL 1 SECOND)",
                        (cid, record.stem, db.ident(), discovery))
        current = db.ident()
        self.raw_turn(uid, cid, current, status='running')
        with DirectToolEvidence(self._testMethodName, {'conversation_id': cid, 'turn_id': current}) as evidence:
            result = evidence.call('media.submit', lambda: media.submit(cid, lease, current, 'reference_analyze', None,
                                   {'ref_id': record.stem, 'user_confirmed': True}),
                                   lambda value: {'result_category': 'queued', 'submit_count': int(bool(value['job_id']))})
            jid = result['job_id']

            def original():
                with db.tx() as cur:
                    cur.execute("SELECT source FROM video_analysis_tasks WHERE conversation_id=%s AND current_job_id=%s LIMIT 2",
                                (cid, jid))
                    tasks = cur.fetchall()
                    self.assertEqual(len(tasks), 1)
                    self.assertEqual(db.decode(tasks[0]['source']),
                                     {'ref_id': record.stem, 'record_path': path, 'record_ref': ref})
                return {'matched_count': len(tasks)}

            def candidate(state, job):
                with db.tx() as cur:
                    cur.execute("SELECT state,analysis_job_id FROM reference_candidates WHERE conversation_id=%s AND ref_id=%s",
                                (cid, record.stem))
                    row = cur.fetchone()
                    self.assertEqual((row['state'], row['analysis_job_id']), (state, job))
                    cur.execute("SELECT id,kind FROM media_jobs WHERE conversation_id=%s LIMIT 2", (cid,))
                    jobs = list(cur.fetchall())
                    self.assertEqual(jobs, [{'id': jid, 'kind': 'reference_analyze'}])
                return {'result_count': len(jobs)}

            evidence.assertion('original_identity_preserved', original)
            evidence.assertion('dedicated_tools_first', lambda: candidate('analyzing', jid))
            with db.tx() as cur:
                cancelled = evidence.call('media.cancel', lambda: media.cancel(cur, cid, jid),
                                          lambda value: {'result_category': value, 'result_count': int(value == 'cancelled')})
                self.assertEqual(cancelled, 'cancelled')
            evidence.assertion('no_duplicate_side_effects', lambda: candidate('available', None))

    def test_candidate_cannot_be_analyzed_in_same_unconfirmed_user_turn(self):
        uid,cid,tid,lease=self.conversation(lease=True);self.raw_turn(uid,cid,tid,status='running')
        with db.tx() as cur:
            cur.execute("INSERT INTO reference_candidates(conversation_id,ref_id,discovery_job_id,discovery_turn_id,state) VALUES(%s,'ref_bv_BVBLOCK',%s,%s,'available')",(cid,db.ident(),tid))
        with self.assertRaisesRegex(ValueError,'展示给用户'):
            media.submit(cid,lease,tid,'reference_analyze',None,{'ref_id':'ref_bv_BVBLOCK','user_confirmed':True})

    def test_post_assemble_requires_exact_approved_workspace(self):
        uid,cid,tid,lease=self.conversation(lease=True);self.raw_turn(uid,cid,tid,status='running')
        workspace={};run='run_post'
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET active_run=%s WHERE id=%s',(run,cid))
            confirmed_script(cur,cid,run)
        with self.assertRaisesRegex(ValueError,'需要用户确认'):
            media.submit(cid,lease,tid,'post_assemble',run,{'approval_id':db.ident()})
        from shared import generation_scope
        prepared=generation_scope.prepare({'run_id':run,'plan_version':1},workspace)
        with db.tx() as cur:generation_scope.sync(cur,cid,prepared)
        aid=db.ident();scope=generation_scope.freeze(prepared,'post','post',['post'])
        with db.tx() as cur:cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,status,summary,scope) VALUES(%s,%s,%s,'post',%s,'approved','进入后期',%s)",(aid,cid,run,'a'*64,db.encode(scope)))
        result=media.submit(cid,lease,tid,'post_assemble',run,{'approval_id':aid})
        with db.tx() as cur:cur.execute('SELECT status FROM approvals WHERE id=%s',(aid,));self.assertEqual(cur.fetchone()['status'],'consumed')
        self.assertEqual(result['status'],'queued')


class BossMediaCases(RealMySQL):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory(dir=ROOT / '.data'))
        self.files = self.enterContext(owned_files(root))

    def test_object_round_trip_preserves_bytes(self):
        from shared.objects import ObjectStore
        with tempfile.TemporaryDirectory(dir=ROOT/'.data') as folder:
            source, target = Path(folder, 'x'), Path(folder, 'y')
            source.write_bytes(b'round-trip')
            ref = ObjectStore().put(source)
            ObjectStore().get(ref, target)
            self.assertEqual(target.read_bytes(), b'round-trip')

    def test_same_content_uses_same_immutable_object_key(self):
        from shared.objects import ObjectStore
        with tempfile.TemporaryDirectory(dir=ROOT/'.data') as folder:
            a, b = Path(folder, 'a'), Path(folder, 'b')
            a.write_bytes(b'same')
            b.write_bytes(b'same')
            store = ObjectStore()
            self.assertEqual(store.key(store.put(a)), store.key(store.put(b)))

    def test_missing_object_does_not_create_partial_target(self):
        from shared.objects import ObjectStore
        with tempfile.TemporaryDirectory(dir=ROOT/'.data') as folder:
            target=Path(folder,'missing')
            store = ObjectStore()
            ref = {'sha256': '0'*64, 'size': 1}
            exists = (self.files / store.key(ref)).exists()
            self.assertFalse(exists)
            with telemetry.bind(injection_point=self._testMethodName, reason='stored_file_missing',
                                path_exists=exists):
                with self.assertRaises(OperationError) as raised:
                    store.get(ref, target)
            self.assertEqual(raised.exception.failure.code, 'stored_file_missing')
            self.assertEqual(raised.exception.failure.phase, 'storage_read')
            self.assertEqual(list(self.files.iterdir()), [])
            self.assertFalse(target.exists())

    def test_download_digest_mismatch_is_rejected(self):
        from shared.objects import ObjectStore
        with tempfile.TemporaryDirectory(dir=ROOT/'.data') as folder:
            source, target = Path(folder, 'x'), Path(folder, 'y')
            source.write_bytes(b'actual')
            store = ObjectStore()
            ref = store.put(source)
            key = self.files / store.key(ref)
            self.assertEqual(key.read_bytes(), b'actual')
            key.write_bytes(b'broken')
            with self.assertRaises(OperationError) as raised:
                store.get(ref, target)
            self.assertEqual(raised.exception.failure.code, 'stored_file_corrupt')
            self.assertEqual(raised.exception.failure.phase, 'storage_read')
            self.assertFalse(target.exists())
            key.write_bytes(source.read_bytes())
            store.get(ref, target)
            self.assertEqual(target.read_bytes(), source.read_bytes())

    def test_preview_and_original_namespaces_remain_distinct(self):
        from shared.objects import ObjectStore
        with tempfile.TemporaryDirectory(dir=ROOT/'.data') as folder:
            source = Path(folder, 'x')
            source.write_bytes(b'bytes')
            default_store = ObjectStore()
            library_store = materials.store()
            default = default_store.put(source)
            library = library_store.put(source)
            self.assertEqual((library_store.bucket, library_store.profile), (default_store.bucket, 'bos'))
            self.assertEqual(library, dict(default, storage='bos', prefix=materials.library_prefix()))
            self.assertNotEqual(default_store.key(default), library_store.key(library))


class PressureExpansionCases(RealMySQL):
    def test_workspace_projection_accepts_configured_ten_thousand_files(self):
        _,cid,_,_=self.conversation();manifest={f'f/{index:05d}.txt':{'size':index} for index in range(10000)}
        with db.tx() as cur:workspace_projection.replace(cur,cid,manifest)
        with db.tx() as cur:cur.execute('SELECT COUNT(*) n FROM conversation_workspace_files WHERE conversation_id=%s AND is_deleted=0',(cid,));self.assertEqual(cur.fetchone()['n'],10000)

    def test_sse_reaper_processes_only_configured_batch(self):
        limiter=sse_limit.Limiter(cluster=1000,owner=1000,conversation=1000,local=1000,ttl=30)
        with db.tx() as cur:
            for index in range(25):
                owner=f'{index+1:032x}';conversation=f'{index+101:032x}';token=f'{index+201:032x}'
                cur.execute('INSERT INTO sse_connections(token,namespace,owner_id,conversation_id,quota_shard,expires_at) VALUES(%s,%s,%s,%s,0,NOW(6)-INTERVAL 1 SECOND)',(token,limiter.namespace,owner,conversation))
                for scope,key in (('shard','0'),('owner',owner),('conversation',conversation)):cur.execute('INSERT INTO sse_quota_usage(namespace,scope_type,scope_key,active_count) VALUES(%s,%s,%s,1) ON DUPLICATE KEY UPDATE active_count=active_count+1',(limiter.namespace,scope,key))
        with patch.dict(os.environ,{'XIAOBAI_SSE_REAP_BATCH_SIZE':'10'}):limiter.reap('f'*32,'e'*32,0)
        with db.tx() as cur:cur.execute('SELECT COUNT(*) n FROM sse_connections WHERE expires_at<=NOW(6)');self.assertEqual(cur.fetchone()['n'],15)

    def test_conversation_deletion_advances_exact_batch_cursor(self):
        _,cid,_ ,_=self.conversation()
        with db.tx() as cur:
            cur.executemany("INSERT INTO conversation_events(conversation_id,seq,kind,payload) VALUES(%s,%s,'x','{}')",[(cid,index) for index in range(1,251)])
            cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting' WHERE id=%s",(cid,));conversation_deletion.enqueue(cur,cid)
        with patch.dict(os.environ,{'XIAOBAI_CONVERSATION_DELETE_BATCH_SIZE':'100'}):
            for _ in range(len(conversation_deletion.TABLES)+1):
                conversation_deletion.process_one()
                with db.tx() as cur:
                    cur.execute('SELECT COUNT(*) n FROM conversation_events WHERE conversation_id=%s AND is_deleted=0',(cid,))
                    remaining=cur.fetchone()['n']
                if remaining<250:break
        self.assertEqual(remaining,150)

    def test_material_reference_limit_rejects_limit_plus_one_without_partial_write(self):
        _,cid,tid,_=self.conversation()
        with patch.dict(os.environ,{'XIAOBAI_CONVERSATION_MATERIAL_REF_LIMIT':'2'}):
            with self.assertRaises(materials.MaterialError):
                with db.tx() as cur:materials._insert_task_refs(cur,cid,'turn',tid,[(1,1),(2,1),(3,1)])
        with db.tx() as cur:cur.execute('SELECT COUNT(*) n FROM material_task_refs WHERE task_id=%s',(tid,));self.assertEqual(cur.fetchone()['n'],0)

    def test_approval_active_limit_returns_actionable_error(self):
        from shared import direct_admission, direct_channel, direct_local, generation_scope, generation_settings, library_paths, run_state
        from shared.objects import ObjectStore
        from test_direct_offers import make_offers
        from test_direct_story import state as plan
        from tools import Tools

        uid, cid, tid, lease = self.conversation(lease=True)
        self.raw_turn(uid, cid, tid, status='running')
        with tempfile.TemporaryDirectory(dir=ROOT/'.data') as folder, owned_files(Path(folder)), \
                patch.dict(os.environ, XIAOBAI_VIDEO_MODEL='sed2', XIAOBAI_VIDEO_ALLOWED_MODELS='sed2',
                           XIAOBAI_APPROVAL_ACTIVE_LIMIT='2'):
            # This process also hosts thread-sensitive failure attribution for subsequent cases.
            pools = {key:self.enterContext(ThreadPoolExecutor(max_workers=1)) for key in direct_local._POOLS}
            self.enterContext(patch.object(direct_local, '_POOLS', pools))
            view = Path(folder)/'materials'
            view.mkdir()
            self.enterContext(library_paths.bound(view))
            store = ObjectStore()
            tool = Tools({'id':cid,'lease':lease},{'id':tid,'root_turn_id':tid},Path(folder),store=store)
            offers = make_offers('ark-video')
            state = plan()
            state.update(run_id='r',plan_version=1,conversation_id=cid)
            state['video_shots'][0]['shot_id'] = 'shot_01'
            state['script_doc'] = {'title':'Owned test script','shots_outline':[{'shot_id':'shot_01'}]}
            with db.tx() as cur:
                state['generation_settings'] = generation_settings.resolve(cur, db.fence(cur, cid, lease))
                confirmed_script(cur, cid, 'r', state)
            recipe = Path(folder)/'recipe.json'
            run_state.write(recipe,state)
            manifest = {'runs/r/run_state.json':store.put(recipe)}
            prepared = generation_scope.prepare(state,manifest,Path(folder))
            with db.tx() as cur:
                cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s AND owner_id=%s',
                            (db.encode(manifest),cid,uid))
                workspace_projection.replace(cur,cid,manifest)
                generation_scope.sync(cur,cid,prepared)
                originals = [db.ident(), db.ident()]
                for index, approval_id in enumerate(originals):
                    cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,summary,scope) "
                                "VALUES(%s,%s,'r','smoke',%s,'确认','{}')", (approval_id, cid, f'{index:064x}'))
            request = {'phase':'smoke','summary':'继续生成','shot_ids':['shot_01']}

            def verify_scope():
                quoted.assert_called_once()
                self.assertEqual(quoted.call_args.args[:4],(cid,lease,tid,'smoke'))
                batch = quoted.call_args.args[4].batch
                self.assertEqual((batch.run_id,batch.domain,batch.targets),('r','video',('shot_01',)))
                self.assertEqual(batch.route,offers.resolve('video','sed2').route)
                cli.assert_not_called()
                return {'result_count': quoted.call_count}

            def verify_originals():
                with db.tx() as cur:
                    cur.execute("SELECT id, status FROM approvals WHERE conversation_id=%s ORDER BY id LIMIT 3", (cid,))
                    rows = cur.fetchall()
                self.assertEqual([(row['id'], row['status']) for row in rows],
                                 [(key, 'pending') for key in sorted(originals)])
                return {'matched_count': len(rows)}

            def verify_no_submit():
                with db.tx() as cur:
                    cur.execute("SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1", (cid,))
                    self.assertIsNone(cur.fetchone())
                    cur.execute("SELECT request_key FROM provider_attempts WHERE conversation_id=%s LIMIT 1", (cid,))
                    self.assertIsNone(cur.fetchone())
                return {'submit_count': 0}

            with patch.object(direct_channel,'current',return_value=offers), \
                    patch.object(tool,'cli',side_effect=AssertionError('Unexpected CLI call')) as cli, \
                    patch.object(direct_admission,'request',wraps=direct_admission.request) as quoted, \
                    DirectToolEvidence(self._testMethodName, {'conversation_id': cid, 'turn_id': tid}) as evidence:
                with self.assertRaisesRegex(ValueError, '确认记录已达上限.*请先处理已有确认'):
                    evidence.call('Tools.approval', lambda: tool.approval('r', request),
                                  lambda value: {'result_category': value['status'], 'result_count': 1},
                                  injection_point='two_active_approvals',
                                  failure=lambda exc: {'error_code': 'approval_active_limit',
                                      'error_phase': 'approval', 'data': {'result_count': 0}}
                                      if isinstance(exc, ValueError) and '确认记录已达上限' in str(exc) else {})
                evidence.assertion('dedicated_tools_first', verify_scope)
                evidence.assertion('original_identity_preserved', verify_originals)
                evidence.assertion('no_duplicate_side_effects', verify_no_submit)


class RetryPolicyCases(RealMySQL):
    def test_side_effect_free_parameter_error_corrects_in_same_turn(self):
        from shared import telemetry
        from shared.errors import Failure, OperationError
        from tools import Tools

        uid, cid, tid, lease = self.conversation(lease=True)
        self.raw_turn(uid, cid, tid, status='running')
        wrong = {'payload': {'shot_ids': ['shot_03']}}
        corrected = {'payload': {'shot_id': 'shot_03'}}
        invalid = OperationError(Failure('invalid_input', '单镜返修参数格式错误', 'input_validation'))
        with tempfile.TemporaryDirectory(dir=ROOT / '.data') as folder, \
                DirectToolEvidence(self._testMethodName, {'conversation_id': cid, 'turn_id': tid}) as evidence:
            tool = Tools({'id': cid, 'lease': lease}, {'id': tid}, Path(folder))
            tool._call = Mock(side_effect=[invalid, {'status': 'updated'}])

            def verify_route():
                self.assertEqual([item.args for item in tool._call.call_args_list],
                                 [('plan_patch', wrong), ('plan_patch', corrected)])
                return {'result_count': tool._call.call_count}

            def same_turn():
                with db.tx() as cur:
                    cur.execute('SELECT id,status FROM turns WHERE conversation_id=%s AND is_deleted=0 LIMIT 2', (cid,))
                    rows = list(cur.fetchall())
                    self.assertEqual(rows, [{'id': tid, 'status': 'running'}])
                return {'matched_count': len(rows)}

            def no_submit():
                with db.tx() as cur:
                    for table in ('media_jobs', 'approvals'):
                        cur.execute(f'SELECT id FROM {table} WHERE conversation_id=%s AND is_deleted=0 LIMIT 1', (cid,))
                        self.assertIsNone(cur.fetchone())
                return {'submit_count': 0}

            def invoke(args):
                return tool.call('plan_patch', args)

            def summary(value):
                return {'result_category': value['status'], 'result_count': 1}

            with telemetry.bind(error_phase=invalid.failure.phase, reason='invalid_repair_parameter'), \
                    self.assertRaises(OperationError) as caught:
                evidence.call('plan_patch', lambda: invoke(wrong), summary,
                              injection_point='invalid_repair_parameter',
                              failure=lambda exc: {'error_code': exc.failure.code, 'error_phase': exc.failure.phase}
                              if exc is invalid else {})
            self.assertIs(caught.exception, invalid)
            self.assertEqual(tool.tool_correction_failures['plan_patch'], 1)
            result = evidence.call('plan_patch', lambda: invoke(corrected), summary)
            self.assertEqual(result, {'status': 'updated'})
            evidence.assertion('dedicated_tools_first', verify_route)
            evidence.assertion('original_identity_preserved', same_turn)
            evidence.assertion('no_duplicate_side_effects', no_submit)


class DependencyFailureCases(RealMySQL):
    def setUp(self):
        with db.tx() as cur:
            cur.execute("DELETE FROM media_admission WHERE resource LIKE 'queue_corrupt:%'")

    def test_redis_publish_failure_does_not_rollback_accepted_turn(self):
        _,cid,_,_=self.conversation()
        with patch.dict(os.environ,{'XIAOBAI_REDIS_URL':'redis://127.0.0.1:1/15'}):
            self.original_conversation = cid
            from shared import event_wakeup, turn_ready
            original = turn_ready.warning

            def observe(operation, error):
                with telemetry.bind(injection_point=self._testMethodName, conversation_id=cid,
                                    error_code='wake_publish_failed', error_phase='notification',
                                    reason='wake_publish_failed', retry_limit=0):
                    return original(operation, error)

            with patch.object(turn_ready, 'warning', observe), patch.object(event_wakeup, 'warning', observe):
                with db.tx() as cur:
                    tid = db.enqueue(cur, cid, 'user:redis-down', 'user', {'text': '仍需入库'})
        with db.tx() as cur:
            cur.execute("SELECT id,status FROM turns WHERE conversation_id=%s AND dedupe_key=%s LIMIT 2",
                        (cid, 'user:redis-down'))
            self.assertEqual(list(cur.fetchall()), [dict(id=tid, status='queued')])

    def test_search_backend_failure_maps_to_friendly_503(self):
        from api import materials as api_materials
        with patch.object(api_materials.material_search,'item_candidates',side_effect=TimeoutError()):
            with self.assertRaises(HTTPException) as caught:api_materials.listing(q='角色',uid='u')
        self.assertEqual(caught.exception.status_code,503);self.assertIn('检索暂不可用',caught.exception.detail.message)
        self.assertEqual(caught.exception.detail.code,'material_search_unavailable')

    def test_stale_marker_does_not_block_but_negative_counter_does(self):
        uid,cid,_,_=self.conversation()
        with db.tx() as cur:cur.execute("INSERT INTO media_admission(resource) VALUES('queue_corrupt:dialogue') ON DUPLICATE KEY UPDATE is_deleted=0")
        from shared import admission
        with db.tx() as cur:
            admission.check(cur,'dialogue',uid)
            cur.execute("SELECT is_deleted FROM media_admission WHERE resource='queue_corrupt:dialogue'")
            self.assertEqual(cur.fetchone()['is_deleted'],0,'read path removed historical evidence')
        with self.assertRaisesRegex(RuntimeError,'offline reconciliation'):
            with db.tx() as cur:
                cur.execute("UPDATE queue_admission_usage SET active_count=-1 WHERE category='dialogue' AND owner_id LIKE '#%'")
                admission.check(cur,'dialogue',uid)
        with db.tx() as cur:admission.check(cur,'dialogue',uid)

    def test_data_disk_budget_failure_is_user_actionable(self):
        from shared.storage_budget import require_space
        from shared.errors import OperationError
        with patch('shutil.disk_usage',return_value=shutil._ntuple_diskusage(100,99,1)),patch.dict(os.environ,{'XIAOBAI_STORAGE_MIN_FREE_BYTES':'1048576'}):
            with self.assertRaisesRegex(OperationError,'存储空间暂时不足'):require_space(ROOT/'.data',1024)


class InvalidMaterialCases(RealMySQL):
    def zip(self,entries):
        folder=tempfile.TemporaryDirectory(dir=ROOT/'.data');self.addCleanup(folder.cleanup);path=Path(folder.name,'bad.zip')
        with zipfile.ZipFile(path,'w') as archive:
            for name,value in entries:archive.writestr(name,value)
        return path,Path(folder.name)

    def error(self,entries,pattern):
        source,root=self.zip(entries)
        work=root/'work';work.mkdir()
        with self.assertRaisesRegex((materials.MaterialError,json.JSONDecodeError),pattern) as caught:materials.prepare_upload(source,work)
        self.assertIn('请',str(caught.exception))

    def character(self,**updates):
        value={'schema_version':'template.character/v2','pack_id':'char_ok','canonical_name':'角色','entry_type':'单角色','visual_domain':'真人','files':{}}
        value.update(updates);return json.dumps(value,ensure_ascii=False)

    def blueprint(self,**updates):
        value={'schema_version':'template.blueprint/v3','blueprint_id':'bp_ok','title':'模板','template_category':'剧情','source_video_mode':'none','sound_mode':'none',
               'base_visual_style':'写实','default_aspect_ratio':'16:9','slots':[],'variants':{},'files':{}}
        value.update(updates);return json.dumps(value,ensure_ascii=False)

    def test_broken_zip_reports_recompress_guidance(self):
        folder=tempfile.TemporaryDirectory(dir=ROOT/'.data');self.addCleanup(folder.cleanup);source=Path(folder.name,'x.zip');source.write_bytes(b'broken')
        work=Path(folder.name,'work');work.mkdir()
        with self.assertRaisesRegex(materials.MaterialError,'损坏|文件表缺失') as caught:materials.prepare_upload(source,work)
        self.assertIn('请',str(caught.exception))

    def test_zip_without_manifest_points_to_example_package(self):self.error([('readme.txt','x')],'没有 manifest.json')
    def test_multiple_manifests_requires_separate_packages(self):self.error([('a/manifest.json',self.character()),('b/manifest.json',self.character(pack_id='b'))],'2 个 manifest.json')
    def test_manifest_json_syntax_and_non_object_are_actionable(self):
        self.error([('manifest.json','{"schema_version":}')],'JSON 格式错误')
        self.error([('manifest.json','[]')],'必须是 JSON 对象')
    def test_unknown_schema_lists_supported_schema_names(self):self.error([('manifest.json',json.dumps({'schema_version':'v1'}))],'schema_version 无效')
    def test_blueprint_v2_is_rejected_with_v3_guidance(self):self.error([('manifest.json',json.dumps({'schema_version':'template.blueprint/v2','blueprint_id':'x','title':'x'}))],'只接受 template.blueprint/v3')
    def test_blueprint_v3_missing_fields_lists_exact_names(self):self.error([('manifest.json',json.dumps({'schema_version':'template.blueprint/v3','blueprint_id':'x','title':'x'}))],'缺少字段')
    def test_character_missing_visual_domain_is_specific(self):self.error([('manifest.json',json.dumps({'schema_version':'template.character/v2','pack_id':'x','canonical_name':'x','entry_type':'单角色'}))],'visual_domain')
    def test_invalid_character_identifier_suggests_where_chinese_belongs(self):self.error([('manifest.json',self.character(pack_id='中文 ID'))],'素材标识只能包含')
    def test_missing_referenced_file_names_the_file(self):self.error([('manifest.json',self.character(files={'portrait':'missing.png'}))],'missing.png')
    def test_parent_path_is_rejected_as_unsafe(self):
        with self.assertRaisesRegex(materials.MaterialError,'不安全'):materials.safe_name('../secret')
    def test_duplicate_zip_entry_is_rejected(self):self.error([('manifest.json',self.character()),('manifest.json',self.character())],'重名文件')
    def test_symlink_zip_entry_is_rejected(self):
        folder=tempfile.TemporaryDirectory(dir=ROOT/'.data');self.addCleanup(folder.cleanup);source=Path(folder.name,'x.zip')
        info=zipfile.ZipInfo('link');info.external_attr=(stat.S_IFLNK|0o777)<<16
        with zipfile.ZipFile(source,'w') as archive:archive.writestr('manifest.json',self.character());archive.writestr(info,'target')
        work=Path(folder.name,'work');work.mkdir()
        with self.assertRaisesRegex(materials.MaterialError,'符号链接'):materials.prepare_upload(source,work)
    def test_oversized_json_names_the_limit(self):
        source,root=self.zip([('manifest.json',self.character(extra='x'*2048))])
        work=root/'work';work.mkdir()
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_METADATA_BYTES':'1024'}),self.assertRaisesRegex(materials.MaterialError,'JSON 文件超过大小上限'):materials.prepare_upload(source,work)
    def test_other_owner_update_is_denied_with_uploader_guidance(self):
        owner,_,_,_=self.conversation();other,_,_,_=self.conversation();descriptor={'kind':'character','slug':'same','entity_id':'same'}
        with db.tx() as cur:cur.execute("INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,file_index,file_count,size_bytes,owner_id,revision,created_by_name,last_uploaded_by) VALUES(%s,'character','same','same','X','','[]','ready','{}','{}','[]',0,0,%s,1,'原上传者','原上传者')",(db.ident(),owner))
        with self.assertRaisesRegex(PermissionError,'只能修改自己上传'):materials.authorize_update(descriptor,other)
    def test_duplicate_search_document_identifies_conflict(self):
        descriptor={'kind':'shared','metadata':{'editing_presets.json':{'presets':[{'preset_id':'p','name':'A'},{'preset_id':'p','name':'B'}]}}}
        with self.assertRaisesRegex(materials.MaterialError,'搜索标识重复'):materials.search_projection(descriptor)


class ExpansionResult(unittest.TextTestResult):
    def startTest(self, test):
        super().startTest(test)
        self.stream.writeln()
        self.stream.flush()

    # Runtime telemetry can interrupt unittest's partial "... ok" line.
    def addSuccess(self, test):
        super().addSuccess(test)
        print(json.dumps({'case': test._testMethodName, 'passed': True,
                          'business_evidence': 'expansion_assertions_completed'}), flush=True)


if __name__ == '__main__':
    from expansion_capture import install
    for fixture in (NormalComplexCases, MultiInstanceCases, SSEExpansionCases, MaterialVersionCases,
                    ReferenceWorkflowCases, BossMediaCases, PressureExpansionCases,
                    DependencyFailureCases, InvalidMaterialCases):
        install(fixture)
    unittest.main(testRunner=unittest.TextTestRunner(verbosity=2, resultclass=ExpansionResult))

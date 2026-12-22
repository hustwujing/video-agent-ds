"""Disposable MySQL deletion/receipt races; controlled executor, no external calls."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import os
import json
import subprocess
from pathlib import Path
from threading import Barrier, Lock
import unittest
from unittest.mock import patch

from fastapi import HTTPException
import pymysql

from api.studio import delete_conversation
from scripts import migrate_provider_deletion_guard
from shared import conversation_deletion, db, maintenance, provider, telemetry
from high_risk_process_hooks import OriginalScopeEvidence
from v6_provider_deletion_hooks import DeletionEvidence, SELECTORS, visible_assert_logs

ROOT=Path(__file__).resolve().parents[1]


class ProviderDeletion(unittest.TestCase):
    def setUp(self):
        self.name='xiaobai_claim_check_provider_delete_'+db.ident()[:10]
        env=patch.dict(os.environ,{'XIAOBAI_DB_NAME':self.name,'XIAOBAI_DB_USER':'root',
            'XIAOBAI_DB_PASSWORD':os.environ['MYSQL_ROOT_PASSWORD'],'XIAOBAI_REDIS_URL':getattr(self,'redis_url',''),
            'XIAOBAI_REDIS_PREFIX':self.name+':','XIAOBAI_REDIS_CLUSTER_MODE':'0',
            'XIAOBAI_LIBRARY_SYNC_ENABLED':'0','XIAOBAI_PROVIDER_INFLIGHT_LIMIT':'8',
            'XIAOBAI_PROVIDER_REQUESTS_PER_MINUTE':'20'})
        env.start();self.addCleanup(env.stop)
        self.admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),
            port=int(os.getenv('XIAOBAI_DB_PORT','13307')),user='root',
            password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
        self.created=False;self.addCleanup(self.close_database)
        with self.admin.cursor() as cur:cur.execute('CREATE DATABASE `'+self.name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        self.created=True
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for file in ('shared/schema.sql','shared/material_schema.sql'):
                for sql in (ROOT/file).read_text().split(';'):
                    if sql.strip():cur.execute(sql)
        if self._testMethodName in SELECTORS:
            self.evidence = self.enterContext(DeletionEvidence(self, globals()))

    def close_database(self):
        if self.created:
            with self.admin.cursor() as cur:cur.execute('DROP DATABASE `'+self.name+'`')
        self.admin.close()

    def fixture(self,*,state='unknown',archived=False,running=False):
        uid,cid,tid,jid,lease,key=[db.ident() for _ in range(6)]
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,'deletion-'+uid))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id,workspace) VALUES(%s,%s,'receipt lifecycle',%s,'{}')",(cid,uid,cid))
            cur.execute("INSERT INTO turns(id,conversation_id,owner_id,dedupe_key,source,payload,status) VALUES(%s,%s,%s,%s,'user','{}','completed')",(tid,cid,uid,tid))
            cur.execute("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status,phase,lease,lease_until,created_at) "
                        "VALUES(%s,%s,%s,%s,'','run_generation',%s,'{}',%s,%s,%s,NOW(6)+INTERVAL 1 HOUR,NOW(6))",
                        (jid,cid,uid,tid,jid,'running' if running else 'failed','await_provider' if running else 'done',lease if running else None))
            if state is not None:
                cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,is_deleted) VALUES(%s,%s,'video','historical-shot',%s,%s,%s)",
                            (jid,key,cid,state,int(archived)))
            else:
                from generation_fixtures import authorize
                authorize(cur,jid,['mountain-take','harbor-take','new-take','forest-shot','city-shot'])
        job = {'id':jid,'conversation_id':cid,'owner_id':uid,'turn_id':tid,'lease':lease}
        if hasattr(self, 'evidence'):
            self.evidence.register(job, key)
        return job,key

    def drain(self):
        for _ in range(80):
            if not conversation_deletion.process_one():return
        self.fail('Deletion did not converge within bounded batches')

    def submit(self,item,runner):
        return provider.submit_and_wait(['updream','generate','video','--model','paiwo-v7','--idempotency-key','placeholder','--wait'],item,'standard',runner)

    def test_api_preserves_pending_requests_and_authorization(self):
        for state in ('submitting','unknown','accepted'):
            for archived in (False,True):
                with self.subTest(state=state,archived=archived):
                    job,_=self.fixture(state=state,archived=archived)
                    with self.assertRaises(HTTPException) as unauthorized:delete_conversation(job['conversation_id'],db.ident())
                    self.assertEqual(unauthorized.exception.status_code,404)
                    with self.assertRaises(HTTPException) as blocked:delete_conversation(job['conversation_id'],job['owner_id'])
                    self.assertEqual(blocked.exception.status_code,409);self.assertIn('核对',blocked.exception.detail)
                    with db.tx() as cur:
                        cur.execute('SELECT is_deleted,deletion_state FROM conversations WHERE id=%s',(job['conversation_id'],))
                        self.assertEqual(cur.fetchone(),{'is_deleted':0,'deletion_state':'active'})
                        cur.execute('SELECT id FROM conversation_deletion_jobs WHERE conversation_id=%s',(job['conversation_id'],))
                        self.assertIsNone(cur.fetchone())

        self.evidence.finish({'delete_conversation':12}, 0, expected_jobs=0)

    def test_queued_and_finalizing_cleanup_preserve_unresolved_context(self):
        expected_deleted = {}
        for deletion_state in ('queued','running','finalizing'):
            job,key=self.fixture();cid=job['conversation_id']
            expected_deleted[job['id']] = int(deletion_state != 'finalizing')
            with db.tx() as cur:
                cur.execute('INSERT INTO material_version_usage(item_id,item_version,active_count,retained_count) VALUES(%s,1,1,1)',(int(key[:8],16),))
                item=int(key[:8],16)
                cur.execute("INSERT INTO material_task_refs(conversation_id,ref_type,task_id,item_id,item_version,active) VALUES(%s,'media',%s,%s,1,1)",(cid,job['id'],item))
                cur.execute('INSERT INTO conversation_material_refs(conversation_id,item_id,item_version) VALUES(%s,%s,1)',(cid,item))
                cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting' WHERE id=%s",(cid,))
                conversation_deletion.enqueue(cur,cid)
                cur.execute('UPDATE conversation_deletion_jobs SET state=%s WHERE conversation_id=%s',(deletion_state,cid))
            barrier=Barrier(2)
            def clean():barrier.wait(timeout=10);return conversation_deletion.process_one()
            def accept():
                barrier.wait(timeout=10)
                provider.remember(job,key,state='accepted',task_id='original-'+deletion_state)
            with ThreadPoolExecutor(max_workers=2) as pool:
                cleaner,receipt=(pool.submit(copy_context().run, fn) for fn in (clean,accept))
                self.assertTrue(cleaner.result(timeout=20));receipt.result(timeout=20)
            with db.tx() as cur:
                cur.execute('SELECT state,last_pk,error,next_at>NOW(6) AS deferred FROM conversation_deletion_jobs WHERE conversation_id=%s',(cid,))
                self.assertEqual(cur.fetchone(),{'state':deletion_state,'last_pk':0,'error':'provider_reconciliation_pending','deferred':1})
                cur.execute('SELECT active_count,retained_count FROM material_version_usage WHERE item_id=%s',(item,))
                self.assertEqual(cur.fetchone(),{'active_count':1,'retained_count':1})
                cur.execute('SELECT is_deleted FROM media_jobs WHERE id=%s',(job['id'],));self.assertEqual(cur.fetchone()['is_deleted'],0)
                # Simulate an authorized reconciliation of the original request,
                # then resume from the same durable cursor. No resubmission.
                cur.execute("UPDATE provider_attempts SET state='failed' WHERE job_id=%s",(job['id'],))
                cur.execute('UPDATE conversation_deletion_jobs SET next_at=NOW(6) WHERE conversation_id=%s',(cid,))
            self.drain()
            with db.tx() as cur:
                cur.execute('SELECT state,error FROM conversation_deletion_jobs WHERE conversation_id=%s',(cid,))
                self.assertEqual(cur.fetchone(),{'state':'done','error':None})
                if deletion_state!='finalizing':
                    cur.execute('SELECT active_count,retained_count FROM material_version_usage WHERE item_id=%s',(item,))
                    self.assertEqual(cur.fetchone(),{'active_count':0,'retained_count':0})

        self.evidence.finish({'cleanup.enqueue':3,'cleanup.process_one':3,'provider.remember':3,'cleanup.drain':3}, 0, expected_jobs=expected_deleted)

    def test_late_terminal_receipt_races_cleanup_without_reopening(self):
        outcomes=[]
        with OriginalScopeEvidence(self._testMethodName, {'execution_id':db.ident()}) as evidence, \
                patch.object(provider,'submit_and_wait',wraps=provider.submit_and_wait) as submissions:
            for item in ('scene-of-rain','scene-of-desert'):
                job,key=self.fixture(state='completed');cid=job['conversation_id'];barrier=Barrier(2)
                with db.tx() as cur:
                    cur.execute('UPDATE provider_attempts SET task_id=%s,receipt=%s WHERE job_id=%s',(item,db.encode({'credits_charged':9}),job['id']))
                identities={'conversation_id':cid,'turn_id':job['turn_id'],'job_id':job['id'],
                            'request_key':key,'provider_job_id':item}
                with telemetry.bind(**identities):
                    evidence.call('delete_conversation', lambda:delete_conversation(cid,job['owner_id']),
                                  lambda _: {'result_category':'owned_deletion_accepted','result_count':1})
                    def race():
                        def clean():barrier.wait(timeout=10);self.drain()
                        def receipt():
                            barrier.wait(timeout=10)
                            provider.remember(job,key,state='accepted',task_id=item,receipt={'credits_charged':1,'node_id':'late-node'})
                            provider.remember_partial(job,key,{'credits_charged':2,'node_id':'late-node','refund_credits':0})
                        with ThreadPoolExecutor(max_workers=2) as pool:
                            futures=[pool.submit(copy_context().run, action) for action in (clean,receipt)]
                            for future in futures:future.result(timeout=20)
                    evidence.call('provider_receipts_race_cleanup', race,
                                  lambda _: {'result_category':'concurrent_original_receipts_settled','result_count':2})
                    evidence.call('provider.remember',
                        lambda:provider.remember(job,key,state='accepted',task_id=item,receipt={'credits_charged':2}),
                        lambda _: {'result_category':'late_original_receipt_preserved','result_count':1})
                    with db.tx() as cur:
                        cur.execute('SELECT state,is_deleted,task_id,receipt,request_key FROM provider_attempts WHERE job_id=%s LIMIT 2',(job['id'],));row=cur.fetchone()
                        self.assertEqual((row['state'],row['is_deleted'],row['task_id']),('completed',1,item))
                        self.assertEqual(db.decode(row['receipt']),{'credits_charged':9,'node_id':'late-node','refund_credits':0})
                        self.assertEqual(row['request_key'],key);self.assertIsNone(cur.fetchone())
                        cur.execute('SELECT is_deleted FROM media_jobs WHERE id=%s',(job['id'],));self.assertEqual(cur.fetchone()['is_deleted'],1)
                    outcomes.append((job,key,row))
                    def failure(error):
                        self.assertIsInstance(error,db.LeaseLost)
                        return {'error_code':'lease_lost','error_phase':'ownership','side_effect_state':'none',
                                'reason':'archived_original_job_rejects_unbound_terminal_write','data':{'result_count':0}}
                    with self.assertRaises(db.LeaseLost):
                        evidence.call('provider.remember_fenced',lambda:provider.remember(job,key,state='completed'),
                            lambda _:self.fail('Deleted original job reopened'),failure=failure,
                            injection_point='late_terminal_receipt_fenced')
            def route():
                self.assertEqual([call['name'] for call in evidence.calls],
                    ['delete_conversation','provider_receipts_race_cleanup','provider.remember','provider.remember_fenced']*2)
                return {'result_count':len(evidence.calls),'expected_count':8}
            def original():
                self.assertEqual(len(outcomes),2)
                for job,key,row in outcomes:
                    self.assertEqual(row['request_key'],key);self.assertEqual(row['state'],'completed')
                    self.assertEqual(row['is_deleted'],1);self.assertEqual(db.decode(row['receipt'])['credits_charged'],9)
                return {'matched_count':len(outcomes)}
            def no_duplicate():
                self.assertEqual(len({key for _,key,_ in outcomes}),2)
                self.assertEqual(len({job['id'] for job,_,_ in outcomes}),2)
                self.assertEqual(len({row['task_id'] for _,_,row in outcomes}),2)
                submissions.assert_not_called()
                return {'resource_count':len(outcomes),'expected_count':2,'submit_count':submissions.call_count}
            evidence.assertion('dedicated_tools_first',route)
            evidence.assertion('original_identity_preserved',original)
            evidence.assertion('no_duplicate_side_effects',no_duplicate)

    def test_archived_terminal_submission_consumes_rate_until_window_expires(self):
        history,_=self.fixture(state='rejected');delete_conversation(history['conversation_id'],history['owner_id']);self.drain()
        job,_=self.fixture(state=None,running=True);calls=[]
        def reject(cmd):calls.append(cmd);return {'ok':False,'error':{'code':'INVALID_ARGUMENT','message':'Owned invalid argument fixture'}}
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease'],'XIAOBAI_PROVIDER_REQUESTS_PER_MINUTE':'1'}):
            reply=self.submit('mountain-take',reject)
            self.assertEqual(reply['error']['code'],'PROVIDER_CAPACITY');self.assertEqual(calls,[])
            with db.tx() as cur:cur.execute('UPDATE provider_attempts SET created_at=NOW(6)-INTERVAL 2 MINUTE WHERE job_id=%s',(history['id'],))
            reply=self.submit('harbor-take',reject)
            self.assertEqual(reply['error']['code'],'INVALID_ARGUMENT');self.assertEqual(len(calls),1)

        self.evidence.finish({'delete_conversation':1,'cleanup.drain':1,'provider.submit_and_wait':2}, 1)

    def test_legacy_archived_unknown_retains_inflight_and_late_acceptance(self):
        original,key=self.fixture(state='unknown',archived=True);job,_=self.fixture(state=None,running=True)
        def forbidden(_):self.fail('Unresolved archived request must still consume capacity')
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease'],'XIAOBAI_PROVIDER_INFLIGHT_LIMIT':'1'}):
            self.assertEqual(self.submit('new-take',forbidden)['error']['code'],'PROVIDER_CAPACITY')
        provider.remember(original,key,state='accepted',task_id='original-task')
        with db.tx() as cur:
            self.assertTrue(provider.unresolved_for_conversation(cur,original['conversation_id']))
            cur.execute('SELECT state,task_id,is_deleted FROM provider_attempts WHERE job_id=%s',(original['id'],))
            self.assertEqual(cur.fetchone(),{'state':'accepted','task_id':'original-task','is_deleted':1})
        # A response without task_id can arrive after another worker took over.
        # Preserve evidence for the original key without granting state changes.
        late,_=self.fixture(state=None,running=True);calls=[]
        def lost_lease(command):
            calls.append(command)
            with db.tx() as cur:cur.execute('UPDATE media_jobs SET lease=%s WHERE id=%s',(db.ident(),late['id']))
            self.evidence.lease_fault_jobs.add(late['id'])
            return {'ok':False,'error':{'code':'UPSTREAM_ERROR','message':'Owned receipt arrives after lease loss','data':{'node_id':77,'token':'private'}}}
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':late['id'],'XIAOBAI_MEDIA_JOB_LEASE':late['lease']}), \
                visible_assert_logs(self) as logged:
            with self.assertRaises(db.LeaseLost):self.submit('forest-shot',lost_lease)
        events=[json.loads(row.getMessage()) for row in logged.records]
        observed=next(row for row in events if row['event']=='provider.submit.end')
        failed=next(row for row in events if row['event']=='provider.receipt.failed')
        self.assertEqual(observed['provider_node_id'],77)
        self.assertEqual(failed['error_type'],'LeaseLost')
        self.assertEqual(failed['request_key'],observed['request_key'])
        self.assertEqual(len(calls),1)
        key=provider.request_key(late['id'],'video','forest-shot','standard')
        with db.tx() as cur:
            cur.execute('SELECT state,task_id,receipt FROM provider_attempts WHERE job_id=%s AND request_key=%s',(late['id'],key))
            row=cur.fetchone();row['receipt']=db.decode(row['receipt'])
            original_ref=row['receipt']['generation_input_ref']
            self.assertEqual(row,{'state':'submitting','task_id':None,
                                  'receipt':{'node_id':77,'generation_input_ref':original_ref,
                                  'submission_diagnostic':{'original_code':'UPSTREAM_ERROR','excerpt':True,
                                                           'reason':'Owned receipt arrives after lease loss'}}})
            self.assertTrue(provider.unresolved_for_conversation(cur,late['conversation_id']))
        from shared.generation_inputs import restore
        body=restore(original_ref,late['id'],key,'video','forest-shot','standard')
        self.assertEqual(body['model'],'paiwo-v7')
        self.assertIsNone(body['prompt'])
        self.assertIsNone(body['params'])
        provider.remember_partial(late,key,{'node_id':77,'token':'private'})
        with db.tx() as cur:
            cur.execute('SELECT state,task_id,receipt FROM provider_attempts WHERE job_id=%s AND request_key=%s',(late['id'],key))
            replay=cur.fetchone();replay['receipt']=db.decode(replay['receipt'])
            self.assertEqual(replay,row)
        from shared.errors import OperationError
        with self.assertRaises(OperationError) as conflict:provider.remember_partial(late,key,{'node_id':88})
        self.assertEqual(conflict.exception.failure.code,'provider_receipt_conflict')
        # Transport exceptions preserve the original ledger and never expose
        # subprocess argv/output or authorize a second paid submission.
        for phase in ('submit','wait'):
            owned,_=self.fixture(state=None,running=True);calls=[]
            key=provider.request_key(owned['id'],'video','city-shot','standard')
            if phase=='wait':
                with db.tx() as cur:
                    cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,task_id,project_id) VALUES(%s,%s,'video','city-shot',%s,'accepted','original-task','original-project')",
                                (owned['id'],key,owned['conversation_id']))
            error=subprocess.TimeoutExpired(['updream','--prompt','PRIVATE_PROMPT'],7,output=b'PRIVATE_OUTPUT')
            def raises(command):calls.append(command);raise error
            with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':owned['id'],'XIAOBAI_MEDIA_JOB_LEASE':owned['lease']}), \
                    visible_assert_logs(self) as logged:
                with self.assertRaises(subprocess.TimeoutExpired) as caught:self.submit('city-shot',raises)
                self.assertIs(caught.exception,error)
                if phase=='submit':self.assertEqual(self.submit('city-shot',raises)['error']['code'],'SUBMISSION_UNKNOWN')
            self.assertEqual(len(calls),1)
            events=[json.loads(row.getMessage()) for row in logged.records]
            end=next(row for row in events if row['event']=='provider.'+phase+'.end')
            self.assertEqual((end['request_key'],end['timeout_seconds']),(key,7))
            self.assertTrue(end['frames']);self.assertNotIn('PRIVATE',json.dumps(events))
            if phase=='wait':self.assertEqual(end['provider_project_id'],'original-project')
            if phase=='wait':
                def late_completion(command):
                    with db.tx() as cur:cur.execute('UPDATE media_jobs SET lease=%s WHERE id=%s',(db.ident(),owned['id']))
                    self.evidence.lease_fault_jobs.add(owned['id'])
                    return {'ok':True,'data':{'status':'completed','task_id':'original-task'}}
                with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':owned['id'],'XIAOBAI_MEDIA_JOB_LEASE':owned['lease']}), \
                        visible_assert_logs(self) as completion:
                    with self.assertRaises(db.LeaseLost):self.submit('city-shot',late_completion)
                events=[json.loads(row.getMessage()) for row in completion.records]
                observed=next(row for row in events if row['event']=='provider.wait.end')
                failed=next(row for row in events if row['event']=='provider.receipt.failed')
                for row in (observed,failed):
                    self.assertEqual((row['provider_project_id'],row['provider_job_id'],row['request_key']),
                                     ('original-project','original-task',key))
            with db.tx() as cur:
                cur.execute('SELECT state,task_id FROM provider_attempts WHERE job_id=%s AND request_key=%s',(owned['id'],key))
                self.assertEqual(cur.fetchone(),{'state':'accepted' if phase=='wait' else 'submitting',
                                                'task_id':'original-task' if phase=='wait' else None})
        # A terminal upstream failure keeps its original reason/code even when
        # the durable/public classification is the generic TASK_FAILED.
        owned,_=self.fixture(state=None,running=True);calls=[]
        def terminal_error(command):
            calls.append(command)
            if 'generate' in command:return {'ok':True,'data':{'task_id':'terminal-task'}}
            return {'ok':False,'error':{'code':'UPSTREAM_ERROR','data':{'task':{
                'status':'failed','error':{'detail':'upstream decoder unavailable secret="PRIVATE VALUE"'}}}}}
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':owned['id'],'XIAOBAI_MEDIA_JOB_LEASE':owned['lease']}), \
                visible_assert_logs(self) as logged:
            self.assertEqual(self.submit('harbor-take',terminal_error)['error']['code'],'TASK_FAILED')
            self.assertEqual(self.submit('harbor-take',terminal_error)['error']['code'],'TASK_FAILED')
        self.assertEqual(len(calls),2)
        end=next(json.loads(row.getMessage()) for row in logged.records if json.loads(row.getMessage())['event']=='provider.wait.end')
        self.assertEqual(end['upstream_error_code'],'UPSTREAM_ERROR')
        self.assertIn('upstream decoder unavailable',end['reason']);self.assertNotIn('PRIVATE',end['reason'])

        self.evidence.finish({'provider.submit_and_wait':8,'provider.remember':1,'provider.remember_partial':2}, 3)

    def test_independent_connections_cannot_exceed_submission_rate(self):
        job,_=self.fixture(state=None,running=True);barrier=Barrier(2);lock=Lock();calls=[]
        def reject(cmd):
            with lock:calls.append(cmd)
            return {'ok':False,'error':{'code':'INVALID_ARGUMENT','message':'Owned invalid argument fixture'}}
        def submit(item):barrier.wait(timeout=10);return self.submit(item,reject)['error']['code']
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease'],'XIAOBAI_PROVIDER_REQUESTS_PER_MINUTE':'1'}):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures=[pool.submit(copy_context().run,submit,item) for item in ('forest-shot','city-shot')]
                results=[future.result(timeout=20) for future in futures]
        self.assertCountEqual(results,['INVALID_ARGUMENT','PROVIDER_CAPACITY']);self.assertEqual(len(calls),1)
        with db.tx() as cur:
            cur.execute('SELECT COUNT(*) AS n FROM provider_attempts WHERE job_id=%s',(job['id'],));self.assertEqual(cur.fetchone()['n'],1)

        self.evidence.finish({'provider.submit_and_wait':2}, 1)

    def test_index_migration_is_lossless_repeatable_and_rejects_drift(self):
        job,key=self.fixture(state='unknown')
        with db.tx() as cur:
            cur.executemany("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state) VALUES(%s,%s,'video','old',%s,'completed')",
                            [(job['id'],str(i),job['conversation_id']) for i in range(2000)])
            cur.execute('SELECT COUNT(*) AS n,SUM(is_deleted) AS archived FROM provider_attempts');before=cur.fetchone()
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:cur.execute('ALTER TABLE provider_attempts DROP INDEX ix_provider_conversation_state')
            migrate_provider_deletion_guard.apply();migrate_provider_deletion_guard.apply()
            with db.tx() as cur:
                cur.execute('SELECT COUNT(*) AS n,SUM(is_deleted) AS archived FROM provider_attempts');self.assertEqual(cur.fetchone(),before)
                cur.execute("EXPLAIN SELECT pk_id FROM provider_attempts FORCE INDEX (ix_provider_conversation_state) WHERE conversation_id=%s AND state IN ('submitting','accepted','unknown') LIMIT 1",(job['conversation_id'],))
                plan=cur.fetchone();self.assertEqual(plan['key'],'ix_provider_conversation_state');self.assertIn('Using index',plan['Extra'])
                self.assertTrue(provider.unresolved_for_conversation(cur,job['conversation_id']))
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('ALTER TABLE provider_attempts DROP INDEX ix_provider_conversation_state, ADD KEY ix_provider_conversation_state (state,conversation_id)')
            with self.assertRaisesRegex(RuntimeError,'index drift'):migrate_provider_deletion_guard.apply()

        self.evidence.finish({'migration.apply':3}, 0, expected_jobs=0)

    def test_delete_enqueue_rolls_back_with_parent(self):
        job,_=self.fixture(state='failed')
        with self.assertRaisesRegex(RuntimeError,'abort'):
            with db.tx() as cur:
                cur.execute("UPDATE conversations SET is_deleted=1,deletion_state='deleting' WHERE id=%s",(job['conversation_id'],))
                conversation_deletion.enqueue(cur,job['conversation_id'])
                raise RuntimeError('abort')
        with db.tx() as cur:
            cur.execute('SELECT is_deleted FROM conversations WHERE id=%s',(job['conversation_id'],));self.assertEqual(cur.fetchone()['is_deleted'],0)
            cur.execute('SELECT id FROM conversation_deletion_jobs WHERE conversation_id=%s',(job['conversation_id'],));self.assertIsNone(cur.fetchone())

        self.evidence.finish({'cleanup.enqueue':1}, 0, expected_jobs=0)


if __name__=='__main__':unittest.main(verbosity=2)

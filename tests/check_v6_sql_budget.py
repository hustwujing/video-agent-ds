"""Disposable MySQL SQL budgets, plans, contention and equal-load baseline evidence.

Creates only xiaobai_claim_check_* databases. No model/provider network calls.
Historical row count is a plan fixture, never a concurrent-user claim.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
from threading import Barrier, local
from time import monotonic
import types
import unittest
from unittest.mock import patch

import check_provider_deletion as fixtures
from shared import agent_settings, db, discovery_models as models, provider, storyboards
from shared.errors import OperationError
from shared.generation_control import WaveControl

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT/'.data/source-migration/v6-sql-review.json'
REF = {'sha256':'1'*64,'size':20}
BASELINE_COMMIT = 'bd695421b99bf0a7a7a867eb21701185976fca56'
RESULTS = {}


@contextmanager
def measured():
    statements=[]
    original=db.tx
    @contextmanager
    def transaction():
        with original() as cur:
            execute=cur.execute
            def observed(sql,params=None):
                started=monotonic()
                try:return execute(sql,params)
                finally:statements.append((sql,params,round((monotonic()-started)*1000,3)))
            with patch.object(cur,'execute',observed):yield cur
    with patch.object(db,'tx',transaction):yield statements


def tables(plan):
    if isinstance(plan,dict):
        if 'table_name' in plan:yield plan
        for value in plan.values():yield from tables(value)
    elif isinstance(plan,list):
        for value in plan:yield from tables(value)


class SqlBudget(unittest.TestCase):
    setUp=fixtures.ProviderDeletion.setUp
    close_database=fixtures.ProviderDeletion.close_database
    fixture=fixtures.ProviderDeletion.fixture

    def tearDown(self):
        EVIDENCE.parent.mkdir(parents=True,exist_ok=True)
        EVIDENCE.write_text(json.dumps(RESULTS,ensure_ascii=False,indent=2,default=str)+'\n')

    def job(self,kind='reference_analyze'):
        job,_=self.fixture(state='completed',running=True)
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET kind=%s,started_at=NOW(6) WHERE id=%s',(kind,job['id']))
            if kind == 'reference_analyze':
                model = agent_settings.read_policy(cur, 'video_analysis')['default_model']
                scope = {'action':'create','model_call_limit':4,'effective_settings':{'model':model},
                         'prepared':{'metadata':{'status':'prepared'},'files':{'runs/_inputs/owned.mp4':REF}},
                         'slots':{}}
                cur.execute("UPDATE media_jobs SET payload=%s WHERE id=%s",(db.encode({'_analysis':scope}),job['id']))
                job['analysis_input'] = {'model':model,'analysis_step':0,'max_tokens':4096}
        return job

    def scope(self):
        job=self.job()
        with db.tx() as cur:
            cur.execute("UPDATE turns SET status='running' WHERE id=%s",(job['turn_id'],))
            cur.execute('UPDATE conversations SET lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR,director_turn_id=%s WHERE id=%s',
                        (job['lease'],job['turn_id'],job['conversation_id']))
        return job['conversation_id'],job['turn_id'],job['lease']

    def reserve_story(self,scope,brief='bounded'):
        args={'action':'create','brief':brief}
        prepared=storyboards.prepare(*scope,args)
        return storyboards.reserve(*scope,args,prepared,REF,20000)

    def seed_history(self,count=10000):
        cid,job,task=db.ident(),db.ident(),db.ident()
        for offset in range(0,count,500):
            rows=range(offset,min(offset+500,count))
            with db.tx() as cur:
                cur.executemany("INSERT INTO storyboard_tasks(task_id,conversation_id,status) VALUES(%s,%s,'completed')",
                    [(f'{i:032x}',cid) for i in rows])
                cur.executemany("INSERT INTO storyboard_operations(task_id,revision,conversation_id,input_id,lease_token,call_key,action,state,input_ref) "
                    "VALUES(%s,%s,%s,%s,%s,%s,'create','completed','{}')",
                    [(task,i+1,cid,f'{i:032x}',cid,f'{i:064x}') for i in rows])
                cur.executemany("INSERT INTO discovery_model_attempts(conversation_id,job_id,call_key,request_key,kind,state,output_budget,ctime) "
                    "VALUES(%s,%s,%s,%s,'responses','completed',200,NOW(6)-INTERVAL 1 DAY)",
                    [(cid,job,f'{i:064x}',f'{i:032x}') for i in rows])
                cur.executemany("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,state) VALUES(%s,%s,'image','history','failed')",
                    [(job,f'history-{i:08d}') for i in rows])
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            for table in ('storyboard_tasks','storyboard_operations','discovery_model_attempts','provider_attempts'):
                cur.execute('ANALYZE TABLE '+table)

    def plans(self,statements):
        plans=[];seen=set()
        for sql,params,_ in statements:
            if sql in seen or not sql.startswith(('SELECT','UPDATE')):continue
            seen.add(sql)
            with db.tx() as cur:
                cur.execute('EXPLAIN FORMAT=JSON '+sql,params)
                plan=json.loads(next(iter(cur.fetchone().values())))
                summary=[{key:row.get(key) for key in ('table_name','access_type','key','used_key_parts','rows_examined_per_scan','using_filesort')}
                         for row in tables(plan)]
                for row in summary:
                    if not row['table_name'].startswith('<') and row['table_name'] != 'bounded':
                        self.assertNotEqual(row['access_type'],'ALL',(sql,plan))
                actual=None
                if sql.startswith('SELECT'):
                    cur.execute('EXPLAIN ANALYZE '+sql,params)
                    actual='\n'.join(str(next(iter(row.values()))) for row in cur.fetchall())
                plans.append({'sql':sql,'tables':summary,'actual':actual,'plan':plan})
        return plans

    def test_query_budgets_and_explain_with_unrelated_history(self):
        self.seed_history()
        scope=self.scope();args={'action':'create','brief':'plan evidence'}
        with db.tx() as cur:
            cur.executemany("INSERT INTO storyboard_tasks(task_id,conversation_id,status) VALUES(%s,%s,'completed')",
                            [(db.ident(),scope[0]) for _ in range(7)])
        groups={}
        with measured() as statements:prepared=storyboards.prepare(*scope,args)
        groups['storyboard.prepare']=statements;self.assertEqual(len(statements),7)
        with measured() as statements:operation=storyboards.reserve(*scope,args,prepared,REF,20000)
        groups['storyboard.reserve']=statements;self.assertEqual(len(statements),14)
        request=db.ident()
        with measured() as statements:storyboards.started(operation,request)
        groups['storyboard.started']=statements;self.assertEqual(len(statements),3)
        with measured() as statements:storyboards.response_receipt(operation,request,REF)
        groups['storyboard.response_receipt']=statements;self.assertEqual(len(statements),2)
        with measured() as statements:storyboards.publish(operation,{'status':'completed','artifact_version':1},REF)
        groups['storyboard.publish']=statements;self.assertEqual(len(statements),8)
        job=self.job()
        with db.tx() as cur:
            cur.executemany("INSERT INTO discovery_model_attempts(conversation_id,job_id,call_key,request_key,kind,state,output_budget,response) "
                            "VALUES(%s,%s,%s,%s,'reference_analysis','completed',4096,'{}')",
                            [(job['conversation_id'],job['id'],db.fingerprint(index),db.ident()) for index in range(3)])
            cur.executemany("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,state) VALUES(%s,%s,'image',%s,'accepted')",
                            [(job['id'],f'accepted-{i:03d}',f'image-{i//3}') for i in range(299)])
        with measured() as statements:
            self.assertEqual(provider.pending_attempts(job),{'accepted':299})
        groups['generation.pending_attempts']=statements
        self.assertEqual(len(statements),2)
        with measured() as statements:token,_=models.reserve(job,'reference_analysis',job['analysis_input'])
        groups['discovery.reserve']=statements;self.assertEqual(len(statements),12)
        with measured() as statements:models.receipt(job['id'],token,result={'ok':True})
        groups['discovery.receipt']=statements;self.assertEqual(len(statements),2)
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease']}):
            with measured() as statements:
                provider.poll_accepted_siblings('other-image','image',self.fail)
            groups['generation.committed']=statements;self.assertEqual(len(statements),2)
            control=WaveControl()
            with measured() as statements:control.observe()
            groups['generation.observe']=statements;self.assertEqual(len(statements),1)
            with measured() as statements:control.stop_new()
            groups['generation.stop_new']=statements;self.assertEqual(len(statements),2)
            self.assertEqual(sum(map(len,control.original.values())),300)
            with measured() as statements:
                for _ in range(100):control.observe()
            self.assertEqual(len(statements),0)
        with db.tx() as cur:
            cur.execute('SELECT VERSION() AS version,@@transaction_isolation AS isolation')
            metadata=cur.fetchone()
        RESULTS['plans']={'history_rows_per_table':10000,**metadata,
                         'business_statements':{name:len(rows) for name,rows in groups.items()},
                         'plans':self.plans([r for rows in groups.values() for r in rows])}

    def test_committed_take_drains_only_accepted_tiers_under_current_lease(self):
        job,_ = self.fixture(state=None,running=True)
        def poll(command):
            self.assertEqual(command, ['updream','task','get','fallback_1'])
            calls.append(command[-1])
            return {'ok':True,'data':{'task_id':'fallback_1','status':'succeeded'}}
        for kind in ('image','video'):
            calls = []
            with db.tx() as cur:
                for tier,status in (('primary','completed'),('fallback_1','accepted'),('fallback_2','failed')):
                    cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,task_id,state) "
                                "VALUES(%s,%s,%s,'original',%s,%s)",
                                (job['id'],provider.request_key(job['id'],kind,'original',tier),kind,tier,status))
            with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease']}):
                provider.poll_accepted_siblings('original',kind,poll)
                provider.poll_accepted_siblings('original',kind,poll)
                self.assertEqual(calls,['fallback_1'])
                os.environ['XIAOBAI_MEDIA_JOB_LEASE'] = db.ident()
                with self.assertRaises(db.LeaseLost):
                    provider.poll_accepted_siblings('original',kind,self.fail)

    def test_create_rechecks_removed_model_before_reserving(self):
        scope = self.scope()
        args = {'action':'create','brief':'fresh policy'}
        with patch.dict(os.environ, {'XIAOBAI_STORYBOARD_MODEL':'hy4-flash',
                                     'XIAOBAI_STORYBOARD_ALLOWED_MODELS':'hy4-flash,new-model'}):
            prepared = storyboards.prepare(*scope,args)
        with patch.dict(os.environ, {'XIAOBAI_STORYBOARD_MODEL':'new-model',
                                     'XIAOBAI_STORYBOARD_ALLOWED_MODELS':'new-model'}):
            with self.assertRaises(OperationError) as removed:
                storyboards.reserve(*scope,args,prepared,REF,20000)
        self.assertEqual(removed.exception.failure.code,'storyboard_model_removed')
        with db.tx() as cur:
            cur.execute('SELECT task_id FROM storyboard_tasks WHERE conversation_id=%s LIMIT 1',(scope[0],))
            self.assertIsNone(cur.fetchone())

    def test_rollback_and_checkpoint_cross_connection_conflict(self):
        scope=self.scope();args={'action':'create','brief':'rollback'}
        prepared=storyboards.prepare(*scope,args)
        with patch.object(db,'event',side_effect=RuntimeError('injected before commit')):
            with self.assertRaisesRegex(RuntimeError,'injected'):
                storyboards.reserve(*scope,args,prepared,REF,20000)
        with db.tx() as cur:
            cur.execute('SELECT task_id FROM storyboard_tasks WHERE conversation_id=%s LIMIT 1',(scope[0],))
            self.assertIsNone(cur.fetchone())
            cur.execute('SELECT id FROM storyboard_operations WHERE conversation_id=%s LIMIT 1',(scope[0],))
            self.assertIsNone(cur.fetchone())
        operation=self.reserve_story(scope);request=db.ident();storyboards.started(operation,request)
        barrier=Barrier(8)
        def checkpoint(index):
            barrier.wait(timeout=10)
            try:storyboards.response_receipt(operation,request,{**REF,'size':20+index});return index
            except OperationError as error:
                self.assertEqual(error.failure.code,'storyboard_response_conflict');return None
        with ThreadPoolExecutor(max_workers=8) as pool:winners=list(pool.map(checkpoint,range(8)))
        self.assertEqual(sum(value is not None for value in winners),1)
        job=self.job()
        original=db.tx
        @contextmanager
        def rollback_transaction():
            with original() as cur:
                yield cur
                raise RuntimeError('injected after model intent')
        with patch.object(db,'tx',rollback_transaction),self.assertRaisesRegex(RuntimeError,'injected'):
            models.reserve(job,'reference_analysis',job['analysis_input'])
        with db.tx() as cur:
            cur.execute('SELECT id FROM discovery_model_attempts WHERE job_id=%s LIMIT 1',(job['id'],))
            self.assertIsNone(cur.fetchone())
        RESULTS['rollback_and_checkpoint']={'storyboard_full_rollback':True,'model_intent_rollback':True,
                                            'competing_connections':8,'immutable_response_winners':1}

    def test_old_transaction_reads_committed_receipt_and_global_capacity(self):
        job=self.job();operation=self.reserve_story(self.scope());request=db.ident();storyboards.started(operation,request)
        with db.connect() as older,older.cursor() as cur:
            cur.execute('SELECT @@transaction_isolation AS isolation')
            self.assertEqual(cur.fetchone()['isolation'],'READ-COMMITTED')
            cur.execute('SELECT response_ref FROM storyboard_operations WHERE task_id=%s AND revision=1',(operation['task_id'],))
            self.assertIsNone(cur.fetchone()['response_ref'])
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(storyboards.response_receipt,operation,request,REF).result(timeout=10)
            cur.execute('SELECT response_ref FROM storyboard_operations WHERE task_id=%s AND revision=1',(operation['task_id'],))
            self.assertEqual(db.decode(cur.fetchone()['response_ref']),REF)
            older.rollback()
        jobs=[job,*[self.job() for _ in range(7)]];barrier=Barrier(8);owned=local()
        @contextmanager
        def existing_transaction():
            with owned.connection.cursor() as cur:
                try:
                    yield cur
                    owned.connection.commit()
                except BaseException:
                    owned.connection.rollback();raise
        with patch.dict(os.environ,{'XIAOBAI_DISCOVERY_MODEL_INFLIGHT_LIMIT':'1'}),patch.object(db,'tx',existing_transaction):
            def compete(job):
                with db.connect() as connection,connection.cursor() as cur:
                    owned.connection=connection
                    cur.execute("SELECT id FROM discovery_model_attempts WHERE state='started' LIMIT 1")
                    self.assertIsNone(cur.fetchone())
                    # All transactions read an empty model pool before competing for the mutex.
                    barrier.wait(timeout=10)
                    try:return models.reserve(job,'reference_analysis',job['analysis_input'])[0]
                    except OperationError as error:
                        self.assertEqual(error.failure.code,'discovery_model_busy');return None
            with ThreadPoolExecutor(max_workers=8) as pool:tokens=list(pool.map(compete,jobs))
        self.assertEqual(sum(token is not None for token in tokens),1)
        RESULTS['visibility_and_capacity']={'isolation':'READ-COMMITTED','old_transaction_sees_new_checkpoint':True,
                                           'all_transactions_read_empty_pool_before_competing':True,
                                           'competing_connections':8,'capacity':1,'accepted':1}

    def test_same_load_baseline_pressure(self):
        baseline_source=subprocess.check_output(['git','show',BASELINE_COMMIT+':shared/discovery_models.py'],cwd=ROOT,text=True)
        baseline=types.ModuleType('shared.v6_review_baseline');baseline.__package__='shared'
        exec(compile(baseline_source,'baseline/discovery_models.py','exec'),baseline.__dict__)
        self.seed_history()
        jobs=[self.job('image_search') for _ in range(512)]
        rounds=[]
        # Identical jobs/config/history/request bodies, with owned benchmark receipts reset between runs.
        with patch.dict(os.environ,{'XIAOBAI_DISCOVERY_MODEL_INFLIGHT_LIMIT':'16',
                                   'XIAOBAI_DISCOVERY_MODEL_REQUESTS_PER_MINUTE':'1000'}):
            for workers in (8,16):
                for label,module in (('baseline',baseline),('candidate',models),('candidate',models),('baseline',baseline)):
                    with db.tx() as cur:
                        cur.execute('DELETE FROM discovery_model_attempts WHERE job_id IN ('+','.join(['%s']*len(jobs))+')',
                                    [job['id'] for job in jobs])
                    def one(job):
                        start=monotonic();token,_=module.reserve(job,'responses',{'max_tokens':200})
                        module.receipt(job['id'],token,result={'ok':True})
                        return (monotonic()-start)*1000
                    start=monotonic()
                    with ThreadPoolExecutor(max_workers=workers) as pool:latencies=list(pool.map(one,jobs))
                    elapsed=monotonic()-start;ordered=sorted(latencies)
                    rounds.append({'version':label,'connections':workers,'operations':len(jobs),
                                   'seconds':round(elapsed,3),'ops_per_second':round(len(jobs)/elapsed,2),
                                   'p50_ms':round(statistics.median(ordered),2),'p95_ms':round(ordered[int(len(ordered)*.95)-1],2),
                                   'max_ms':round(max(ordered),2),'errors':0})
        RESULTS['same_load']={'baseline_commit':BASELINE_COMMIT,
            'baseline_sha256':hashlib.sha256(baseline_source.encode()).hexdigest(),'round_order':'ABBA',
            'inflight_limit':16,'rate_per_minute':1000,'history_rows_per_table':10000,'rounds':rounds,
            'limitations':'SQL-only 512 requests per round at 8/16 threads, no cloud/provider/100k-user arrival simulation'}


if __name__=='__main__':unittest.main(verbosity=2)

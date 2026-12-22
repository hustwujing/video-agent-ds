"""Disposable MySQL SQL budgets, plans, contention and equal-load baseline evidence.

Creates only xiaobai_claim_check_* databases. No model/provider network calls.
Historical row count is a plan fixture, never a concurrent-user claim.
"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
from threading import Barrier, local
from time import monotonic
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'edit-worker')]

import check_direct_batch as batch_fixtures
import check_provider_deletion as fixtures
import direct_dispatch
from direct_generation import advance
from shared import agent_settings, db, discovery_models as models, provider, storyboards
from shared.errors import Failure, OperationError
from shared.external_reconciliation import expire_discovery
from shared import direct_chain, direct_execution as host, direct_snapshot, generation_progress
from shared.direct_media import Result
from shared.media_reconciliation import direct_reader
from shared.media_routes import AcceptedRequest, RouteAccess, RouteRegistry
from test_direct_media_adapters import adapter, intents, fake, URL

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
            if sql in seen or not sql.startswith(('SELECT','(SELECT','UPDATE')):continue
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
                if sql.startswith(('SELECT','(SELECT')):
                    cur.execute('EXPLAIN ANALYZE '+sql,params)
                    actual='\n'.join(str(next(iter(row.values()))) for row in cur.fetchall())
                plans.append({'sql':sql,'tables':summary,'actual':actual,'plan':plan})
        return plans

    def install_direct(self):
        with db.connect(autocommit=True) as connection, connection.cursor() as cur:
            for file in fixtures.DIRECT_SCHEMA:
                for statement in (ROOT / file).read_text().split(';'):
                    if statement.strip():
                        cur.execute(statement)

    def bind_direct(self, name, count):
        route = adapter(name).route
        template = batch_fixtures.plans()[0]
        intent = next(i for i in intents(name) if not i.reference_png)
        plans = [replace(template, target=f's{i:03d}', route=route, intent=intent) for i in range(count)]
        fixture = batch_fixtures.BatchSqlChecks()
        # All operations use this case's own database, never the batch suite's.
        with patch.object(batch_fixtures, 'tx', db.tx):
            fixture.bind(plans)
        e = fixture.a
        job = dict(id=e.job_id, conversation_id=e.conversation_id, owner_id=e.owner_id, lease=e.lease)
        args = dict(_direct_snapshot=direct_snapshot.encode(plans), _direct_order=e.order_key,
                    shot_ids=list(fixture.batch.targets))
        return fixture, job, args

    def receipt_budget(self, groups, name, job, token, **values):
        with measured() as statements:
            models.receipt(job['id'], token, **values)
        groups['discovery.' + name] = statements
        self.assertEqual(len(statements), 1)
        self.assertIn("state IN ('started','unknown')", statements[0][0])
        for sql, params, _ in statements:
            self.assertIn('WHERE job_id=%s AND request_key=%s', sql)
            self.assertEqual(params[-2:], (job['id'], token))
        self.assertIn('FORCE INDEX(uk_discovery_request)', sql)
        self.assertEqual("state='expired_unknown' AND response IS NULL" in sql, 'failure' not in values)

    def original_attempt(self, job, token):
        with db.tx() as cur:
            cur.execute("SELECT state,response,error,is_deleted FROM discovery_model_attempts "
                        "WHERE job_id=%s AND request_key=%s", (job['id'], token))
            return cur.fetchone()

    def check_expired_receipts(self, groups, job, token):
        failure = Failure('owned_timeout','等待超时','execution',side_effect_state='unknown')
        self.receipt_budget(groups, 'receipt_unknown', job, token, failure=failure)
        with db.tx() as cur:
            cur.execute("UPDATE discovery_model_attempts SET is_deleted=1,unconfirmed_until=NOW(6)-INTERVAL 1 SECOND "
                        "WHERE job_id=%s AND request_key=%s AND state='unknown'", (job['id'], token))
            self.assertEqual(cur.rowcount, 1)
        self.assertTrue(expire_discovery())
        expired = self.original_attempt(job, token)
        self.assertEqual((expired['state'], expired['response'], expired['is_deleted']), ('expired_unknown', None, 1))
        self.assertEqual(db.decode(expired['error'])['code'], failure.code)
        self.assertTrue(db.decode(expired['error'])['occupancy_expiry']['local_occupancy_released'])
        self.receipt_budget(groups, 'receipt_expired', job, token, result={'late':1})
        self.receipt_budget(groups, 'receipt_expired_duplicate', job, token, result={'late':2})
        self.receipt_budget(groups, 'receipt_expired_error', job, token, failure=failure)
        current = self.original_attempt(job, token)
        self.assertEqual(db.decode(current['response']), {'late':1})
        self.assertEqual(current, {**expired, 'response':current['response']})
        with self.assertRaises(OperationError) as blocked:
            models.reserve(job,'reference_analysis',job['analysis_input'])
        self.assertEqual(blocked.exception.failure.code, 'discovery_model_unknown')

    def check_locked_projection(self, statement, original):
        sql, params, _ = statement
        self.assertEqual(params, (original['id'], original['lease'], original['conversation_id']))
        self.assertTrue(sql.endswith('FOR UPDATE'))
        for kind in ('reference_analyze', 'image_search', 'video_read'):
            job = original if kind == 'reference_analyze' else self.job(kind)
            with db.tx() as cur:
                cur.execute(sql, (job['id'], job['lease'], job['conversation_id']))
                row = cur.fetchone()
                self.assertEqual(set(row), {'kind','status','cancel_requested','payload'})
                self.assertEqual(row['kind'], kind)
                if kind == 'reference_analyze':
                    self.assertIn('_analysis', db.decode(row['payload']))
                else:
                    self.assertIsNone(row['payload'])
                cur.execute(sql, (job['id'], job['lease'], db.ident()))
                self.assertIsNone(cur.fetchone())
                cur.execute(sql, (job['id'], db.ident(), job['conversation_id']))
                self.assertIsNone(cur.fetchone())

    def test_query_budgets_and_explain_with_unrelated_history(self):
        self.install_direct()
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
            # Historical ceiling, 300 rows for 100 targets. Two old siblings
            # of the completed video must not make that target pending again.
            cur.executemany("INSERT INTO provider_attempts(job_id,conversation_id,request_key,media_kind,item_id,state) "
                            "VALUES(%s,%s,%s,%s,%s,'accepted')",
                            [(job['id'],job['conversation_id'],f'accepted-{i:03d}',
                              'image' if i < 297 else 'video', f'image-{i//3}' if i < 297 else 'historical-shot')
                             for i in range(299)])
        with measured() as statements, db.tx() as cur:
            self.assertEqual(generation_progress.counts(cur,job['id']), {
                'image':dict(completed=0,pending=99,failed=0,reasons=[]),
                'video':dict(completed=1,pending=0,failed=0,reasons=[])})
        groups['generation.progress']=statements
        self.assertEqual(len(statements),1)
        with measured() as statements, db.tx() as cur:
            self.assertTrue(provider.unresolved_for_conversation(cur,job['conversation_id']))
        groups['generation.deletion_guard']=statements
        self.assertEqual(len(statements),1)
        with measured() as statements:token,_=models.reserve(job,'reference_analysis',job['analysis_input'])
        cold = groups['discovery.reserve_first'] = statements
        self.assertEqual(len(cold),13)
        self.assertEqual([i for i,(sql,_,_) in enumerate(cold) if 'GET_LOCK(' in sql],[7])
        self.assertTrue(cold[6][0].startswith('SELECT is_deleted FROM media_admission'))
        self.assertTrue(cold[8][0].startswith('INSERT INTO media_admission'))
        self.check_locked_projection(cold[2], job)
        self.receipt_budget(groups, 'receipt', job, token, result={'ok':True})
        self.receipt_budget(groups, 'receipt_duplicate', job, token, result={'ok':False})
        with measured() as statements:
            self.assertEqual(models.reserve(job,'reference_analysis',job['analysis_input']),(None,{'ok':True}))
        groups['discovery.replay']=statements;self.assertEqual(len(statements),4)
        # A second job shares the same resource row. Neither a named lock nor
        # another insert may be charged to the ordinary reservation path.
        warm_job = self.job()
        with measured() as statements:
            warm_token,_ = models.reserve(warm_job,'reference_analysis',warm_job['analysis_input'])
        groups['discovery.reserve']=statements
        self.assertEqual(len(statements),11)
        self.assertEqual([sql for sql,_,_ in statements],[sql for sql,_,_ in cold[:7]+cold[9:]])
        self.assertTrue(warm_token)
        self.check_expired_receipts(groups, warm_job, warm_token)
        fixture, running, args = self.bind_direct('openai-image', 100)
        for cancelling in (False, True):
            if cancelling:
                with db.tx() as cur:
                    cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s',(running['id'],))
            with measured() as statements:
                self.assertEqual(direct_dispatch._select(running,args,fixture.batch), fixture.a.target)
            groups['generation.select_cancelled' if cancelling else 'generation.select']=statements
            self.assertEqual(len(statements),3)
        with db.tx() as cur:
            items=direct_dispatch._rows(cur,running,args)
        with measured() as statements:
            cursor=''
            for target in fixture.batch.targets:
                cursor=direct_chain.select(args['_direct_snapshot']['plans'],items,cursor,cancelled=True)
                self.assertEqual(cursor,target)
        self.assertEqual(len(statements),0)
        with db.tx() as cur:
            cur.execute('SELECT VERSION() AS version,@@transaction_isolation AS isolation')
            metadata=cur.fetchone()
        plans = self.plans([r for rows in groups.values() for r in rows])
        RESULTS['plans']={'history_rows_per_table':10000,**metadata,
                         'business_statements':{name:len(rows) for name,rows in groups.items()},
                         'plans':plans}
        by_sql = {plan['sql']:plan['tables'] for plan in plans}
        self.assertEqual(by_sql[cold[2][0]][0]['key'], 'uk_media_id')
        for sql, _, _ in groups['discovery.receipt_expired']:
            row = by_sql[sql][0]
            self.assertEqual(row['table_name'], 'discovery_model_attempts')
            self.assertEqual(row['key'], 'uk_discovery_request')
            self.assertEqual(row['used_key_parts'], ['job_id','request_key'])

    def test_committed_take_drains_only_accepted_tiers_under_current_lease(self):
        """The current contract binds one request per target, never a fallback tier."""
        self.install_direct()
        for name in ('ark-video', 'openai-image'):
            with self.subTest(name=name):
                fixture, job, args = self.bind_direct(name, 3)
                batch = fixture.batch
                route = fixture.a.route
                tasks = [batch.execution(t, **fixture.identifiers) for t in batch.targets]
                done, middle, failed = tasks
                video = name == 'ark-video'
                quantity = batch.items[0].quantity
                with db.tx() as cur:
                    for e in tasks:
                        self.assertTrue(batch_fixtures.prepare(cur, e).fresh)
                        if video:
                            original = AcceptedRequest(route, e.request, 'task-' + e.target)
                            host.observe(cur, e, Result('accepted', accepted=original))
                        else:
                            original = None
                        if e == done:
                            host.observe(cur, e, Result('succeeded',accepted=original),result_ref='delivered')
                            delivery = host.Delivery('delivered','a'*64,quantity)
                            self.assertTrue(host.settle(cur,e,evidence='fixture.done',deliver=delivery).posted)
                        elif e == failed:
                            host.observe(cur, e, Result('failed',accepted=original) if video else Result('rejected'))
                            self.assertTrue(host.settle(cur,e,evidence='fixture.failed').posted)
                        elif not video:
                            host.observe(cur, e, Result('unknown'))

                # The real dispatcher must skip both terminal items. Synchronous images
                # cannot be polled. An unknown image receipt must never trigger a POST.
                registry = RouteRegistry(adapters=(route.adapter,),routes=(route,),limit=1,
                                         reconcilers=(direct_reader(route),),
                                         access=(RouteAccess(route,'probe',True,True,True),))
                task_id = 'task-' + middle.target
                transport = fake(dict(id=task_id,status='succeeded',duration=quantity,content=dict(video_url=URL)))
                def resume(e):
                    return asyncio.run(advance(e,fixture.plans[1],authority=self.fail,registry=registry,
                        transport=transport,store=None,root=EVIDENCE.parent,deadline=monotonic()+10,
                        allowed_hosts=(),finalize=self.fail,transaction=db.tx,recovery_only=True))

                with self.assertRaises(db.LeaseLost):
                    resume(replace(middle, lease=db.ident()))
                transport.send.assert_not_awaited()
                self.assertEqual(direct_dispatch._select(job,args,batch), middle.target)
                EVIDENCE.parent.mkdir(parents=True,exist_ok=True)
                with patch('shared.direct_archive.async_archive_result',return_value='receipt') as archive:
                    step = resume(middle)
                    if video:
                        self.assertEqual((step.attempt.state, step.attempt.result_ref), ('completed','receipt'))
                        archive.assert_awaited_once()
                        with db.tx() as cur:
                            delivery = host.Delivery('receipt','b'*64,quantity)
                            self.assertTrue(host.settle(cur,middle,evidence='fixture.query',deliver=delivery).posted)
                        self.assertFalse(resume(middle).receipt.posted)
                        request = transport.send.await_args.args[1]
                        self.assertEqual((request.method,request.path),('GET','/contents/generations/tasks/'+task_id))
                        transport.send.assert_awaited_once()
                    else:
                        for observed in (step,resume(middle)):
                            self.assertEqual((observed.attempt.state,observed.reconciliation),('unknown','unsupported'))
                        archive.assert_not_awaited()
                        transport.send.assert_not_awaited()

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

    def test_competing_receipts_and_expiry_preserve_first_evidence(self):
        rounds = 32
        with patch.dict(os.environ, {'XIAOBAI_DISCOVERY_MODEL_REQUESTS_PER_MINUTE':'1000'}):
            expired = sum(self.race_one_receipt() for _ in range(rounds))
        RESULTS['receipt_race'] = {'connections':3, 'rounds':rounds, 'expired':expired,
                                   'completed':rounds-expired, 'first_response_preserved':True}

    def race_one_receipt(self):
        job = self.job('image_search')
        token, _ = models.reserve(job, 'responses', {'max_tokens':200})
        with db.tx() as cur:
            cur.execute("UPDATE discovery_model_attempts SET unconfirmed_until=NOW(6)-INTERVAL 1 SECOND "
                        "WHERE job_id=%s AND request_key=%s", (job['id'], token))
            self.assertEqual(cur.rowcount, 1)
        barrier = Barrier(3)
        def compete(index):
            barrier.wait(timeout=10)
            if index == 0:
                return expire_discovery()
            models.receipt(job['id'], token, result={'winner':index})
        with ThreadPoolExecutor(max_workers=3) as pool:
            expired, _, _ = pool.map(compete, range(3))
        row = self.original_attempt(job, token)
        self.assertEqual(row['state'], 'expired_unknown' if expired else 'completed')
        self.assertIn(db.decode(row['response']), ({'winner':1}, {'winner':2}))
        if expired:
            self.assertTrue(db.decode(row['error'])['occupancy_expiry']['local_occupancy_released'])
        else:
            self.assertIsNone(row['error'])
        models.receipt(job['id'], token, result={'winner':3})
        self.assertEqual(self.original_attempt(job, token), row)
        return int(expired)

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

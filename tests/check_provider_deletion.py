"""Disposable MySQL deletion/receipt races; controlled executor, no external calls."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import os
import json
import asyncio
from dataclasses import replace
from pathlib import Path
from threading import Barrier
import unittest
from unittest.mock import patch

from fastapi import HTTPException
import pymysql

from api.studio import delete_conversation
from scripts import migrate_provider_deletion_guard
from shared import conversation_deletion, credit_ledger, db, direct_execution as direct, maintenance, provider, telemetry
from shared.direct_media import DirectMediaAdapter, Response, Result
from shared.errors import OperationError
from test_direct_media_adapters import intents, URL
from high_risk_process_hooks import OriginalScopeEvidence
from v6_provider_deletion_hooks import (DIRECT_SCHEMA, DeletionEvidence, SELECTORS, accepted, admit,
                                        execution, observe, retained, visible_assert_logs)

ROOT=Path(__file__).resolve().parents[1]


class ProviderDeletion(unittest.TestCase):
    def setUp(self):
        self.name='xiaobai_claim_check_provider_delete_'+db.ident()[:10]
        # Use the validated defaults or the enclosing case's complete budgets.
        # A nested fixture must preserve intentional per-domain shutdowns.
        env=patch.dict(os.environ,{'XIAOBAI_DB_NAME':self.name,'XIAOBAI_DB_USER':'root',
            'XIAOBAI_DB_PASSWORD':os.environ['MYSQL_ROOT_PASSWORD'],'XIAOBAI_REDIS_URL':getattr(self,'redis_url',''),
            'XIAOBAI_REDIS_PREFIX':self.name+':','XIAOBAI_REDIS_CLUSTER_MODE':'0',
            'XIAOBAI_LIBRARY_SYNC_ENABLED':'0'})
        env.start();self.addCleanup(env.stop)
        self.admin=pymysql.connect(host=os.getenv('XIAOBAI_DB_HOST','127.0.0.1'),
            port=int(os.getenv('XIAOBAI_DB_PORT','13307')),user='root',
            password=os.environ['MYSQL_ROOT_PASSWORD'],autocommit=True)
        self.created=False;self.addCleanup(self.close_database)
        with self.admin.cursor() as cur:cur.execute('CREATE DATABASE `'+self.name+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        self.created=True
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            files = ('shared/schema.sql','shared/material_schema.sql')
            if type(self) is ProviderDeletion:
                files += DIRECT_SCHEMA
            for file in files:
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

    def original(self):
        e = execution()
        if hasattr(self, 'evidence'):
            self.evidence.register(dict(id=e.job_id, conversation_id=e.conversation_id,
                                        owner_id=e.owner_id, turn_id=e.owner_id), e.request)
        return e

    def exchange(self, e, attempt, body, *, status=200):
        case = self
        adapter = DirectMediaAdapter(e.route, attempt.scope)
        intent = next(intents('ark-video'))

        class Transport:
            async def send(self, route, request):
                case.assertEqual(route, e.route)
                case.assertLess(len(case.evidence.transport), 32)
                case.evidence.transport.append((e, request))
                if isinstance(body, Exception):
                    raise body
                return Response(status, json.dumps(body).encode())

        with telemetry.bind(job_id=e.job_id, request_key=e.request, conversation_id=e.conversation_id):
            if attempt.fresh:
                return asyncio.run(adapter.submit(intent, Transport()))
            self.assertEqual(attempt.state, 'accepted')
            return asyncio.run(adapter.query(attempt.accepted, Transport(), prompt=intent.prompt))

    def refused(self, e):
        result = self.exchange(e, admit(e), dict(error=dict(code='InvalidParameter',
                               message='Owned invalid argument fixture')), status=400)
        self.assertEqual(result.state, 'rejected')
        self.assertEqual(observe(e, result).state, 'rejected')
        return result.incident.causes[0].code

    def blocked(self, e):
        with self.assertRaises(OperationError) as caught:
            admit(e)
        self.assertEqual(caught.exception.failure.code, 'direct_capacity')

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
            e = self.original()
            self.assertTrue(admit(e).fresh)
            observe(e, Result('unknown'))
            job,key,cid=dict(id=e.job_id),e.request,e.conversation_id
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
                observe(e, accepted(e, 'original-'+deletion_state))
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
                self.assertEqual(direct.observe(cur,e,accepted(e,'original-'+deletion_state,
                                                               state='failed')).state, 'failed')
                cur.execute('UPDATE conversation_deletion_jobs SET next_at=NOW(6) WHERE conversation_id=%s',(cid,))
            self.drain()
            with db.tx() as cur:
                cur.execute('SELECT state,error FROM conversation_deletion_jobs WHERE conversation_id=%s',(cid,))
                self.assertEqual(cur.fetchone(),{'state':'done','error':None})
                if deletion_state!='finalizing':
                    cur.execute('SELECT active_count,retained_count FROM material_version_usage WHERE item_id=%s',(item,))
                    self.assertEqual(cur.fetchone(),{'active_count':0,'retained_count':0})

        self.evidence.finish({'cleanup.enqueue':3,'cleanup.process_one':3,'direct_execution.intent':3,'direct_execution.observe':9,'cleanup.drain':3}, 0, expected_jobs=expected_deleted)

    def test_late_terminal_receipt_races_cleanup_without_reopening(self):
        outcomes=[]
        with OriginalScopeEvidence(self._testMethodName, {'execution_id':db.ident()}) as evidence, \
                patch.object(DirectMediaAdapter,'submit',side_effect=AssertionError('unexpected POST')) as submissions:
            for item in ('scene-of-rain','scene-of-desert'):
                e = self.original()
                job,key,cid = dict(id=e.job_id,turn_id=e.owner_id,owner_id=e.owner_id),e.request,e.conversation_id
                barrier=Barrier(2)
                self.assertTrue(admit(e).fresh)
                observe(e, accepted(e,item))
                observe(e, accepted(e,item,state='succeeded',tokens=9))
                with db.tx() as cur:
                    direct.settle(cur,e,evidence='unpublished',undeliverable=True)
                    cur.execute("UPDATE media_jobs SET status='failed',phase='done',lease=NULL WHERE id=%s", (e.job_id,))
                before = retained(e)['diagnostics']
                identities={'conversation_id':cid,'turn_id':job['turn_id'],'job_id':job['id'],
                            'request_key':key,'provider_job_id':item}
                with telemetry.bind(**identities):
                    evidence.call('delete_conversation', lambda:delete_conversation(cid,job['owner_id']),
                                  lambda _: {'result_category':'owned_deletion_accepted','result_count':1})
                    def race():
                        def clean():barrier.wait(timeout=10);self.drain()
                        def receipt():
                            barrier.wait(timeout=10)
                            observe(e, accepted(e,item,tokens=1))
                            observe(e, accepted(e,item,state='pending',tokens=2))
                        with ThreadPoolExecutor(max_workers=2) as pool:
                            futures=[pool.submit(copy_context().run, action) for action in (clean,receipt)]
                            for future in futures:future.result(timeout=20)
                    evidence.call('provider_receipts_race_cleanup', race,
                                  lambda _: {'result_category':'concurrent_original_receipts_settled','result_count':2})
                    evidence.call('direct_execution.observe',
                        lambda:observe(e, accepted(e,item,tokens=2)),
                        lambda _: {'result_category':'late_original_receipt_preserved','result_count':1})
                    row = retained(e)
                    self.assertEqual((row['state'],row['is_deleted'],row['task_id']),('completed',1,item))
                    self.assertEqual(row['diagnostics'], before)
                    self.assertEqual(row['request_key'],key)
                    with db.tx() as cur:
                        cur.execute('SELECT is_deleted FROM media_jobs WHERE id=%s',(job['id'],))
                        self.assertEqual(cur.fetchone()['is_deleted'],1)
                        self.assertEqual(credit_ledger.balance(cur,e.owner_id)['available_units'],50_000)
                    outcomes.append((job,key,row))
                    def failure(error):
                        self.assertIsInstance(error,db.LeaseLost)
                        return {'error_code':'lease_lost','error_phase':'ownership','side_effect_state':'none',
                                'reason':'archived_original_job_rejects_unbound_terminal_write','data':{'result_count':0}}
                    with self.assertRaises(db.LeaseLost):
                        evidence.call('direct_execution.observe_fenced',lambda:observe(replace(e,lease=db.ident()),accepted(e,item,state='succeeded')),
                            lambda _:self.fail('Deleted original job reopened'),failure=failure,
                            injection_point='late_terminal_receipt_fenced')
            def route():
                self.assertEqual([call['name'] for call in evidence.calls],
                    ['delete_conversation','provider_receipts_race_cleanup','direct_execution.observe','direct_execution.observe_fenced']*2)
                return {'result_count':len(evidence.calls),'expected_count':8}
            def original():
                self.assertEqual(len(outcomes),2)
                for job,key,row in outcomes:
                    self.assertEqual(row['request_key'],key);self.assertEqual(row['state'],'completed')
                    self.assertEqual(row['is_deleted'],1);self.assertEqual(row['diagnostics']['provider_reported']['succeeded']['fields']['usage.total_tokens'],9)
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
        history,_=self.fixture(state='rejected')
        delete_conversation(history['conversation_id'],history['owner_id'])
        self.drain()
        e = self.original()
        with patch.dict(os.environ, XIAOBAI_PROVIDER_REQUESTS_PER_MINUTE='1'):
            self.blocked(e)
            self.assertEqual(self.evidence.transport, [])
            with db.tx() as cur:
                cur.execute('UPDATE provider_attempts SET created_at=NOW(6)-INTERVAL 2 MINUTE '
                            'WHERE job_id=%s AND is_deleted=1',(history['id'],))
                self.assertEqual(cur.rowcount,1)
            self.assertEqual(self.refused(e),'InvalidParameter')
        self.evidence.finish({'delete_conversation':1,'cleanup.drain':1,
                              'direct_execution.intent':2,'direct_execution.observe':1}, 1)

    def test_legacy_archived_unknown_retains_inflight_and_late_acceptance(self):
        from check_direct_execution import takeover
        original = self.original()
        self.assertTrue(admit(original).fresh)
        observe(original,Result('unknown'))
        with db.tx() as cur:
            cur.execute('UPDATE provider_attempts SET is_deleted=1 WHERE job_id=%s',(original.job_id,))
        with patch.dict(os.environ, XIAOBAI_PROVIDER_INFLIGHT_LIMIT='1'):
            self.blocked(self.original())
        self.assertEqual(self.evidence.transport, [])
        observe(original, accepted(original,'original-task'))
        with db.tx() as cur:
            self.assertTrue(provider.unresolved_for_conversation(cur, original.conversation_id))
        archived = retained(original)
        self.assertEqual((archived['state'],archived['task_id'],archived['is_deleted']),('accepted','original-task',1))

        # The original submission lease may append evidence after takeover. Only
        # the current owner can deliver, and no second POST can be authorized.
        late = self.original()
        fresh = admit(late)
        with db.tx() as cur:
            current = takeover(cur,late)
        unknown = self.exchange(late,fresh,dict(error=dict(code='UPSTREAM_ERROR',
                                message='Owned receipt after lease loss', token='PRIVATE')),status=503)
        self.assertEqual(unknown.state,'unknown')
        self.assertEqual(observe(late,unknown).state,'unknown')
        row = retained(late)
        self.assertEqual((row['state'],row['task_id']), ('unknown',None))
        self.assertEqual(row['binding'], late.binding())
        self.assertEqual(row['diagnostics']['latest']['causes'][0]['code'],'UPSTREAM_ERROR')
        self.assertNotIn('PRIVATE',json.dumps(row))
        with db.tx() as cur:
            self.assertTrue(provider.unresolved_for_conversation(cur,late.conversation_id))
        observe(late,unknown)
        self.assertEqual(retained(late), row)
        with self.assertRaises(OperationError) as conflict:
            observe(late, replace(unknown, incident=replace(unknown.incident,scope=replace(fresh.scope,request=db.ident()))))
        self.assertEqual(conflict.exception.failure.code,'direct_identity_conflict')
        with self.assertRaises(db.LeaseLost), db.tx() as cur:
            direct.settle(cur,late,evidence='stale')
        self.assertFalse(admit(current).fresh)

        for phase in ('submit','query'):
            e = self.original()
            attempt = admit(e)
            if phase == 'query':
                attempt = observe(e,accepted(e,'query-task'))
            with telemetry.bind(error_code='provider_transport_timeout', error_phase=phase,
                                injection_point=self._testMethodName, reason='owned_timeout', result_count=0), \
                    visible_assert_logs(self) as logged:
                result = self.exchange(e,attempt,TimeoutError('PRIVATE_TIMEOUT'))
            self.assertEqual(result.issue,'timeout')
            events=[json.loads(r.getMessage()) for r in logged.records]
            end=next(r for r in events if r['event']=='media.transport_failed')
            self.assertEqual((end['request_key'],end['error_type']), (e.request,'TimeoutError'))
            self.assertTrue(end['exception_chain'][0]['sites'])
            self.assertNotIn('PRIVATE',json.dumps(events))
            observe(e,result)
            resumed = admit(e)
            self.assertFalse(resumed.fresh)
            if phase == 'submit':
                self.assertEqual((resumed.state,resumed.accepted),('unknown',None))
                continue
            self.assertEqual((resumed.state,resumed.accepted.provider_task_id),('accepted','query-task'))
            with db.tx() as cur:
                successor = takeover(cur,e)
            completed = self.exchange(e,resumed,dict(id='query-task',status='succeeded',content=dict(video_url=URL)))
            self.assertEqual(observe(e,completed).state,'completed')
            with self.assertRaises(db.LeaseLost), db.tx() as cur:
                direct.settle(cur,e,evidence='stale')
            self.assertEqual(admit(successor).state,'completed')
            self.assertEqual(retained(e)['task_id'],'query-task')

        e = self.original()
        submitted = self.exchange(e,admit(e),dict(id='terminal-task'))
        attempt = observe(e,submitted)
        result = self.exchange(e,attempt,dict(id='terminal-task',status='failed',error=dict(
            code='UPSTREAM_ERROR',message='upstream decoder unavailable secret="PRIVATE VALUE"')))
        observed = observe(e,result)
        self.assertEqual(observed.state, 'failed')
        replay = admit(e)
        self.assertEqual(replay.state,'failed')
        self.assertTrue(replay.settlement_due)
        self.assertEqual(replay.incident.reference, observed.incident.reference)
        cause = retained(e)['diagnostics']['latest']['causes'][0]
        self.assertEqual(cause['code'],'UPSTREAM_ERROR')
        self.assertIn('upstream decoder unavailable',cause['reason'])
        self.assertNotIn('PRIVATE',json.dumps(cause))
        self.evidence.finish({'direct_execution.intent':11,'direct_execution.observe':11,'direct_execution.settle':2},3)

    def test_independent_connections_cannot_exceed_submission_rate(self):
        originals = [self.original(),self.original()]
        barrier = Barrier(2)
        def submit(e):
            barrier.wait(timeout=10)
            try:
                return self.refused(e)
            except OperationError as error:
                return error.failure.code

        with patch.dict(os.environ,XIAOBAI_PROVIDER_REQUESTS_PER_MINUTE='1'):
            with ThreadPoolExecutor(max_workers=2) as pool:
                futures=[pool.submit(copy_context().run,submit,e) for e in originals]
                results=[future.result(timeout=20) for future in futures]
        self.assertCountEqual(results,['InvalidParameter','direct_capacity'])
        with db.tx() as cur:
            cur.execute('SELECT job_id FROM provider_attempts WHERE job_id IN (%s,%s) LIMIT 2',
                        tuple(e.job_id for e in originals))
            self.assertEqual(list(cur.fetchall()),[dict(job_id=self.evidence.transport[0][0].job_id)])
        self.evidence.finish({'direct_execution.intent':2,'direct_execution.observe':1}, 1)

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

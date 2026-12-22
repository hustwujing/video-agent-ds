"""Disposable MySQL reconciliation races; no paid upstream request is submitted."""
from concurrent.futures import ThreadPoolExecutor
import os
import json
import subprocess
import sys
import time
import tempfile
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Barrier, Thread
import unittest
from unittest.mock import patch

import check_provider_deletion as fixtures
from shared import db, provider, maintenance, external_reconciliation as recovery
from shared.provider_capacity import blocked


class ExternalReconciliation(unittest.TestCase):
    setUp=fixtures.ProviderDeletion.setUp
    close_database=fixtures.ProviderDeletion.close_database
    fixture=fixtures.ProviderDeletion.fixture
    submit=fixtures.ProviderDeletion.submit

    def pending(self, *, expired=False, archived=False, identity=True):
        job,key=self.fixture(archived=archived)
        with patch.dict(os.environ,{'XIAOBAI_PROVIDER_ACCOUNT_ID':'42'}):
            receipt=recovery.lookup_identity('video',key,[]) if identity else {}
        with db.tx() as cur:
            cur.execute('UPDATE provider_attempts SET receipt=%s,reconcile_at=NOW(6),'
                        'unconfirmed_until=NOW(6)+INTERVAL %s SECOND WHERE job_id=%s',
                        (db.encode(receipt),-1 if expired else 3600,job['id']))
        return job,key,receipt.get('lookup',{}).get('task_id')

    def read(self,job):
        with db.tx() as cur:
            cur.execute('SELECT * FROM provider_attempts WHERE job_id=%s LIMIT 1',(job['id'],))
            return cur.fetchone()

    def installed_query_server(self, task, *, result=None):
        binary=Path(os.getenv('XIAOBAI_TEST_UPDREAM_BINARY', str(fixtures.ROOT/'.data/bin/updream')))
        self.assertTrue(binary.is_file(),'Installed UpDream CLI required')
        calls=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                calls.append(self.path)
                body=json.dumps(result if result is not None else {'task_id':task,'status':'failed','error':{'code':'SERVICE_UNAVAILABLE'}}).encode()
                self.send_response(200);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        environment={'PATH':str(binary.parent)+os.pathsep+os.environ.get('PATH',''),
                     'UPDREAM_API_KEY':'sk-owned-test-only','UPDREAM_PROJECT':'1',
                     'UPDREAM_BASE_URL':f'http://127.0.0.1:{server.server_port}/api','UPDREAM_NO_TELEMETRY':'1'}
        return environment,calls

    def test_foreign_cancel_cannot_override_unknown_deadline(self):
        job, _, _ = self.pending(expired=True)
        self.assertTrue(recovery.reconcile_provider(lambda _: dict(ok=True, data=dict(task_id='other', status='canceled'))))
        row = self.read(job)
        self.assertEqual(row['state'], 'expired_unknown')
        self.assertNotEqual(row['error_code'], 'TASK_CANCELLED')

    def test_lookup_distinguishes_missing_status_and_identity_from_conflict(self):
        for field, reason in [('missing', 'identity_missing'), ('other', 'identity_mismatch'),
                              ('empty', 'status_missing'), ('novel', 'status_invalid')]:
            job, _, task = self.pending()
            data = {} if field == 'missing' else {'task_id': 'other' if field == 'other' else task}
            if field != 'empty':
                data['status'] = 'novel' if field == 'novel' else 'completed'
            self.assertTrue(recovery.reconcile_provider(lambda _: dict(ok=True, data=data)))
            row = self.read(job)
            self.assertEqual(row['state'], 'unknown')
            audit = db.decode(row['receipt'])['reconciliation']
            self.assertEqual(audit['reason'], 'provider_lookup_' + reason)

    def test_reconciliation_preserves_terminal_code_for_every_resource(self):
        from shared import generation_progress
        from shared.errors import media_failure
        for kind in ('image', 'video', 'audio', 'music', 'text'):
            for status, expected in [('failed', 'RATE_LIMITED'), ('canceled', 'TASK_CANCELLED')]:
                with self.subTest(kind=kind, status=status):
                    job, key = self.fixture(state='accepted')
                    task = db.ident()
                    with db.tx() as cur:
                        cur.execute('UPDATE provider_attempts SET media_kind=%s,task_id=%s,reconcile_at=NOW(6) '
                                    'WHERE job_id=%s AND request_key=%s', (kind, task, job['id'], key))
                    calls = []
                    def query(command):
                        calls.append(command[-3:])
                        return dict(ok=True, data=dict(task_id=task, status=status, error_code='RATE_LIMITED'))
                    self.assertTrue(recovery.reconcile_provider(query))
                    row = self.read(job)
                    self.assertEqual((row['state'], row['error_code'], row['task_id']), ('failed', expected, task))
                    self.assertEqual(calls, [['task', 'get', task]])
                    failure = media_failure(provider.response(expected, task), 'run_generation')
                    with db.tx() as cur:
                        summary = generation_progress.counts(cur, job['id'])[kind]
                    self.assertEqual(summary['reasons'], [failure.message])
                    self.assertEqual((summary['failed'], summary['pending']), (1, 0))

    def test_installed_cli_systemd_environment_without_home_reconciles_original_task(self):
        job,_,task=self.pending();environment,calls=self.installed_query_server(task)
        with patch.dict(os.environ,environment):
            os.environ.pop('HOME',None)
            command=recovery.lookup_command(self.read(job))
            before=subprocess.run(command,capture_output=True,timeout=8)
            self.assertEqual(json.loads(before.stdout)['error']['code'],'INVALID_ARGUMENT')
            self.assertEqual(calls,[])
            self.assertTrue(recovery.reconcile_provider())
            self.assertNotIn('HOME',os.environ)
        row=self.read(job)
        self.assertEqual((row['state'],row['task_id']),('failed',task))
        self.assertEqual(len(calls),1);self.assertIn(task,calls[0])

    def test_installed_cli_terminal_string_error_is_logged_without_changing_outcome(self):
        job,_,task=self.pending()
        result={'task_id':task,'status':'failed','error_code':'SERVICE_UNAVAILABLE',
                'error':'controlled unavailable token="owned secret" prompt: private input'}
        environment,calls=self.installed_query_server(task,result=result)
        with patch.dict(os.environ,environment),patch.object(recovery.obs,'event') as event:
            self.assertTrue(recovery.reconcile_provider())
        row=self.read(job);self.assertEqual((row['state'],row['task_id']),('failed',task))
        self.assertEqual(row['error_code'],'TASK_SERVICE_UNAVAILABLE')
        fields=event.call_args.kwargs
        self.assertIn('controlled unavailable',fields['terminal_reason'])
        self.assertEqual(fields['upstream_error_code'],'SERVICE_UNAVAILABLE')
        self.assertNotIn('owned secret',str(fields));self.assertNotIn('private input',str(fields))
        self.assertEqual(len(calls),1);self.assertIn(task,calls[0])
        private = db.decode(row['receipt'])['terminal_diagnostic']
        self.assertEqual(private['original_code'], 'SERVICE_UNAVAILABLE')
        self.assertIn('controlled unavailable', private['reason'])
        self.assertNotIn('owned secret', str(private))
        self.assertNotIn('private input', str(private))
        from shared.generation_public import result as public_result
        public = public_result('run_generation', {'provider_attempts': [row]})
        self.assertNotIn('controlled unavailable', str(public))
        self.assertNotIn('SERVICE_UNAVAILABLE', str(public))
        with db.tx() as cur:self.assertIsNone(blocked(cur,'video'))

    def test_installed_cli_worker_poll_preserves_bounded_string_error_diagnostics(self):
        job,key,task=self.pending()
        result={'task_id':task,'status':'failed','error_code':'SERVICE_UNAVAILABLE',
                'error':'controlled terminal detail '+('x'*20000)}
        environment,calls=self.installed_query_server(task,result=result)
        with db.tx() as cur:
            cur.execute("UPDATE provider_attempts SET state='accepted',task_id=%s WHERE job_id=%s",(task,job['id']))
            cur.execute("UPDATE media_jobs SET status='running',lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s",(job['lease'],job['id']))
        with patch.dict(os.environ,{**environment,'XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease']}),patch.object(provider,'request_key',return_value=key),patch.object(provider.obs,'event') as event:
            reply=self.submit('historical-shot',recovery.query)
            self.assertEqual(self.submit('historical-shot',lambda _:self.fail('No replay')),reply)
        self.assertEqual(reply['error']['code'],'TASK_SERVICE_UNAVAILABLE')
        from shared.errors import media_failure
        failure=media_failure(reply,'run_generation')
        self.assertIn('生成服务暂时不可用',failure.message)
        self.assertEqual((failure.side_effect_state,failure.retryable),('accepted',False))
        records=[c.kwargs for c in event.call_args_list if c.args[0]=='provider.wait.end']
        self.assertEqual(len(records),1);self.assertIn('controlled terminal detail',records[0]['reason'])
        self.assertLessEqual(len(records[0]['reason']),280)
        self.assertNotIn('controlled terminal detail',str(reply));self.assertEqual(len(calls),1)
        self.assertEqual(self.read(job)['state'],'failed')
        from shared import media
        result = dict(error=failure.public(job['id']), message=failure.message,
                      provider_attempts=provider.attempts(job))
        detail = result['provider_attempts'][0]['receipt']['terminal_diagnostic']
        self.assertEqual(detail['original_code'], 'SERVICE_UNAVAILABLE')
        self.assertEqual(detail['reason'], records[0]['reason'])
        with db.tx() as cur:
            media.publish(cur, dict(job, kind='run_generation', run_id=''), 'failed', result, [])
            cur.execute("SELECT payload FROM turns WHERE conversation_id=%s AND source='media' LIMIT 2",
                        (job['conversation_id'],))
            turns = cur.fetchall()
            self.assertEqual(len(turns), 1)
            self.assertEqual(db.decode(turns[0]['payload'])['result'], result)
            from shared.turns import input_text
            agent = input_text(dict(source='media', payload=turns[0]['payload']))
            self.assertIn('controlled terminal detail', agent)
            self.assertIn('SERVICE_UNAVAILABLE', agent)
            cur.execute("SELECT kind,payload FROM conversation_events WHERE conversation_id=%s "
                        "AND kind IN ('job.failed','turn.queued') ORDER BY seq LIMIT 3", (job['conversation_id'],))
            events = cur.fetchall()
        self.assertEqual([row['kind'] for row in events], ['job.failed', 'turn.queued'])
        for row in events:
            body = db.decode(row['payload'])
            self.assertNotIn('provider_attempts', body['result'])
            self.assertNotIn('controlled terminal detail', str(body))
            self.assertNotIn('SERVICE_UNAVAILABLE', str(body))
            self.assertEqual(body['result']['error'], result['error'])

    def test_query_error_string_cannot_prove_original_terminal_or_rejection(self):
        job,_,task=self.pending()
        result={'task_id':'different-original','status':'failed','error':'queue full'}
        environment,calls=self.installed_query_server(task,result=result)
        with patch.dict(os.environ,environment),patch.object(recovery.obs,'event') as event:
            recovery.reconcile_provider()
        self.assertEqual(self.read(job)['state'],'unknown')
        self.assertNotIn('terminal_reason',event.call_args.kwargs)
        self.assertEqual(event.call_args.kwargs['reason'],'provider_lookup_identity_mismatch')
        self.assertEqual(len(calls),1)

    def test_wrong_nested_terminal_cannot_close_original(self):
        from scripts.real_machine_hooks import DirectToolEvidence
        from shared import telemetry
        job, key, task = self.pending()
        commands = []
        trace = self.enterContext(DirectToolEvidence(self._testMethodName,{'job_id':job['id']}))
        self.enterContext(telemetry.bind(injection_point=self._testMethodName))
        for conflict in ({'data': {'task_id': task, 'task': {'id': 'other', 'status': 'failed'}}},
                         {'data': {'task_id': task, 'status': 'completed'}, 'error': {'data': {'task_id': 'other'}}}):
            with db.tx() as cur:
                cur.execute('UPDATE provider_attempts SET reconcile_at=NOW(6) WHERE job_id=%s', (job['id'],))
            def lookup(cmd):
                commands.append(cmd)
                return trace.call('provider.task_get', lambda:{'ok': True, **conflict},
                                  lambda result:dict(result_category='conflicting_reply',result_count=int(result['ok'])))
            self.assertTrue(recovery.reconcile_provider(lookup))
            row = self.read(job)
            self.assertEqual(row['state'], 'unknown')
            self.assertIsNone(row['task_id'])

        def route():
            self.assertEqual([cmd[-3:] for cmd in commands],[['task','get',task]]*2)
            return dict(matched_count=len(commands),expected_count=2)
        def effects():
            with db.tx() as cur:
                cur.execute('SELECT state,task_id FROM provider_attempts WHERE job_id=%s LIMIT 2',(job['id'],))
                rows = cur.fetchall()
            self.assertEqual([(r['state'],r['task_id']) for r in rows],[('unknown',None)])
            return dict(result_count=len(rows),expected_count=1)
        def identity():
            original = self.read(job)
            self.assertEqual(original['request_key'],key)
            self.assertEqual(db.decode(original['receipt'])['lookup']['task_id'],task)
            return dict(matched_count=len(commands),expected_count=2)
        trace.assertion('dedicated_tools_first',route)
        trace.assertion('no_duplicate_side_effects',effects)
        trace.assertion('original_identity_preserved',identity)

    def test_query_ignores_inherited_operator_cli_configuration(self):
        job,_,task=self.pending();environment,calls=self.installed_query_server(task)
        with tempfile.TemporaryDirectory(dir=recovery.DATA/'tmp') as directory:
            config=Path(directory)/'.updream';config.mkdir();(config/'cli.json').write_text('invalid operator config')
            with patch.dict(os.environ,{**environment,'HOME':directory}):
                self.assertTrue(recovery.reconcile_provider())
                self.assertEqual(os.environ['HOME'],directory)
        self.assertEqual(self.read(job)['state'],'failed');self.assertEqual(len(calls),1)

    def test_query_refusal_is_diagnostic_not_original_submission_rejection(self):
        job,_,_=self.pending()
        reply={'ok':False,'error':{'code':'UPSTREAM_ERROR','http_status':429,
              'details':{'backend_code':'VIDEO_QUEUE_FULL'},
              'message':'queue full token="owned secret" prompt: private input'}}
        with patch.object(recovery.obs,'event') as event:
            recovery.reconcile_provider(lambda _:reply)
        self.assertEqual(self.read(job)['state'],'unknown')
        fields=event.call_args.kwargs
        self.assertEqual(fields['lookup_http_status'],429)
        self.assertEqual(fields['lookup_backend_code'],'VIDEO_QUEUE_FULL')
        self.assertIn('queue full',fields['lookup_reason'])
        self.assertNotIn('owned secret',str(fields));self.assertNotIn('private input',str(fields))

    def test_concurrent_query_process_homes_are_private_and_removed(self):
        command=[sys.executable,'-c','import json,os;print(json.dumps({"home":os.environ["HOME"]}))']
        original=os.environ.get('HOME')
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies=list(pool.map(recovery.query,[command,command]))
        directories=[row['home'] for row in replies]
        self.assertEqual(len(set(directories)),2)
        self.assertTrue(all(not Path(path).exists() for path in directories))
        self.assertEqual(os.environ.get('HOME'),original)

    def test_lost_submission_receipt_queries_original_identity_and_releases_terminal(self):
        job,key,task=self.pending(archived=True)
        commands=[]
        def query(command):
            commands.append(command)
            return {'ok':True,'data':{'task_id':task,'status':'completed','credits_charged':123}}
        self.assertTrue(recovery.reconcile_provider(query))
        row=self.read(job)
        self.assertEqual((row['state'],row['task_id'],row['is_deleted']),('completed',task,1))
        self.assertEqual(commands[0][-3:],['task','get',task])
        self.assertNotIn('generate',commands[0])
        with db.tx() as cur:
            self.assertFalse(provider.unresolved_for_conversation(cur,job['conversation_id']))
            cur.execute('SELECT status,phase FROM media_jobs WHERE id=%s',(job['id'],))
            self.assertEqual(cur.fetchone(),{'status':'failed','phase':'done'})

    def test_unqueryable_request_expires_and_late_receipts_never_reopen_or_resubmit(self):
        job,key,_=self.pending(expired=True,identity=False)
        recovery.reconcile_provider(lambda _:self.fail('No lookup identity'))
        row=self.read(job);self.assertEqual(row['state'],'expired_unknown')
        self.assertIsNotNone(row['review_at'])
        self.assertEqual(row['review_reason'],'provider_lookup_identity_missing')
        self.assertEqual(db.decode(row['receipt'])['reconciliation']['remote_outcome'],'unknown')
        with db.tx() as cur:
            self.assertIsNone(blocked(cur,'video'))
            cur.execute("UPDATE media_jobs SET status='running',lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s",(job['lease'],job['id']))
        provider.remember(job,key,state='accepted',task_id='late-original',receipt={'credits_charged':17})
        provider.remember(job,key,state='completed',receipt={'credits_charged':99})
        with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease']}),patch.object(provider,'request_key',return_value=key):
            self.assertEqual(self.submit('historical-shot',lambda _:self.fail('No replay'))['error']['code'],'SUBMISSION_UNKNOWN')
        row=self.read(job);self.assertEqual(row['state'],'expired_unknown')
        self.assertEqual(db.decode(row['receipt'])['credits_charged'],17)

    def test_404_or_wrong_identity_does_not_prove_rejection_before_deadline(self):
        for reply in ({'ok':False,'error':{'code':'NOT_FOUND'}},
                      {'ok':True,'data':{'task_id':'unrelated','status':'completed'}}):
            job,_,_=self.pending()
            recovery.reconcile_provider(lambda _:reply)
            row=self.read(job);self.assertEqual(row['state'],'unknown')
            self.assertIsNotNone(row['reconcile_at'])
            self.assertIsNone(row['review_at'])
            with db.tx() as cur:
                cur.execute("UPDATE provider_attempts SET state='failed' WHERE job_id=%s",(job['id'],))

    def test_confirmed_running_retains_capacity_and_refreshes_unconfirmed_deadline(self):
        job,_,task=self.pending(expired=True)
        recovery.reconcile_provider(lambda _:{'ok':True,'data':{'task_id':task,'status':'processing'}})
        row=self.read(job);self.assertEqual(row['state'],'accepted')
        with db.tx() as cur:
            cur.execute('SELECT unconfirmed_until>NOW(6) AS retained FROM provider_attempts WHERE job_id=%s',(job['id'],))
            self.assertTrue(cur.fetchone()['retained'])

    def test_two_workers_claim_once_and_expired_claim_cannot_overwrite_new_receipt(self):
        job,_,task=self.pending()
        barrier=Barrier(2)
        def claim():barrier.wait(timeout=10);return recovery.claim_provider()
        with ThreadPoolExecutor(max_workers=2) as pool:
            rows=list(pool.map(lambda _:claim(),range(2)))
        owned=[r for r in rows if r];self.assertEqual(len(owned),1)
        old=owned[0]
        with db.tx() as cur:cur.execute('UPDATE provider_attempts SET reconcile_at=NOW(6) WHERE job_id=%s',(job['id'],))
        new=recovery.claim_provider()
        self.assertFalse(recovery.finish_provider(old,{'ok':True,'data':{'task_id':task,'status':'failed'}}))
        self.assertTrue(recovery.finish_provider(new,{'ok':True,'data':{'task_id':task,'status':'completed'}}))
        self.assertEqual(self.read(job)['state'],'completed')

    def test_resource_policies_and_scope_identity_are_independent(self):
        with patch.dict(os.environ,{'XIAOBAI_PROVIDER_ACCOUNT_ID':'42','XIAOBAI_PROVIDER_IMAGE_UNKNOWN_RELEASE_SECONDS':'61',
                                    'XIAOBAI_PROVIDER_VIDEO_UNKNOWN_RELEASE_SECONDS':'99'}):
            self.assertEqual((recovery.release_seconds('image'),recovery.release_seconds('video')),(61,99))
            a=recovery.lookup_identity('video','key',[])
            b=recovery.lookup_identity('video','key',['--team','7'])
            c=recovery.lookup_identity('image','key',[])
            self.assertEqual(len({x['lookup']['task_id'] for x in (a,b,c)}),3)

    def test_video_default_one_hour_is_persisted_and_expiry_never_releases_early(self):
        # Advance only the owned SQL deadline: no production clock/config change.
        with patch.dict(os.environ):
            os.environ.pop('XIAOBAI_PROVIDER_VIDEO_UNKNOWN_RELEASE_SECONDS',None)
            self.assertEqual(recovery.release_seconds('video'),3600)
            job,_=self.fixture(state=None,running=True)
            with patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease']}):
                self.submit('mountain-take',lambda _:{'ok':False,'error':{'code':'UPSTREAM_ERROR'}})
            with db.tx() as cur:
                cur.execute('SELECT TIMESTAMPDIFF(SECOND,created_at,unconfirmed_until) AS ttl FROM provider_attempts WHERE job_id=%s',(job['id'],))
                self.assertEqual(cur.fetchone()['ttl'],3600)
                cur.execute('UPDATE provider_attempts SET reconcile_at=NOW(6),unconfirmed_until=NOW(6)+INTERVAL 60 SECOND WHERE job_id=%s',(job['id'],))
            recovery.reconcile_provider(lambda _:{'ok':False,'error':{'code':'NOT_FOUND'}})
            self.assertEqual(self.read(job)['state'],'unknown')
            with db.tx() as cur:
                cur.execute('UPDATE provider_attempts SET reconcile_at=NOW(6),unconfirmed_until=NOW(6)-INTERVAL 1 MICROSECOND WHERE job_id=%s',(job['id'],))
            recovery.reconcile_provider(lambda _:{'ok':False,'error':{'code':'NOT_FOUND'}})
            self.assertEqual(self.read(job)['state'],'expired_unknown')

    def test_process_exit_recovers_original_claim_without_submission(self):
        job,_,task=self.pending()
        child=subprocess.run([sys.executable,'-c',
            "import json; from shared.external_reconciliation import claim_provider; "
            "r=claim_provider(); print(json.dumps({'token':r['reconcile_token'],'pk':r['pk_id']}))"],
            capture_output=True,text=True,timeout=15,check=True)
        old=json.loads(child.stdout)
        self.assertIsNone(recovery.claim_provider())
        with db.tx() as cur:
            cur.execute('UPDATE provider_attempts SET reconcile_at=NOW(6)-INTERVAL 1 MICROSECOND WHERE pk_id=%s',(old['pk'],))
        new=recovery.claim_provider()
        self.assertEqual(new['pk_id'],old['pk']);self.assertNotEqual(new['reconcile_token'],old['token'])
        recovery.finish_provider(new,{'ok':True,'data':{'task_id':task,'status':'completed'}})
        self.assertEqual(self.read(job)['state'],'completed')

    def test_late_lookup_after_release_adds_evidence_without_reoccupying(self):
        job,_,task=self.pending(expired=True)
        old=recovery.claim_provider()
        with db.tx() as cur:cur.execute('UPDATE provider_attempts SET reconcile_at=NOW(6) WHERE job_id=%s',(job['id'],))
        new=recovery.claim_provider()
        recovery.finish_provider(new,{'ok':False,'error':{'code':'NOT_FOUND'}})
        self.assertEqual(self.read(job)['state'],'expired_unknown')
        self.assertFalse(recovery.finish_provider(old,{'ok':True,'data':{'task_id':task,'status':'completed','credits_charged':12}}))
        row=self.read(job);receipt=db.decode(row['receipt'])
        self.assertEqual(row['state'],'expired_unknown')
        self.assertEqual(receipt['credits_charged'],12)
        self.assertEqual(receipt['late_reconciliation']['status'],'completed')
        self.assertIsNone(recovery.claim_provider())

    def test_lookup_process_heartbeat_and_output_are_bounded(self):
        from shared.process import OutputLimitExceeded
        with patch.dict(os.environ,{'XIAOBAI_EXTERNAL_RECONCILE_REQUEST_SECONDS':'1'}):
            start=time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                recovery.query([sys.executable,'-u','-c',
                    'import time\nwhile True:\n print("heartbeat",flush=True)\n time.sleep(.05)'])
            self.assertLess(time.monotonic()-start,4)
            with self.assertRaises(OutputLimitExceeded):
                recovery.query([sys.executable,'-c','import sys;sys.stdout.write("x"*300000)'])

    def test_review_queue_is_bounded_and_preserves_archived_original_identities(self):
        from scripts.observe_external_reviews import page
        identities=[]
        for archived in (False,True,False):
            job,key,_=self.pending(expired=True,archived=archived,identity=False)
            recovery.reconcile_provider(lambda _:self.fail('No lookup identity'))
            identities.append(key)
        first=page(limit=2);self.assertEqual(len(first['records']),2)
        second=page(limit=2,after=first['next'],through=first['through'])
        self.assertEqual(len(second['records']),1);self.assertIsNone(second['next'])
        rows=first['records']+second['records']
        self.assertEqual([row['request_key'] for row in rows],identities)
        self.assertEqual([row['is_deleted'] for row in rows],[0,1,0])
        self.assertTrue(all(row['state']=='expired_unknown' for row in rows))
        with self.assertRaises(ValueError):page(limit=101)

    def test_original_identity_and_expiry_are_committed_before_remote_side_effect(self):
        job,_=self.fixture(state=None,running=True)
        sent=[]
        def runner(command):
            sent.append(command)
            row=self.read(job);identity=db.decode(row['receipt'])['lookup']
            self.assertIsNotNone(row['unconfirmed_until'])
            self.assertEqual(identity['task_id'],recovery.lookup_identity('video',row['request_key'],command)['lookup']['task_id'])
            return {'ok':False,'error':{'code':'UPSTREAM_ERROR'}}
        with patch.dict(os.environ,{'XIAOBAI_PROVIDER_ACCOUNT_ID':'42','XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease']}):
            self.assertEqual(self.submit('mountain-take',runner)['error']['code'],'SUBMISSION_UNKNOWN')
        self.assertEqual(len(sent),1)

    def test_offline_migration_is_repeatable_preserves_original_columns_and_rejects_drift(self):
        from scripts import migrate_external_reconciliation as migration
        self.fixture()
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                for table in migration.COLUMNS:
                    clauses=['DROP KEY '+name for name in migration.INDEXES[table]]
                    clauses+=['DROP COLUMN '+name for name in migration.COLUMNS[table]]
                    cur.execute('ALTER TABLE '+table+' '+','.join(clauses))
            before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
            migration.apply();migration.apply()
            after=maintenance.data_fingerprints(columns={name:row['columns'] for name,row in before.items()},order_by={name:row['order'] for name,row in before.items()})
            self.assertEqual(before,after)
            with db.tx() as cur:
                cur.execute("EXPLAIN SELECT pk_id FROM provider_attempts FORCE INDEX(ix_provider_reconcile) WHERE state IN ('submitting','accepted','unknown') AND reconcile_at<=NOW(6) ORDER BY reconcile_at,pk_id LIMIT 1")
                self.assertEqual(cur.fetchone()['key'],'ix_provider_reconcile')
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('ALTER TABLE provider_attempts MODIFY COLUMN reconcile_token VARCHAR(64)')
            with self.assertRaisesRegex(RuntimeError,'column drift'):migration.apply()


if __name__ == '__main__':
    from background_case_capture import install
    install(ExternalReconciliation)
    # The real-machine manifest runs the nested direct-tool probe in its own
    # process. A bare manual invocation still exercises every method.
    if sys.argv[1:] == ['--ledger-only']:
        methods = unittest.defaultTestLoader.getTestCaseNames(ExternalReconciliation)
        methods.remove('test_wrong_nested_terminal_cannot_close_original')
        if not methods:
            raise RuntimeError('No reconciliation ledger cases')
        sys.argv[1:] = ['ExternalReconciliation.' + method for method in methods]
    unittest.main(verbosity=2)

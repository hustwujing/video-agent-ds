"""Real SQL and installed CLI/TCP rejection contracts; no paid calls."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from statistics import median
from time import perf_counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import unittest
from unittest.mock import patch

import check_provider_deletion as fixtures
from provider_outcome_evidence import provider_evidence
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'experiments/video-agent'))
from shared import db, media, provider, generation_progress, external_reconciliation as recovery
from shared.errors import media_failure, provider_failure
from shared.settings import DATA
from provider_cli_evidence import save_cli_result


class ProviderOutcomes(unittest.TestCase):
    setUp=fixtures.ProviderDeletion.setUp
    close_database=fixtures.ProviderDeletion.close_database
    fixture=fixtures.ProviderDeletion.fixture
    submit=fixtures.ProviderDeletion.submit

    def read(self,job):
        with db.tx() as cur:
            cur.execute('SELECT state,error_code,task_id,receipt FROM provider_attempts WHERE job_id=%s LIMIT 1',(job['id'],))
            return cur.fetchone()

    def environment(self,job):
        return patch.dict(os.environ,{'XIAOBAI_MEDIA_JOB_ID':job['id'],'XIAOBAI_MEDIA_JOB_LEASE':job['lease']})

    def progress_rows(self, job):
        with db.tx() as cur:
            cur.execute("SELECT payload FROM conversation_events FORCE INDEX(ix_event_live) "
                        "WHERE conversation_id=%s AND is_deleted=0 ORDER BY seq LIMIT 30",
                        (job['conversation_id'],))
            return [db.decode(row['payload']) for row in cur.fetchall()]

    @provider_evidence(calls=3, submits=2, polls=1)
    def test_partial_rejection_visible_while_original_request_still_running(self):
        job,_=self.fixture(state=None,running=True)
        calls=[]
        accepted_key=provider.request_key(job['id'],'video','mountain-take','standard')
        def run(command):
            calls.append(command)
            if 'generate' not in command:
                return {'ok':True,'data':{'task_id':'original-owned','status':'running','progress':20}}
            if accepted_key in command:
                return {'ok':True,'data':{'task_id':'original-owned'}}
            return {'ok':False,'error':{'code':'INSUFFICIENT_CREDIT','message':'private upstream text'}}
        with self.environment(job):
            self.submit('mountain-take',run)
            self.submit('harbor-take',run)
            rejected=self.progress_rows(job)[-1]
            self.assertEqual(rejected['stage'],'provider_rejected')
            self.assertEqual(rejected['generation_counts']['video'],
                {'completed':0,'pending':1,'failed':1,'reasons':['生成积分不足']})
            self.submit('harbor-take',run)
            self.assertEqual([row['stage'] for row in self.progress_rows(job)],
                             ['provider_submitting', 'provider_accepted', 'provider_waiting',
                              'provider_submitting', 'provider_rejected'])
            # Independent connections publishing other item progress retain the
            # failure from SQL; no process-local warning state is authoritative.
            with ThreadPoolExecutor(max_workers=2) as pool:
                list(pool.map(lambda percent:media.progress(job,'provider_waiting',item_id='mountain-take',percent=percent),(30,40)))
            rows=self.progress_rows(job)
            self.assertEqual(rows[-1]['generation_counts'],rejected['generation_counts'])
            self.assertNotIn('private upstream text',json.dumps(rows))
            self.assertEqual(sum('generate' in command for command in calls),2)
        with db.tx() as cur:
            cur.execute('SELECT status FROM media_jobs WHERE id=%s',(job['id'],))
            self.assertEqual(cur.fetchone()['status'],'running')
            cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s',(job['id'],))
        before=len(rows)
        media.progress(job,'provider_rejected',item_id='harbor-take')
        self.assertEqual(len(self.progress_rows(job)),before)
        with db.tx() as cur:cur.execute('UPDATE media_jobs SET lease=%s WHERE id=%s',('replacement',job['id']))
        with self.assertRaises(db.LeaseLost):media.progress(job,'provider_rejected',item_id='harbor-take')
        self.assertEqual(len(self.progress_rows(job)),before)

    @provider_evidence(calls=4, operation='counts', rows=7)
    def test_generation_counts_follow_target_outcomes_and_rollback(self):
        job,_=self.fixture(state=None,running=True)
        rows=[('a','rejected','INSUFFICIENT_CREDIT'),('a','accepted',None),
              ('b','failed','TASK_FAILED'),('b','completed',None),
              ('c','unknown','SUBMISSION_UNKNOWN'),('d','rejected','CONTENT_POLICY'),
              ('e','rejected','INSUFFICIENT_CREDIT')]
        with db.tx() as cur:
            for index,(item,state,code) in enumerate(rows):
                cur.execute('INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,error_code) '
                            'VALUES(%s,%s,%s,%s,%s,%s,%s)',(job['id'],str(index),'image',item,job['conversation_id'],state,code))
            summary=generation_progress.counts(cur,job['id'])['image']
            self.assertEqual(summary,{'completed':1,'pending':2,'unconfirmed':1,'failed':2,'reasons':sorted(['生成积分不足','上游内容审核未通过'])})
        class Rollback(Exception):pass
        with self.assertRaises(Rollback),db.tx() as cur:
            cur.execute("UPDATE provider_attempts SET state='completed' WHERE job_id=%s",(job['id'],))
            self.assertEqual(generation_progress.counts(cur,job['id'])['image']['failed'],0)
            raise Rollback()
        with db.tx() as cur:self.assertEqual(generation_progress.counts(cur,job['id'])['image'],summary)

        # A refusal before dispatch and rejection of an accepted task can
        # carry the same upstream code. Keep the receipt attached to its item.
        for code in ('CONTENT_POLICY', 'FACE_AUDIT_REJECTED'):
            refused = provider.response(code)
            accepted = provider.response(code, 'original-image-task')
            failure = media_failure(refused, 'run_generation')
            self.assertEqual((failure.phase, failure.side_effect_state), ('validation', 'none'))
            for value in (accepted, {'ok':False, 'design_results':[
                    {'design_id':'card', 'status':'failed', 'attempts':[accepted]}]}):
                failure = media_failure(value, 'run_generation')
                self.assertEqual((failure.code, failure.phase, failure.side_effect_state, failure.retryable),
                                 ('provider_task_content_rejected','execution','accepted',False))
                self.assertNotIn('original-image-task', json.dumps(failure.public()))
            mixed = {'ok':False,'design_results':[{'status':'failed','attempts':[accepted,refused]}]}
            self.assertEqual(media_failure(mixed,'run_generation').side_effect_state,'none')
        with db.tx() as cur:
            cur.execute("UPDATE provider_attempts SET state='failed',task_id=%s WHERE job_id=%s AND request_key=%s",
                        ('original-image-task',job['id'],'5'))
            progress=generation_progress.counts(cur,job['id'])['image']
            self.assertEqual(progress['failed'],2)
            message=media_failure(provider.response('CONTENT_POLICY','original-image-task'),'run_generation').message
            self.assertIn(message,progress['reasons'])
            self.assertNotIn('上游内容审核未通过',progress['reasons'])

    @provider_evidence(calls=22, operation='counts', rows=301)
    def test_progress_receipts_have_indexed_hard_bound(self):
        job,_=self.fixture(state=None,running=True)
        with db.tx() as cur:
            cur.executemany('INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,error_code) '
                            "VALUES(%s,%s,'video',%s,%s,'rejected','INSUFFICIENT_CREDIT')",
                            [(job['id'],f'{i:04}',str(i//3),job['conversation_id']) for i in range(300)])
            self.assertEqual(generation_progress.counts(cur,job['id'])['video']['failed'],100)
            old=[];new=[]
            for _ in range(20):
                start=perf_counter()
                cur.execute("SELECT media_kind,item_id,MAX(state='completed') AS done, "
                            "MAX(state IN ('accepted','submitting','unknown')) AS pending FROM provider_attempts "
                            'WHERE job_id=%s AND is_deleted=0 GROUP BY media_kind,item_id',(job['id'],))
                cur.fetchall();old.append((perf_counter()-start)*1000)
                start=perf_counter();generation_progress.counts(cur,job['id']);new.append((perf_counter()-start)*1000)
            cur.execute('EXPLAIN ANALYZE SELECT media_kind,item_id,state,error_code FROM provider_attempts '
                        'FORCE INDEX(uk_provider_request) WHERE job_id=%s AND is_deleted=0 ORDER BY request_key LIMIT 301',(job['id'],))
            plan=str(cur.fetchone())
            self.assertIn('uk_provider_request',plan)
            self.assertIn('rows=300',plan)
            print(json.dumps({'event':'fixture.progress.query_budget','rows':300,
                'baseline_median_ms':median(old),'new_median_ms':median(new),'plan':plan}),flush=True)
            cur.execute('INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state) '
                        "VALUES(%s,'overflow','video','overflow',%s,'unknown')",(job['id'],job['conversation_id']))
            with self.assertRaisesRegex(ValueError,'receipt bound'):generation_progress.counts(cur,job['id'])

    @provider_evidence(calls=3, submits=2)
    def test_installed_cli_queue_refusal_releases_slot_and_keeps_original_receipt(self):
        binary=Path(os.getenv('XIAOBAI_TEST_UPDREAM_BINARY',str(fixtures.ROOT/'.data/bin/updream')))
        self.assertTrue(binary.is_file(),'Installed UpDream CLI required')
        calls=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                self.rfile.read(int(self.headers.get('Content-Length','0')))
                calls.append(self.path)
                body=json.dumps({'detail':{'code':'VIDEO_QUEUE_FULL','message':'controlled queue refusal'}}).encode()
                self.send_response(429);self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close);self.addCleanup(server.shutdown)
        job,_=self.fixture(state=None,running=True)
        attempts = 0
        def run(command):
            nonlocal attempts
            attempts += 1
            self.assertLessEqual(attempts, 2)
            env={k:v for k,v in os.environ.items() if not k.startswith('UPDREAM_')}
            env.update(UPDREAM_API_KEY='sk-owned-test-only',UPDREAM_BASE_URL=f'http://127.0.0.1:{server.server_port}/api',
                       UPDREAM_PROJECT='1',UPDREAM_NO_TELEMETRY='1')
            identity = {'job_id': job['id'], 'request_key': command[command.index('--idempotency-key') + 1],
                        'attempt': attempts}
            try:
                result=subprocess.run([str(binary),*command[1:],'--prompt','test coast'],
                                      env=env,capture_output=True,timeout=8)
            except subprocess.TimeoutExpired as error:
                try:
                    evidence = save_cli_result(DATA, **identity, timeout=error)
                except Exception as evidence_error:
                    error.add_note('CLI evidence save failed: ' + type(evidence_error).__name__)
                    raise error from evidence_error
                self.cli_receipt(identity, evidence)
                raise
            evidence = save_cli_result(DATA, **identity, result=result)
            self.cli_receipt(identity, evidence)
            self.assertTrue(evidence['complete'], 'Original CLI output exceeded private evidence limit')
            self.assertEqual(result.returncode,1, 'Original CLI receipt: ' + evidence['receipt_path'])
            return json.loads(result.stdout)
        with self.environment(job),patch.dict(os.environ,{'XIAOBAI_PROVIDER_INFLIGHT_LIMIT':'1'}):
            reply=self.submit('mountain-take',run)
            self.assertEqual(reply['error']['code'],'PROVIDER_QUEUE_FULL')
            self.assertEqual(self.submit('mountain-take',run)['error']['code'],'PROVIDER_QUEUE_FULL')
            self.assertEqual(len(calls),1)
            row=self.read(job);self.assertEqual(row['state'],'rejected')
            self.assertEqual(db.decode(row['receipt'])['submission_error'],
                             {'http_status':429,'backend_code':'VIDEO_QUEUE_FULL','cli_code':'UPSTREAM_ERROR'})
            failure=provider_failure(reply['error']['code'])
            self.assertEqual(failure.side_effect_state,'none');self.assertIn('未受理',failure.message)
            self.assertFalse(failure.retryable)
            from core import executor
            self.assertEqual(executor._classify_error(reply['error'],{'error_handling_policy':{
                'switch_fallback_new_key':['PROVIDER_QUEUE_FULL'],
                'replay_same_idempotency_key':['PROVIDER_QUEUE_FULL']}}),'halt')
            self.assertIsNone(recovery.claim_provider())
            self.submit('harbor-take',run);self.assertEqual(len(calls),2)

    @provider_evidence(calls=4, submits=2, jobs=2)
    def test_known_rejections_apply_to_images_and_videos_without_message_matching(self):
        from generation_fixtures import authorize
        for kind in ('image','video'):
            job,_=self.fixture(state=None,running=True)
            with db.tx() as cur:authorize(cur,job['id'],['landscape'],domain=kind,phase='design' if kind=='image' else 'smoke')
            calls=[]
            def run(command):
                calls.append(command)
                return {'ok':False,'error':{'code':'INSUFFICIENT_CREDIT','http_status':402,'message':'different locale and subject'}}
            with self.environment(job):
                command=['updream','generate',kind,'--model','seedream-5.0-pro' if kind=='image' else 'paiwo-v7',
                         '--idempotency-key','owned','--wait']
                reply=provider.submit_and_wait(command,'landscape','primary',run)
                provider.submit_and_wait(command,'landscape','primary',run)
            self.assertEqual(len(calls),1);self.assertEqual(self.read(job)['state'],'rejected')
            self.assertEqual(provider_failure(reply['error']['code']).side_effect_state,'none')

    @provider_evidence(calls=10, submits=5, jobs=5)
    def test_new_codes_http_status_and_rejection_text_alone_remain_unknown(self):
        errors=[{'code':'UNRECOGNIZED_NEW_CODE'},
                {'code':'UPSTREAM_ERROR','http_status':429,'message':'queue full'},
                {'code':'UPSTREAM_ERROR','message':'视频任务排队已满，请等待已有任务完成后再试'},
                {'code':'UPSTREAM_ERROR','http_status':503,'details':{'backend_code':'VIDEO_QUEUE_FULL'}},
                {'code':'INVALID_ARGUMENT','http_status':502}]
        for error in errors:
            job,_=self.fixture(state=None,running=True);calls=[]
            def run(command):calls.append(command);return {'ok':False,'error':error}
            with self.environment(job):
                self.assertEqual(self.submit('mountain-take',run)['error']['code'],'SUBMISSION_UNKNOWN')
                self.submit('mountain-take',run)
            self.assertEqual(len(calls),1);self.assertEqual(self.read(job)['state'],'unknown')
            self.assertEqual([row['stage'] for row in self.progress_rows(job)],
                             ['provider_submitting', 'provider_unconfirmed'])

    @provider_evidence(calls=6, submits=3, jobs=3)
    def test_untrusted_conflicting_acceptance_never_polls_or_replays(self):
        for inconsistency in ({'task': {'id': 'different'}}, {'task_id': []}, {'task': {'task_id': False}}):
            job, _ = self.fixture(state=None, running=True)
            commands = []
            def run(command):
                commands.append(command)
                return {'ok': False, 'data': {'task_id': 'original', 'credits_charged': 70},
                        'error': {'code': 'INVALID_ARGUMENT', 'data': inconsistency}}
            with self.environment(job):
                for _ in range(2):
                    self.assertEqual(self.submit('mountain-take', run)['error']['code'], 'SUBMISSION_UNKNOWN')
            self.assertEqual(len(commands), 1)
            row = self.read(job)
            self.assertIsNone(row['task_id'])
            self.assertEqual(row['state'], 'unknown')
            self.assertNotIn('credits_charged', db.decode(row['receipt']))

    @provider_evidence(calls=1, submits=1, polls=1)
    def test_original_task_receipt_wins_over_rejection_metadata(self):
        job,_=self.fixture(state=None,running=True);calls=[]
        def run(command):
            calls.append(command)
            if 'generate' in command:
                return {'ok':False,'data':{'task_id':'original-owned'},'error':{'code':'UPSTREAM_ERROR',
                    'http_status':429,'details':{'backend_code':'VIDEO_QUEUE_FULL'}}}
            return {'ok':True,'data':{'task_id':'original-owned','status':'running'}}
        with self.environment(job):reply=self.submit('mountain-take',run)
        self.assertEqual(reply['error']['code'],'PROVIDER_PENDING')
        self.assertEqual(self.read(job)['state'],'accepted')
        self.assertEqual(sum('generate' in c for c in calls),1)
        self.assertEqual(calls[-1][-3:],['task','get','original-owned'])

    @provider_evidence(calls=1, submits=1)
    def test_late_rejection_settles_only_original_request_after_parent_lease_loss(self):
        job,_=self.fixture(state=None,running=True)
        def run(command):
            with db.tx() as cur:cur.execute('UPDATE media_jobs SET lease=%s WHERE id=%s',('replacement',job['id']))
            return {'ok':False,'error':{'code':'INVALID_ARGUMENT'}}
        with self.environment(job):self.submit('mountain-take',run)
        self.assertEqual(self.read(job)['state'],'rejected')
        self.assertEqual([row['stage'] for row in self.progress_rows(job)], ['provider_submitting'],
                         'Late refusal must not publish stale progress')
        with db.tx() as cur:
            cur.execute('SELECT status,lease FROM media_jobs WHERE id=%s',(job['id'],))
            self.assertEqual(cur.fetchone(),{'status':'running','lease':'replacement'})

    @provider_evidence(calls=2, operation='finish', rows=1)
    def test_late_reconciliation_cannot_reopen_definitively_rejected_request(self):
        job,key=self.fixture(state='unknown');old=recovery.claim_provider()
        # Legacy fixture is not scheduled; explicitly schedule this owned row.
        if old is None:
            with db.tx() as cur:cur.execute('UPDATE provider_attempts SET reconcile_at=NOW(6) WHERE job_id=%s',(job['id'],))
            old=recovery.claim_provider()
        self.assertIsNotNone(old)
        provider.remember(job,key,state='rejected',error='INVALID_ARGUMENT')
        self.assertFalse(recovery.finish_provider(old,{'ok':False,'error':{'code':'NETWORK_ERROR'}}))
        self.assertEqual(self.read(job)['state'],'rejected')

    @provider_evidence(calls=1, operation='remember', rows=1)
    def test_refusal_after_forced_release_keeps_release_state_and_adds_original_evidence(self):
        job,key=self.fixture(state='expired_unknown')
        provider.remember(job,key,state='rejected',error='PROVIDER_QUEUE_FULL',
                          receipt={'submission_error':{'http_status':429,'backend_code':'VIDEO_QUEUE_FULL'}})
        row=self.read(job)
        self.assertEqual(row['state'],'expired_unknown')
        self.assertEqual(db.decode(row['receipt'])['late_submission_rejection']['code'],'PROVIDER_QUEUE_FULL')


if __name__=='__main__':unittest.main(verbosity=2)

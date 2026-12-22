"""Real isolated SQL/process tests with injected original sandbox responses."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import subprocess
import sys
import time
from threading import Barrier, Thread
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'edit-worker'))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'experiments/video-agent'))
import aliyun
import check_provider_deletion as fixtures
from shared import db, sandbox_control, maintenance
from shared.errors import OperationError
from scripts.real_machine_hooks import DirectToolEvidence


from v6_research_hooks import OwnedRedis


class SandboxReconciliation(OwnedRedis, unittest.TestCase):
    setUp=fixtures.ProviderDeletion.setUp
    close_database=fixtures.ProviderDeletion.close_database
    fixture=fixtures.ProviderDeletion.fixture

    def job(self, *, allocated=True, expired=False):
        job,_=self.fixture(state=None,running=True)
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET kind='agent_edit',phase='allocating',sandbox_retries=0,"
                        'allocation_deadline=UNIX_TIMESTAMP()+180,sandbox_id=NULL WHERE id=%s',(job['id'],))
            cur.execute("INSERT INTO sandbox_agent_jobs(job_id) VALUES(%s)",(job['id'],))
            if allocated:
                cur.execute('INSERT INTO sandbox_allocation_attempts(job_id,attempt_no,allocation_token,sandbox_id,'
                            'expires_at,unconfirmed_until) VALUES(%s,0,%s,%s,UNIX_TIMESTAMP()+600,NOW(6)+INTERVAL %s SECOND)',
                            (job['id'],db.ident(),'original-sandbox',-1 if expired else 3600))
            cur.execute('SELECT * FROM media_jobs WHERE id=%s',(job['id'],))
            return cur.fetchone()

    def due(self, job, *, expire=False):
        with db.tx() as cur:
            cur.execute('UPDATE sandbox_allocation_attempts SET next_cleanup_at=NOW(6)'+
                        (',unconfirmed_until=NOW(6)-INTERVAL 1 SECOND' if expire else '')+' WHERE job_id=%s',(job['id'],))

    def test_exit_before_durable_identity_does_not_leave_cleanup_stuck(self):
        job=self.job(allocated=False)
        with patch.object(sandbox_control,'control') as call:
            self.assertTrue(aliyun.retire(job,require_confirmed=True))
        call.assert_not_called()

    def test_cleanup_failure_retains_before_deadline_and_releases_unknown_after(self):
        job=self.job()
        with patch.object(aliyun,'_configuration',return_value=('template',{})), \
             patch.object(sandbox_control,'control',side_effect=TimeoutError('bounded lookup')):
            self.assertFalse(aliyun.retire(job))
            self.assertEqual(aliyun.allocation(job)['state'],'retiring')
            self.due(job,expire=True)
            self.assertTrue(aliyun.retire(job))
        row=aliyun.allocation(job)
        self.assertEqual(row['state'],'expired_unknown')
        self.assertIsNotNone(row['review_at'])
        self.assertEqual(row['review_reason'],'sandbox_cleanup_unconfirmed')
        self.assertFalse(aliyun.retire(job,require_confirmed=True))

    def test_configuration_failure_cannot_hold_local_capacity_forever(self):
        job=self.job(expired=True)
        with patch.object(aliyun,'_configuration',side_effect=ValueError('missing configuration')):
            self.assertTrue(aliyun.retire(job))
        self.assertEqual(aliyun.allocation(job)['state'],'expired_unknown')

    def test_empty_inventory_never_authorizes_preparation_replay(self):
        job=self.job(expired=True)
        with db.tx() as cur:cur.execute('UPDATE sandbox_allocation_attempts SET sandbox_id=NULL WHERE job_id=%s',(job['id'],))
        with patch.object(aliyun,'_configuration',return_value=('template',{})), \
             patch.object(sandbox_control,'control',return_value={'ok':True,'ids':[],'deleted':[]}):
            self.assertFalse(aliyun.retire(job,require_confirmed=True))
        self.assertEqual(aliyun.allocation(job)['state'],'expired_unknown')

    def test_confirmed_deletion_allows_safe_recovery_and_queries_only_original(self):
        job=self.job()
        original=aliyun.allocation(job)
        with patch.object(aliyun,'_configuration',return_value=('template',{})), \
             patch.object(sandbox_control,'control',return_value={'ok':True,'ids':[],'deleted':['original-sandbox']}) as call:
            self.assertTrue(aliyun.retire(job,require_confirmed=True))
        self.assertEqual(call.call_args.args[1]['allocation_token'],original['allocation_token'])
        self.assertEqual(call.call_args.args[2],['original-sandbox'])
        self.assertEqual(aliyun.allocation(job)['state'],'retired')
        self.assertEqual(db.decode(aliyun.allocation(job)['cleanup_receipt'])['deleted_ids'],['original-sandbox'])

    def test_two_workers_claim_once_and_stale_result_is_fenced(self):
        job=self.job();barrier=Barrier(2)
        def claim():barrier.wait(timeout=10);return aliyun.claim_cleanup(job)
        with ThreadPoolExecutor(max_workers=2) as pool:rows=list(pool.map(lambda _:claim(),range(2)))
        claimed=[row for row in rows if row]
        self.assertEqual(len(claimed),1)
        old=claimed[0];self.due(job);new=aliyun.claim_cleanup(job)
        self.assertEqual(aliyun.finish_cleanup(old,{'ok':True,'deleted':['original-sandbox']}),'retiring')
        self.assertEqual(aliyun.finish_cleanup(new,{'ok':True,'deleted':['original-sandbox']}),'retired')

    def test_cleanup_backoff_cannot_be_bypassed_by_another_entrypoint(self):
        job=self.job();claimed=aliyun.claim_cleanup(job)
        aliyun.finish_cleanup(claimed,{'ok':False})
        self.assertIsNone(aliyun.claim_cleanup(job))
        with patch.object(sandbox_control,'control') as call:
            self.assertFalse(aliyun.retire(job))
        call.assert_not_called()

    def test_inventory_process_timeout_stays_original_request_observation(self):
        job=self.job()
        with patch.object(sandbox_control,'control',side_effect=subprocess.TimeoutExpired('python',.1)), \
             patch.object(aliyun.Sandbox,'create') as create:
            with self.assertRaises(OperationError) as caught:aliyun.inventory(job,{})
        self.assertEqual(caught.exception.failure.code,'sandbox_allocation_pending')
        self.assertEqual(caught.exception.failure.side_effect_state,'unknown')
        create.assert_not_called()

    def test_crashed_cleanup_claim_is_recovered_by_another_process(self):
        job=self.job()
        # Datetimes are not needed for the claim; pass only the original key.
        script="import sys;sys.path[:0]=['edit-worker','experiments/video-agent'];import aliyun;aliyun.claim_cleanup("+repr({'id':job['id'],'sandbox_retries':0})+")"
        subprocess.run([sys.executable,'-c',script],env=os.environ.copy(),check=True,timeout=10,capture_output=True)
        self.assertIsNone(aliyun.claim_cleanup(job))
        self.due(job)
        self.assertIsNotNone(aliyun.claim_cleanup(job))

    def test_duplicate_create_never_calls_provider_twice(self):
        job=self.job(allocated=False)
        with DirectToolEvidence(self._testMethodName, {'conversation_id':job['conversation_id'],
                'turn_id':job['turn_id'],'job_id':job['id']}) as evidence, \
                patch.object(aliyun.sandbox_create,'create',side_effect=TimeoutError('receipt lost')) as create:
            def failure(error):
                if isinstance(error,TimeoutError):
                    code,phase,side,reason='sandbox_create_receipt_timeout','sandbox_allocation','unknown','original_create_receipt_was_lost'
                else:
                    self.assertIsInstance(error,OperationError)
                    actual=error.failure
                    code,phase,side,reason=actual.code,actual.phase,actual.side_effect_state,actual.message
                return {'error_code':code,'error_phase':phase,'side_effect_state':side,'reason':reason,
                        'data':{'submit_count':create.call_count,'result_count':0}}
            def call():
                return evidence.call('aliyun.create_sandbox',lambda:aliyun.create_sandbox(job,timeout=600),
                    lambda _:self.fail('Unknown original allocation must not succeed'),failure=failure,
                    injection_point='original_sandbox_create_receipt_lost')
            with self.assertRaises(TimeoutError):call()
            original=aliyun.allocation(job)
            with self.assertRaises(OperationError) as caught:call()
            self.assertEqual(create.call_count,1)
            self.assertEqual(caught.exception.failure.side_effect_state,'unknown')
            row=aliyun.allocation(job)
            self.assertGreaterEqual((row['unconfirmed_until']-row['ctime']).total_seconds(),3599)
            def route():
                self.assertEqual([call['name'] for call in evidence.calls],['aliyun.create_sandbox']*2)
                return {'result_count':len(evidence.calls),'expected_count':2}
            def no_duplicate():
                self.assertEqual(create.call_count,1)
                self.assertEqual(row['id'],original['id']);self.assertEqual(row['allocation_token'],original['allocation_token'])
                return {'submit_count':create.call_count,'resource_count':1,'expected_count':1}
            def identity():
                metadata=create.call_args.args[0]['metadata']
                self.assertEqual(metadata,{'app':aliyun.APP,'job_id':job['id'],'allocation_token':row['allocation_token']})
                self.assertEqual(row['job_id'],job['id']);self.assertEqual(row['attempt_no'],job['sandbox_retries'])
                self.assertIsNone(row['sandbox_id']);self.assertEqual(row['state'],'active')
                return {'matched_count':1,'result_revision':row['attempt_no']}
            evidence.assertion('dedicated_tools_first',route)
            evidence.assertion('no_duplicate_side_effects',no_duplicate)
            evidence.assertion('original_identity_preserved',identity)

    def test_late_create_receipt_preserves_expired_identity_and_never_reopens(self):
        job=self.job(allocated=False)
        def create(options, **kwargs):
            with db.tx() as cur:
                cur.execute("UPDATE sandbox_allocation_attempts SET state='expired_unknown',review_at=NOW(6),"
                            "review_reason='sandbox_cleanup_unconfirmed' WHERE job_id=%s",(job['id'],))
            return SimpleNamespace(sandbox_id='late-original')
        with patch.object(aliyun.sandbox_create,'create',side_effect=create):
            with self.assertRaises(db.LeaseLost):aliyun.create_sandbox(job,timeout=600)
        row=aliyun.allocation(job)
        self.assertEqual((row['state'],row['sandbox_id']),('expired_unknown','late-original'))
        with db.tx() as cur:
            cur.execute('SELECT sandbox_id FROM media_jobs WHERE id=%s',(job['id'],))
            self.assertIsNone(cur.fetchone()['sandbox_id'])

    def test_known_cleanup_runs_before_broken_inventory_and_inventory_is_one_page(self):
        metadata={'app':aliyun.APP,'job_id':db.ident(),'allocation_token':db.ident()}
        with patch.object(aliyun.Sandbox,'kill') as kill, \
             patch.object(aliyun.Sandbox,'list',side_effect=TimeoutError('list unavailable')):
            reply=sandbox_control.execute({'operation':'retire','metadata':metadata,'known':['original'],'options':{}})
        kill.assert_called_once();self.assertFalse(reply['ok']);self.assertEqual(reply['deleted'],['original'])
        pager=Mock();pager.has_next=True;pager.next_items.return_value=[]
        with patch.object(aliyun.Sandbox,'list',return_value=pager):
            reply=sandbox_control.execute({'operation':'list','metadata':metadata,'known':[],'options':{}})
        self.assertFalse(reply['ok']);pager.next_items.assert_called_once()

    def test_control_process_total_deadline_and_output_are_bounded(self):
        original=sandbox_control.process.run
        def run(argv,**kwargs):return original([sys.executable,'-c','import time;time.sleep(30)'],**kwargs)
        with patch.object(sandbox_control.process,'run',side_effect=run),patch.object(sandbox_control,'value',return_value=.1):
            start=time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):sandbox_control.control('list',{},options={})
            self.assertLess(time.monotonic()-start,2)
        def flood(argv,**kwargs):return original([sys.executable,'-c',"print('x'*100000)"],**kwargs)
        with patch.object(sandbox_control.process,'run',side_effect=flood):
            with self.assertRaises(sandbox_control.process.OutputLimitExceeded):sandbox_control.control('list',{},options={})

    def test_real_sdk_control_process_uses_get_delete_only_and_original_metadata(self):
        calls=[]
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_GET(self):
                calls.append(('GET',self.path));self.send_response(200)
                self.send_header('Content-Length','2');self.end_headers();self.wfile.write(b'[]')
            def do_DELETE(self):
                calls.append(('DELETE',self.path));self.send_response(204);self.end_headers()
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=Thread(target=server.serve_forever,daemon=True);thread.start()
        metadata={'app':aliyun.APP,'job_id':db.ident(),'allocation_token':db.ident()}
        try:
            reply=sandbox_control.control('retire',metadata,['original'],options={
                'api_url':'http://127.0.0.1:'+str(server.server_port),'api_key':'fixture','validate_api_key':False})
        finally:server.shutdown();server.server_close();thread.join(timeout=2)
        self.assertTrue(reply['ok'],reply)
        self.assertEqual([method for method,_ in calls],['DELETE','GET'])
        self.assertIn(metadata['allocation_token'],calls[1][1])
        self.assertIn('limit=16',calls[1][1])

    def test_cleanup_releases_resource_projection_exactly_once_without_changing_failure(self):
        job=self.job(expired=True)
        with db.tx() as cur:
            cur.execute("UPDATE media_jobs SET status='failed',phase='cleanup',lease=NULL,lease_until=NULL,next_at=NOW(6) WHERE id=%s",(job['id'],))
            cur.execute("INSERT INTO media_resource_usage(resource,active_count) VALUES('sandbox',1) ON DUPLICATE KEY UPDATE active_count=1")
        with patch.object(aliyun,'_configuration',return_value=('template',{})), \
             patch.object(sandbox_control,'control',return_value={'ok':False}), \
             patch.object(aliyun.media,'started'):
            aliyun.cleanup();aliyun.cleanup()
        with db.tx() as cur:
            cur.execute('SELECT status,phase FROM media_jobs WHERE id=%s',(job['id'],))
            self.assertEqual(cur.fetchone(),{'status':'failed','phase':'done'})
            cur.execute("SELECT SUM(active_count) AS active_count FROM media_resource_usage WHERE resource='sandbox'")
            self.assertEqual(cur.fetchone()['active_count'],0)
        self.assertEqual(aliyun.allocation(job)['state'],'expired_unknown')

    def test_review_queue_has_bounded_snapshot_and_preserves_original_identity(self):
        from scripts.observe_external_reviews import page
        job=self.job(expired=True);attempt=aliyun.claim_cleanup(job);aliyun.finish_cleanup(attempt,{'ok':False})
        result=page(resource='sandbox',limit=1)
        self.assertEqual(result['records'][0]['allocation_token'],attempt['allocation_token'])
        with self.assertRaises(ValueError):page(resource='sandbox',limit=101)

    def test_migration_is_repeatable_and_old_columns_are_preserved(self):
        from scripts import migrate_sandbox_reconciliation as migration
        self.job()
        with db.connect(autocommit=True) as connection,connection.cursor() as cur:
            cur.execute('ALTER TABLE sandbox_allocation_attempts DROP INDEX ix_allocation_review,'
                        'DROP COLUMN cleanup_receipt,DROP COLUMN cleanup_token,DROP COLUMN unconfirmed_until,DROP COLUMN review_at,DROP COLUMN review_reason')
        with maintenance.offline(test_database=True):
            before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
            migration.apply();migration.apply()
            after=maintenance.data_fingerprints(columns={key:row['columns'] for key,row in before.items()},
                                               order_by={key:row['order'] for key,row in before.items()})
        self.assertEqual(before,after)


if __name__ == '__main__':
    from background_case_capture import install
    install(SandboxReconciliation)
    unittest.main(verbosity=2)

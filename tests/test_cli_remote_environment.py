"""Remote media CLIs receive the credentials and ledger identity they need."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from shared.business import _run_cli
from shared.business import MEDIA
from shared.errors import OPERATIONS


class RemoteCliEnvironment(unittest.TestCase):
    def job(self, kind):
        job = {'id':'a'*32, 'lease':'b'*32, 'kind':kind}
        if kind == 'reference_analyze':
            job['payload'] = {'_analysis':{'action':'create', 'model_call_limit':2, 'slots':{},
                'effective_settings':{'model':'frozen-analysis-model'}}}
        return job

    def test_reference_detail_http_failure_keeps_safe_status_and_host_identity(self):
        import json
        from shared import telemetry as obs
        from shared.business import _forward_child_line
        source = '''from shared import telemetry as obs
obs.event('reference.detail_unavailable', status=412, job_id='wrong-child-job',
    error_code='PRIVATE_CODE', reason='PRIVATE_BODY', response='PRIVATE_RESPONSE',
    response_diagnostic={'response_status':412,'content_type':'text/html','body':'PRIVATE',
                         'rejection':'bilibili_security_policy','response_bytes':100,'response_sha256':'a'*64},
    url='https://example.invalid/?token=PRIVATE_TOKEN', retry_limit=99)
for status in (True, '412', 200, 600, -1):
    obs.event('reference.detail_unavailable', status=status)
obs.event('reference.detail_unavailable_extra', status=412)
'''
        child = subprocess.run([sys.executable, '-c', source],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, 'XIAOBAI_SERVICE': 'edit-cli', 'XIAOBAI_LOG_LEVEL': 'INFO'},
            capture_output=True, text=True, check=True, timeout=10)
        with obs.bind(job_id='host-original-job'), self.assertLogs('xiaobai.events', level='INFO') as logged:
            for line in child.stderr.splitlines():
                _forward_child_line(line, 'reference-discover')
        self.assertEqual(len(logged.records), 1)
        self.assertEqual(logged.records[0].levelname, 'ERROR')
        failure = json.loads(logged.records[0].getMessage())
        self.assertEqual(failure['response_diagnostic']['rejection'], 'bilibili_security_policy')
        self.assertEqual(failure['job_id'], 'host-original-job')
        self.assertEqual({key: failure[key] for key in (
            'status', 'error_code', 'error_phase', 'side_effect_state', 'reason', 'retry_limit')},
            {'status': 412, 'error_code': 'reference_detail_http_error',
             'error_phase': 'reference_metadata', 'side_effect_state': 'none',
             'reason': 'bilibili_detail_http_non200', 'retry_limit': 0})
        self.assertNotIn('PRIVATE', json.dumps(failure))

    def test_image_thread_failure_is_forwarded_at_info(self):
        import json
        from shared.business import _forward_child_line
        from shared.failure_diagnostics import exception_chain
        try:
            raise RuntimeError('owned failure token=private https://example.invalid/private')
        except RuntimeError as error:
            detail=exception_chain(error)
        row={'service':'edit-cli','event':'generation.image_worker_failed',
             'design_id':'owned','error':{'code':'WORKER_EXCEPTION','reference':'owned'},'exceptions':detail}
        with patch('shared.business.obs.event') as logged:
            _forward_child_line(json.dumps(row),'run-generation')
        self.assertEqual(logged.call_args.args,('generation.image_worker_failed',))
        emitted=logged.call_args.kwargs
        self.assertEqual(emitted['exceptions'][0]['type'],'RuntimeError')
        self.assertTrue(emitted['exceptions'][0]['frames'])
        self.assertNotIn('private',str(emitted))
        # A real INFO-only child must preserve reconciliation evidence through
        # the parent whitelist, without exposing arbitrary response fields.
        source='''from shared import telemetry as obs
from shared.errors import safe_reason
with obs.bind(request_key='a'*64, provider_project_id='original-project', tier='primary'):
    obs.event('provider.submit.end',provider_node_id=77,status='unknown',error_code='UPSTREAM_ERROR',
        reason=safe_reason('upstream unavailable token=PRIVATE_TOKEN credential: "PRIVATE VALUE"'),
        prompt='PRIVATE_PROMPT',arbitrary='PRIVATE_BODY')
'''
        child=subprocess.run([sys.executable,'-c',source],cwd=Path(__file__).resolve().parents[1],
            env={**os.environ,'XIAOBAI_SERVICE':'edit-cli','XIAOBAI_LOG_LEVEL':'INFO'},
            capture_output=True,text=True,check=True,timeout=10)
        with self.assertLogs('xiaobai.events',level='INFO') as logged:
            for line in child.stderr.splitlines():_forward_child_line(line,'run-generation')
        emitted=json.loads(logged.records[0].getMessage())
        self.assertEqual((emitted['request_key'],emitted['provider_project_id'],emitted['tier'],emitted['provider_node_id']),
                         ('a'*64,'original-project','primary',77))
        self.assertIn('upstream unavailable',emitted['reason']);self.assertNotIn('PRIVATE',json.dumps(emitted))
        from shared.errors import safe_reason
        for text in ('token=PRIVATE','credential: PRIVATE','{"secret": "PRIVATE VALUE"}',
                     'access_key=PRIVATE','signature=PRIVATE','authorization="Bearer PRIVATE"',
                     'credential="first\nPRIVATE"','secret="first\\"PRIVATE"','token="first PRIVATE'):
            self.assertNotIn('PRIVATE',safe_reason(text))
        self.assertLessEqual(len(safe_reason('x'*100000)),280)
        source='''from shared import telemetry as obs
obs.event('video_review.receipt_unconfirmed',job_id='untrusted-child-identity',request_key='b'*32,
    error_code='video_review_receipt_unconfirmed',error_phase='result_storage',
    side_effect_state='completed',reason='original receipt failed token=PRIVATE_TOKEN',
    model_completed=True,used=1,limit=1,remaining_ms=1234,output_budget=8192,
    result_count=0,failed_attempt=2,retry_limit=1,response='PRIVATE_RESPONSE',prompt='PRIVATE_PROMPT')
obs.event('video_review.request_reserved',used=True,limit=-1,remaining_ms=2**64,
    output_budget={'private':'PRIVATE_BODY'},model_completed='PRIVATE_BODY')
obs.event('vision.end',vision_request_id='b'*32,error_code='vision_output_truncated',
    error_phase='image_analysis',side_effect_state='completed',finish_reason='length',response='PRIVATE_RESPONSE')
'''
        child=subprocess.run([sys.executable,'-c',source],cwd=Path(__file__).resolve().parents[1],
            env={**os.environ,'XIAOBAI_SERVICE':'edit-cli','XIAOBAI_LOG_LEVEL':'INFO'},
            capture_output=True,text=True,check=True,timeout=10)
        from shared import telemetry as obs
        with obs.bind(job_id='host-original-job'),self.assertLogs('xiaobai.events',level='INFO') as logged:
            for line in child.stderr.splitlines():_forward_child_line(line,'video-read')
        self.assertEqual(len(logged.records),3)
        self.assertEqual(logged.records[0].levelname,'ERROR')
        failure,invalid,vision_failure=[json.loads(record.getMessage()) for record in logged.records]
        self.assertEqual(failure['job_id'],'host-original-job')
        self.assertEqual((failure['request_key'],failure['error_phase'],failure['side_effect_state']),
                         ('b'*32,'result_storage','completed'))
        self.assertEqual({k:failure[k] for k in ('used','limit','remaining_ms','output_budget','result_count','failed_attempt','retry_limit')},
                         {'used':1,'limit':1,'remaining_ms':1234,'output_budget':8192,'result_count':0,'failed_attempt':2,'retry_limit':1})
        self.assertIs(failure['model_completed'],True)
        self.assertNotIn('PRIVATE',json.dumps([failure,invalid,vision_failure]))
        self.assertTrue({'used','limit','remaining_ms','output_budget','model_completed'}.isdisjoint(invalid))
        self.assertEqual((vision_failure['vision_request_id'],vision_failure['error_phase'],vision_failure['side_effect_state']),
                         ('b'*32,'image_analysis','completed'))
        self.assertEqual(vision_failure['finish_reason'],'length')

    def test_generation_cannot_launch_business_child(self):
        with tempfile.TemporaryDirectory() as folder, patch('shared.business.process.run') as launch:
            for op in ('run-generation', 'auth-status', 'project-init', 'project-rename', 'plan-authorize'):
                with self.assertRaisesRegex(ValueError, '直连'):
                    _run_cli([op], Path(folder), editing=True)
            with self.assertRaisesRegex(ValueError, '直连'):
                _run_cli(['run-get'], Path(folder), editing=True, job=self.job('run_generation'))
            launch.assert_not_called()

    def test_media_child_does_not_receive_old_generation_credentials(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, UPDREAM_API_KEY='private',
            XIAOBAI_PROVIDER_ACCOUNT_ID='private'), patch('shared.business.process.run') as launch:
            launch.return_value = SimpleNamespace(returncode=0,stdout=b'{"ok":true,"data":{}}',stderr=b'')
            _run_cli(['extract-qc'],Path(folder),editing=True,job=self.job('extract_qc'))
            env = launch.call_args.kwargs['env']
            self.assertNotIn('XIAOBAI_PROVIDER_ACCOUNT_ID',env)
            self.assertFalse(any(k.startswith('UPDREAM_') for k in env))

    def test_every_queued_media_operation_has_a_result_contract(self):
        self.assertEqual(MEDIA-set(OPERATIONS),set())

    def test_remote_model_cli_timeout_does_not_claim_request_was_unsent(self):
        from shared.errors import OperationError
        from shared.settings import DATA
        for kind in ('video_read','reference_analyze','reference_discover','image_search','extract_qc'):
            with self.subTest(kind=kind),tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder:
                timeout=subprocess.TimeoutExpired('owned-child',.01)
                with patch.dict(os.environ,{'BILIBILI_LLM_GATEWAY_API_KEY':'owned-fixture'}),\
                     patch('shared.business.process.run',side_effect=timeout) as execute:
                    with self.assertRaises(OperationError) as raised:
                        _run_cli([kind.replace('_','-')],Path(folder),editing=True,
                                 job=self.job(kind))
                failure=raised.exception.failure
                self.assertEqual(failure.code,'cli_timeout')
                self.assertEqual(failure.phase,'execution')
                self.assertFalse(failure.retryable)
                self.assertEqual(failure.side_effect_state,'none' if kind=='extract_qc' else 'unknown')
                self.assertEqual(execute.call_count,1)

    def test_reference_jobs_receive_real_gateway_and_database_environment(self):
        for kind,command in (
            ('reference_discover',['reference-discover','--query','test']),
            ('reference_analyze',['reference-analyze','--ref-id','ref_bv_test','--user-confirmed']),
        ):
            with self.subTest(kind=kind),tempfile.TemporaryDirectory() as folder:
                captured={}
                def execute(*args,**kwargs):
                    captured.update(kwargs['env'])
                    return SimpleNamespace(returncode=0,stdout=b'{"ok":true,"data":{}}',stderr=b'')
                job=self.job(kind)
                environment={
                    'XIAOBAI_BILI_SEARCH_DETAIL_ENABLED':'0',
                    'BILIBILI_LLM_GATEWAY_API_KEY':'real-test-credential',
                    'XIAOBAI_VISION_MODEL':'qwen3.8-flash',
                    'XIAOBAI_DB_HOST':'mysql.test',
                    'XIAOBAI_DB_NAME':'xiaobai',
                    'XIAOBAI_DB_USER':'tester',
                    'XIAOBAI_DB_PASSWORD':'secret',
                }
                with patch.dict(os.environ,environment),patch('shared.business.process.run',side_effect=execute):
                    _run_cli(command,Path(folder),editing=True,job=job)
                self.assertEqual(captured['XIAOBAI_SERVICE'],'edit-cli')
                self.assertEqual(captured['XIAOBAI_BILI_SEARCH_DETAIL_ENABLED'],'0')
                self.assertEqual(captured['XIAOBAI_MEDIA_JOB_ID'],job['id'])
                self.assertEqual(captured['XIAOBAI_MEDIA_JOB_LEASE'],job['lease'])
                if kind == 'reference_analyze':
                    self.assertEqual(captured['XIAOBAI_ANALYSIS_FROZEN_MODEL'],'frozen-analysis-model')
                self.assertEqual(captured['BILIBILI_LLM_GATEWAY_API_KEY'],'real-test-credential')
                self.assertEqual(captured['XIAOBAI_VISION_MODEL'],'qwen3.8-flash')
                self.assertEqual(captured['XIAOBAI_DB_HOST'],'mysql.test')

    def test_child_interpreter_reads_host_asr_and_reference_budgets(self):
        import json
        from shared.settings import DATA,ROOT
        from shared.runtime_config import value
        budgets={'ASR_TIMEOUT_SECONDS':121,'ASR_MAX_DURATION_SECONDS':321,
                 'ASR_MEMORY_BYTES':1024**3,'ASR_CPU_THREADS':2,
                 'ASR_OUTPUT_BYTES':131072,'ASR_SEGMENT_LIMIT':123,
                 'REFERENCE_ANALYSIS_MODEL_CALL_LIMIT':2,'REFERENCE_ANALYSIS_TIMEOUT_SECONDS':1200}
        for kind in ('video_read','reference_analyze','post_assemble'):
            names=[name for name in budgets if name.startswith('ASR_') or kind=='reference_analyze']
            script='from shared.runtime_config import value; import json; print(json.dumps({"ok":True,"data":{n:value(n) for n in '+repr(names)+'}}))'
            def child(*args,**kwargs):
                return subprocess.run([sys.executable,'-c',script],cwd=ROOT,env=kwargs['env'],
                                      capture_output=True,check=True,timeout=10)
            with self.subTest(kind=kind),tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder:
                with patch.dict(os.environ,{'XIAOBAI_'+key:str(raw) for key,raw in budgets.items()}),\
                     patch.dict(os.environ,{'BILIBILI_LLM_GATEWAY_API_KEY':'owned-fixture'}),\
                     patch('shared.business.process.run',side_effect=child) as execute:
                    received=_run_cli([kind.replace('_','-')],Path(folder),editing=True,
                                      job=self.job(kind))
                    self.assertEqual(received,{name:value(name) for name in names})
                    self.assertEqual(received,{name:budgets[name] for name in names})
                    self.assertEqual(execute.call_count,1)


if __name__=='__main__':unittest.main()

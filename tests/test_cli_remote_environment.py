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
from shared.provider import response_reason
with obs.bind(request_key='a'*64, provider_project_id='original-project', tier='primary'):
    obs.event('provider.submit.end',provider_node_id=77,status='unknown',error_code='UPSTREAM_ERROR',
        reason=response_reason({'error':{'data':{'detail':'upstream unavailable token=PRIVATE_TOKEN credential: "PRIVATE VALUE"'}}}),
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
        from shared.provider import response_reason
        self.assertEqual(response_reason({'error':{'detail':'service rejected prompt="PRIVATE_PROMPT"'}}),'service rejected')

    def test_generation_child_inherits_actual_provider_budgets(self):
        with tempfile.TemporaryDirectory() as folder:
            captured={}
            def execute(*args,**kwargs):
                captured.update(kwargs['env'])
                return SimpleNamespace(returncode=0,stdout=b'{"ok":true,"data":{}}',stderr=b'')
            values={'XIAOBAI_PROVIDER_INFLIGHT_LIMIT':'17','XIAOBAI_PROVIDER_REQUESTS_PER_MINUTE':'7',
                    'XIAOBAI_PROVIDER_ASSET_RECOVERY_PAGES':'3','XIAOBAI_GENERATION_CONCURRENCY':'5'}
            with patch.dict(os.environ,values),patch('shared.business.process.run',side_effect=execute):
                _run_cli(['run-generation'],Path(folder),editing=True,
                         job={'id':'a'*32,'lease':'b'*32,'kind':'run_generation'})
            self.assertEqual({k:captured[k] for k in values},values)

    def test_every_queued_media_operation_has_a_result_contract(self):
        self.assertEqual(MEDIA-set(OPERATIONS),set())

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
                job={'id':'a'*32,'lease':'b'*32,'kind':kind}
                environment={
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
                self.assertEqual(captured['XIAOBAI_MEDIA_JOB_ID'],job['id'])
                self.assertEqual(captured['XIAOBAI_MEDIA_JOB_LEASE'],job['lease'])
                self.assertEqual(captured['BILIBILI_LLM_GATEWAY_API_KEY'],'real-test-credential')
                self.assertEqual(captured['XIAOBAI_VISION_MODEL'],'qwen3.8-flash')
                self.assertEqual(captured['XIAOBAI_DB_HOST'],'mysql.test')


if __name__=='__main__':unittest.main()

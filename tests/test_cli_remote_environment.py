"""Remote media CLIs receive the credentials and ledger identity they need."""

import os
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

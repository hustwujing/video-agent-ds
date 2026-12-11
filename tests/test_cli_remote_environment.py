"""Remote media CLIs receive the credentials and ledger identity they need."""

import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from shared.business import _run_cli


class RemoteCliEnvironment(unittest.TestCase):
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

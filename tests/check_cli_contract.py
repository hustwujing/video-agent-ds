"""Real CLI parser and owner process; Worker side effects use explicit fixtures."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from shared import business
from shared.errors import OperationError
from shared.settings import DATA, ROOT

sys.path.insert(0, str(ROOT / 'edit-worker'))
spec = importlib.util.spec_from_file_location('cli_contract_worker', ROOT / 'edit-worker/main.py')
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class CLIContract(unittest.TestCase):
    def parse(self, arguments, *_args, **_kwargs):
        # Parse the actual command, then exit before any provider or business call.
        code = """import argparse,json,sys
original=argparse.ArgumentParser.parse_args
def parse(self,*args,**kwargs):
 value=original(self,*args,**kwargs)
 print(json.dumps(vars(value)));raise SystemExit(0)
argparse.ArgumentParser.parse_args=parse
from core.cli import main
main()
"""
        run = subprocess.run([sys.executable, '-c', code, *arguments], cwd=ROOT,
            env={**os.environ, 'PYTHONPATH': os.pathsep.join(map(str, (ROOT/'experiments/video-agent', ROOT)))},
            capture_output=True, text=True, timeout=20)
        self.assertEqual(run.returncode, 0, run.stderr)
        return json.loads(run.stdout)

    def dispatch(self, kind, payload, run_id='owned-plan'):
        with tempfile.TemporaryDirectory(dir=DATA/'tmp', prefix='cli-contract-') as directory:
            with patch.object(worker, 'stage_workspace'), patch.object(worker.media, 'inputs', return_value=[]), \
                    patch.object(worker.media, 'progress'), patch.object(worker.media, 'phase'), \
                    patch.object(worker.provider, 'recorded_project', return_value=None), \
                    patch('shared.generation_scope.stage_execution'), \
                    patch.object(worker, 'run_cli', side_effect=self.parse):
                return worker.process({'id':'owned-job', 'kind':kind, 'conversation_id':'owned-conversation',
                    'payload':payload, 'run_id':run_id, 'processing_started_at':time.time()*1000}, Path(directory), object(), {})

    def test_reference_commands_ignore_incidental_plan_identity(self):
        discover = self.dispatch('reference_discover', {'query':'owned query', 'scope':'character', 'max_candidates':6})
        analyze = self.dispatch('reference_analyze', {'ref_id':'owned-reference', 'user_confirmed':True})
        self.assertNotIn('run_id', discover)
        self.assertNotIn('run_id', analyze)
        self.assertEqual(discover['query'], 'owned query')
        self.assertTrue(analyze['user_confirmed'])

    def test_run_scoped_media_commands_keep_their_plan_identity(self):
        cases = {'run_generation':{'phase':'design'}, 'media_preprocess':{}, 'extract_qc':{},
                 'video_read':{'source':'owned-shot'}, 'extract_style_frame':{'source':'owned-shot'},
                 'post_assemble':{}}
        for kind, payload in cases.items():
            with self.subTest(kind=kind):
                self.assertEqual(self.dispatch(kind, payload)['run_id'], 'owned-plan')

    def test_reference_analysis_uses_original_deadline_including_preparation(self):
        job={'id':'owned-job','kind':'reference_analyze','conversation_id':'owned-conversation',
             'payload':{'ref_id':'owned-reference','user_confirmed':True},'run_id':None,
             'processing_started_at':1_000_000}
        with patch.object(worker.media,'inputs',return_value=[]), patch.object(worker.media,'progress'), \
                patch.object(worker.media,'phase'), patch.object(worker,'stage_workspace'), \
                patch.object(worker,'run_cli',return_value={'ok':True}) as cli, \
                patch.dict(os.environ,{'XIAOBAI_REFERENCE_ANALYSIS_TIMEOUT_SECONDS':'900'}), \
                patch.object(worker,'time',Mock(time=Mock(side_effect=[1180,1200]))):
            self.assertEqual(worker.process(job,Path('/owned'),object(),{}),{'ok':True})
            self.assertEqual(cli.call_args.kwargs['timeout'],700)

    def test_expired_or_unidentified_analysis_never_stages_or_launches_cli(self):
        for started,code in ((None,'reference_analysis_start_missing'),(1_000_000,'reference_analysis_timeout')):
            with self.subTest(started=started), patch.object(worker,'stage_workspace') as stage, \
                    patch.object(worker,'run_cli') as cli, patch.object(worker.time,'time',return_value=1901), \
                    patch.dict(os.environ,{'XIAOBAI_REFERENCE_ANALYSIS_TIMEOUT_SECONDS':'900'}):
                with self.assertRaises(OperationError) as caught:
                    worker.process({'id':'owned-job','kind':'reference_analyze','conversation_id':'owned-conversation',
                        'payload':{},'run_id':None,'processing_started_at':started},Path('/owned'),object(),{})
                self.assertEqual(caught.exception.failure.code,code)
                self.assertEqual(caught.exception.failure.side_effect_state,'unknown')
                stage.assert_not_called();cli.assert_not_called()
                if started is not None:
                    self.assertIn('901.0',caught.exception.failure.message)
                    self.assertIn('900',caught.exception.failure.message)

    def test_real_owner_cli_preserves_argument_diagnostic(self):
        with tempfile.TemporaryDirectory(dir=DATA/'tmp', prefix='cli-error-') as directory:
            root=Path(directory);workspace=root/('c'*32);workspace.mkdir();library=root/'library';library.mkdir()
            with patch.object(business, 'current', return_value=library):
                with self.assertRaises(OperationError) as caught:
                    business._run_cli(['reference-discover', '--run-id', 'private-owned-plan'], workspace, timeout=20)
            failure=caught.exception.failure
            self.assertEqual((failure.code, failure.phase, failure.side_effect_state),
                             ('cli_arguments_invalid', 'input_validation', 'none'))
            self.assertIn('--run-id', failure.message)
            self.assertNotIn('private-owned-plan', failure.message)
            self.assertFalse(failure.retryable)


if __name__=='__main__':
    unittest.main(verbosity=2)

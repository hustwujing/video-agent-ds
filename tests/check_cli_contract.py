"""Real CLI parser and owner process; Worker side effects use explicit fixtures."""
from contextlib import ExitStack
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
import video_analysis_job as analysis
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db
from v6_generation_process_evidence import failure as observed_failure


class CLIContract(unittest.TestCase):
    def _callTestMethod(self, method):
        expected = {
            'test_reference_commands_ignore_incidental_plan_identity':
                ['reference-discover','reference-analyze','reference-analyze'],
            'test_reference_analysis_uses_original_deadline_including_preparation':['reference-analyze']*2,
            'test_run_scoped_media_commands_keep_their_plan_identity':
                ['media-preprocess','extract-qc','video-read','extract-style-frame','post-assemble'],
            'test_expired_or_unidentified_analysis_never_stages_or_launches_cli':['worker.deadline']*2,
            'test_real_owner_cli_preserves_argument_diagnostic':['core.owner_exec'],
        }[self._testMethodName]
        with DirectToolEvidence(self._testMethodName,{'execution_id':db.ident()}) as evidence:
            self.evidence = evidence
            method()
            def route():
                self.assertEqual([r['name'] for r in evidence.calls],expected)
                return {'matched_count':len(expected)}
            def identity():
                self.assertTrue(all(r['execution_id']==evidence.identities['execution_id'] for r in evidence.calls))
                self.assertEqual(len({r['call_id'] for r in evidence.calls}),len(expected))
                return {'matched_count':len(evidence.calls)}
            def no_submits():
                self.assertFalse(any(item['event']=='provider.submit.start' for item in evidence.collector.observations))
                self.assertEqual(len(evidence.calls),len(expected))
                self.assertEqual(sum(c['outcome']=='failed' for c in evidence.calls),
                                 len(expected) if expected[0] in ('worker.deadline','core.owner_exec') else 0)
                return {'result_count':len(evidence.calls)}
            evidence.assertion('dedicated_tools_first',route)
            evidence.assertion('no_duplicate_side_effects',no_submits)
            evidence.assertion('original_identity_preserved',identity)

    def parse(self, arguments, *_args, **_kwargs):
        return self.evidence.call(arguments[0],lambda:self.parse_command(arguments),
            lambda result:{'result_category':result['cmd'],'result_count':len(result)})

    def parse_command(self, arguments):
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
                    patch('shared.generation_scope.stage_execution'), \
                    patch.object(worker, 'run_cli', side_effect=self.parse):
                return worker.process({'id':'owned-job', 'kind':kind, 'conversation_id':'owned-conversation',
                    'payload':payload, 'run_id':run_id, 'processing_started_at':time.time()*1000}, Path(directory), object(), {})

    def analysis_commands(self):
        scope = {'task_id':db.ident(),'revision':1,'operation':{},'model_call_limit':1,'action':'create','slots':{},
                 'source':{'ref_id':'owned-reference','record_path':'ref.json','record_ref':{}},
                 'observed_source':None,'effective_settings':{}}
        job = {'id':'owned-job','kind':'reference_analyze','conversation_id':'owned-conversation',
               'payload':{'_analysis':scope},'run_id':'incidental','processing_started_at':1_000_000}
        commands = []
        def save_prepared(current, prepared, observed):
            self.assertIs(current,job)
            scope['prepared'] = prepared
        def cli(command, root, *, timeout, **kw):
            self.assertIs(kw['job'],job)
            parsed = self.parse(command)
            commands.append((parsed,timeout))
            if parsed['prepare_only']:
                self.assertEqual(parsed['ref_id'],'owned-reference')
                return {'status':'prepared'}
            self.assertEqual(parsed['ref_id'],'analysis_'+scope['task_id']+'_r1')
            frozen = json.loads(Path(parsed['prepared_input']).read_text())
            self.assertEqual(frozen['prepared']['research_ref_id'],parsed['ref_id'])
            path = root/'runs/_research'/(parsed['ref_id']+'.analysis.json')
            path.parent.mkdir(parents=True)
            path.write_text('{}')
            return {'ok':True}
        with tempfile.TemporaryDirectory(dir=DATA/'tmp') as folder, ExitStack() as stack:
            stack.enter_context(patch.object(worker.media,'progress'))
            stack.enter_context(patch.object(worker.media,'phase'))
            stack.enter_context(patch.object(worker,'time',Mock(time=Mock(return_value=1180))))
            stack.enter_context(patch.object(analysis,'time',return_value=1180))
            stack.enter_context(patch.object(analysis,'monotonic',side_effect=[0,10,20]))
            stack.enter_context(patch.dict(os.environ,{'XIAOBAI_REFERENCE_ANALYSIS_TIMEOUT_SECONDS':'900'}))
            stack.enter_context(patch.object(analysis.Execution,'transfer'))
            stack.enter_context(patch.object(analysis.video_analysis,'record_prepared',side_effect=save_prepared))
            stack.enter_context(patch.object(analysis,'run_cli',side_effect=cli))
            archive = stack.enter_context(patch.object(analysis.Execution,'archive',return_value={'ok':True}))
            self.assertEqual(worker.process(job,Path(folder),object(),{}),{'ok':True})
            archive.assert_called_once_with({'ok':True},{})
        return commands

    def test_reference_commands_ignore_incidental_plan_identity(self):
        discover = self.dispatch('reference_discover', {'query':'owned query', 'scope':'character', 'max_candidates':6})
        self.assertNotIn('run_id', discover)
        self.assertEqual(discover['query'], 'owned query')
        for analyze,_ in self.analysis_commands():
            self.assertNotIn('run_id', analyze)
            self.assertTrue(analyze['user_confirmed'])

    def test_run_scoped_media_commands_keep_their_plan_identity(self):
        with self.assertRaisesRegex(ValueError, '异步直连执行器'):
            self.dispatch('run_generation', {'phase':'design'})
        with self.assertRaisesRegex(ValueError, '通用执行池'):
            worker.execute_pinned_job({'kind':'run_generation'})
        cases = {'media_preprocess':{}, 'extract_qc':{},
                 'video_read':{'source':'owned-shot'}, 'extract_style_frame':{'source':'owned-shot'},
                 'post_assemble':{}}
        for kind, payload in cases.items():
            with self.subTest(kind=kind):
                self.assertEqual(self.dispatch(kind, payload)['run_id'], 'owned-plan')

    def test_reference_analysis_uses_original_deadline_including_preparation(self):
        self.assertEqual([timeout for _,timeout in self.analysis_commands()],[710,700])

    def test_expired_or_unidentified_analysis_never_stages_or_launches_cli(self):
        for started,code in ((None,'reference_analysis_start_missing'),(1_000_000,'reference_analysis_timeout')):
            with self.subTest(started=started), patch.object(worker,'stage_workspace') as stage, \
                    patch.object(analysis.Execution,'transfer') as transfer, patch.object(analysis.Execution,'run') as execute, \
                    patch.object(analysis,'run_cli') as cli, patch.object(worker,'time',Mock(time=Mock(return_value=1901))), \
                    patch.dict(os.environ,{'XIAOBAI_REFERENCE_ANALYSIS_TIMEOUT_SECONDS':'900'}):
                with self.assertRaises(OperationError) as caught:
                    self.evidence.call('worker.deadline',lambda:worker.process(
                        {'id':'owned-job','kind':'reference_analyze','conversation_id':'owned-conversation',
                        'payload':{},'run_id':None,'processing_started_at':started},Path('/owned'),object(),{}),
                        lambda _:self.fail('deadline bypass'),failure=observed_failure,injection_point=self._testMethodName)
                self.assertEqual(caught.exception.failure.code,code)
                self.assertEqual(caught.exception.failure.side_effect_state,'unknown')
                stage.assert_not_called()
                transfer.assert_not_called()
                execute.assert_not_called()
                cli.assert_not_called()
                if started is not None:
                    self.assertIn('901.0',caught.exception.failure.message)
                    self.assertIn('900',caught.exception.failure.message)

    def test_real_owner_cli_preserves_argument_diagnostic(self):
        with tempfile.TemporaryDirectory(dir=DATA/'tmp', prefix='cli-error-') as directory:
            root=Path(directory);workspace=root/('c'*32);workspace.mkdir();library=root/'library';library.mkdir()
            with patch.object(business, 'current', return_value=library):
                with self.assertRaises(OperationError) as caught:
                    self.evidence.call('core.owner_exec',lambda:business._run_cli(
                            ['reference-discover', '--run-id', 'private-owned-plan'],workspace,timeout=20),
                            lambda _:self.fail('invalid CLI accepted'),failure=observed_failure,
                            injection_point=self._testMethodName)
            failure=caught.exception.failure
            self.assertEqual((failure.code, failure.phase, failure.side_effect_state),
                             ('cli_arguments_invalid', 'input_validation', 'none'))
            self.assertIn('--run-id', failure.message)
            self.assertNotIn('private-owned-plan', failure.message)
            self.assertFalse(failure.retryable)


if __name__=='__main__':
    unittest.main(verbosity=2)

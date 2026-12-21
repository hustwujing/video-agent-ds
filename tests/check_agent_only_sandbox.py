"""Owned SQL and real child processes enforce Agent-only custom execution."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
from types import SimpleNamespace
import unittest

import check_real_machine_expansion as lab
from shared import db, edit_runtime, media, task_contract, telemetry, turns
from shared.errors import OperationError, from_exception
from shared.settings import DATA, ROOT
from tools import BY_NAME, Tools
from scripts.real_machine_hooks import DirectToolEvidence
from v6_research_hooks import OwnedRedis


class AgentOnlySandbox(lab.RealMySQL):
    @classmethod
    def setUpClass(cls):
        class Cache(OwnedRedis):
            pass
        Cache.setUpClass()
        cls.addClassCleanup(Cache.tearDownClass)
        super().setUpClass()
        os.environ.update(XIAOBAI_REDIS_URL=Cache.redis_url, XIAOBAI_SANDBOX_HARNESSES='deepseek',
                          XIAOBAI_SANDBOX_MODEL_DEEPSEEK='controlled')

    def setUp(self):
        os.environ['XIAOBAI_LIBRARY_SYNC_ENABLED'] = '0'
        self.uid, self.cid, self.tid, self.lease = self.conversation(lease=True)
        self.raw_turn(self.uid, self.cid, self.tid, status='running')
        self.folder = tempfile.TemporaryDirectory(dir=DATA/'tmp', prefix='agent-only-')
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        os.environ['XIAOBAI_REDIS_PREFIX'] = 'agent-only:' + self.cid
        self.observed = []
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName,
            {'conversation_id':self.cid, 'turn_id':self.tid}))

    def invoke(self, name, operation):
        def summary(value):
            rows = value if isinstance(value,list) else [value]
            if name!='sandbox.stage_runner':
                self.observed.extend(row['job_id'] for row in rows)
            return dict(result_category='runtime_profile' if name=='sandbox.stage_runner' else 'job_receipt',
                        result_count=len(rows))

        def failure(exc):
            if isinstance(exc,ValueError):
                code,phase = 'invalid_input','input_validation'
            elif isinstance(exc,db.LeaseLost):
                code,phase = 'lease_lost','ownership'
            elif isinstance(exc,OperationError):
                code,phase = exc.failure.code,exc.failure.phase
            else:
                return {}
            return dict(error_code=code,error_phase=phase,reason=code,data=dict(result_count=0))

        return self.trace.call(name,operation,summary,failure=failure,injection_point=self._testMethodName)

    def tearDown(self):
        path, receipts = {
            'test_retired_tool_and_direct_submission_cannot_create_tasks':
                (['run_edit_script','media.edit_script','media.unknown_execution'],0),
            'test_checkpoint_refresh_directs_custom_work_to_agent_without_code_fields':(['run_sandbox_task'],1),
            'test_parallel_duplicate_agent_submissions_keep_one_job_and_cancel_releases':
                (['media.concurrent_submit','media.submit'],5),
            'test_expired_lease_does_not_admit_agent_task':(['media.submit'],0),
            'test_historical_failed_script_callback_cannot_create_new_agent_task':(['run_sandbox_task'],0),
            'test_arbitrary_attachment_identity_survives_agent_admission':(['media.submit'],1),
            'test_missing_optional_media_tools_does_not_block_agent_preparation':(['sandbox.stage_runner'],0),
        }[self._testMethodName]
        with db.tx() as cur:
            cur.execute('SELECT id,kind,turn_id,status FROM media_jobs WHERE conversation_id=%s LIMIT 2',(self.cid,))
            rows = cur.fetchall()

        def identity():
            self.assertEqual(len(self.observed),receipts)
            self.assertEqual(set(self.observed),{row['id'] for row in rows})
            self.assertTrue(all(row['turn_id']==self.tid and row['kind']=='agent_edit' for row in rows))
            return dict(result_count=len(rows),matched_count=len(self.observed))

        def route():
            self.assertEqual([call['name'] for call in self.trace.calls],path)
            outcome = 'completed' if receipts or path==['sandbox.stage_runner'] else 'failed'
            self.assertEqual([call['outcome'] for call in self.trace.calls],[outcome]*len(path))
            return dict(matched_count=len(self.trace.calls),expected_count=len(path))

        def unique():
            self.assertEqual(len(rows),int(bool(receipts)))
            self.assertTrue(all(row['status']=='cancelled' for row in rows))
            return dict(resource_count=len(rows),expected_count=int(bool(receipts)))

        self.trace.assertion('original_identity_preserved',identity)
        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',unique)


    def spec(self, **changes):
        return {'title': 'owned Agent task', 'instruction': '核验当前环境并汇报实际结果',
                'input_mode': 'none', 'result_mode': 'text', 'expected_artifacts': [], 'continue_after': True, **changes}

    def submit(self, **changes):
        return media.submit(self.cid, self.lease, self.tid, 'agent_edit', '', self.spec(**changes))

    def assert_empty(self):
        with db.tx() as cur:
            for query in ('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1',
                          "SELECT seq FROM conversation_events WHERE conversation_id=%s AND kind='job.queued' LIMIT 1"):
                cur.execute(query, (self.cid,)); self.assertIsNone(cur.fetchone())

    def test_retired_tool_and_direct_submission_cannot_create_tasks(self):
        self.assertNotIn('run_edit_script', BY_NAME)
        tool = Tools({'id': self.cid, 'lease': self.lease}, {'id': self.tid}, self.root)
        with telemetry.bind(error_phase='input_validation',reason='invalid_input'), self.assertRaisesRegex(
                ValueError, 'run_sandbox_task'):
            self.invoke('run_edit_script',lambda:tool.call('run_edit_script',
                {'code': 'raise RuntimeError("must not execute")'}))
        for kind in ('edit_script', 'unknown_execution'):
            with self.assertRaises(ValueError) as caught:
                self.invoke('media.'+kind,lambda:media.submit(self.cid, self.lease, self.tid,
                                                            kind, '', {'code': 'print(1)'}))
            failure = from_exception(caught.exception)
            self.assertEqual((failure.code, failure.phase, failure.side_effect_state),
                             ('invalid_input', 'input_validation', 'none'))
        self.assert_empty()

    def test_checkpoint_refresh_directs_custom_work_to_agent_without_code_fields(self):
        text = task_contract.director_input('继续处理')
        self.assertIn('旧 run_edit_script 工具已移除', text)
        self.assertIn('沙箱 Agent', text)
        self.assertNotIn('code', BY_NAME['run_sandbox_task']['properties'])
        tool = Tools({'id': self.cid, 'lease': self.lease}, {'id': self.tid}, self.root)
        result = self.invoke('run_sandbox_task',lambda:tool.call('run_sandbox_task', self.spec()))
        with db.tx() as cur:
            cur.execute('SELECT kind,payload FROM media_jobs WHERE id=%s', (result['job_id'],))
            row = cur.fetchone()
            self.assertEqual(row['kind'], 'agent_edit')
            payload = db.decode(row['payload'])
            self.assertNotIn('code',payload)
            self.assertEqual((payload['harness'],payload['model']),('deepseek','controlled'))
            media.cancel(cur, self.cid, result['job_id'])

    def test_parallel_duplicate_agent_submissions_keep_one_job_and_cancel_releases(self):
        barrier = Barrier(4)
        def submit(_):
            barrier.wait(10)
            return self.submit()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = self.invoke('media.concurrent_submit',lambda:list(pool.map(submit, range(4),timeout=20)))
        self.assertEqual(len({row['job_id'] for row in results}), 1)
        jid = results[0]['job_id']
        from shared.runtime_config import value
        with db.tx() as cur:
            cur.execute('SELECT requests_left,tokens_left FROM sandbox_agent_jobs WHERE job_id=%s LIMIT 1',
                        (jid,))
            self.assertEqual(cur.fetchone(), {'requests_left': value('SANDBOX_REQUEST_BUDGET'),
                                              'tokens_left': value('SANDBOX_TOKEN_BUDGET')})
            self.assertEqual(media.cancel(cur, self.cid, jid), 'cancelled')
            cur.execute('SELECT job_id FROM media_job_queue WHERE job_id=%s AND is_deleted=0', (jid,))
            self.assertIsNone(cur.fetchone())
        self.assertEqual(self.invoke('media.submit',self.submit), {'job_id': jid, 'status': 'cancelled'})

    def test_expired_lease_does_not_admit_agent_task(self):
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (self.cid,))
        with self.assertRaises(db.LeaseLost): self.invoke('media.submit',self.submit)
        self.assert_empty()

    def test_historical_failed_script_callback_cannot_create_new_agent_task(self):
        tool = Tools({'id': self.cid, 'lease': self.lease}, {'id': self.tid}, self.root)
        tool.request = {'kind': 'edit_script', 'status': 'failed'}
        with self.assertRaises(OperationError) as caught:
            self.invoke('run_sandbox_task',lambda:tool.call('run_sandbox_task', self.spec()))
        self.assertEqual(caught.exception.failure.code, 'sandbox_retry_requires_user')
        self.assert_empty()

    def test_arbitrary_attachment_identity_survives_agent_admission(self):
        aid = db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO assets(id,conversation_id,name,media_type,object_ref) VALUES(%s,%s,'no-extension','application/octet-stream',%s)",
                        (aid, self.cid, db.encode({'size': 0, 'sha256': hashlib.sha256(b'').hexdigest()})))
        result = self.invoke('media.submit',lambda:self.submit(input_mode='selected',
            input_refs=[{'ref': 'asset:'+aid, 'role': 'source'}]))
        with db.tx() as cur:
            cur.execute('SELECT payload FROM media_jobs WHERE id=%s', (result['job_id'],))
            self.assertEqual(db.decode(cur.fetchone()['payload'])['input_refs'][0]['ref'], 'asset:'+aid)
            media.cancel(cur, self.cid, result['job_id'])

    def test_missing_optional_media_tools_does_not_block_agent_preparation(self):
        import aliyun
        staged = {}
        class Files:
            def make_dir(self, path, **kwargs): pass
            def write(self, path, content, **kwargs): staged[path] = content
        class Commands:
            def run(self, command, **kwargs):
                return SimpleNamespace(stdout=json.dumps({'ffmpeg': None, 'probe_status': {'ffmpeg': 'missing'}}))
        result = self.invoke('sandbox.stage_runner',lambda:aliyun.stage_runner(
            SimpleNamespace(files=Files(), commands=Commands()), 'owned-no-media'))
        self.assertEqual(result['probe_status']['ffmpeg'], 'missing')
        self.assertIsNone(result['ffmpeg'])
        self.assertEqual(len(staged), 2)
        with db.tx() as cur:
            cur.execute('SELECT capabilities FROM edit_runtime_profiles WHERE template=%s AND runner=%s',
                        ('owned-no-media', result['runner']))
            self.assertEqual(db.decode(cur.fetchone()['capabilities'])['probe_status']['ffmpeg'], 'missing')


class AgentEnvironment(unittest.TestCase):
    def child(self, code, **extra):
        with tempfile.TemporaryDirectory(dir=DATA/'tmp', prefix='agent-reference-') as folder:
            root = Path(folder)
            for name, raw in edit_runtime.bundle()[0].items(): (root/name).write_bytes(raw)
            trace = self.enterContext(DirectToolEvidence(self._testMethodName,{'execution_id':root.name}))
            calls = []
            def invoke():
                calls.append(root)
                return subprocess.run([sys.executable, '-c', code], cwd=root,
                    env={**os.environ, 'PYTHONPATH': os.pathsep.join((str(root), str(ROOT/'sandbox-runtime'),
                        str(ROOT/'shared'))), **extra}, capture_output=True, text=True, timeout=30)
            run = trace.call('sandbox.local_probe',invoke,
                lambda value:dict(result_category='local_probe',response_bytes=len(value.stdout.encode())))
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertFalse(run.stderr)
            self.assertLessEqual(len(run.stdout.encode()),65536)
            result = json.loads(run.stdout)

            def identity():
                self.assertEqual(calls,[root])
                for name, raw in edit_runtime.bundle()[0].items():
                    self.assertEqual((root/name).read_bytes(),raw)
                return dict(matched_count=len(calls))

            def route():
                self.assertIsInstance(result,dict)
                self.assertEqual(run.args,[sys.executable,'-c',code])
                self.assertEqual(trace.calls[0]['name'],'sandbox.local_probe')
                return dict(result_count=len(result))

            def unique():
                self.assertEqual((len(trace.calls),len(calls)),(1,1))
                return dict(submit_count=len(calls),expected_count=1)

            trace.assertion('original_identity_preserved',identity)
            trace.assertion('dedicated_tools_first',route)
            trace.assertion('no_duplicate_side_effects',unique)
            return result

    def test_retired_cli_and_worker_refuse_execution_before_staging(self):
        result = self.child('''import importlib.util,json,subprocess,sys
from pathlib import Path
from shared.settings import ROOT as root
run=subprocess.run([sys.executable,'-m','core.cli','edit-script'],capture_output=True,text=True,timeout=15)
assert run.returncode==2 and 'invalid choice' in run.stderr
spec=importlib.util.spec_from_file_location('retired_worker',root/'edit-worker/main.py')
worker=importlib.util.module_from_spec(spec);spec.loader.exec_module(worker)
class NoStorage:
 def __getattr__(self,name):raise AssertionError('retired task touched storage')
try:worker.process({'kind':'edit_script','payload':{},'conversation_id':'owned'},Path.cwd(),NoStorage(),{})
except ValueError as error:assert 'Agent' in str(error)
else:raise AssertionError('retired task executed')
print(json.dumps({'cli':True,'worker':True}))
''', PYTHONPATH=os.pathsep.join(map(str, (ROOT/'experiments/video-agent', ROOT/'edit-worker', ROOT))))
        self.assertEqual(result, {'cli': True, 'worker': True})

    def test_context_keeps_remote_inputs_without_host_hydration(self):
        result = self.child('''import json
from unittest.mock import patch
from core import edit_context
path=edit_context.WORKSPACE_ROOT/'uploads'/'arbitrary.data'
assert not path.exists()
with patch.object(edit_context,'list_uploads',return_value=[{'upload_id':'owned','local_path':str(path)}]):
 context=edit_context.build_edit_context(workspace_index=['uploads/arbitrary.data'])
 assert len(context['uploads'])==1 and context['capabilities']['verified'] is False
 assert edit_context.build_edit_context(workspace_index=[])['uploads']==[]
print(json.dumps({'metadata_only':True}))
''', PYTHONPATH=os.pathsep.join(map(str, (ROOT/'experiments/video-agent', ROOT))))
        self.assertEqual(result, {'metadata_only': True})

    def test_actual_helper_reference_and_documented_example_render(self):
        result = self.child('''import edit_kit,inspect,json,os,hashlib
from pathlib import Path
os.environ['WORK_DIR']=str(Path.cwd())
reference=edit_kit.api_reference()
for name, item in reference['functions'].items():
 assert item['signature']==name+str(inspect.signature(getattr(edit_kit,name)))
assert reference['sha256']==hashlib.sha256(Path(edit_kit.__file__).read_bytes()).hexdigest()
assert not any(name in reference['functions'] for name in ('output_path','report','run_dir'))
exec(reference['examples']['render_text_png'])
info=edit_kit.probe(card)
print(json.dumps({'width':info['width'],'height':info['height'],'functions':len(reference['functions'])}))
''')
        self.assertEqual((result['width'], result['height']), (720, 1280))
        self.assertGreaterEqual(result['functions'], 10)

    def test_agent_prompt_receives_current_environment_and_full_api(self):
        result = self.child('''import edit_kit,remote_worker,runner,json,os
from pathlib import Path
delivery=Path('delivery')
delivery.mkdir()
receipt=Path('receipt.json')
os.environ.update(EDIT_ARTIFACT_DIR=str(delivery), XIAOBAI_TASK_RESULT_JSON=str(receipt),
                  EDIT_RESULT_MODE='text', WORK_DIR=str(Path.cwd()))
evidence={'inputs':[],'capabilities':remote_worker.capabilities(),'helper_api':edit_kit.api_reference()}
prompt=runner.task_prompt({'instruction':'核对航线','result_mode':'text','expected_artifacts':[]},evidence)
assert '交付目录必须为空' in prompt and '3000' in prompt and '8192' in prompt
assert 'deliver_file' not in evidence['helper_api']['examples']
try: edit_kit.artifact_path('map.png')
except ValueError as exc: assert 'work_dir' in str(exc)
else: raise AssertionError('unexpected attachment allowed')
stray=delivery/'route.tsv'
stray.write_bytes(b'north')
try: edit_kit.finish_task('completed',summary='已核对')
except ValueError as exc: assert 'work_dir' in str(exc)
else: raise AssertionError('unexpected attachment ignored')
assert not receipt.exists() and stray.read_bytes()==b'north'
stray.rename(edit_kit.work_dir()/'route.tsv')
exec(evidence['helper_api']['examples']['deliver_text'])
assert json.loads(receipt.read_text())['status']=='completed' and not list(delivery.iterdir())
os.environ['EDIT_RESULT_MODE']='files'
file_api=edit_kit.api_reference()
assert 'deliver_text' not in file_api['examples']
exec(file_api['examples']['deliver_file'])
assert (delivery/'result.txt').is_file()
assert 'render_text_png(' in prompt and 'width: int' in prompt and 'primary_hex' in prompt
assert evidence['helper_api']['sha256'] in prompt
assert evidence['capabilities']['source']=='current_sandbox'
assert 'probe_status' in prompt and 'package_status' in prompt
assert 'python_distributions' in prompt and 'command_status' in prompt and 'task_tools' in prompt
assert 'pdfplumber' in prompt and 'openpyxl' in prompt and 'tesseract' in prompt
print(json.dumps({'api':True,'environment':True,'size':len(prompt.encode())}))
''')
        self.assertTrue(result['api'] and result['environment'])
        self.assertLess(result['size'], 98304)

    def test_missing_programs_are_reported_and_old_runner_cannot_execute(self):
        result = self.child('''import remote_worker,subprocess,sys,json
caps=remote_worker.capabilities()
assert caps['ffmpeg'] is None and caps['probe_status']['ffmpeg']=='missing'
run=subprocess.run([sys.executable,remote_worker.__file__],capture_output=True,text=True,timeout=5)
assert run.returncode!=0 and 'removed' in run.stderr
assert not hasattr(remote_worker,'main')
print(json.dumps({'missing':True,'retired':True}))
''', PATH='/owned-no-programs')
        self.assertEqual(result, {'missing': True, 'retired': True})


if __name__ == '__main__': unittest.main(verbosity=2)

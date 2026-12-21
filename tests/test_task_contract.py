"""Regressions for empty inputs, mixed context protocols and false completion."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from shared import library_paths, task_contract as contract, task_inputs
from shared.errors import OperationError

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'sandbox-runtime'), str(ROOT / 'shared'), str(ROOT / 'edit-worker')]
import runner
import edit_kit
sys.path.insert(0, str(ROOT / 'experiments/video-agent'))
import agent_job


def request(**changes):
    return contract.normalize_request({'input_mode': 'none', 'input_refs': [], 'result_mode': 'files',
                                       'expected_artifacts': ['结果.json'], **changes})


class ContractTests(unittest.TestCase):
    def test_original_requirements_reach_runtime_without_overwriting_scoped_task(self):
        original = {'turn_id': 'a' * 32, 'text': '交付 checked-inputs.zip；原件.bin 的字节不变。'}
        later = {'turn_id': 'b' * 32, 'text': '只检查已有产物，不重新处理。'}
        spec = request(instruction='review checked.zip', harness='deepseek', model='fixture',
                       user_request=original)
        state = {'execution_revision': 1, 'execution_id': 'e' * 32, 'event_cursor': 3}
        updates = [{'instruction': 'only inspect', 'user_request': later}]
        with patch.object(agent_job, 'exists', return_value=False), \
             patch.object(agent_job.media, 'progress'), patch.object(agent_job, 'prepare_inputs', return_value=[]), \
             patch.object(agent_job.db, 'ident', return_value='e' * 32), patch.object(agent_job, 'put') as put:
            value = agent_job.prepare_execution(object(), {'id': 'job'}, spec, state, updates, None, {}, 'gateway')
        written = json.loads(put.call_args.args[2])
        self.assertEqual(written['user_requests'], [original, later])
        self.assertEqual(written['expected_artifacts'], ['结果.json'])
        prompt = runner.task_prompt(value, {'inputs': []})
        self.assertIn(json.dumps([original, later], ensure_ascii=False), prompt)
        self.assertIn('review checked.zip', prompt)
        self.assertIn('仅执行本次子任务范围', prompt)
        self.assertIn('提交 blocked', prompt)
        # A persisted execution is immutable, including after host restart or a
        # later user message. It must not acquire new requirements mid-execution.
        with patch.object(agent_job, 'exists', return_value=True), \
             patch.object(agent_job, 'read', return_value=json.dumps(written)), \
             patch.object(agent_job, 'put') as overwrite, patch.object(agent_job, 'prepare_inputs') as inputs:
            restored = agent_job.prepare_execution(object(), {'id': 'job'}, {}, state, [], None, {}, 'changed')
        self.assertEqual(restored, written); overwrite.assert_not_called(); inputs.assert_not_called()

    def test_source_conflicts_and_escaped_history_are_bounded_without_content_guessing(self):
        from shared import task_sources
        item = {'turn_id': 'a' * 32, 'text': '输入 任意.bin；输出 无后缀；\n\x00"\\'}
        self.assertEqual(task_sources.history([{'user_request': item}] * 1000), [item])
        with self.assertRaises(OperationError):
            task_sources.history([{'user_request': item}, {'user_request': {**item, 'text': 'changed'}}])
        self.assertEqual(task_sources.history([{'instruction': 'legacy scoped task'}]), [])
        second = {**item, 'turn_id': 'b' * 32}
        expected = [item, second]
        from shared import db
        exact = len(db.encode(expected).encode('utf-8'))
        with patch.object(task_sources, 'MAX_HISTORY_BYTES', exact):
            self.assertEqual(task_sources.history([{'user_request': row} for row in expected]), expected)
        with patch.object(task_sources, 'MAX_HISTORY_BYTES', exact - 1), self.assertRaises(OperationError):
            task_sources.history([{'user_request': row} for row in expected])

    def test_old_empty_input_and_no_output_requests_are_rejected(self):
        # The two historical bad submissions omitted structured inputs and/or delivery.
        for spec in ({'instruction': 'read context and assemble'},
                     {'input_mode': 'selected', 'result_mode': 'files', 'expected_artifacts': ['视频.mp4']},
                     {'input_mode': 'none', 'result_mode': 'files'},
                     {'input_mode': 'none', 'result_mode': 'text', 'expected_artifacts': ['视频.mp4']}):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                contract.normalize_request(spec)

    def test_text_and_creation_from_scratch_are_valid(self):
        self.assertEqual(request(result_mode='text', expected_artifacts=[])['protocol_version'], 2)
        self.assertEqual(request()['input_mode'], 'none')

    def test_missing_file_and_empty_success_cannot_pass(self):
        spec = request()
        for status in (None, {}, {'status': 'completed', 'summary': 'done'}):
            self.assertIsNotNone(contract.delivery_error(spec, status, []))
        status = {'status': 'completed'}
        self.assertIsNone(contract.delivery_error(spec, status, [{'name': '结果.json'}]))
        self.assertEqual(contract.delivery_error(spec, status, [{'name': 'other.json'}])['code'], 'edit_artifacts_incomplete')

    def test_blocked_and_unauthorized_substitutions_do_not_complete(self):
        value = {'status': 'blocked', 'summary': '输入未提供', 'missing_inputs': ['required-records']}
        self.assertEqual(contract.delivery_error(request(), value, [])['code'], 'sandbox_task_blocked')
        for field in ('missing_inputs', 'deviations'):
            with self.assertRaises(ValueError):
                contract.validate_status({'status': 'completed', field: ['placeholder']})
        self.assertEqual(contract.delivery_error(request(), ['malformed'], [])['code'], 'sandbox_result_invalid')

    def test_text_requires_final_body_and_rejects_undeclared_files(self):
        spec = request(result_mode='text', expected_artifacts=[])
        self.assertEqual(contract.delivery_error(spec, {'status': 'completed'}, [])['code'], 'sandbox_text_missing')
        self.assertIsNone(contract.delivery_error(spec, {'status': 'completed', 'summary': '正文'}, []))
        self.assertIsNotNone(contract.delivery_error(spec, {'status': 'completed', 'summary': '正文'}, [{'name': 'leak.txt'}]))

    def test_bad_refs_and_outside_symlinks_are_rejected(self):
        for ref in ('/etc/passwd', 'material:../secret', 'workspace:/absolute', 'workspace:a//b',
                    'workspace:a/./b', 'asset:not-an-id', 'http://arbitrary'):
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                contract.split_ref(ref)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); (root/'lib').mkdir(); (root/'secret').write_text('secret')
            (root/'lib'/'escape').symlink_to(root/'secret')
            with library_paths.bound(root/'lib'), self.assertRaises(OperationError):task_inputs.material_file('escape')

    def test_context_refs_are_transferable_and_legacy_tips_are_removed(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); (root/'sound.wav').write_bytes(b'sound')
            metadata = {'shots': [{'preferred_video': '{conversation-workspace}/takes/a.mp4'}],
                        'bgm_path': '{template-repository}/templates/sound.wav',
                        'tips': ['OUTPUT_PATH'], 'capabilities': {'ffmpeg': 'yes'}}
            manifest = {'takes/a.mp4': {'size': 5, 'sha256': 'abc'}}
            with library_paths.bound(root):
                described = task_inputs.describe(metadata, manifest)
                spec = request(input_mode='selected', input_refs=described['inputs'])
                resolved = task_inputs.resolve(spec, 'scope', manifest)
            self.assertEqual({x['ref'] for x in resolved}, {'workspace:takes/a.mp4', 'material:sound.wav'})
            self.assertNotIn('tips', described['metadata'])
            self.assertEqual(described['metadata']['shots'][0]['preferred_video'], {'ref': 'workspace:takes/a.mp4'})
            self.assertNotIn('shots', {k: v for k, v in described.items() if k != 'metadata'})

    def test_nine_inputs_are_supported_and_duplicate_roles_keep_one_file(self):
        manifest = {f'data/{i}.txt': {'size': 1, 'sha256': str(i)} for i in range(9)}
        refs = [{'ref': 'workspace:'+p, 'role': 'record'+str(i)} for i, p in enumerate(manifest)]
        refs.append({'ref': refs[0]['ref'], 'role': 'alternate-role'})
        resolved = task_inputs.resolve(request(input_mode='selected', input_refs=refs), 'scope', manifest)
        self.assertEqual(len(resolved), 9)
        self.assertEqual(resolved[0]['roles'], ['alternate-role', 'record0'])
        with self.assertRaises(OperationError):
            task_inputs.resolve(request(input_mode='selected', input_refs=[{'ref': 'workspace:missing'}]), 'scope', {})

    def test_v1_receipts_remain_compatible(self):
        self.assertIsNone(contract.delivery_error({}, None, []))


class HostTests(unittest.TestCase):
    def test_nine_mixed_sources_stage_exact_bytes_and_roles(self):
        class Store:
            data = {}
            def put(self, path):
                raw=Path(path).read_bytes(); sha=hashlib.sha256(raw).hexdigest();self.data[sha]=raw
                return {'sha256':sha,'size':len(raw)}
            def get(self, ref, path): Path(path).write_bytes(self.data[ref['sha256']])
        class Files:
            data={}
            def make_dir(self,*args,**kwargs):pass
            def exists(self,path,**kwargs):return path in self.data
            def write(self,path,data,**kwargs):self.data[path]=data.read() if hasattr(data,'read') else data
            def rename(self,old,new,**kwargs):self.data[new]=self.data.pop(old)
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);store=Store();manifest={};refs=[]
            for i in range(8):
                path=root/f'{i}.bin';path.write_bytes(bytes([i])*4)
                manifest[f'data/{i}.bin']=store.put(path)
                refs.append({'ref':f'workspace:data/{i}.bin','role':f'record.{i}'})
            library=root/'material';library.mkdir();(library/'audio.bin').write_bytes(b'material bytes')
            refs.append({'ref':'material:audio.bin','role':'sound'})
            sandbox=types.SimpleNamespace(files=Files())
            with library_paths.bound(library),patch.object(agent_job,'DATA',root):
                (root/'tmp').mkdir()
                staged=agent_job.prepare_inputs(sandbox,{'conversation_id':'scope'},request(input_mode='selected',input_refs=refs),store,manifest)
            self.assertEqual(len(staged),9)
            self.assertEqual({i['input_ref'] for i in staged},{i['ref'] for i in refs})
            for item in staged:
                self.assertEqual(sandbox.files.data[item['local_path']],store.data[item['sha256']])
                self.assertTrue(item['roles'])

    def host_result(self,spec,status,artifacts=None):
        import time
        receipt={'revision':0,'execution_id':'same','finished_at':int(time.time()),'exit_code':0,
                 'artifacts':artifacts or []}
        if status is not None:receipt['task_result']=status
        sandbox=types.SimpleNamespace(files=types.SimpleNamespace(read=lambda *a,**k:json.dumps(receipt),exists=lambda *a,**k:True))
        state={'revision':0,'execution_revision':0,'execution_id':'same','event_cursor':0}
        job={'id':'fixture','lease':'lease','phase':'await_sandbox','payload':json.dumps({'title':'generic',**spec})}
        with patch.object(agent_job,'gateway_address',return_value=('http://gateway','127.0.0.1',80)), \
             patch.object(agent_job,'allocate',return_value=(sandbox,{'phase':'await_sandbox','execution_deadline':int(time.time())+60})), \
             patch.object(agent_job,'revisions',return_value=(state,[])),patch.object(agent_job,'events'), \
             patch.object(agent_job.media,'progress'),patch.object(agent_job,'collect',return_value={'artifacts':[]}) as collect:
            value=agent_job.run(job,Path('/unused'),None,{})
        return value,collect.called

    def test_host_independently_rejects_empty_or_blocked_delivery(self):
        for status,code in [(None,'sandbox_result_missing'),
                            ({'status':'completed'},'edit_artifacts_incomplete'),
                            ({'status':'blocked','summary':'依赖缺失','missing_inputs':['x']},'sandbox_task_blocked')]:
            with self.subTest(status=status):
                value,collected=self.host_result(request(),status)
                self.assertFalse(value['ok']);self.assertFalse(collected)
                self.assertEqual(value['failure_reason']['code'],code)
        value,_=self.host_result(request(),{'status':'blocked','summary':'依赖缺失','missing_inputs':['x']})
        self.assertEqual(value['missing_inputs'],['x'])

    def test_host_accepts_explicit_text_and_legacy_receipts(self):
        value,collected=self.host_result(request(result_mode='text',expected_artifacts=[]),{'status':'completed','summary':'正文'})
        self.assertTrue(value['ok']);self.assertTrue(collected)
        value,collected=self.host_result({},None)
        self.assertTrue(value['ok']);self.assertTrue(collected)


class RuntimeTests(unittest.TestCase):
    def run_task(self, callback, *, text=False, broken_input=False, runtime_options=None):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); work=root/'work'; control=root/'control';work.mkdir();control.mkdir()
            source=root/'input.txt'; source.write_bytes(b'real input')
            spec = {**request(input_mode='selected', input_refs=[{'ref':'workspace:input.txt'}],
                             result_mode='text' if text else 'files', expected_artifacts=[] if text else ['结果.json']),
                    'revision':0,'cursor':0,'execution_id':'identity','instruction':'process selected input',
                    'harness':'codex','model':'fixture','gateway':'http://unused','capability':'fixture-token',
                    'runtime_options':runtime_options or {},
                    'inputs':[{'name':'input.txt','local_path':str(source),'input_ref':'workspace:input.txt',
                               'roles':['record'],'size':10,'sha256':hashlib.sha256(b'real input').hexdigest()}]}
            if broken_input: source.unlink()
            (control/'input-0.json').write_text(json.dumps(spec))
            env = dict(os.environ)
            with patch.object(runner,'ROOT',root),patch.object(runner,'WORK',work),patch.object(runner,'CONTROL',control), \
                 patch.object(runner,'capabilities',return_value={'ffmpeg':'fixture'}), \
                 patch.object(runner,'native',side_effect=callback),patch.dict(os.environ,env,clear=True):
                runner.main(0)
            self.runtime_events=[json.loads(line) for line in (control/'events-0.ndjson').read_text().splitlines()]
            return spec,json.loads((control/'result-0.json').read_text())

    def test_public_report_flows_through_runtime_monitor_before_verified_delivery(self):
        import time
        def execute(spec,prompt,gateway,journal):
            self.assertTrue(edit_kit.report_progress('正在读取输入并核对格式。'))
            deadline=time.monotonic()+2
            while not journal.reports and time.monotonic()<deadline:time.sleep(.01)
            self.assertEqual(journal.reports[-1]['text'],'正在读取输入并核对格式。')
            edit_kit.artifact_path('结果.json').write_text('{"verified":true}')
            edit_kit.finish_task('completed','文件已读回核验')
            return True
        from activity_case_capture import exercise

        def run():
            spec,receipt=self.run_task(execute)
            self.assertIsNone(contract.delivery_error(spec,receipt['task_result'],receipt['artifacts']))
            reports=[row for row in self.runtime_events if row.get('activity',{}).get('reports')]
            self.assertTrue(reports)
            stages=[row for row in self.runtime_events if row.get('kind')=='stage']
            self.assertEqual(stages[-1]['stage'],'agent_checking')
            summary=self.runtime_events[-1]
            self.assertEqual(summary['kind'],'sandbox.tool_summary')
            self.assertEqual(summary['execution_id'],spec['execution_id'])
            self.assertEqual(summary['outcome'],'completed')
            self.assertGreater(summary['sequence'],stages[-1]['sequence'])
            return (len(receipt['artifacts']), int(summary['execution_id'] == spec['execution_id']))

        exercise(self, run,
                 expected={'runner.main': (runner.main, 1), 'edit_kit.report_progress': (edit_kit.report_progress, 1)},
                 expected_records=1, expected_messages=1)

    def test_real_helper_and_file_receipt_complete(self):
        def execute(spec,prompt,gateway,journal):
            ctx=edit_kit.load_context()
            self.assertEqual(ctx['inputs'][0]['roles'],['record'])
            self.assertNotIn('shots',ctx)
            edit_kit.artifact_path('结果.json').write_text('{"verified":true}')
            edit_kit.finish_task('completed','已完成')
            return True
        spec,receipt=self.run_task(execute)
        self.assertEqual(receipt['exit_code'],0)
        self.assertIsNone(contract.delivery_error(spec,receipt['task_result'],receipt['artifacts']))

    def test_side_effect_free_failure_retries_and_delivers_in_same_execution(self):
        calls=[]
        def execute(spec,prompt,gateway,journal):
            calls.append(prompt)
            if len(calls)==1:
                journal.emit('issue',issue={'code':'script_command_failed','exit_code':1,
                    'stderr_tail':'ffmpeg bad option','stderr_tail_sha256':'a'*64})
                return False
            edit_kit.artifact_path('结果.json').write_text('{"verified":true}')
            edit_kit.finish_task('completed','调整后完成')
            return True
        spec,receipt=self.run_task(execute,runtime_options={'agent_retries':5,'task_seconds':60,'dsh_timeout':30})
        self.assertEqual(receipt['exit_code'],0);self.assertEqual(receipt['agent_retries'],1)
        self.assertEqual(len(calls),2);self.assertIn('ffmpeg bad option',calls[1])
        self.assertIsNone(contract.delivery_error(spec,receipt['task_result'],receipt['artifacts']))

    def test_no_file_no_receipt_does_not_complete(self):
        spec,receipt=self.run_task(lambda *args:True)
        self.assertEqual(contract.delivery_error(spec,receipt.get('task_result'),receipt['artifacts'])['code'],'sandbox_result_missing')

    def test_explicit_blocking_does_not_complete_even_with_placeholder(self):
        def execute(*args):
            edit_kit.artifact_path('结果.json').write_text('placeholder')
            edit_kit.finish_task('blocked','必要依赖不存在',missing_inputs=['required dependency'])
            return True
        spec,receipt=self.run_task(execute)
        self.assertEqual(contract.delivery_error(spec,receipt['task_result'],receipt['artifacts'])['code'],'sandbox_task_blocked')

    def test_changed_or_missing_input_stops_before_model_call(self):
        callback=unittest.mock.Mock(side_effect=AssertionError('model must not run'))
        spec,receipt=self.run_task(callback,broken_input=True)
        self.assertEqual(receipt['task_result']['status'],'blocked')
        callback.assert_not_called()

    def test_text_mode_rejects_scratch_delivery_before_sealing_and_allows_correction(self):
        def execute(spec, prompt, gateway, journal):
            self.assertIn('本次仅交付正文', prompt)
            self.assertNotIn('deliver_file', edit_kit.load_context()['helper_api']['examples'])
            with self.assertRaisesRegex(ValueError, 'work_dir'):
                edit_kit.artifact_path('temps.csv')
            with self.assertRaisesRegex(ValueError, 'summary'):
                edit_kit.finish_task('completed', '  ')
            for body, expected in (('x' * 3001, '3001.*3000'), ('温度' * 1450, 'UTF-8.*8192'),
                                   (['测量'], 'summary 必须是字符串')):
                with self.assertRaisesRegex(ValueError, expected):
                    edit_kit.finish_task('completed', body)
            extra = Path(os.environ['EDIT_ARTIFACT_DIR']) / 'scratch.bin'
            extra.write_bytes(b'x')
            with self.assertRaisesRegex(ValueError, 'work_dir'):
                edit_kit.finish_task('completed', '测量完成')
            self.assertFalse(Path(os.environ['XIAOBAI_TASK_RESULT_JSON']).exists())
            self.assertTrue(extra.exists())
            extra.rename(edit_kit.work_dir() / 'scratch.bin')
            edit_kit.finish_task('completed', '测量完成')
            return True
        spec, receipt = self.run_task(execute, text=True)
        self.assertEqual(receipt['artifacts'], [])
        self.assertEqual(receipt['task_result']['summary'], '测量完成')
        self.assertIsNone(contract.delivery_error(spec, receipt['task_result'], []))

    def test_text_delivery_has_explicit_body(self):
        def execute(*args):
            edit_kit.finish_task('completed','输入已核对')
            return True
        spec,receipt=self.run_task(execute,text=True)
        self.assertEqual(receipt['task_result']['summary'],'输入已核对')
        self.assertIsNone(contract.delivery_error(spec,receipt['task_result'],receipt['artifacts']))


if __name__=='__main__': unittest.main()

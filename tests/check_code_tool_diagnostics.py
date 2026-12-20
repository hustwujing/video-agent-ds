"""Real MCP subprocesses and owned local scripts; no model or cloud calls."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from shared.settings import DATA, ROOT
from background_faults import MCP_FAILURES
from scripts.real_machine_hooks import DirectToolEvidence


class CodeToolDiagnostics(unittest.TestCase):
    def exchange(self, arguments, *, params=None, missing_work=False):
        with tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='code-tool-check-') as folder:
            root = Path(folder)
            self.trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id':root.name}))
            requests = [{'jsonrpc': '2.0', 'id': index, 'method': 'tools/call',
                         'params': item} for index, item in enumerate(params if params is not None else
                         [{'name': 'execute_python', 'arguments': item} for item in arguments], 1)]
            requests.append({'jsonrpc': '2.0', 'id': len(requests) + 1, 'method': 'tools/list'})
            # Substitute only the fixed cloud working directory in this child.
            # Its MCP parser, validators, child processes and outputs are real.
            bootstrap = ('import sys,code_tool\noriginal=code_tool.subprocess.Popen\n'
                         'def local_process(*args,**kwargs):\n'
                         ' kwargs["cwd"]=sys.argv[1]\n return original(*args,**kwargs)\n'
                         'code_tool.subprocess.Popen=local_process\ncode_tool.main()')
            def invoke():
                return subprocess.run([sys.executable, '-c', bootstrap,
                                  str(root / 'absent' if missing_work else root)],
                input=''.join(json.dumps(row) + '\n' for row in requests), text=True,
                capture_output=True, timeout=15, env={**os.environ,
                    'PYTHONPATH': str(ROOT / 'sandbox-runtime') + ':' + str(ROOT / 'shared'),
                    'XIAOBAI_SANDBOX_CODE_TIMEOUT_SECONDS': '1',
                    'XIAOBAI_SCRIPT_ISSUES': str(root / 'issues.ndjson'),
                    'XIAOBAI_TASK_ACTIVITY': str(root / 'activity.ndjson')})
            run = self.trace.call('sandbox.mcp_exchange',invoke,
                lambda result:dict(result_category='jsonrpc',response_bytes=len(result.stdout.encode()),
                                   submit_count=len(requests)-1))
            self.assertEqual(run.returncode, 0, run.stderr)
            self.assertFalse(run.stderr)
            self.assertLess(len(run.stdout.encode()),65536)
            replies = [json.loads(line) for line in run.stdout.splitlines()]
            self.assertEqual(len(replies), len(requests))
            self.assertEqual([tool['name'] for tool in replies[-1]['result']['tools']], ['execute_python', 'execute_bash'])
            values = [json.loads(row['result']['content'][0]['text']) for row in replies[:-1]]
            issue_file = root / 'issues.ndjson'
            issues = [json.loads(line) for line in issue_file.read_text().splitlines()] if issue_file.exists() else []
            self.assertFalse((root / 'must-not-run').exists())
            self.requests, self.replies = requests, replies
            self.values, self.issues = values, issues
            path = root / 'activity.ndjson'
            self.assertLessEqual(path.stat().st_size if path.exists() else 0,65536)
            self.events = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
            return values, issues

    def tearDown(self):
        if not hasattr(self, 'events'):
            return
        expected = MCP_FAILURES.get(self._testMethodName, [])
        def identity():
            wanted = list(range(1,len(self.requests)+1))
            self.assertEqual([r['id'] for r in self.requests],wanted)
            self.assertEqual([r['id'] for r in self.replies],wanted)
            self.assertTrue(all(r['jsonrpc']=='2.0' for r in self.replies))
            self.assertEqual(len(self.trace.calls),1)
            return dict(matched_count=len(self.replies),expected_count=len(wanted))

        def route():
            self.assertEqual([r['code'] for r in self.issues],expected)
            self.assertEqual(len(self.values),len(self.requests)-1)
            self.assertEqual([r['result']['isError'] for r in self.replies[:-1]],
                             [v['exit_code']!=0 for v in self.values])
            failures = iter(self.issues)
            actual = []
            for request,value in zip(self.requests,self.values):
                if value['exit_code']:
                    issue = next(failures)
                    code = issue['code']
                    self.assertEqual(value['exit_code'],124 if code=='script_timeout' else 1)
                    self.trace.mcp_reply(self.trace.calls[0],request['id'],value['exit_code'],code)
                    if code == 'script_arguments_invalid':
                        self.assertEqual(value['error']['code'],'invalid_input')
                        self.assertEqual(value['error']['side_effect_state'],'none')
                        continue
                else:
                    self.trace.mcp_reply(self.trace.calls[0],request['id'],0)
                actual.append((str(request['id']),request['params']['name']))
            self.assertIsNone(next(failures,None))
            starts = self.events[::2]
            self.assertEqual([(e['native_call_id'],e['operation']) for e in starts],actual)
            self.assertTrue(all(name in ('execute_python','execute_bash') for _,name in actual))
            return dict(matched_count=len(starts),expected_count=len(actual))

        def unique():
            starts, ends = self.events[::2], self.events[1::2]
            self.assertEqual(len(starts),len(ends))
            self.assertEqual(len(set(e['id'] for e in starts)),len(starts))
            for start,end in zip(starts,ends):
                self.assertEqual((start['status'],end['status']),('started','finished'))
                self.assertEqual((end['id'],end['operation']),(start['id'],start['operation']))
                self.assertTrue(start['id'].endswith('.'+start['native_call_id']))
                code = self.values[int(start['native_call_id'])-1]['exit_code']
                if self._testMethodName == 'test_launch_failure_identifies_operation_and_errno':
                    self.assertEqual(end['outcome'],'unknown')
                    self.assertNotIn('exit_code',end)
                else:
                    self.assertEqual(end['exit_code'],code)
                    self.assertEqual(end['outcome'],'failed' if code else 'completed')
            return dict(matched_count=len(ends),expected_count=len(starts))

        self.trace.assertion('original_identity_preserved',identity)
        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',unique)

    def test_missing_fields_are_actionable_without_running_the_script(self):
        values, issues = self.exchange([{}, {'code': None},
            {'code': "open('must-not-run','w').write('input-secret-canary')", 'language': 'python'}])
        for row, field in zip(values, ('code', 'code', 'only code')):
            self.assertEqual(row['error']['code'], 'invalid_input')
            self.assertEqual(row['error']['side_effect_state'], 'none')
            self.assertIn(field, row['stderr'])
            self.assertNotIn('input-secret-canary', json.dumps(row))
        self.assertTrue(all(item['code'] == 'script_arguments_invalid' for item in issues))
        self.assertTrue(all('KeyError' not in item['stderr_tail'] for item in issues))

    def test_malformed_calls_do_not_kill_the_protocol_or_echo_values(self):
        params = [None, {}, {'name': 'unknown-secret-tool', 'arguments': {}},
                  {'name': 'execute_python', 'arguments': 'input-secret-canary'},
                  *[{'name': 'execute_python', 'arguments': args} for args in
                    ({'language': [], 'code': 'input-secret-canary'},
                     {'code': None},
                     {'code': 'x' * 100001},
                     {'code': ' ', 'extra': 'input-secret-canary'})]]
        values, _ = self.exchange([], params=params)
        self.assertTrue(all(item.get('error', {}).get('code') == 'invalid_input' for item in values))
        self.assertNotIn('secret', json.dumps(values))

    def test_timeout_preserves_output_and_next_call_executes_once(self):
        values, issues = self.exchange([
            {'code': "import sys,time;print('partial stdout',flush=True);print('partial stderr',file=sys.stderr,flush=True);time.sleep(3)"},
            {'code': "print(sum([11,17]))"},
            {'code': "raise RuntimeError('independent failure detail')"}])
        self.assertEqual(values[0]['exit_code'], 124)
        self.assertIn('partial stdout', values[0]['stdout'])
        self.assertIn('partial stderr', values[0]['stderr'])
        self.assertEqual(values[1]['stdout'].strip(), '28')
        self.assertIn('independent failure detail', values[2]['stderr'])
        self.assertEqual(issues[0]['code'], 'script_timeout')
        self.assertIn('partial stderr', issues[0]['stderr_tail'])
        self.assertTrue(all(len(item['stderr_tail'].encode()) <= 2048 for item in issues))

    def test_launch_failure_identifies_operation_and_errno(self):
        values, issues = self.exchange([{'code': 'print(23)'}], missing_work=True)
        self.assertEqual(values[0]['exit_code'], 1)
        self.assertIn('FileNotFoundError', values[0]['stderr'])
        self.assertIn('errno=2', values[0]['stderr'])
        self.assertIn('start script', values[0]['stderr'])
        self.assertIn('FileNotFoundError', issues[0]['stderr_tail'])

    def test_interpreter_is_selected_by_tool_name_without_language_field(self):
        values, issues = self.exchange([], params=[
            {'name': 'execute_python', 'arguments': {'code': 'import sys;print(sys.version_info.major)'}},
            {'name': 'execute_bash', 'arguments': {'code': 'value=41; echo $((value + 1))'}},
            {'name': 'execute_python', 'arguments': {'code': 'print(sum([7,13]))'}},
        ])
        self.assertEqual([row['exit_code'] for row in values], [0, 0, 0])
        self.assertEqual([row['stdout'].strip() for row in values], ['3', '42', '20'])
        self.assertEqual(issues, [])

    def test_retired_tool_and_wrong_interpreter_do_not_guess_or_run(self):
        values, issues = self.exchange([], params=[
            {'name': 'execute_code', 'arguments': {'language': 'python',
                'code': "open('must-not-run','w').write('canary')"}},
            {'name': 'execute_python', 'arguments': {'code': 'value=41; echo $((value + 1))'}},
            {'name': 'execute_bash', 'arguments': {'code': 'printf recovered'}},
        ])
        self.assertEqual(issues[0]['code'], 'script_arguments_invalid')
        self.assertEqual(issues[1]['code'], 'script_syntax_error')
        self.assertEqual(values[2]['stdout'], 'recovered')

    def test_process_calls_keep_files_but_not_imports_or_variables(self):
        values, issues = self.exchange([
            {'code': "import math;from pathlib import Path;prior_value=17;Path('saved').write_text('kept');print(math.isqrt(49))"},
            {'code': "from pathlib import Path;assert 'math' not in globals();assert 'prior_value' not in globals();print(Path('saved').read_text())"},
            {'code': "import math;print(math.isqrt(81))"},
        ])
        self.assertEqual([row['exit_code'] for row in values], [0, 0, 0])
        self.assertEqual([row['stdout'].strip() for row in values], ['7', 'kept', '9'])
        self.assertEqual(issues, [])

    def test_python_exception_identifies_script_line_instead_of_library_line(self):
        values, issues = self.exchange([
            {'code': 'import json\njson.dumps(object())'},
            {'code': 'items=[1]\nprint(unknown_name)'},
            {'code': 'items=[1]\nprint(items[2])'},
        ])
        self.assertEqual([row['exit_code'] for row in values], [1, 1, 1])
        self.assertEqual([row['code'] for row in issues], ['script_python_error'] * 3)
        self.assertEqual([row['exception_type'] for row in issues], ['TypeError', 'NameError', 'IndexError'])
        self.assertEqual([row['line'] for row in issues], [2, 2, 2])


if __name__ == '__main__': unittest.main(verbosity=2)

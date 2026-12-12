"""Real MCP subprocesses and owned local scripts; no model or cloud calls."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from shared.settings import DATA, ROOT


class CodeToolDiagnostics(unittest.TestCase):
    def exchange(self, arguments, *, params=None, missing_work=False):
        with tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='code-tool-check-') as folder:
            root = Path(folder)
            requests = [{'jsonrpc': '2.0', 'id': index, 'method': 'tools/call',
                         'params': item} for index, item in enumerate(params if params is not None else
                         [{'name': 'execute_code', 'arguments': item} for item in arguments], 1)]
            requests.append({'jsonrpc': '2.0', 'id': len(requests) + 1, 'method': 'tools/list'})
            # Substitute only the fixed cloud working directory in this child.
            # Its MCP parser, validators, child processes and outputs are real.
            bootstrap = ('import sys,code_tool\noriginal=code_tool.subprocess.Popen\n'
                         'def local_process(*args,**kwargs):\n'
                         ' kwargs["cwd"]=sys.argv[1]\n return original(*args,**kwargs)\n'
                         'code_tool.subprocess.Popen=local_process\ncode_tool.main()')
            run = subprocess.run([sys.executable, '-c', bootstrap,
                                  str(root / 'absent' if missing_work else root)],
                input=''.join(json.dumps(row) + '\n' for row in requests), text=True,
                capture_output=True, timeout=15, env={**os.environ,
                    'PYTHONPATH': str(ROOT / 'sandbox-runtime') + ':' + str(ROOT / 'shared'),
                    'XIAOBAI_SANDBOX_CODE_TIMEOUT_SECONDS': '1',
                    'XIAOBAI_SCRIPT_ISSUES': str(root / 'issues.ndjson'),
                    'XIAOBAI_TASK_ACTIVITY': str(root / 'activity.ndjson')})
            self.assertEqual(run.returncode, 0, run.stderr)
            replies = [json.loads(line) for line in run.stdout.splitlines()]
            self.assertEqual(len(replies), len(requests))
            self.assertEqual(replies[-1]['result']['tools'][0]['name'], 'execute_code')
            values = [json.loads(row['result']['content'][0]['text']) for row in replies[:-1]]
            issues = [json.loads(line) for line in (root / 'issues.ndjson').read_text().splitlines()]
            self.assertFalse((root / 'must-not-run').exists())
            return values, issues

    def test_missing_fields_are_actionable_without_running_the_script(self):
        values, issues = self.exchange([{}, {'language': 'python'},
            {'code': "open('must-not-run','w').write('input-secret-canary')"}])
        for row, field in zip(values, ('language', 'code', 'language')):
            self.assertEqual(row['error']['code'], 'invalid_input')
            self.assertEqual(row['error']['side_effect_state'], 'none')
            self.assertIn(field, row['stderr'])
            self.assertNotIn('input-secret-canary', json.dumps(row))
        self.assertTrue(all('KeyError' not in item['stderr_tail'] for item in issues))

    def test_malformed_calls_do_not_kill_the_protocol_or_echo_values(self):
        params = [None, {}, {'name': 'unknown-secret-tool', 'arguments': {}},
                  {'name': 'execute_code', 'arguments': 'input-secret-canary'},
                  *[{'name': 'execute_code', 'arguments': args} for args in
                    ({'language': [], 'code': 'input-secret-canary'},
                     {'language': 'python', 'code': None},
                     {'language': 'python', 'code': 'x' * 100001},
                     {'language': 'python', 'code': ' ', 'extra': 'input-secret-canary'})]]
        values, _ = self.exchange([], params=params)
        self.assertTrue(all(item.get('error', {}).get('code') == 'invalid_input' for item in values))
        self.assertNotIn('secret', json.dumps(values))

    def test_timeout_preserves_output_and_next_call_executes_once(self):
        values, issues = self.exchange([
            {'language': 'python', 'code': "import sys,time;print('partial stdout',flush=True);print('partial stderr',file=sys.stderr,flush=True);time.sleep(3)"},
            {'language': 'python', 'code': "print(sum([11,17]))"},
            {'language': 'python', 'code': "raise RuntimeError('independent failure detail')"}])
        self.assertEqual(values[0]['exit_code'], 124)
        self.assertIn('partial stdout', values[0]['stdout'])
        self.assertIn('partial stderr', values[0]['stderr'])
        self.assertEqual(values[1]['stdout'].strip(), '28')
        self.assertIn('independent failure detail', values[2]['stderr'])
        self.assertEqual(issues[0]['code'], 'script_timeout')
        self.assertIn('partial stderr', issues[0]['stderr_tail'])
        self.assertTrue(all(len(item['stderr_tail'].encode()) <= 2048 for item in issues))

    def test_launch_failure_identifies_operation_and_errno(self):
        values, issues = self.exchange([{'language': 'python', 'code': 'print(23)'}], missing_work=True)
        self.assertEqual(values[0]['exit_code'], 1)
        self.assertIn('FileNotFoundError', values[0]['stderr'])
        self.assertIn('errno=2', values[0]['stderr'])
        self.assertIn('start script', values[0]['stderr'])
        self.assertIn('FileNotFoundError', issues[0]['stderr_tail'])


if __name__ == '__main__': unittest.main(verbosity=2)

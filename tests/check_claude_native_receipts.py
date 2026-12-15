"""Real native-entry subprocess protocol fixture; not an installed/cloud Claude CLI.

The owned executable emits bounded native JSON. Popen is never replaced. Original
Journal bytes, process output and exact invocation receipts remain private.
"""
import hashlib
import json
import os
from pathlib import Path
import sys
import unittest
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.process_evidence_files import RawEvidence
from scripts.real_machine_hooks import DirectToolEvidence
from scripts.run_real_machine_cases import capture
from shared import telemetry

SELECTOR = 'test_real_claude_native_receipt_matrix'
CASES = (
    ('omitted_error', {}, 'completed'),
    ('explicit_false', {'is_error': False, 'content': 'PRIVATE_SUCCESS'}, 'completed'),
    ('explicit_error', {'is_error': True, 'content': 'controlled fixture rejection'}, 'failed'),
    ('malformed_error', {'is_error': 'false'}, 'unknown'),
    ('malformed_error_int', {'is_error': 0}, 'unknown'),
    ('malformed_status', {'status': 1}, 'unknown'),
    ('running_completed', {'status': 'running'}, 'completed'),
    ('failed_status', {'status': 'failed', 'content': 'controlled fixture rejection'}, 'failed'),
    ('conflicting_status', {'status': 'completed', 'is_error': False}, 'unknown'),
    ('unknown_status', {'status': 'other'}, 'unknown'),
    ('missing_receipt', None, 'open'),
    ('running_only', {'status': 'running'}, 'open'),
)

# Predeclared from the fixed injected protocol matrix, never from observed logs.
POLICY = {'schema_version': 1, 'agent_required': False, 'log_phases': ['execution'], 'expected_errors': [
    {'code': 'native_fixture_tool_failed', 'phase': 'native_receipt', 'injection_point': 'explicit_error', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 1, 'revision': 2}},
    {'code': 'script_command_failed', 'phase': 'native_tool', 'injection_point': 'explicit_error', 'min_count': 1, 'max_count': 1, 'expected_data': {'exit_code': 1, 'revision': 2}},
    {'code': 'native_fixture_tool_failed', 'phase': 'native_receipt', 'injection_point': 'failed_status', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 1, 'revision': 2}},
    {'code': 'script_command_failed', 'phase': 'native_tool', 'injection_point': 'failed_status', 'min_count': 1, 'max_count': 1, 'expected_data': {'exit_code': 1, 'revision': 2}},
    {'code': 'native_fixture_tool_unknown', 'phase': 'native_receipt', 'injection_point': 'malformed_error', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 1, 'revision': 2}},
    {'code': 'native_fixture_summary_incomplete', 'phase': 'native_receipt', 'injection_point': 'malformed_error', 'min_count': 1, 'max_count': 1, 'expected_data': {'used': 1, 'total': 0, 'submit_count': 1}},
    {'code': 'native_fixture_tool_unknown', 'phase': 'native_receipt', 'injection_point': 'malformed_error_int', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 1, 'revision': 2}},
    {'code': 'native_fixture_summary_incomplete', 'phase': 'native_receipt', 'injection_point': 'malformed_error_int', 'min_count': 1, 'max_count': 1, 'expected_data': {'used': 1, 'total': 0, 'submit_count': 1}},
    {'code': 'native_fixture_tool_unknown', 'phase': 'native_receipt', 'injection_point': 'malformed_status', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 1, 'revision': 2}},
    {'code': 'native_fixture_summary_incomplete', 'phase': 'native_receipt', 'injection_point': 'malformed_status', 'min_count': 1, 'max_count': 1, 'expected_data': {'used': 1, 'total': 0, 'submit_count': 1}},
    {'code': 'native_fixture_tool_unknown', 'phase': 'native_receipt', 'injection_point': 'conflicting_status', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 1, 'revision': 2}},
    {'code': 'native_fixture_summary_incomplete', 'phase': 'native_receipt', 'injection_point': 'conflicting_status', 'min_count': 1, 'max_count': 1, 'expected_data': {'used': 1, 'total': 0, 'submit_count': 1}},
    {'code': 'native_fixture_tool_unknown', 'phase': 'native_receipt', 'injection_point': 'unknown_status', 'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 1, 'revision': 2}},
    {'code': 'native_fixture_summary_incomplete', 'phase': 'native_receipt', 'injection_point': 'unknown_status', 'min_count': 1, 'max_count': 1, 'expected_data': {'used': 1, 'total': 0, 'submit_count': 1}},
    {'code': 'native_fixture_summary_incomplete', 'phase': 'native_receipt', 'injection_point': 'missing_receipt', 'min_count': 1, 'max_count': 1, 'expected_data': {'used': 0, 'total': 1, 'submit_count': 1}},
    {'code': 'native_fixture_summary_incomplete', 'phase': 'native_receipt', 'injection_point': 'running_only', 'min_count': 1, 'max_count': 1, 'expected_data': {'used': 0, 'total': 1, 'submit_count': 1}},
]}

BOOTSTRAP = '''import importlib.util,json,resource,sys
from pathlib import Path
root,source,execution=Path(sys.argv[1]),Path(sys.argv[2]),sys.argv[3]
resource.setrlimit(resource.RLIMIT_FSIZE,(131072,131072))
resource.setrlimit(resource.RLIMIT_NOFILE,(128,128))
resource.setrlimit(resource.RLIMIT_CPU,(5,5))
def audit(name,args):
 if name.startswith('socket.'):raise RuntimeError('Network forbidden in native protocol fixture')
sys.addaudithook(audit)
sys.path[:0]=[str(source/'sandbox-runtime'),str(source/'shared'),str(source/'edit-worker')]
spec=importlib.util.spec_from_file_location('owned_native_runner',source/'sandbox-runtime/runner.py')
runner=importlib.util.module_from_spec(spec);spec.loader.exec_module(runner)
runner.ROOT=root;runner.WORK=root/'work';runner.CONTROL=root/'control';runner.BUNDLE=root/'bundle'
journal=runner.Journal(root/'journal.jsonl',2,7,byte_limit=65536,execution_id=execution)
ok=runner.native({'harness':'claude','model':'controlled-protocol'},'owned protocol fixture','http://127.0.0.1:1',journal)
journal.tool_summary()
print(json.dumps({'event':'native.fixture.returned','execution_id':execution,'result_count':int(ok)}))
'''

EXECUTABLE = '''import hashlib,json,os,sys
from pathlib import Path
def audit(name,args):
 if name.startswith('socket.'):raise RuntimeError('Network forbidden in native protocol fixture')
sys.addaudithook(audit)
root=Path(__file__).resolve().parents[2]
assert sys.argv[sys.argv.index('--output-format')+1]=='stream-json'
assert sys.argv[sys.argv.index('--model')+1]=='controlled-protocol'
assert os.environ['ANTHROPIC_API_KEY']=='sandbox-local-client'
assert not any(key in os.environ for key in ('UPDREAM_API_KEY','BILIBILI_LLM_GATEWAY_API_KEY','XIAOBAI_DB_PASSWORD'))
prompt=sys.stdin.buffer.read(32769);assert len(prompt)<=32768
receipt={'pid':os.getpid(),'parent_pid':os.getppid(),'prompt_sha256':hashlib.sha256(prompt).hexdigest()}
with (root/'invocations.jsonl').open('a') as output:output.write(json.dumps(receipt)+'\\n')
raw=(root/'events.jsonl').read_bytes();assert len(raw)<=32768
sys.stdout.buffer.write(raw);sys.stdout.buffer.flush()
'''


def use(identity):
    return {'type': 'assistant', 'message': {'content': [
        {'type': 'tool_use', 'id': identity, 'name': 'Write', 'input': {'file_path': 'PRIVATE_INPUT'}}]}}


def result(identity, fields):
    return {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': identity, **fields}]}}


class ClaudeNativeReceipts(unittest.TestCase):
    def setUp(self):
        previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, previous_umask)

    def launch(self, root, name, fields, execution, evidence):
        folder = root / name
        folder.mkdir(mode=0o700)
        for relative in ('work', 'control', 'bundle/bin'):
            (folder / relative).mkdir(parents=True, mode=0o700)
        events = [use(name)]
        if fields is not None:
            events.append(result(name, fields))
        if name == 'running_completed':
            events.extend([use('barrier'), result(name, {'status': 'completed'}), result('barrier', {})])
        raw = ''.join(json.dumps(row)+'\n' for row in events).encode()
        self.assertLessEqual(len(raw), 32768)
        (folder / 'events.jsonl').write_bytes(raw)
        executable = folder / 'bundle/bin/claude'
        executable.write_text('#!'+sys.executable+'\n'+EXECUTABLE)
        executable.chmod(0o700)
        env = {'PATH': str(Path(sys.executable).parent), 'LANG': 'C.UTF-8', 'TMPDIR': str(folder)}
        sink = RawEvidence(folder / 'process.raw.log', 131072)
        run = None
        try:
            run = capture([sys.executable, '-c', BOOTSTRAP, str(folder), str(ROOT), execution], env,
                          timeout=10, output_limit=131072, raw_sink=sink)
        finally:
            saved = sink.finish(stream_complete=run is not None and not run['timed_out'])
            (folder / 'capture.json').write_text(json.dumps(saved, indent=2))
        stdout = (folder / 'process.raw.log').read_bytes()
        sys.stdout.flush();sys.stdout.buffer.write(stdout);sys.stdout.buffer.flush()
        evidence.collector.feed('process_output', stdout)
        self.assertTrue(saved['complete'], saved)
        self.assertEqual(run['returncode'], 0, 'Original subprocess output is retained')
        self.assertTrue(run['output_complete'])
        self.assertEqual(hashlib.sha256(stdout).hexdigest(), saved['sha256'])
        self.assertEqual([json.loads(line) for line in stdout.splitlines()], [
            {'event': 'native.fixture.returned', 'execution_id': execution, 'result_count': 1}])
        journal = (folder / 'journal.jsonl').read_bytes()
        self.assertLessEqual(len(journal), 65536)
        rows = [json.loads(line) for line in journal.splitlines()]
        for raw_line, row in zip(journal.splitlines(keepends=True), rows):
            kind = row['kind']
            if kind not in {'tool.start', 'tool.end', 'sandbox.tool_summary', 'issue'}:
                continue
            # Audited projection of each original persisted row, not a tool call
            # invented from a final PASS. Keep raw kind, sequence and byte hash.
            observed = {key: row[key] for key in ('call_id', 'native_call_id', 'operation', 'outcome',
                'sequence', 'revision', 'submit_count', 'result_count', 'failed_attempt', 'used', 'total', 'requested') if key in row}
            observed.update(execution_id=execution, injection_point=name,
                            original_sha256=hashlib.sha256(raw_line).hexdigest())
            if kind == 'tool.end':
                observed['result_count'] = 1
                if row['outcome'] in {'failed', 'unknown'}:
                    observed.update(error_code='native_fixture_tool_'+row['outcome'], error_phase='native_receipt',
                                    reason='controlled_native_receipt_'+row['outcome'], side_effect_state='none')
            elif kind == 'sandbox.tool_summary' and row['outcome'] == 'unknown':
                observed.update(error_code='native_fixture_summary_incomplete', error_phase='native_receipt',
                                reason='original_journal_has_unknown_or_open_tool', side_effect_state='none')
            elif kind == 'issue':
                observed.update(error_code=row['issue']['code'], error_phase='native_tool',
                                reason='controlled_native_tool_rejection', exit_code=row['issue']['exit_code'], side_effect_state='none')
            telemetry.event('native.journal.'+kind, **observed)
        invocations = [json.loads(line) for line in (folder / 'invocations.jsonl').read_text().splitlines()]
        self.assertEqual(len(invocations), 1)
        self.assertEqual(invocations[0]['prompt_sha256'], hashlib.sha256(b'owned protocol fixture').hexdigest())
        self.assertNotEqual(invocations[0]['pid'], invocations[0]['parent_pid'])
        self.assertEqual((folder / 'control/native.log').read_bytes(), b'')
        return {'rows': rows, 'folder': str(folder), 'journal_sha256': hashlib.sha256(journal).hexdigest(),
                'invocations': invocations, 'input_sha256': hashlib.sha256(raw).hexdigest()}

    def test_real_claude_native_receipt_matrix(self):
        execution = uuid.uuid4().hex
        parent = ROOT / '.data/source-migration/claude-native-receipts'
        parent.mkdir(parents=True, exist_ok=True)
        root = parent / execution;root.mkdir(mode=0o700)
        observed = []
        with DirectToolEvidence(SELECTOR, {'execution_id': execution}) as evidence:
            for name, fields, expected in CASES:
                value = evidence.call('runner.native_protocol',
                    lambda: self.launch(root, name, fields, execution, evidence),
                    lambda value: {'result_category': 'native_protocol_process_returned',
                                   'result_count': len(value['rows']), 'submit_count': len(value['invocations'])})
                rows = value['rows'];calls = [row for row in rows if row['kind'].startswith('tool.')]
                ends = [row for row in calls if row['kind'] == 'tool.end' and row['native_call_id'] == name]
                self.assertEqual([row['outcome'] for row in ends], [] if expected == 'open' else [expected])
                for row in rows:
                    self.assertEqual(row['revision'], 2)
                self.assertEqual([row['sequence'] for row in rows], list(range(8, 8+len(rows))))
                for row in calls:
                    self.assertEqual(row['execution_id'], execution)
                    self.assertEqual(row['call_id'], execution+':claude:1:'+row['native_call_id'])
                    self.assertEqual(row['operation'], 'Write')
                self.assertNotIn('PRIVATE', json.dumps(rows))
                summary = rows[-1]
                self.assertEqual(summary['kind'], 'sandbox.tool_summary')
                self.assertEqual(summary['submit_count'], 2 if name == 'running_completed' else 1)
                self.assertEqual(summary['result_count'], (2 if name == 'running_completed' else 1) if expected == 'completed' else 0)
                self.assertEqual(summary['failed_attempt'], int(expected == 'failed'))
                self.assertEqual(summary['used'], int(expected == 'unknown'))
                self.assertEqual(summary['total'], int(expected == 'open'))
                self.assertEqual(summary['requested'], 0)
                self.assertEqual(summary['outcome'], 'unknown' if expected in {'unknown', 'open'} else 'completed')
                self.assertEqual(len([row for row in rows if row['kind'] == 'issue']), int(expected == 'failed'))
                if name == 'running_completed':
                    barrier = next(row for row in calls if row['native_call_id'] == 'barrier' and row['kind'] == 'tool.start')
                    self.assertGreater(ends[0]['sequence'], barrier['sequence'], 'running prematurely closed the original call')
                observed.append({'scenario': name, 'expected': expected, **value})

            def route():
                self.assertEqual([row['name'] for row in evidence.calls], ['runner.native_protocol'] * len(CASES))
                return {'matched_count': len(evidence.calls), 'expected_count': len(CASES)}

            def duplicates():
                self.assertEqual(sum(len(value['invocations']) for value in observed), len(CASES))
                ids = [row['call_id'] for value in observed for row in value['rows'] if row['kind'] == 'tool.start']
                self.assertEqual(len(ids), len(set(ids)))
                return {'submit_count': len(CASES), 'result_count': len(ids)}

            def identity():
                for value in observed:
                    original = (Path(value['folder']) / 'journal.jsonl').read_bytes()
                    self.assertEqual(hashlib.sha256(original).hexdigest(), value['journal_sha256'])
                    self.assertEqual(json.loads(original.splitlines()[-1])['execution_id'], execution)
                return {'matched_count': len(observed), 'expected_count': len(CASES)}

            evidence.assertion('dedicated_tools_first', route)
            evidence.assertion('no_duplicate_side_effects', duplicates)
            evidence.assertion('original_identity_preserved', identity)
        (root / 'report.json').write_text(json.dumps({'case': SELECTOR, 'execution_id': execution,
            'fidelity': 'local_native_protocol_with_controlled_executable', 'cloud_or_installed_cli': False,
            'scenarios': observed}, ensure_ascii=False, indent=2))
        for path in root.rglob('*'):
            expected_mode = 0o700 if path.is_dir() or path.name == 'claude' else 0o600
            self.assertEqual(path.stat().st_mode & 0o777, expected_mode, str(path.relative_to(root)))


if __name__ == '__main__':
    unittest.main(verbosity=2)

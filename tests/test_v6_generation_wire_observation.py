"""Real local subprocess and parameter-byte evidence; no supplier/network/SQL."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from shared.business import _forward_child_line
from shared import telemetry as obs

ROOT = Path(__file__).resolve().parents[1]
JOB, KEY = 'a' * 32, 'b' * 64


class GenerationWireObservation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=ROOT / '.data/source-migration/tmp')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.params = self.root / 'params.json'
        self.values = {'duration': 45, 'generate_type': 'ref2v',
                       'ref_images': ['https://private.invalid/tail?token=PRIVATE_ONE',
                                      'https://private.invalid/design?signature=PRIVATE_TWO'],
                       'prompt': 'PRIVATE_PROMPT'}
        self.params.write_text(json.dumps(self.values, ensure_ascii=False, indent=2))
        self.cli = self.root / 'fixture.py'
        self.cli.write_text('''import hashlib,json,pathlib,sys,time
path=pathlib.Path(sys.argv[sys.argv.index('--params-json')+1])
raw=path.read_bytes()
marker=path.parent/'calls'
with marker.open('a') as stream:stream.write('invoked\\n')
mode=sys.argv[-1]
if mode=='mutate':path.write_text('{"PRIVATE_CHANGED":true}')
if mode=='empty':
    print('invalid argument PRIVATE',file=sys.stderr)
    sys.exit(2)
if mode=='timeout':time.sleep(5)
print(json.dumps({'ok':True,'data':{'task_id':'local-fixture-task','read_sha256':hashlib.sha256(raw).hexdigest()}}))
''')

    def invoke(self, mode='normal', *, executable=True):
        # Two actual process boundaries: edit CLI -> supplier CLI fixture.
        source = '''import json,sys
from pathlib import Path
from shared import telemetry as obs
sys.path.insert(0,str(Path.cwd()/'experiments/video-agent'))
from core import executor
if sys.argv[3]=='timeout':
    original=executor.subprocess.run
    def bounded(*args,**kwargs):
        kwargs['timeout']=0.2
        return original(*args,**kwargs)
    executor.subprocess.run=bounded
cmd=[sys.executable,sys.argv[1],'generate','video','--params-json',sys.argv[2],
     '--idempotency-key','b'*64,'--prompt','PRIVATE_COMMAND',sys.argv[3]]
if sys.argv[4]=='missing':cmd[0]='/no-such-owned-executable'
with obs.bind(job_id='a'*32,request_key='b'*64):
    result=executor.default_updream_runner(cmd)
print(json.dumps(result))
'''
        child = subprocess.run([sys.executable, '-c', source, str(self.cli), str(self.params), mode,
                                'present' if executable else 'missing'], cwd=ROOT,
                               env={**os.environ, 'XIAOBAI_SERVICE': 'edit-cli', 'XIAOBAI_LOG_LEVEL': 'INFO'},
                               capture_output=True, text=True, timeout=10, check=True)
        records = [{**json.loads(line), '_line_sha256': hashlib.sha256((line + '\n').encode()).hexdigest()}
                   for line in child.stderr.splitlines() if line.startswith('{')]
        self.assertNotIn('PRIVATE', child.stderr)
        self.assertNotIn('https://', child.stderr)
        return json.loads(child.stdout), records

    def forward(self, row, *, job=JOB):
        with obs.bind(job_id='host-context-must-not-override-owned-job'):
            _forward_child_line(json.dumps(row), 'run-generation', {'id': job})

    def test_actual_cli_reads_exact_parameters_and_info_event_survives_host(self):
        raw = self.params.read_bytes()
        reply, records = self.invoke()
        self.assertTrue(reply['ok'])
        self.assertEqual((self.root / 'calls').read_text(), 'invoked\n')
        self.assertEqual(len(records), 1)
        row = records[0]
        self.assertEqual(row['event'], 'updream.generate.invoked')
        self.assertEqual(row['params_sha256'], reply['data']['read_sha256'])
        self.assertEqual(row['params_sha256'], hashlib.sha256(raw).hexdigest())
        self.assertEqual(row['params_bytes'], len(raw))
        refs = self.values['ref_images']
        self.assertEqual(row['ref_images_sha256'], [hashlib.sha256(ref.encode()).hexdigest() for ref in refs])
        self.assertEqual(row['ref_images_order_sha256'], hashlib.sha256(json.dumps(
            refs, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest())
        with self.assertLogs('xiaobai.events', level='INFO') as logged:
            self.forward({**row, 'prompt': 'PRIVATE_EXTRA', 'url': 'https://PRIVATE_URL'})
        host = json.loads(logged.records[0].getMessage())
        self.assertEqual((host['job_id'], host['request_key']), (JOB, KEY))
        self.assertEqual(host['ref_images_sha256'], row['ref_images_sha256'])
        self.assertNotIn('PRIVATE', json.dumps(host))

    def test_actual_timeout_is_not_an_acceptance_or_a_retry(self):
        reply, records = self.invoke('timeout')
        self.assertEqual(reply['error']['code'], 'TASK_TIMEOUT')
        self.assertEqual((self.root / 'calls').read_text(), 'invoked\n')
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['invocation_state'], 'timeout')
        self.assertFalse(any(row['event'] == 'provider.submit.end' for row in records))

    def test_stderr_cannot_authorize_new_route(self):
        from shared.provider import submission_error
        reply, records = self.invoke('empty')
        self.assertEqual(reply['error']['code'], 'CLI_RECEIPT_MISSING')
        self.assertNotIn('PRIVATE', str(reply))
        self.assertIsNone(submission_error(reply)[0])
        self.assertEqual(len(records), 1)

    def test_failed_spawn_cannot_claim_actual_invocation(self):
        reply, records = self.invoke(executable=False)
        self.assertEqual(reply['error']['code'], 'CLI_START_FAILED')
        self.assertEqual(records, [])
        self.assertFalse((self.root / 'calls').exists())

    def test_changed_parameters_are_missing_evidence_not_retried_or_validated(self):
        reply, records = self.invoke('mutate')
        self.assertTrue(reply['ok'])
        self.assertEqual((self.root / 'calls').read_text(), 'invoked\n')
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['event'], 'updream.generate.evidence_unavailable')
        self.assertEqual(records[0]['reason'], 'original_parameters_changed_during_invocation')

    def test_observation_bound_does_not_invent_or_resubmit_oversized_parameters(self):
        self.params.write_bytes(b' ' * (1024**2 + 1))
        reply, records = self.invoke()
        self.assertTrue(reply['ok'])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['event'], 'updream.generate.evidence_unavailable')
        self.assertEqual((self.root / 'calls').read_text(), 'invoked\n')

    def test_foreign_identity_invalid_hashes_counts_and_event_names_do_not_forward(self):
        _, records = self.invoke()
        row = records[0]
        for fields in ({'job_id': 'c' * 32}, {'request_key': 'PRIVATE'}, {'params_bytes': 1024**2 + 1},
                       {'duration': float('nan')}, {'ref_images_count': True}, {'ref_images_count': 0},
                       {'ref_images_sha256': ['x']}, {'event': 'updream.generate.invoked_extra'},
                       {'invocation_state': 'prepared'}, {'generate_type': 'https://PRIVATE'}):
            with self.subTest(fields=fields), self.assertNoLogs('xiaobai.events', level='INFO'):
                self.forward({**row, **fields})
        with self.assertNoLogs('xiaobai.events', level='INFO'):
            _forward_child_line(json.dumps(row), 'run-generation')

    def test_wire_rejects_reordered_actual_references_and_duplicate_invocations(self):
        from v6_video_acceptance import wire_evidence
        _, records = self.invoke()
        expected = {'job_id': JOB, 'request_key': KEY, 'task_id': 'local-fixture-task',
                    'duration': 45, 'generate_type': 'ref2v', 'ref_images': self.values['ref_images'],
                    'params_sha256': hashlib.sha256(self.params.read_bytes()).hexdigest(),
                    'params_bytes': self.params.stat().st_size}
        # Deliberately synthetic receipt for contract testing, not a supplier claim.
        accepted = {'event': 'provider.submit.end', 'status': 'accepted', 'job_id': JOB,
                    'request_key': KEY, 'provider_job_id': 'local-fixture-task', '_line_sha256': 'c' * 64}
        self.assertTrue(wire_evidence([*records, accepted], [expected])['complete'])
        with self.assertRaisesRegex(ValueError, 'references'):
            wire_evidence([{**records[0], 'ref_images_sha256': records[0]['ref_images_sha256'][::-1]},
                           accepted], [expected])
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            wire_evidence([*records, *records, accepted], [expected])


if __name__ == '__main__':
    unittest.main()

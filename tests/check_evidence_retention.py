"""Owned real child processes, role-log rotation and private evidence files.

No database, model, cloud sandbox or supplier is contacted.
"""
import hashlib
import json
import logging
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.process_evidence_files import RawEvidence
from scripts.real_machine_acceptance import FileLogCapture, ProcessCollector
from scripts.real_machine_hooks import DirectToolEvidence
from scripts.run_real_machine_cases import capture
from scripts.service_runner import LockedRotatingFileHandler


class EvidenceRetentionMachine(unittest.TestCase):
    def setUp(self):
        (ROOT / '.data').mkdir(exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix='evidence-machine-', dir=ROOT / '.data')
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def exercise(self, mode):
        execution = self.root.name
        path = self.root / 'role.log'
        handler = LockedRotatingFileHandler(path, maxBytes=8 * 1024**2, backupCount=3)
        handler.emit(logging.LogRecord('owned', logging.INFO, '', 1,
                                       '{"event":"before.capture"}', (), None))
        handler.close()
        collector = ProcessCollector(observation_limit=16384)
        collector.add_source('process_output')
        logs = FileLogCapture([path], collector)
        raw = RawEvidence(self.root / 'stdout.raw.log', 4096)
        marker = self.root / 'created.once'
        child = self.root / 'writer.py'
        child.write_text('''import fcntl,json,logging,sys
from pathlib import Path
from scripts.service_runner import LockedRotatingFileHandler
path,marker,execution,mode=sys.argv[1:]
with open(marker,'xb') as stream: stream.write(execution.encode())
handler=LockedRotatingFileHandler(path,maxBytes=8*1024**2,backupCount=1 if mode=='evicted' else 3)
for index in range(5001):
    if index in (2000,4000):
        with handler.gate.open('a') as gate:
            fcntl.flock(gate,fcntl.LOCK_EX); handler.doRollover()
    value=json.dumps({'event':'evidence.tick','execution_id':execution,'index':index})
    handler.emit(logging.LogRecord('owned',logging.INFO,'',1,value,(),None))
handler.close()
print(execution,flush=True)
if mode=='limited': print('x'*20000,flush=True)
''')
        command = [sys.executable, str(child), str(path), str(marker), execution, mode]
        operations = []
        with DirectToolEvidence(self._testMethodName, {'execution_id': execution}) as evidence:
            def run_child():
                operations.append('child')
                return capture(command, {**os.environ, 'PYTHONPATH': str(ROOT)}, timeout=10,
                               output_limit=4096, collector=collector, raw_sink=raw)
            try:
                result = evidence.call('retention.child', run_child,
                    lambda value: {'result_category': 'captured_child', 'actual_bytes': value['output_bytes'],
                                   'result_count': int(value['returncode'] == 0)})
            finally:
                raw.finish()
                logs.finish(directory=self.root)
            collection = collector.report()
            service = next(row for row in collection['sources'] if row['kind'] == 'journal')
            snapshot = raw.finish()
            self.assertEqual(result['returncode'], 0)
            if mode == 'evicted':
                self.assertFalse(service['complete'])
                self.assertIn('service_log_gap_or_limit', collection['missing'])
            else:
                self.assertTrue(service['complete'])
                self.assertEqual(service['records'], 5001)
                self.assertEqual(len(service['rotation_segments']), 3)
                saved = (self.root / 'service_log_0.raw.log').read_bytes()
                self.assertEqual(hashlib.sha256(saved).hexdigest(), service['sha256'])
                self.assertEqual(len(saved), service['bytes'])
                self.assertEqual(sum(row['bytes'] for row in service['rotation_segments']), len(saved))
                self.assertFalse(collection['missing'])
            self.assertEqual(snapshot['complete'], mode != 'limited')
            self.assertEqual(result['output_complete'], mode != 'limited')
            self.assertLessEqual(snapshot['saved_bytes'], 4096)
            def routing():
                self.assertEqual(operations, ['child'])
                self.assertTrue(child.is_relative_to(self.root))
                self.assertEqual(len(collector.claims), 0)
                self.assertFalse(any(row.get('operation') for row in collection['observations']))
                return {'result_count': len(operations), 'expected_count': 1}
            def duplicates():
                self.assertEqual(marker.read_text(), execution)
                self.assertEqual(len(list(self.root.glob('created.*'))), 1)
                before = (self.root / 'stdout.raw.log').read_bytes()
                with self.assertRaises(FileExistsError): RawEvidence(self.root / 'stdout.raw.log', 4096)
                self.assertEqual((self.root / 'stdout.raw.log').read_bytes(), before)
                return {'submit_count': len(operations), 'resource_count': 1}
            def identities():
                saved = (self.root / 'stdout.raw.log').read_bytes()
                self.assertTrue(saved.startswith(execution.encode() + b'\n'))
                self.assertEqual(hashlib.sha256(saved).hexdigest(), snapshot['saved_sha256'])
                self.assertEqual((self.root / 'stdout.raw.log').stat().st_mode & 0o777, 0o600)
                return {'matched_count': 1, 'actual_bytes': len(saved)}
            evidence.assertion('dedicated_tools_first', routing)
            evidence.assertion('no_duplicate_side_effects', duplicates)
            evidence.assertion('original_identity_preserved', identities)

    def test_long_child_preserves_two_rotations_and_original_output(self):
        self.exercise('complete')

    def test_evicted_rotation_origin_is_explicitly_incomplete(self):
        self.exercise('evicted')

    def test_stdout_budget_does_not_repeat_or_interrupt_child(self):
        self.exercise('limited')


if __name__ == '__main__':
    unittest.main(verbosity=2)

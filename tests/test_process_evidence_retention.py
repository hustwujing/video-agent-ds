"""Real local files, locks and subprocesses; no SQL or supplier calls."""
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from scripts import real_machine_acceptance as audit
from scripts import run_real_machine_cases as runner
from scripts.service_runner import LockedRotatingFileHandler


class EvidenceRetention(unittest.TestCase):
    def setUp(self):
        data = Path(__file__).resolve().parents[1] / '.data'
        data.mkdir(exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(prefix='evidence-test-', dir=data)
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def handler(self, backups=3):
        path = self.root / 'role.log'
        handler = LockedRotatingFileHandler(path, maxBytes=1024, backupCount=backups)
        self.addCleanup(handler.close)
        return path, handler

    def emit(self, handler, event, **fields):
        raw = json.dumps({'event': event, **fields})
        handler.emit(logging.LogRecord('owned', logging.INFO, '', 1, raw, (), None))

    def rotate(self, handler):
        # Use the production writer's lock and rotation operation.
        with handler.gate.open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            handler.doRollover()

    def test_two_rotations_retain_exact_order_and_private_bytes(self):
        path, handler = self.handler()
        self.emit(handler, 'old.failed', error_code='historical')
        collector = audit.ProcessCollector()
        capture = audit.FileLogCapture([path], collector)
        self.emit(handler, 'job.start', job_id='a' * 32)
        self.rotate(handler)
        self.emit(handler, 'provider.submit.end', task_id='original-task')
        self.rotate(handler)
        self.emit(handler, 'job.end', job_id='a' * 32)
        evidence = self.root / 'evidence'; evidence.mkdir(mode=0o700)
        capture.finish(directory=evidence)
        report = collector.report()
        self.assertFalse(report['missing'])
        self.assertEqual([x['event'] for x in report['observations']],
                         ['job.start', 'provider.submit.end', 'job.end'])
        source = report['sources'][0]
        self.assertTrue(source['complete'])
        self.assertEqual(len(source['rotation_segments']), 3)
        raw = (evidence / 'service_log_0.raw.log').read_bytes()
        self.assertNotIn(b'old.failed', raw)
        self.assertEqual(hashlib.sha256(raw).hexdigest(), source['sha256'])
        self.assertEqual((evidence / 'service_log_0.raw.log').stat().st_mode & 0o777, 0o600)
        self.assertEqual(sum(x['bytes'] for x in source['rotation_segments']), len(raw))

    def test_evicted_original_or_unlocked_rename_cannot_certify_chain(self):
        path, handler = self.handler(backups=1)
        self.emit(handler, 'before')
        collector = audit.ProcessCollector(); capture = audit.FileLogCapture([path], collector)
        self.rotate(handler); self.emit(handler, 'middle')
        self.rotate(handler); self.emit(handler, 'after')
        capture.finish()
        self.assertFalse(collector.report()['sources'][0]['complete'])
        plain = self.root / 'plain.log'; plain.write_text('before\n')
        collector = audit.ProcessCollector(); capture = audit.FileLogCapture([plain], collector)
        plain.rename(self.root / 'plain.log.1'); plain.write_text('after\n')
        capture.finish()
        self.assertFalse(collector.report()['sources'][0]['complete'])

    def test_gate_contention_is_bounded_and_not_a_successful_empty_capture(self):
        path, handler = self.handler(); self.emit(handler, 'before')
        collector = audit.ProcessCollector(); capture = audit.FileLogCapture([path], collector)
        code = ('import fcntl,sys,time; f=open(sys.argv[1],"a"); '
                'fcntl.flock(f,fcntl.LOCK_EX); print("locked",flush=True); time.sleep(5)')
        process = subprocess.Popen([sys.executable, '-c', code, str(handler.gate)], stdout=subprocess.PIPE)
        try:
            self.assertEqual(process.stdout.readline(), b'locked\n')
            started = time.monotonic()
            capture.finish()
            self.assertLess(time.monotonic() - started, .5)
            self.assertFalse(collector.report()['sources'][0]['complete'])
            self.assertEqual(collector.report()['sources'][0]['capture_error_code'],
                             'evidence_rotation_gate_busy')
        finally:
            process.terminate(); process.wait(timeout=2); process.stdout.close()

    def test_replaced_gate_and_symlinked_rotation_fail_closed(self):
        path, handler = self.handler(); self.emit(handler, 'before')
        collector = audit.ProcessCollector(); capture = audit.FileLogCapture([path], collector)
        self.rotate(handler); self.emit(handler, 'after')
        original_gate = self.root / 'old.lock'; handler.gate.rename(original_gate)
        handler.gate.touch()
        capture.finish()
        self.assertFalse(collector.report()['sources'][0]['complete'])
        collector = audit.ProcessCollector(); capture = audit.FileLogCapture([path], collector)
        self.rotate(handler); self.emit(handler, 'new')
        backup = Path(str(path) + '.1'); moved = self.root / 'moved'; backup.rename(moved); backup.symlink_to(moved)
        capture.finish()
        self.assertFalse(collector.report()['sources'][0]['complete'])

    def test_record_budget_is_explicit_and_late_error_is_not_dropped(self):
        collector = audit.ProcessCollector(observation_limit=16384)
        collector.add_source('local')
        collector.feed('local', b'{"event":"provider.wait.end"}\n' * 5000)
        collector.feed('local', b'{"event":"job.end","error_code":"late_failure"}\n')
        collector.finish_source('local')
        report = collector.report()
        self.assertTrue(report['sources'][0]['complete'])
        self.assertEqual(len(report['observations']), 5001)
        self.assertIn('structured_error', report['observations'][-1]['signals'])
        limited = audit.ProcessCollector(observation_limit=64); limited.add_source('local')
        limited.feed('local', b'{"event":"tick"}\n' * 65); limited.finish_source('local')
        self.assertIn('observation_count_limit', limited.report()['missing'])
        for value in (True, 0, 16385):
            with self.assertRaises(ValueError): audit.ProcessCollector(observation_limit=value)

    def test_stdout_original_bytes_are_retained_without_public_body(self):
        from scripts.process_evidence_files import RawEvidence
        path = self.root / 'stdout.raw.log'
        sink = RawEvidence(path, 4096)
        collector = audit.ProcessCollector(); collector.add_source('process_output')
        result = runner.capture([sys.executable, '-c', 'print("private test body")'],
                                os.environ.copy(), timeout=3, output_limit=4096,
                                collector=collector, raw_sink=sink)
        snapshot = sink.finish()
        self.assertEqual(result['returncode'], 0)
        self.assertEqual(path.read_bytes(), b'private test body\n')
        self.assertTrue(snapshot['complete'])
        self.assertEqual(snapshot['sha256'], collector.report()['sources'][0]['sha256'])
        self.assertNotIn('private test body', runner.acceptance.safe_output(result['output']))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError): RawEvidence(path, 4096)

    def test_timeout_retains_bytes_but_never_claims_complete_stream(self):
        from scripts.process_evidence_files import RawEvidence
        sink = RawEvidence(self.root / 'timeout.raw.log', 4096)
        result = runner.capture([sys.executable, '-c',
            'import time; print("original receipt", flush=True); time.sleep(5)'],
            os.environ.copy(), timeout=.2, output_limit=4096, raw_sink=sink)
        self.assertTrue(result['timed_out'])
        snapshot = sink.finish()
        self.assertFalse(snapshot['complete'])
        self.assertFalse(snapshot['stream_complete'])
        self.assertEqual(snapshot['error_code'], 'raw_evidence_stream_incomplete')
        self.assertEqual((self.root / 'timeout.raw.log').read_bytes(), b'original receipt\n')

    def test_stdout_limit_and_disk_failure_keep_draining_child(self):
        from scripts.process_evidence_files import RawEvidence
        for failed in (False, True):
            with self.subTest(disk_failure=failed):
                sink = RawEvidence(self.root / ('failed' if failed else 'limited'), 128)
                marker = self.root / ('marker_failed' if failed else 'marker_limited')
                code = 'import pathlib; print("x"*10000); pathlib.Path(' + repr(str(marker)) + ').touch()'
                context = patch.object(sink, '_write', side_effect=OSError('controlled')) if failed else patch.dict(os.environ, {})
                with context:
                    result = runner.capture([sys.executable, '-c', code], os.environ.copy(),
                                            timeout=3, output_limit=128, raw_sink=sink)
                snapshot = sink.finish()
                self.assertEqual(result['returncode'], 0)
                self.assertTrue(marker.exists())
                self.assertFalse(snapshot['complete'])
                self.assertEqual(snapshot['bytes'], 10001)
                self.assertLessEqual(snapshot['saved_bytes'], 128)

    def test_private_directory_required_before_raw_file_creation(self):
        from scripts.process_evidence_files import RawEvidence
        public = self.root / 'public'; public.mkdir(mode=0o755)
        public.chmod(0o755)
        with self.assertRaises(PermissionError): RawEvidence(public / 'raw.log', 128)
        linked = self.root / 'linked'; linked.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(PermissionError): RawEvidence(linked / 'raw.log', 128)
        self.assertFalse((public / 'raw.log').exists())
        self.assertFalse((self.root / 'raw.log').exists())

    def test_run_disk_budget_is_checked_before_reserving_or_starting_work(self):
        from scripts.process_evidence_files import reserve_run_directory
        path = self.root / 'not-created'
        for count, size, logs in ((257, 4096, False), (65, 4 * 1024**2, False),
                                  (52, 1024**2, True)):
            with self.assertRaises(ValueError): reserve_run_directory(path, count, size, logs)
            self.assertFalse(path.exists())

    def test_new_catalog_cases_do_not_erase_reviewed_fault_assertions(self):
        from scripts import build_real_machine_manifest as manifest
        folder = self.root / 'catalog'; (folder / 'tests').mkdir(parents=True)
        prior = {'id': 'RM-OWNED-001', 'origin': 'existing', 'selector': 'owned',
                 'suite_command': 'tests/owned.py', 'acceptance_policy': {
                     'expected_errors': [{'code': 'owned_fault', 'max_count': 1}]}}
        (folder / 'tests/real_machine_cases.json').write_text(json.dumps({'cases': [prior]}))
        updated = {**prior, 'acceptance_policy': {'expected_errors': []}}
        with patch.object(manifest, 'ROOT', folder):
            restored = manifest.preserve_case_ids([updated])
            self.assertEqual(restored[0]['acceptance_policy'], prior['acceptance_policy'])
            changed = {**prior, 'acceptance_policy': {'expected_errors': [{'code': 'new_fault'}]}}
            self.assertEqual(manifest.preserve_case_ids([changed])[0]['acceptance_policy'],
                             changed['acceptance_policy'])

    def test_concurrent_runner_reserves_evidence_before_executing_child(self):
        marker = self.root / 'executions'
        child = self.root / 'owned.py'
        child.write_text('import pathlib,time\nwith pathlib.Path(' + repr(str(marker)) +
                         ').open("ab") as f: f.write(b"executed\\n")\ntime.sleep(.1)\n'
                         'print(\'{"case":"owned","passed":true}\')\n')
        manifest = self.root / 'manifest.json'
        manifest.write_text(json.dumps({'total_cases': 1, 'cases': [{'id': 'owned',
            'selector': 'owned', 'suite_command': str(child), 'impacts': [], 'asserts': []}]}))
        output = self.root / 'report.json'
        command = [sys.executable, str(runner.ROOT / 'scripts/run_real_machine_cases.py'),
                   '--manifest', str(manifest), '--output', str(output)]
        children = [subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                    for _ in range(2)]
        try:
            results = [process.communicate(timeout=5)[0] for process in children]
        finally:
            for process in children:
                if process.poll() is None: process.kill(); process.wait(timeout=2)
        self.assertEqual(marker.read_bytes(), b'executed\n')
        self.assertEqual(sum(b'"selected_cases": 1' in value for value in results), 1)
        original = output.read_bytes()
        repeated = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=5)
        self.assertNotEqual(repeated.returncode, 0)
        self.assertEqual(marker.read_bytes(), b'executed\n')
        self.assertEqual(output.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()

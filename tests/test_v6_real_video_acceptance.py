"""Offline entrypoint contracts and full FFmpeg files, not paid supplier evidence."""
from copy import deepcopy
from contextlib import nullcontext, redirect_stdout
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from run_real_v6_video_acceptance import load_journal, main
from v6_video_acceptance import (SELECTORS, VideoAudit, MediaPoolProof, continuation_binding, digest,
                                media_file, original_receipt, wire_evidence)


class VideoAcceptanceContract(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.network = patch.object(socket, 'create_connection', side_effect=AssertionError('offline test attempted network'))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.take = {'take_id': 'source_v1', 'version': 1, 'task_id': 'original-source',
                     'media_job_id': 'original-job'}
        self.receipt = {'job_id': 'original-job', 'conversation_id': 'owned-cid', 'media_kind': 'video',
                        'item_id': 'source', 'request_key': 'original-key', 'state': 'completed',
                        'task_id': 'original-source'}
        self.expected = {'job_id': 'original-job', 'request_key': 'original-key', 'task_id': 'original-source',
                         'duration': 45, 'generate_type': 't2v', 'ref_images': []}

    def records(self):
        common = {'job_id': 'original-job', 'request_key': 'original-key'}
        values = [
            {**common, 'event': 'updream.cli', 'direction': 'input', 'body': json.dumps(['updream', 'generate', 'video', '--idempotency-key', 'original-key'])},
            {**common, 'event': 'updream.cli.params', 'direction': 'input', 'body': json.dumps({'duration': 45, 'generate_type': 't2v'})},
            {**common, 'event': 'provider.submit.end', 'status': 'accepted', 'provider_job_id': 'original-source'}]
        import hashlib
        return [{**row, '_line_sha256': hashlib.sha256((json.dumps(row) + '\n').encode()).hexdigest()} for row in values]

    def verify_receipt(self, rows):
        return original_receipt(rows, job_id='original-job', cid='owned-cid', shot_id='source',
                                request_key='original-key', take=self.take)

    def test_offline_plan_declares_one_45_second_request_or_exact_parent_plan(self):
        for case, requests in [('duration45', 1), ('continuation', 2)]:
            output = io.StringIO()
            with patch.object(sys, 'argv', ['case', 'plan', '--case', case]), redirect_stdout(output):
                main()
            result = json.loads(output.getvalue())
            self.assertEqual(result['case'], SELECTORS[case])
            self.assertEqual(result['new_supplier_requests'], requests)
            self.assertEqual(result['process_status'], 'not_run')
            self.assertTrue(result['stop_on_unknown'])

    def test_paid_start_requires_explicit_gate_before_fixture_import(self):
        with patch.dict(os.environ, {'XIAOBAI_RUN_PAID_MATERIAL_SHOOT': '0'}), \
                patch.object(sys, 'argv', ['case', 'start', '--case', 'duration45', '--output', str(self.root / 'journal.json')]):
            with self.assertRaisesRegex(RuntimeError, 'explicitly authorized'):
                main()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_journal_requires_original_identity_private_mode_and_preserves_bytes(self):
        path = self.root / 'original.json'
        path.write_text(json.dumps({'fixture': {'cid': 'owned'}, 'run_id': 'run', 'jobs': []}))
        path.chmod(0o600)
        before = path.read_bytes()
        self.assertEqual(load_journal(path)['run_id'], 'run')
        self.assertEqual(path.read_bytes(), before)
        path.chmod(0o644)
        with self.assertRaisesRegex(ValueError, 'private'):
            load_journal(path)
        alias = self.root / 'alias.json'; alias.symlink_to(path)
        with self.assertRaises(ValueError):
            load_journal(alias)

    def test_exact_child_target_and_quote_ceiling_stop_before_approval_consumption(self):
        import run_real_generation_domains as domains
        flow = domains.Canary.__new__(domains.Canary)
        flow.name, flow.case = 'continuation', {'cid': 'owned', 'tid': 'turn', 'lease': 'lease'}
        flow.report, flow.store = {'run_id': 'run', 'jobs': []}, object()
        flow.workspace = lambda: nullcontext((self.root, {}))
        flow.save = Mock()
        context = Mock()
        context.approval.return_value = {'approval_id': 'approval', 'quote': {'domain': 'video', 'estimated_credits': 6}}
        with patch.object(domains, 'run_cli', return_value={}), patch.object(domains, 'read_state', return_value={}), \
                patch.object(domains, 'confirm_fixture_script'), patch.object(domains, 'Tools', return_value=context), \
                patch.object(domains.db, 'tx', side_effect=AssertionError('budget refusal consumed approval')):
            with self.assertRaisesRegex(RuntimeError, 'budget'):
                flow.generate('video', 'smoke', selected=['exact-child'], max_credits=5)
        self.assertEqual(context.approval.call_args.args[1]['shot_ids'], ['exact-child'])
        self.assertEqual(flow.report['jobs'][0]['state'], 'intent_recorded')
        self.assertNotIn('job_id', flow.report['jobs'][0])

    def test_original_receipt_rejects_unknown_foreign_owner_scope_and_duplicates(self):
        self.assertEqual(self.verify_receipt([self.receipt])['task_id'], self.take['task_id'])
        for key, value in [('state', 'unknown'), ('conversation_id', 'other'), ('job_id', 'other'),
                           ('request_key', 'different'), ('task_id', 'new-task'), ('item_id', 'other')]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.verify_receipt([{**self.receipt, key: value}])
        with self.assertRaisesRegex(ValueError, 'Exactly one'):
            self.verify_receipt([self.receipt, self.receipt])

    def test_actual_wire_requires_original_command_parameters_and_acceptance(self):
        self.assertTrue(wire_evidence(self.records(), [self.expected])['complete'])
        for removed in range(3):
            with self.subTest(removed=removed):
                self.assertFalse(wire_evidence([row for index, row in enumerate(self.records()) if index != removed],
                                               [self.expected])['complete'])
        self.assertFalse(wire_evidence([], [self.expected])['complete'])

    def test_22_seconds_or_wrong_provider_task_cannot_satisfy_45_seconds(self):
        rows = self.records()
        rows[1]['body'] = json.dumps({'duration': 22, 'generate_type': 't2v'})
        with self.assertRaisesRegex(ValueError, 'duration'):
            wire_evidence(rows, [self.expected])
        rows = self.records(); rows[2]['provider_job_id'] = 'unrelated-task'
        with self.assertRaisesRegex(ValueError, 'task'):
            wire_evidence(rows, [self.expected])
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            wire_evidence([*self.records(), self.records()[0]], [self.expected])

    def test_redacted_reference_stays_needs_review_and_wrong_reference_fails(self):
        expected = {**self.expected, 'generate_type': 'ref2v', 'ref_images': ['https://example.invalid/exact-tail']}
        rows = self.records()
        rows[1]['body'] = json.dumps({'duration': 45, 'generate_type': 'ref2v', 'ref_images': ['[REDACTED]']})
        self.assertIn('original_tail_wire_reference_redacted', wire_evidence(rows, [expected])['missing'])
        rows[1]['body'] = json.dumps({'duration': 45, 'generate_type': 'ref2v', 'ref_images': ['https://example.invalid/other']})
        with self.assertRaisesRegex(ValueError, 'references'):
            wire_evidence(rows, [expected])

    def test_tail_binding_rejects_new_take_or_changed_original_bytes(self):
        source, tail = self.root / 'source.mp4', self.root / 'tail.png'
        source.write_bytes(b'original source fixture'); tail.write_bytes(b'original tail fixture')
        binding = {'source_shot_id': 'source', 'source_take': self.take, 'source_sha256': digest(source),
                   'tail_sha256': digest(tail), 'tail_offset_sec': .08}
        self.assertEqual(continuation_binding(binding, binding, self.take, source, tail)['take_id'], 'source_v1')
        with self.assertRaisesRegex(ValueError, 'Take'):
            continuation_binding(binding, binding, {**self.take, 'take_id': 'replacement'}, source, tail)
        tail.write_bytes(b'other tail')
        with self.assertRaisesRegex(ValueError, 'tail bytes'):
            continuation_binding(binding, binding, self.take, source, tail)

    def test_real_45_second_file_full_decode_and_22_second_rejection(self):
        path = self.root / 'original45.mp4'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc2=size=320x180:rate=6:duration=45', '-threads', '1', '-c:v', 'libx264',
                        '-pix_fmt', 'yuv420p', str(path)], check=True, timeout=30)
        proof = media_file(path, 45)
        self.assertTrue(proof['full_decode'])
        self.assertEqual(proof['sha256'], digest(path))
        self.assertEqual(proof['content_quality'], 'needs_review')
        with self.assertRaisesRegex(ValueError, 'duration'):
            media_file(path, 22)

    def test_real_local_supervisors_bind_all_workers_and_detect_exit(self):
        import signal
        import time
        data = self.root / 'data'
        worker = self.root / 'owned-worker.py'
        worker.write_text('import time\nprint("owned fixture worker ready", flush=True)\ntime.sleep(30)\n')
        runner = Path(__file__).resolve().parents[1] / 'scripts/service_runner.py'
        env = {**os.environ, 'XIAOBAI_DATA': str(data), 'XIAOBAI_SERVICE': 'media-worker',
               'XIAOBAI_MEDIA_WORKER_COUNT': '2'}
        processes = []
        def stop():
            for process in processes:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=5)
        self.addCleanup(stop)
        for _ in range(2):
            processes.append(subprocess.Popen([sys.executable, str(runner), sys.executable, str(worker)],
                                             env=env, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        deadline = time.monotonic() + 5
        while len(list((data / 'runtime').glob('media-worker-*.json'))) != 2:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.02)
        log = data / 'logs/media-worker.log'
        proof = MediaPoolProof(data, [log], 2, worker_script=worker)
        self.assertTrue(proof.finish()['complete'])
        self.assertEqual({row['supervisor_pid'] for row in proof.before['supervisors']}, {process.pid for process in processes})
        with self.assertRaisesRegex(ValueError, 'shared media-worker'):
            MediaPoolProof(data, [self.root / 'arbitrary.log'], 2, worker_script=worker)
        with self.assertRaises(ValueError):
            MediaPoolProof(data, [log], 1, worker_script=worker)
        os.killpg(processes[0].pid, signal.SIGTERM)
        processes[0].wait(timeout=5)
        with self.assertRaises(ValueError):
            proof.finish()

    def test_audit_missing_worker_logs_remains_review_and_keeps_raw(self):
        log = self.root / 'media.log'; log.write_text('')
        from scripts.real_machine_acceptance import ProcessCollector, FileLogCapture, evaluate_collected
        from v6_video_acceptance import POLICY
        outer = ProcessCollector()
        outer.add_source('process_output')
        independent = FileLogCapture([log], outer)
        audit = VideoAudit([log], self.root / 'audit', SELECTORS['duration45'])
        with log.open('a') as stream:
            stream.write(json.dumps({'event': 'owned-fixture-only'}) + '\n')
        output = io.StringIO()
        with redirect_stdout(output):
            result = audit.finish({'conversation_id': 'owned-cid'}, [self.expected], business=True)
        self.assertEqual(result['status'], 'needs_review')
        self.assertIn('missing_original_media_job_lifecycle', result['reasons'])
        self.assertIn('worker_pool_coverage_not_certified', result['reasons'])
        self.assertTrue((self.root / 'audit/service_log_0.raw.log').is_file())
        outer.feed('process_output', output.getvalue().encode())
        outer.finish_source('process_output')
        independent.finish()
        selector = SELECTORS['duration45']
        self.assertIn(selector, outer.claims)
        independently_reviewed = evaluate_collected({'selector': selector, 'acceptance_policy': POLICY},
                                                     outer.claims[selector], outer.report(), single_selector=True)
        self.assertEqual(independently_reviewed['status'], 'needs_review')
        business = [json.loads(line) for line in output.getvalue().splitlines() if '"acceptance"' in line]
        self.assertEqual([(row['case'], row['passed']) for row in business], [(selector, True)])

    def test_real_compiler_preserves_45_seconds_and_exact_continuation_edge(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
        from core import orchestrator
        with patch.object(orchestrator, 'RUNS_ROOT', self.root / 'runs'):
            fortyfive = orchestrator.init_run_plan(blueprint_id='free_create', run_id='duration45',
                script_shots=[{'shot_id': 'long', 'duration_sec': 45, 'enable_audio': False,
                               'dialogue_mode': 'none', 'visual_action': '河边树叶缓缓摇动'}], _persist=False)
            self.assertEqual(fortyfive['video_shots'][0]['duration_sec'], 45)
            self.assertTrue(fortyfive['video_shots'][0]['duration_explicit'])
            chain = orchestrator.init_run_plan(blueprint_id='free_create', run_id='chain', script_shots=[
                {'shot_id': 'original', 'duration_sec': 5, 'enable_audio': False, 'dialogue_mode': 'none'},
                {'shot_id': 'child', 'duration_sec': 5, 'enable_audio': False, 'dialogue_mode': 'none',
                 'continue_from_shot': 'original'}], _persist=False)
            self.assertEqual(chain['video_shots'][1]['continue_from_shot'], 'original')


if __name__ == '__main__':
    unittest.main()

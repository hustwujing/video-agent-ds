"""Offline entrypoint contracts and full FFmpeg files, not paid supplier evidence."""
from copy import deepcopy
from contextlib import nullcontext, redirect_stdout
import io
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from run_real_v6_video_acceptance import (load_journal, main, original_video_take, pending_child, require_original_lookup,
                                         save_lookup_receipt, workflow_class)
from v6_video_acceptance import (SELECTORS, VideoAudit, MediaPoolProof, continuation_binding, digest,
                                frozen_parameters, media_file, original_receipt, wire_evidence)


class VideoAcceptanceContract(unittest.TestCase):
    def setUp(self):
        credentials = patch.dict(os.environ, {'UPDREAM_API_KEY': 'offline-contract-placeholder'})
        credentials.start(); self.addCleanup(credentials.stop)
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
                         'duration': 45, 'generate_type': 't2v', 'ref_images': [],
                         'params_sha256': 'a' * 64, 'params_bytes': 50}

    def records(self):
        common = {'job_id': 'original-job', 'request_key': 'original-key'}
        values = [
            {**common, 'event': 'updream.generate.invoked', 'invocation_state': 'returned',
             'duration': 45, 'generate_type': 't2v', 'params_sha256': 'a' * 64, 'params_bytes': 50,
             'ref_images_sha256': [], 'ref_images_count': 0,
             'ref_images_order_sha256': hashlib.sha256(b'[]').hexdigest()},
            {**common, 'event': 'provider.submit.end', 'status': 'accepted', 'provider_job_id': 'original-source'}]
        return [{**row, '_line_sha256': hashlib.sha256((json.dumps(row) + '\n').encode()).hexdigest()} for row in values]

    def verify_receipt(self, rows):
        return original_receipt(rows, job_id='original-job', cid='owned-cid', shot_id='source',
                                request_key='original-key', take=self.take)

    @staticmethod
    def recovery_fixture():
        saved = {'case': SELECTORS['continuation'], 'run_id': 'original-run',
                 'planned_targets': ['parent', 'child'], 'jobs': [
                     {'selected': ['parent'], 'domain': 'video', 'state': 'completed',
                      'job_id': 'original-job', 'approval_id': 'original-approval'}]}
        state = {'run_id': saved['run_id'], 'video_shots': [
            {'shot_id': 'parent', 'status': 'completed', 'takes': [{'task_id': 'original-task'}]},
            {'shot_id': 'child', 'continue_from_shot': 'parent', 'shot_state': 'generate',
             'status': 'pending', 'takes': [], 'adapter_routes': {'primary': {'model': 'original-model'}}}]}
        return saved, state

    def test_pending_child_keeps_exact_plan_and_rejects_every_existing_intent(self):
        saved, state = self.recovery_fixture()
        before = deepcopy((saved, state))
        self.assertEqual(pending_child(saved, state, 'parent'), 'child')
        self.assertEqual((saved, state), before)
        for key, value in [('status', 'cancelled'), ('takes', [{'task_id': 'paid'}]),
                           ('task_id', 'paid'), ('active_task_id', 'unknown'),
                           ('continue_from_shot', 'other'), ('continuation_binding', {'media_job_id': 'old'}),
                           ('generated_local_path', '/old.mp4'), ('attempts', [{}]),
                           ('adapter_routes', {'primary': {}, 'fallback': {}})]:
            altered = deepcopy(state); altered['video_shots'][1][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                pending_child(saved, altered, 'parent')
        for altered in ({**saved, 'jobs': saved['jobs'] + [{'approval_id': 'child-intent'}]},
                        {**saved, 'planned_targets': ['child', 'parent']},
                        {**saved, 'case': SELECTORS['duration45']}):
            with self.assertRaises(ValueError):pending_child(altered, state, 'parent')

    def test_exact_duplicate_routes_only_and_post_quote_check(self):
        saved, state = self.recovery_fixture()
        state['generation_settings'] = {'video': {'model': 'chosen'}}
        route = {'model': 'chosen', 'params': {'duration': 5, 'sound': False}}
        parent, child = state['video_shots']
        child['duration_sec'] = 5
        for shot in (parent, child):
            shot['adapter_routes'] = {tier: deepcopy(route) for tier in ('primary', 'fallback_1', 'fallback_2')}
        original = deepcopy(state)
        cls = workflow_class()
        flow = cls.__new__(cls)
        flow.report = {'expected_duration': 5}
        with self.assertRaises(ValueError):
            flow.check_paid_workspace(state, ['child'])
        with self.assertRaises(ValueError):
            pending_child(saved, state, 'parent')
        for key, value in [('sound', 0), ('duration', 6)]:
            altered = deepcopy(state)
            altered['video_shots'][1]['adapter_routes']['fallback_1']['params'][key] = value
            with self.assertRaises(ValueError):
                pending_child(saved, altered, 'parent', repair=True)
        self.assertEqual(pending_child(saved, state, 'parent', repair=True), 'child')
        self.assertEqual(child['adapter_routes'], {'primary': route})
        original['video_shots'][1]['adapter_routes'] = {'primary': route}
        self.assertEqual(state, original)
        flow.check_paid_workspace(state, ['child'])

    def test_prior_claim_is_immutable_and_recovery_exclusive(self):
        from argparse import Namespace
        from run_real_v6_video_acceptance import claim_child
        saved, _ = self.recovery_fixture()
        saved['fixture'] = {'cid': 'owned'}
        source = self.root / 'parent.json'
        source.write_text(json.dumps(saved))
        source.chmod(0o600)
        prior = self.root / 'first.json'
        args = Namespace(previous_child_journal=None, parent_journal=source, parent_shot='parent',
                         output=prior, max_credits=300)
        claim_child(args, saved)
        claim = source.with_suffix('.continuation-claim')
        before = claim.read_bytes()
        args.previous_child_journal = prior
        args.output = self.root / 'second.json'
        report = dict(case=saved['case'], run_id=saved['run_id'], fixture=saved['fixture'], jobs=[],
                      reused_parent=dict(saved['jobs'][0], verified=True), parent_journal_sha256=digest(source),
                      error_type='ValueError', error='Original child route changed', passed=False, max_credits=300)
        for changed in [dict(jobs=[{}]), dict(error='timeout'), dict(parent_journal_sha256='other'),
                        dict(fixture={}), dict(planned_targets=['child']), dict(max_credits=301)]:
            prior.write_text(json.dumps(dict(report, **changed)))
            prior.chmod(0o600)
            with self.assertRaises(ValueError):
                claim_child(args, saved)
        prior.write_text(json.dumps(report))
        self.assertEqual(claim_child(args, saved), digest(prior))
        with self.assertRaises(FileExistsError):
            claim_child(args, saved)
        self.assertEqual(claim.read_bytes(), before)

    def test_explicit_recovery_dispatches_only_child_and_preserves_failed_parent_journal(self):
        import run_real_v6_video_acceptance as entry
        saved, _ = self.recovery_fixture()
        saved['fixture'] = {'cid': 'owned', 'tid': 'original-turn', 'uid': 'owner', 'lease': 'original-lease'}
        saved['error'] = 'Original supplier task is not positively completed'
        original = self.root / 'original.json'; original.write_text(json.dumps(saved)); original.chmod(0o600)
        before = original.read_bytes()
        flow = Mock(); flow.case = None; flow.report = {'jobs': []}
        flow.resume_pending_child.return_value = 'child'
        def generate(*args, **kwargs):
            flow.report['jobs'].append({'selected': kwargs['selected'], 'quote': {'estimated_credits': 4},
                                       'job_id': 'child-job', 'verified': True})
        flow.generate.side_effect = generate
        audit = Mock(); audit.finish.return_value = {'status': 'needs_review'}
        argv = ['entry', 'start', '--case', 'continuation', '--output', str(self.root / 'child.json'),
                '--parent-journal', str(original), '--parent-shot', 'parent', '--max-credits', '5',
                '--process-log', str(self.root / 'service.log'), '--retain-fixture']
        with patch('run_real_material_shoot.require_enabled'), patch.object(sys, 'argv', argv), \
                patch.object(entry, 'workflow_class', return_value=Mock(return_value=flow)), \
                patch.object(entry, 'MediaPoolProof'), patch.object(entry, 'VideoAudit', return_value=audit):
            audit.call.side_effect = lambda ids, operation, action, summarize: action()
            main()
            flow.generate.assert_called_once_with('video', 'smoke', selected=['child'], max_credits=5)
            flow.start.assert_not_called(); flow.compile_video.assert_not_called()
            self.assertEqual(flow.case, saved['fixture'])
            self.assertEqual(flow.report['reused_parent']['job_id'], saved['jobs'][0]['job_id'])
            self.assertEqual(original.read_bytes(), before)
            with self.assertRaises(FileExistsError):main()
            self.assertEqual(flow.generate.call_count, 1, 'An already claimed original parent may not submit twice')

    def test_lookup_keeps_flat_nested_exact_completion_and_private_original_receipt(self):
        # Shape of the independently observed original task, without its private content.
        data = {'status': 'completed', 'task_id': 'original-task',
                'result_urls': ['https://example.invalid/original.mp4'],
                'result': {'videos': [{'video_url': 'https://example.invalid/original.mp4'}]}}
        for body in (data, {'task': data}):
            self.assertEqual(require_original_lookup({'ok': True, 'data': body}, 'original-task'), data['result_urls'][0])
        for reply in ({'ok': False, 'data': data}, {'ok': True, 'data': {**data, 'status': 'processing'}},
                      {'ok': True, 'data': {**data, 'task_id': 'different'}},
                      {'ok': True, 'data': {**data, 'status': 'https://secret.invalid/body'}}):
            with self.assertRaisesRegex(ValueError, 'ok=.*status=.*task_match=') as error:
                require_original_lookup(reply, 'original-task')
            self.assertNotIn('secret', str(error.exception))
        attempt = {}; output = self.root / 'journal.json'
        reply = {'ok': True, 'data': data}
        save_lookup_receipt(output, attempt, reply)
        path = Path(attempt['lookup_receipt']['path']); raw = path.read_bytes()
        self.assertEqual(json.loads(raw), reply)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(attempt['lookup_receipt']['sha256'], digest(path))
        save_lookup_receipt(output, attempt, reply)
        self.assertEqual(path.read_bytes(), raw, 'Later observations must not overwrite the original reply')
        with self.assertRaises(ValueError):save_lookup_receipt(output, {}, {'body': 'x' * (512 * 1024)})

    def test_recompile_preserves_unhydrated_parent_object_manifest_and_take(self):
        from shared import db, generation_scope, objects, script_confirmation, workspace_projection, business
        cls = workflow_class(); flow = cls.__new__(cls)
        flow.case = {'cid': 'owned', 'lease': 'lease'}
        flow.report = {'run_id': 'original-run'}; flow.save = Mock(); flow.owned_for_submission = Mock()
        root = self.root / 'workspace'; root.mkdir()
        run = root / 'runs/original-run'; run.mkdir(parents=True)
        video = run / 'parent.mp4'; video.write_bytes(b'original immutable paid video')
        state = {'run_id': 'original-run', 'video_shots': [{'shot_id': 'parent', 'status': 'completed',
                  'takes': [{'task_id': 'paid', 'local_path': str(video)}], 'active_take_index': 0}]}
        state_path = run / 'run_state.json'; state_path.write_text(json.dumps(state))
        with patch.dict(os.environ, {'XIAOBAI_BOS_BUCKET': ''}), patch.object(objects, 'DATA', self.root / 'objects-data'):
            flow.store = objects.ObjectStore()
            previous = flow.store.snapshot(root, portable=True)
            video.unlink()  # The real workspace() deliberately hydrates only JSON metadata.
            flow.workspace = lambda: nullcontext((root, previous))
            def compile_child(*args):
                fresh = deepcopy(state)
                fresh['video_shots'].append({'shot_id': 'v6_continuation_child', 'takes': [],
                                            'adapter_routes': {'primary': {'model': 'original', 'params': {}}}})
                state_path.write_text(json.dumps(fresh))
            cur = Mock()
            with patch.object(business, 'run_cli', side_effect=compile_child), \
                    patch.object(db, 'tx', return_value=nullcontext(cur)), \
                    patch.object(db, 'fence', return_value={'workspace': previous}), \
                    patch.object(generation_scope, 'prepare', return_value={}), patch.object(generation_scope, 'sync'), \
                    patch.object(script_confirmation, 'prepare', return_value={}), patch.object(script_confirmation, 'sync'), \
                    patch.object(workspace_projection, 'replace') as replace:
                # workflow_class captures run_cli at creation time.
                cls = workflow_class(); flow.__class__ = cls
                flow.compile_video(reuse=True, parent_shot='parent')
            published = replace.call_args.args[2]
            self.assertEqual(published['runs/original-run/parent.mp4'], previous['runs/original-run/parent.mp4'])
            self.assertEqual(json.loads(state_path.read_text())['video_shots'][0], state['video_shots'][0])
            restored = self.root / 'restored.mp4'; flow.store.get(published['runs/original-run/parent.mp4'], restored)
            self.assertEqual(restored.read_bytes(), b'original immutable paid video')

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

    def test_full_selected_take_keeps_frozen_metadata_and_rejects_ambiguity(self):
        take = dict(self.take, local_path='owned.mp4', generation_input_ref={'sha256':'a'*64},
                    submitted_prompt='original', model='test')
        shot = dict(status='completed', active_take_index=0, takes=[take], shot_id='shot_01')
        self.assertIs(original_video_take(shot), take)
        for changed in (dict(shot, takes=[take,take]),dict(shot,active_take_index=1),
                        dict(shot,status='pending'),dict(shot,takes=[dict(take,task_id=None)])):
            with self.assertRaises(ValueError):
                original_video_take(changed)

    def test_wire_digest_uses_the_original_frozen_cli_file(self):
        from functools import partial
        from shared import generation_inputs, provider
        from shared.objects import ObjectStore
        job, shot = 'a' * 32, 'shot_01'
        key = provider.request_key(job, 'video', shot, 'primary')
        params = {'ref_images': ['图一', '图二'], 'generate_type': 'ref2v', 'duration': 5}
        workspace = self.root / 'planned.json'
        workspace.write_text(json.dumps(params, ensure_ascii=False, indent=2))
        command = ['updream', 'generate', 'video', '--model', 'owned', '--prompt', '花瓶',
                   '--params-json', str(workspace)]
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_BOS_BUCKET': ''}))
        store = ObjectStore()
        store.local = self.root / 'objects'
        with generation_inputs.prepared(command, job, key, 'video', shot, 'primary',
                                        store=store, directory=self.root) as (ref, frozen):
            sent = Path(frozen[frozen.index('--params-json') + 1]).read_bytes()
        self.assertNotEqual(sent, workspace.read_bytes())
        receipt = {'generation_input_ref': ref}
        take = dict(receipt, model='owned', submitted_prompt='花瓶')
        restore = partial(generation_inputs.restore, store=store, directory=self.root)
        with patch.object(generation_inputs, 'restore', restore):
            proof = frozen_parameters(receipt, take, params, job, key, shot)
            self.assertEqual(proof, dict(params_bytes=len(sent), params_sha256=hashlib.sha256(sent).hexdigest()))
            for changed in (dict(params, duration=6), dict(params, ref_images=['图二', '图一']), None):
                with self.assertRaises(ValueError):
                    frozen_parameters(receipt, take, changed, job, key, shot)
            for changed in (dict(take, model='other'), dict(take, submitted_prompt='other'), {}):
                with self.assertRaises(ValueError):
                    frozen_parameters(receipt, changed, params, job, key, shot)
            with self.assertRaises(ValueError):
                frozen_parameters(receipt, take, params, job, key, 'shot_02')

    def test_actual_wire_requires_original_command_parameters_and_acceptance(self):
        self.assertTrue(wire_evidence(self.records(), [self.expected])['complete'])
        for removed in range(2):
            with self.subTest(removed=removed):
                self.assertFalse(wire_evidence([row for index, row in enumerate(self.records()) if index != removed],
                                               [self.expected])['complete'])
        self.assertFalse(wire_evidence([], [self.expected])['complete'])

    def test_22_seconds_or_wrong_provider_task_cannot_satisfy_45_seconds(self):
        rows = self.records()
        rows[0]['duration'] = 22
        with self.assertRaisesRegex(ValueError, 'duration'):
            wire_evidence(rows, [self.expected])
        rows = self.records(); rows[1]['provider_job_id'] = 'unrelated-task'
        with self.assertRaisesRegex(ValueError, 'task'):
            wire_evidence(rows, [self.expected])
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            wire_evidence([*self.records(), self.records()[0]], [self.expected])

    def test_redacted_reference_stays_needs_review_and_wrong_reference_fails(self):
        expected = {**self.expected, 'generate_type': 'ref2v', 'ref_images': ['https://example.invalid/exact-tail']}
        rows = self.records()
        rows[0]['event'] = 'updream.cli.params'
        rows[0]['body'] = json.dumps({'duration': 45, 'generate_type': 'ref2v', 'ref_images': ['[REDACTED]']})
        self.assertFalse(wire_evidence(rows, [expected])['complete'])
        rows = self.records(); rows[0]['generate_type'] = 'ref2v'
        with self.assertRaisesRegex(ValueError, 'references'):
            wire_evidence(rows, [expected])
        refs = expected['ref_images']
        rows[0].update(ref_images_sha256=[hashlib.sha256(ref.encode()).hexdigest() for ref in refs],
                       ref_images_count=1, ref_images_order_sha256=hashlib.sha256(json.dumps(
                           refs, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest())
        self.assertTrue(wire_evidence(rows, [expected])['complete'])

    def test_unknown_missing_or_changed_parameter_evidence_never_passes(self):
        for state in ('unknown', 'rejected'):
            rows = self.records(); rows[1]['status'] = state
            self.assertFalse(wire_evidence(rows, [self.expected])['complete'])
        rows = self.records(); rows[0]['invocation_state'] = 'timeout'
        self.assertFalse(wire_evidence(rows, [self.expected])['complete'])
        rows = self.records(); rows[0]['params_sha256'] = 'b' * 64
        with self.assertRaisesRegex(ValueError, 'parameter bytes'):
            wire_evidence(rows, [self.expected])
        expected = {**self.expected}; expected.pop('params_sha256')
        self.assertFalse(wire_evidence(self.records(), [expected])['complete'])
        for field in ('job_id', 'request_key'):
            rows = self.records(); rows[0][field] = 'foreign'
            self.assertFalse(wire_evidence(rows, [self.expected])['complete'])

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


@unittest.skipUnless(os.getenv('MYSQL_ROOT_PASSWORD'), 'Explicit disposable MySQL fixture credentials required')
class VideoPendingChildSQL(unittest.TestCase):
    def setUp(self):
        from check_provider_deletion import ProviderDeletion
        self.close_database = ProviderDeletion.close_database.__get__(self)
        ProviderDeletion.setUp(self)
        self.job, _ = ProviderDeletion.fixture(self, state='completed', running=True)
        from shared import db
        self.case = {'uid': self.job['owner_id'], 'cid': self.job['conversation_id'],
                     'tid': self.job['turn_id'], 'lease': self.job['lease']}
        self.saved, self.state = VideoAcceptanceContract.recovery_fixture()
        self.parent = self.saved['jobs'][0]
        self.parent.update(job_id=self.job['id'], approval_id=db.ident())
        self.directory = tempfile.TemporaryDirectory(); self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        state_file = root / 'runs/original-run/run_state.json'
        state_file.parent.mkdir(parents=True); state_file.write_text(json.dumps(self.state))
        cls = workflow_class(); self.flow = cls.__new__(cls)
        self.flow.case, self.flow.report = self.case, {'run_id': self.saved['run_id']}
        self.flow.workspace = lambda: nullcontext((root, {})); self.flow.save = Mock()
        with db.tx() as cur:
            cur.execute('UPDATE accounts SET username=%s WHERE id=%s',
                        ('real-material-' + self.case['uid'][:12], self.case['uid']))
            cur.execute('UPDATE conversations SET lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR,director_turn_id=%s WHERE id=%s',
                        (self.case['lease'], self.case['tid'], self.case['cid']))
            cur.execute("UPDATE turns SET status='running' WHERE id=%s", (self.case['tid'],))
            cur.execute("UPDATE media_jobs SET status='completed',phase='done',run_id='original-run' WHERE id=%s", (self.job['id'],))
            cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,consumed_job_id,dedupe_key,status,summary,scope) "
                        "VALUES(%s,%s,'original-run','smoke',%s,%s,'consumed','owned fixture','{}')",
                        (self.parent['approval_id'], self.case['cid'], self.job['id'], db.ident()))

    def test_exact_pending_child_and_every_extra_intent_refuse_without_write(self):
        from shared import db, business
        with patch.object(business, 'run_cli', side_effect=AssertionError('Recovery recompiled the original plan')):
            self.assertEqual(self.flow.resume_pending_child(self.saved, 'parent'), 'child')
        self.assertEqual(self.flow.report['recovery_mode'], 'original_pending_child_without_recompile')
        for column, value in [('status', 'approved'), ('consumed_job_id', db.ident()), ('run_id', 'other-run')]:
            with db.tx() as cur:
                cur.execute(f'UPDATE approvals SET {column}=%s WHERE id=%s', (value, self.parent['approval_id']))
                cur.execute('SELECT * FROM approvals WHERE id=%s', (self.parent['approval_id'],)); before = cur.fetchone()
            with self.subTest(column=column), self.assertRaisesRegex(ValueError, 'approval intent'):
                self.flow.resume_pending_child(self.saved, 'parent')
            with db.tx() as cur:
                cur.execute('SELECT * FROM approvals WHERE id=%s', (self.parent['approval_id'],)); self.assertEqual(cur.fetchone(), before)
                cur.execute("UPDATE approvals SET status='consumed',consumed_job_id=%s,run_id='original-run' WHERE id=%s",
                            (self.job['id'], self.parent['approval_id']))
        for deleted in (0, 1):
            identifier = db.ident()
            with db.tx() as cur:
                cur.execute("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,status,summary,scope,is_deleted) "
                            "VALUES(%s,%s,'original-run','smoke',%s,'invalidated','child intent','{}',%s)",
                            (identifier, self.case['cid'], identifier, deleted))
            with self.subTest(deleted=deleted), self.assertRaisesRegex(ValueError, 'approval intent'):
                self.flow.resume_pending_child(self.saved, 'parent')
            with db.tx() as cur:cur.execute('DELETE FROM approvals WHERE id=%s', (identifier,))
        for table, column, identity in [('conversations', 'director_cancel_requested', self.case['cid']),
                                        ('turns', 'cancel_requested', self.case['tid'])]:
            with db.tx() as cur:cur.execute(f'UPDATE {table} SET {column}=NOW(6) WHERE id=%s', (identity,))
            with self.subTest(table=table), self.assertRaises(ValueError):
                self.flow.resume_pending_child(self.saved, 'parent')
            with db.tx() as cur:
                cur.execute(f'SELECT {column} FROM {table} WHERE id=%s', (identity,)); self.assertIsNotNone(cur.fetchone()[column])
                cur.execute(f'UPDATE {table} SET {column}=NULL WHERE id=%s', (identity,))

    def test_original_scope_queries_stop_at_three_rows_with_ten_thousand_history(self):
        import ast
        import inspect
        import textwrap
        from shared import db
        identifiers = [db.ident() for _ in range(10000)]
        for start in range(0, len(identifiers), 500):
            batch = identifiers[start:start + 500]
            with db.tx() as cur:
                cur.executemany("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,status,summary,scope) "
                                "VALUES(%s,%s,'other-run','smoke',%s,'invalidated','owned history','{}')",
                                [(identifier, self.case['cid'], identifier) for identifier in batch])
                cur.executemany("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status) "
                                "VALUES(%s,%s,%s,%s,'other-run','run_generation',%s,'{}','completed')",
                                [(identifier, self.case['cid'], self.case['uid'], self.case['tid'], identifier) for identifier in batch])
        tree = ast.parse(textwrap.dedent(inspect.getsource(type(self.flow).resume_pending_child)))
        queries = [ast.literal_eval(node.args[0]) for node in ast.walk(tree)
                   if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == 'execute']
        plans = []
        self.assertEqual(len(queries), 2)
        for sql in queries:
            with db.tx() as cur:
                cur.execute(sql, (self.case['cid'],)); self.assertEqual(len(cur.fetchall()), 3)
                cur.execute('EXPLAIN ' + sql, (self.case['cid'],)); explain = cur.fetchall()
                cur.execute('EXPLAIN ANALYZE ' + sql, (self.case['cid'],))
                actual = '\n'.join(str(next(iter(row.values()))) for row in cur.fetchall())
            self.assertNotIn('Table scan', actual)
            self.assertNotIn('Sort:', actual)
            self.assertIn('rows=3 loops=1', actual)
            plans.append({'sql': sql, 'same_conversation_history': 10001, 'explain': explain, 'analyze': actual})
        output = os.getenv('VIDEO_RESUME_PLAN_OUT')
        if output:
            with Path(output).open('x') as stream:json.dump(plans, stream, indent=2, default=str)


if __name__ == '__main__':
    unittest.main()

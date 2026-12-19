"""Real SQL, executor, files and FFmpeg; paid provider/upload/download are injected."""
from collections import Counter
from contextlib import ExitStack, redirect_stderr
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import executor, orchestrator
from shared import db, provider
import check_provider_deletion
from generation_fixtures import authorize
from v6_generation_hooks import generation_evidence


class ContinuationExecution(unittest.TestCase):
    setUp = check_provider_deletion.ProviderDeletion.setUp
    close_database = check_provider_deletion.ProviderDeletion.close_database
    fixture = check_provider_deletion.ProviderDeletion.fixture

    def exercise(self, *, pending=False, recover=False, cancel_after_first=False, cancel_during_first=False, takeover=False, source_size="320x240"):
        job, _ = self.fixture(state=None, running=True)
        with ExitStack() as stack:
            directory = stack.enter_context(tempfile.TemporaryDirectory(dir=os.environ['TMPDIR']))
            root = Path(directory)
            fixture = root / 'source.mp4'
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                            f'testsrc2=size={source_size}:rate=12:duration=4', '-threads', '1',
                            '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(fixture)], check=True, timeout=20)
            stack.enter_context(patch.object(orchestrator, 'RUNS_ROOT', root / 'runs'))
            stack.enter_context(patch.object(executor, 'preprocess_run_media', return_value={}))
            names = ['first', 'second', 'independent', 'third']
            state = {'schema_version': 'video_agent.run_state/v6', 'shooting_ruleset': orchestrator.SHOOTING_RULESET,
                     'run_id': 'relay', 'plan_version': 1, 'phase': 'PLAN', 'resolution': '720p',
                     'aspect_ratio': '16:9', 'updream_project_id': 'owned', 'credits_spent': 0,
                     'design_image_stage': [], 'summary': {}, 'budget': {}, 'video_shots': [
                         {'shot_id': name, 'shot_state': 'generate', 'duration_sec': 4, 'status': 'pending',
                          'prompt': '教室里自然移动', 'ref_images': [], 'generation_mode': '文生视频',
                          'adapter_routes': {'primary': {'model': 'paiwo-v7', 'params': {'generate_type': 't2v'}}}}
                         for name in names]}
            state['video_shots'][1]['continue_from_shot'] = 'first'
            state['video_shots'][3]['continue_from_shot'] = 'second'
            executor.save_run_state(state)
            orchestrator.authorize_run_generation('relay', 'batch', names)
            state = executor.load_run_state('relay')
            with db.tx() as cur:
                frozen = authorize(cur, job['id'], names, state=state)
                self.assertEqual(frozen['generation_settings']['model'], 'paiwo-v7')
            executor.save_run_state(state)
            calls = Counter(); submitted = []; downloads = []; uploads = []; lock = threading.Lock()

            def upstream(command):
                if 'generate' in command:
                    key = command[command.index('--idempotency-key') + 1]
                    name = next(name for name in names if provider.request_key(job['id'], 'video', name, 'primary') == key)
                    params = json.loads(Path(command[command.index('--params-json') + 1]).read_text())
                    with lock:
                        submitted.append(name); calls[name] += 1
                        if name in {'second', 'third'}:
                            previous = 'first' if name == 'second' else 'second'
                            self.assertIn(previous, downloads)
                            self.assertEqual(params['generate_type'], 'ref2v')
                            self.assertTrue(params.get('ref_images'))
                    # Verify exact dependency evidence committed before external send.
                    with db.tx() as cur:
                        cur.execute('SELECT receipt FROM provider_attempts WHERE job_id=%s AND request_key=%s', (job['id'], key))
                        receipt = db.decode(cur.fetchone()['receipt']) or {}
                    if name in {'second', 'third'}:
                        evidence = receipt['continuation']
                        self.assertEqual(evidence['source_take']['task_id'], 'original-' + previous)
                        self.assertEqual(evidence['source_take']['media_job_id'], job['id'])
                        self.assertEqual(len(evidence['tail_sha256']), 64)
                        persisted = executor.load_run_state('relay')
                        child = next(shot for shot in persisted['video_shots'] if shot['shot_id'] == name)
                        binding = child['continuation_binding']
                        tail_path = root / 'runs' / 'relay' / binding['tail_path']
                        self.assertEqual(hashlib.sha256(tail_path.read_bytes()).hexdigest(), evidence['tail_sha256'])
                        self.assertEqual(binding['source_take']['task_id'], evidence['source_take']['task_id'])
                        self.assertEqual(binding['source_sha256'], hashlib.sha256(fixture.read_bytes()).hexdigest())
                        self.assertEqual(tail_path.name.endswith('-raw.png'), source_size == '640x360')
                        self.assertIn(str(tail_path), uploads)
                    return {'ok': True, 'data': {'task_id': 'original-' + name}}
                name = command[-1].removeprefix('original-')
                if cancel_during_first and name == 'first':
                    # B is already accepted; cancellation commits before its
                    # completion response arrives. A must not become runnable.
                    with db.tx() as cur:
                        cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (job['id'],))
                return {'ok': True, 'data': {'task_id': command[-1],
                        'status': 'running' if pending and name == ('second' if recover else 'first') else 'completed',
                        'result_url': 'https://owned.invalid/' + name + '.mp4'}}

            def download(url, dest, *args, **kwargs):
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(fixture, dest)
                with lock:
                    downloads.append(Path(url).stem)
                if cancel_after_first and Path(url).stem == 'first':
                    with db.tx() as cur:
                        cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (job['id'],))
                return dest

            def upload(path, *args, **kwargs):
                self.assertTrue(path.is_file())
                uploads.append(str(path))
                return {'url': 'https://owned.invalid/tail-' + path.name}

            stack.enter_context(patch.object(executor, 'default_updream_runner', upstream))
            stack.enter_context(patch.object(executor, '_download_url', download))
            stack.enter_context(patch.object(executor, 'upload_asset_cached', side_effect=upload))
            stack.enter_context(patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID': job['id'], 'XIAOBAI_MEDIA_JOB_LEASE': job['lease']}))
            with redirect_stderr(sys.stderr):
                result = executor.run_generation('relay', 'batch', names, runner=upstream, max_concurrency=2)
                self.assertEqual(result['execution_mode'], 'serial_chained')
            if cancel_after_first or cancel_during_first:
                self.assertFalse(result['ok'], result)
                self.assertNotIn('second', submitted)
                self.assertNotIn('third', submitted)
                with db.tx() as cur:
                    cur.execute('SELECT item_id,task_id,state FROM provider_attempts WHERE job_id=%s LIMIT 5', (job['id'],))
                    attempts = cur.fetchall()
                self.assertEqual({r['item_id'] for r in attempts}, set(submitted))
                self.assertTrue(all(r['task_id'] == 'original-' + r['item_id'] for r in attempts))
                self.assertIn('first', downloads)
                self.assertEqual(len(uploads), 0, 'cancelled DAG still prepared/uploaded a new dependent tail')
                if takeover:
                    previous = executor.load_run_state('relay')
                    prior_takes = [shot.get('takes', []) for shot in previous['video_shots']]
                    prior_calls = calls.copy()
                    prior_downloads = list(downloads)
                    job['lease'] = db.ident()
                    with db.tx() as cur:
                        cur.execute('UPDATE media_jobs SET lease=%s WHERE id=%s', (job['lease'], job['id']))
                    os.environ['XIAOBAI_MEDIA_JOB_LEASE'] = job['lease']
                    from shared.generation_scope import stage_execution
                    stage_execution({**job, 'run_id': 'relay'}, root, {})
                    with redirect_stderr(sys.stderr), patch.object(executor, 'preprocess_run_media',
                            side_effect=AssertionError('cancelled takeover prepared new inputs')):
                        resumed = executor.run_generation('relay', 'batch', names, runner=upstream, max_concurrency=2)
                    self.assertFalse(resumed['ok'], resumed)
                    restored = executor.load_run_state('relay')
                    self.assertEqual([shot.get('takes', []) for shot in restored['video_shots']], prior_takes)
                    self.assertEqual(restored['credits_spent'], previous['credits_spent'])
                    self.assertEqual(calls, prior_calls)
                    self.assertEqual(downloads, prior_downloads)
                    self.assertEqual(uploads, [])
            elif recover:
                self.assertFalse(result['ok'])
                self.assertEqual(calls, Counter({'first': 1, 'second': 1, 'independent': 1}))
                original_uploads = len(uploads)
                restored = executor.load_run_state('relay')
                source = restored['video_shots'][0]
                Path(source['takes'][0]['local_path']).unlink()
                source['status'] = 'failed'
                executor.save_run_state(restored)
                from shared.generation_scope import stage_execution, clear_execution
                stage_execution({**job, 'run_id': 'relay'}, root, {})
                pending = False
                with redirect_stderr(sys.stderr):
                    recovered = executor.run_generation('relay', 'batch', ['second'], runner=upstream)
                self.assertTrue(recovered['ok'], recovered)
                self.assertEqual(len(uploads), original_uploads)
                self.assertEqual(calls, Counter({'first': 1, 'second': 1, 'independent': 1}))
                completed = executor.load_run_state('relay')['video_shots'][1]['takes'][-1]
                self.assertEqual(completed['task_id'], 'original-second')
                self.assertEqual(completed['continuation_binding']['source_take']['task_id'], 'original-first')
                clear_execution(root, 'relay')
                self.assertNotIn('generation_execution', executor.load_run_state('relay'))
            elif pending:
                self.assertFalse(result['ok'])
                self.assertEqual(set(submitted), {'first', 'independent'})
                self.assertEqual(result['blocked_shot_ids'], ['second', 'third'])
                self.assertEqual(uploads, [])
                self.assertIn('independent', downloads)
            else:
                self.assertTrue(result['ok'], result)
                self.assertEqual(calls, Counter({name: 1 for name in names}))
                self.assertLess(submitted.index('first'), submitted.index('second'))
                self.assertLess(submitted.index('second'), submitted.index('third'))
                final = executor.load_run_state('relay')
                self.assertEqual(final['video_shots'][1]['prompt'], '教室里自然移动')
                self.assertEqual(final['video_shots'][1]['ref_images'], [])
                original_takes = [shot['takes'] for shot in final['video_shots']]
                upload_count = len(uploads)
                with redirect_stderr(sys.stderr):
                    repeated = executor.run_generation('relay', 'batch', names, runner=upstream, max_concurrency=2)
                self.assertTrue(repeated['ok'])
                self.assertEqual(calls, Counter({name: 1 for name in names}))
                self.assertEqual(len(uploads), upload_count)
                self.assertEqual([shot['takes'] for shot in executor.load_run_state('relay')['video_shots']], original_takes)

    @generation_evidence(submissions=4, calls=2, states=['completed', 'completed', 'completed', 'completed'])
    def test_chain_uses_original_task_takes_and_replay_never_resubmits(self):
        self.exercise()

    @generation_evidence(submissions=4, calls=2, states=['completed', 'completed', 'completed', 'completed'])
    def test_full_size_tail_keeps_exact_file_binding_and_replay_never_resubmits(self):
        self.exercise(source_size='640x360')

    @generation_evidence(submissions=3, calls=2, states=['completed', 'completed', 'completed'])
    def test_full_size_tail_recovery_keeps_original_source_receipt(self):
        self.exercise(source_size='640x360', pending=True, recover=True)

    @generation_evidence(submissions=2, calls=1, states=['completed', 'completed'])
    def test_full_size_tail_cancel_before_dependent_submit_prevents_upload(self):
        self.exercise(source_size='640x360', cancel_after_first=True)

    @generation_evidence(submissions=2, calls=1, states=['accepted', 'completed'])
    def test_pending_source_blocks_dependents_but_independent_shot_completes(self):
        self.exercise(pending=True)

    @generation_evidence(submissions=3, calls=2, states=['completed', 'completed', 'completed'])
    def test_recovery_uses_original_receipt_even_when_source_take_unavailable(self):
        self.exercise(pending=True, recover=True)

    @generation_evidence(submissions=2, calls=1, states=['completed', 'completed'])
    def test_cancel_after_source_completion_stops_dependent_submission_and_upload(self):
        self.exercise(cancel_after_first=True)

    @generation_evidence(submissions=2, calls=1, states=['completed', 'completed'])
    def test_cancel_while_source_running_late_completion_never_schedules_dependent(self):
        self.exercise(cancel_during_first=True)

    @generation_evidence(submissions=2, calls=2, states=['completed', 'completed'])
    def test_cancelled_continuation_stays_closed_after_lease_takeover(self):
        self.exercise(cancel_during_first=True, takeover=True)


if __name__ == '__main__':
    unittest.main()

"""Owned SQL, executor and files; controlled provider cancellation races, no paid calls."""
from collections import Counter
from contextlib import ExitStack, redirect_stderr
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import executor, orchestrator
from shared import db, provider
from shared.generation_control import WaveControl
from generation_fixtures import authorize
from v6_generation_hooks import generation_evidence, observed_logs, job_protocol_evidence
import check_provider_deletion


class GenerationCancellation(unittest.TestCase):
    setUp = check_provider_deletion.ProviderDeletion.setUp
    close_database = check_provider_deletion.ProviderDeletion.close_database
    fixture = check_provider_deletion.ProviderDeletion.fixture

    def exercise_image_cancellation(self, *, takeover=False, capacity=False):
        job, _ = self.fixture(state=None, running=True)
        calls = Counter()
        with ExitStack() as stack:
            root = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=os.environ['TMPDIR'])))
            sample = root / 'sample.png'
            subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                            'color=c=blue:s=32x32', '-frames:v', '1', '-threads', '1', str(sample)],
                           check=True, timeout=10)
            stack.enter_context(patch.object(orchestrator, 'RUNS_ROOT', root / 'runs'))
            preprocess = stack.enter_context(patch.object(executor, 'preprocess_run_media', return_value={}))
            state = {'schema_version': 'video_agent.run_state/v6', 'shooting_ruleset': orchestrator.SHOOTING_RULESET,
                     'run_id': 'cancel-dag', 'plan_version': 1, 'phase': 'PLAN', 'resolution': '720p',
                     'aspect_ratio': '16:9', 'updream_project_id': 'owned', 'credits_spent': 0,
                     'video_shots': [], 'summary': {}, 'budget': {}, 'design_image_stage': [
                         {'design_id': name, 'status': 'pending', 'prompt': '固定教室参考图', 'ref_images': [],
                          'adapter_routes': {'primary': {'model': 'seedream-5.0-pro', 'params': {}}}}
                         for name in ('B', 'A')]}
            state['design_image_stage'][1]['depends_on_design_id'] = 'B'
            executor.save_run_state(state)
            orchestrator.authorize_run_generation('cancel-dag', 'design', ['B', 'A'])
            state = executor.load_run_state('cancel-dag')
            with db.tx() as cur:
                authorize(cur, job['id'], ['B', 'A'], domain='image', phase='design',
                          state=state)
            executor.save_run_state(state)

            def upstream(command):
                if 'generate' in command:
                    key = command[command.index('--idempotency-key') + 1]
                    self.assertEqual(key, provider.request_key(job['id'], 'image', 'B', 'primary'))
                    calls['submit_B'] += 1
                    return {'ok': True, 'data': {'task_id': 'original-B'}}
                self.assertEqual(command[-1], 'original-B')
                calls['query_B'] += 1
                if capacity:
                    if calls['query_B'] == 1:
                        return {'ok': True, 'data': {'task_id': 'original-B', 'status': 'running'}}
                else:
                    with db.tx() as cur:
                        cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (job['id'],))
                # Late success from already accepted B after cancellation.
                return {'ok': True, 'data': {'task_id': 'original-B', 'status': 'completed',
                                           'result_url': 'https://owned.invalid/B.png'}}

            def download(url, dest, *args, **kwargs):
                self.assertTrue(url.endswith('/B.png'))
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(sample, dest)
                calls['download_B'] += 1
                return dest

            stack.enter_context(patch.object(executor, 'default_updream_runner', upstream))
            stack.enter_context(patch.object(executor, '_download_url', download))
            upload = stack.enter_context(patch.object(executor, 'upload_asset_cached',
                                                     side_effect=AssertionError('cancelled A prepared a new upload')))
            stack.enter_context(patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID': job['id'],
                'XIAOBAI_MEDIA_JOB_LEASE': job['lease']}))
            with redirect_stderr(sys.stderr):
                result = executor.run_generation('cancel-dag', 'design', ['B', 'A'], runner=upstream, max_concurrency=1)
            self.assertFalse(result['ok'], result)
            if capacity:
                snapshot = executor.load_run_state('cancel-dag')
                snapshot['history'] = 'x' * 990000
                executor.save_run_state(snapshot)
                preprocess.side_effect = AssertionError('recovery must skip all new uploads')
                with patch.dict(os.environ, XIAOBAI_STORYBOARD_REVISION_STATE_BYTES='1048576'):
                    resumed = executor.run_generation('cancel-dag', 'design', ['B','A'], runner=upstream, max_concurrency=1)
                self.assertFalse(resumed['ok'])
                statuses = {row['design_id']: row for row in resumed['design_results']}
                self.assertEqual(statuses['B']['status'], 'completed')
                self.assertEqual(statuses['A']['error']['code'], 'GENERATION_NOT_SUBMITTED')
                with db.tx() as cur:
                    cur.execute('SELECT cancel_requested FROM media_jobs WHERE id=%s', (job['id'],))
                    self.assertIsNone(cur.fetchone()['cancel_requested'])
            self.assertEqual(calls, Counter(submit_B=1, query_B=2 if capacity else 1, download_B=1))
            upload.assert_not_called()
            with db.tx() as cur:
                cur.execute('SELECT item_id,task_id,state FROM provider_attempts WHERE job_id=%s LIMIT 3', (job['id'],))
                self.assertEqual(cur.fetchall(), [{'item_id': 'B', 'task_id': 'original-B', 'state': 'completed'}])
            saved = executor.load_run_state('cancel-dag')['design_image_stage']
            self.assertEqual(saved[0]['takes'][0]['task_id'], 'original-B')
            self.assertEqual(saved[0]['takes'][0]['prompt'], '固定教室参考图')
            self.assertEqual(saved[0]['takes'][0]['model'], 'seedream-5.0-pro')
            self.assertEqual(saved[0]['takes'][0]['input_history_status'], 'recorded')
            self.assertGreater(saved[0]['takes'][0]['generation_input_ref']['size'], 0)
            self.assertTrue(Path(saved[0]['takes'][0]['local_path']).is_file())
            self.assertFalse(saved[1].get('takes'))
            if takeover:
                original_take = saved[0]['takes'][0].copy()
                credits = executor.load_run_state('cancel-dag')['credits_spent']
                job['lease'] = db.ident()
                with db.tx() as cur:
                    cur.execute('UPDATE media_jobs SET lease=%s WHERE id=%s', (job['lease'], job['id']))
                os.environ['XIAOBAI_MEDIA_JOB_LEASE'] = job['lease']
                preprocess.side_effect = AssertionError('cancelled takeover prepared new inputs')
                with redirect_stderr(sys.stderr):
                    resumed = executor.run_generation('cancel-dag', 'design', ['B', 'A'], runner=upstream, max_concurrency=1)
                self.assertFalse(resumed['ok'], resumed)
                self.assertEqual(calls['submit_B'], 1)
                self.assertEqual(calls['download_B'], 1)
                self.assertEqual(preprocess.call_count, 1)
                upload.assert_not_called()
                restored = executor.load_run_state('cancel-dag')
                self.assertEqual(restored['design_image_stage'][0]['takes'], [original_take])
                self.assertFalse(restored['design_image_stage'][1].get('takes'))
                self.assertEqual(restored['credits_spent'], credits)
                with db.tx() as cur:
                    cur.execute('SELECT item_id,task_id,state FROM provider_attempts WHERE job_id=%s LIMIT 3', (job['id'],))
                    self.assertEqual(cur.fetchall(), [{'item_id': 'B', 'task_id': 'original-B', 'state': 'completed'}])

    @generation_evidence(submissions=1, calls=2, states=['completed'], drained=True)
    def test_state_capacity_drains_original_without_cancellation_or_new_sibling(self):
        self.exercise_image_cancellation(capacity=True)

    @generation_evidence(submissions=1, calls=1, states=['completed'])
    def test_image_dependency_late_completion_cannot_reopen_cancelled_dag(self):
        self.exercise_image_cancellation()

    @generation_evidence(submissions=1, calls=2, states=['completed'])
    def test_cancelled_image_dependency_stays_closed_after_lease_takeover(self):
        self.exercise_image_cancellation(takeover=True)

    @job_protocol_evidence(operation='wave_control.ready_batch', rows=1)
    def test_cancel_snapshot_uses_indexed_bounded_queries_and_is_reused(self):
        job, _ = self.fixture(state=None, running=True)
        other_job = db.ident()
        # This is an isolated SQL scale/plan check, not a concurrent-user claim.
        for batch in range(20):
            with db.tx() as cur:
                cur.executemany('INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,state) '
                                'VALUES(%s,%s,%s,%s,%s)',
                                [(other_job, f'historical-{batch * 500 + n:05d}', 'image', 'history', 'failed')
                                 for n in range(500)])
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (job['id'],))
            cur.execute('INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,state,task_id) '
                        'VALUES(%s,%s,%s,%s,%s,%s)',
                        (job['id'], provider.request_key(job['id'], 'image', 'B', 'primary'),
                         'image', 'B', 'accepted', 'original-B'))
        statements = []
        original_tx = db.tx
        from contextlib import contextmanager

        @contextmanager
        def measured_tx(*args, **kwargs):
            with original_tx(*args, **kwargs) as cur:
                execute = cur.execute

                def measured_execute(sql, params=None):
                    statements.append((sql, params))
                    return execute(sql, params)

                with patch.object(cur, 'execute', side_effect=measured_execute):
                    yield cur

        with patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID': job['id'], 'XIAOBAI_MEDIA_JOB_LEASE': job['lease']}), \
                patch.object(db, 'tx', measured_tx):
            control = WaveControl()
            indexed = {'A': {'design_id': 'A'}, 'B': {'design_id': 'B'}}
            def ready_batch():
                observed=0
                for _ in range(100):
                    ready, stopped = control.ready(indexed, {'A', 'B'}, {'B'}, lambda item: [], 2, 'design_id', 'image')
                    self.assertEqual([item['design_id'] for item in ready], ['B'])
                    self.assertEqual([item['design_id'] for item in stopped], ['A'])
                    observed+=1
                return observed
            self.process_evidence.call('wave_control.ready_batch',ready_batch,
                lambda count:{'result_category':'original_only_ready','result_count':count},
                injection_point=self._testMethodName)
        self.assertEqual(len(statements), 2, 'cancelled waves must reuse the original bounded snapshot')
        for sql, params in statements:
            with db.tx() as cur:
                cur.execute('EXPLAIN FORMAT=JSON ' + sql, params)
                plan = json.loads(next(iter(cur.fetchone().values())))
            table = plan['query_block'].get('table') or plan['query_block']['ordering_operation']['table']
            self.assertIn(table['access_type'], {'const', 'ref', 'range'}, plan)
            self.assertIn(table['key'], {'uk_media_id', 'uk_provider_request'}, plan)
            self.assertLessEqual(table['rows_examined_per_scan'], 1, plan)

    @job_protocol_evidence(operation='provider.submit_and_wait', rows=0)
    def test_original_recovery_cannot_create_a_missing_attempt(self):
        job, _ = self.fixture(state=None, running=True)
        with patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID': job['id'], 'XIAOBAI_MEDIA_JOB_LEASE': job['lease']}), \
                observed_logs(self, 'xiaobai.events', level='ERROR') as logged:
            def summarize(response):
                from shared.errors import provider_failure
                failure=provider_failure(response['error']['code'])
                return {'result_category':'original_request_missing','result_count':int(response['ok']),
                        'failure':{'error_code':failure.code,'error_phase':failure.phase,
                                   'side_effect_state':failure.side_effect_state,'reason':failure.message}}
            response = self.process_evidence.call('provider.submit_and_wait',
                lambda:provider.submit_and_wait(['updream', 'generate', 'image', '--wait'], 'missing', 'primary',
                    lambda command: self.fail('recovery issued an external request'), existing_only=True),
                summarize,injection_point=self._testMethodName)
        self.assertFalse(response['ok'])
        self.assertEqual(response['error']['code'], 'SUBMISSION_UNKNOWN')
        evidence = [json.loads(record.getMessage()) for record in logged.records]
        failure = next(item for item in evidence if item['event'] == 'provider.original_missing')
        self.assertEqual((failure['actual_rows'], failure['expected_rows']), (0, 1))
        self.assertIn('ledger is missing', failure['reason'])
        with db.tx() as cur:
            cur.execute('SELECT request_key FROM provider_attempts WHERE job_id=%s LIMIT 1', (job['id'],))
            self.assertIsNone(cur.fetchone())


if __name__ == '__main__':
    unittest.main()

"""Owned MySQL and real object transfers; controlled provider, no paid requests."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import wraps
import json
import os
from pathlib import Path
import tempfile
import subprocess
import sys
from threading import Barrier, Lock
import unittest
from unittest.mock import patch

import check_provider_deletion as fixture
from scripts import storage_inventory
from generation_download_fixture import artifact
from shared import db, generation_inputs, objects, provider, telemetry
from shared.errors import OperationError
from v6_provider_deletion_hooks import ConcurrentDeletionEvidence

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import executor


EXPECTED_ERRORS = {
    'test_poll_ignores_conflicting_nested_receipts_and_preserves_original': [],
    'test_executor_recovers_original_video_and_inputs_after_plan_edit': [],
    'test_completed_input_survives_parameter_edit_and_cold_collection': [],
    'test_cancel_after_upload_cannot_create_intent': [],
    'test_concurrent_freezes_submit_once_and_keep_winning_input': [],
    'test_historical_missing_input_is_explicit_and_never_uses_current_plan': [],
    'test_unknown_never_reads_changed_input_or_resubmits': [{
        'code': 'NETWORK_ERROR', 'phase': 'submission',
        'injection_point': 'test_unknown_never_reads_changed_input_or_resubmits',
        'min_count': 1, 'max_count': 1, 'expected_data': {'submit_count': 1}}],
    'test_lease_expiry_after_upload_cannot_create_intent': [{
        'code': 'lease_lost', 'phase': 'ownership',
        'injection_point': 'test_lease_expiry_after_upload_cannot_create_intent',
        'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}],
    'test_corrupt_input_keeps_completed_fact_and_soft_deleted_reference': [{
        'code': 'stored_file_corrupt', 'phase': 'generation_input',
        'injection_point': 'test_corrupt_input_keeps_completed_fact_and_soft_deleted_reference',
        'min_count': 1, 'max_count': 1, 'expected_data': {'maximum_bytes': 262144}}, {
        'code': 'generation_input_unavailable', 'phase': 'collection',
        'injection_point': 'test_corrupt_input_keeps_completed_fact_and_soft_deleted_reference',
        'min_count': 2, 'max_count': 2, 'expected_data_by_event': {
            'generation_input.restore_failed': {'expected_count': 1, 'result_count': 0},
            'tool.end': {'result_count': 0}}}],
    'test_invalid_input_and_storage_failure_leave_no_paid_intent': [{
        'code': 'generation_input_invalid', 'phase': 'generation_input',
        'injection_point': 'test_invalid_input_and_storage_failure_leave_no_paid_intent',
        'min_count': 1, 'max_count': 1, 'expected_data': {'result_count': 0}}, {
        'code': 'storage_write_failed', 'phase': 'generation_input',
        'injection_point': 'test_invalid_input_and_storage_failure_leave_no_paid_intent',
        'min_count': 2, 'max_count': 2, 'expected_data_by_event': {
            'generation_input.storage_result': {'maximum_bytes': 65536}, 'tool.end': {'result_count': 0}}}],
}


def contract(method):
    @wraps(method)
    def run(case):
        with ConcurrentDeletionEvidence(method.__name__, {'execution_id': db.ident(),
                'conversation_id': case.job['conversation_id'], 'job_id': case.job['id']}) as evidence:
            case.evidence = evidence
            method(case)
            def routing():
                case.assertEqual(len(evidence.calls), case.expected_calls)
                case.assertTrue(all(call['name'] in {'provider.submit_and_wait', 'generation_inputs.take_metadata',
                                                     'storage_inventory.referenced', 'executor.recover_original'} for call in evidence.calls))
                return {'result_count': len(evidence.calls), 'expected_count': case.expected_calls}
            evidence.assertion('dedicated_tools_first', routing)
            def duplicates():
                submissions = [command for command in case.transport if 'generate' in command]
                case.assertEqual(len(submissions), case.expected_submits)
                keys = [command[command.index('--idempotency-key') + 1] for command in submissions]
                case.assertEqual(len(keys), len(set(keys)))
                case.assertEqual(len(case.rows()), case.expected_rows)
                return {'submit_count': len(submissions), 'resource_count': len(case.rows())}
            evidence.assertion('no_duplicate_side_effects', duplicates)
            def identity():
                rows = case.rows()
                case.assertTrue(os.environ['XIAOBAI_DB_NAME'].startswith('xiaobai_claim_check_'))
                for row in rows:
                    case.assertEqual(row['request_key'], case.key)
                    case.assertEqual(row['conversation_id'], case.job['conversation_id'])
                return {'matched_count': len(rows), 'expected_count': case.expected_rows}
            evidence.assertion('original_identity_preserved', identity)
    return run


class GenerationInputHistory(unittest.TestCase):
    close_database = fixture.ProviderDeletion.close_database
    fixture = fixture.ProviderDeletion.fixture

    def setUp(self):
        fixture.ProviderDeletion.setUp(self)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_BOS_BUCKET': ''}))
        self.enterContext(patch.object(objects, 'DATA', self.folder))
        self.enterContext(patch.object(generation_inputs, 'DATA', self.folder))
        self.job, _ = self.fixture(state=None, running=True)
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_MEDIA_JOB_ID': self.job['id'],
                                                'XIAOBAI_MEDIA_JOB_LEASE': self.job['lease']}))
        self.key = provider.request_key(self.job['id'], 'video', 'new-take', 'primary')
        self.params = self.folder / 'mutable-params.json'
        self.params.write_text('{"ratio":"16:9","duration":6}')
        self.command = ['updream', 'generate', 'video', '--model', 'paiwo-v7', '--prompt', 'original wire prompt',
                        '--params-json', str(self.params), '--idempotency-key', 'placeholder', '--wait']
        self.transport, self.lock = [], Lock()
        self.expected_calls = self.expected_submits = self.expected_rows = None

    def rows(self):
        with db.tx() as cur:
            cur.execute('SELECT request_key,conversation_id,state,receipt,task_id,is_deleted FROM provider_attempts '
                        'WHERE job_id=%s ORDER BY request_key LIMIT 4', (self.job['id'],))
            return [{**row, 'receipt': db.decode(row['receipt'])} for row in cur.fetchall()]

    def runner(self, command):
        with self.lock: self.transport.append(list(command))
        if 'generate' in command:
            self.sent_params = json.loads(Path(command[command.index('--params-json') + 1]).read_text())
            self.sent_prompt = command[command.index('--prompt') + 1]
            return {'ok': True, 'data': {'task_id': 'owned-original-task'}}
        self.assertEqual(command[-3:], ['task', 'get', 'owned-original-task'])
        return {'ok': True, 'data': {'task_id': 'owned-original-task', 'status': 'completed'}}

    def observed(self, name, invoke):
        def failure(error):
            if isinstance(error, OperationError):
                detail = error.failure
                return {'error_code': detail.code, 'error_phase': detail.phase,
                        'side_effect_state': detail.side_effect_state, 'reason': detail.message, 'data': {'result_count': 0}}
            return {'error_code': 'lease_lost' if isinstance(error, db.LeaseLost) else 'invalid_input',
                    'error_phase': 'ownership' if isinstance(error, db.LeaseLost) else 'input_validation',
                    'side_effect_state': 'none', 'data': {'result_count': 0}}
        return self.evidence.call(name, invoke, lambda value: {'result_category': 'original_contract_result',
            'result_count': 1}, failure=failure, injection_point=self._testMethodName)

    def submit(self, command=None, runner=None):
        return self.observed('provider.submit_and_wait', lambda: provider.submit_and_wait(
            command or self.command, 'new-take', 'primary', runner or self.runner,
            take_input={'prompt': 'canonical prompt', 'ref_images': [{'stage_ref': 'design:portrait'}]}))

    def metadata(self, ref):
        return self.observed('generation_inputs.take_metadata', lambda: generation_inputs.take_metadata(
            ref, self.job['id'], self.key, 'video', 'new-take', 'primary'))

    def after_upload(self, action):
        original = generation_inputs.storyboard_storage.run
        def transfer(*args, **kwargs):
            result = original(*args, **kwargs)
            if args[1] == 'put': action()
            return result
        return patch.object(generation_inputs.storyboard_storage, 'run', transfer)

    @contract
    def test_completed_input_survives_parameter_edit_and_cold_collection(self):
        with self.after_upload(lambda: self.params.write_text('{"ratio":"9:16"}')):
            first = self.submit()
        self.assertEqual(self.sent_params['ratio'], '16:9')
        changed = self.command.copy()
        changed[changed.index('--model') + 1] = 'removed-model'
        changed[changed.index('--prompt') + 1] = 'later prompt'
        self.params.unlink()
        second = self.submit(changed)
        self.assertEqual(first['data']['generation_input_ref'], second['data']['generation_input_ref'])
        saved = self.metadata(second['data']['generation_input_ref'])
        self.assertEqual(saved['model'], 'paiwo-v7')
        self.assertEqual(saved['submitted_prompt'], 'original wire prompt')
        self.assertEqual(saved['prompt'], 'canonical prompt')
        self.assertEqual(self.rows()[0]['state'], 'completed')
        self.expected_calls, self.expected_submits, self.expected_rows = 3, 1, 1

    @contract
    def test_unknown_never_reads_changed_input_or_resubmits(self):
        def unknown(command):
            self.transport.append(list(command))
            return {'ok': False, 'error': {'code': 'NETWORK_ERROR', 'message': 'owned transport response lost'}}
        with telemetry.bind(error_phase='submission', side_effect_state='unknown', submit_count=1):
            first = self.submit(runner=unknown)
        self.assertEqual(first['error']['code'], 'SUBMISSION_UNKNOWN')
        original = self.rows()[0]['receipt']['generation_input_ref']
        self.params.unlink()
        second = self.submit()
        self.assertEqual(second['error']['code'], 'SUBMISSION_UNKNOWN')
        self.assertEqual(self.rows()[0]['receipt']['generation_input_ref'], original)
        self.assertEqual(self.rows()[0]['state'], 'unknown')
        self.expected_calls, self.expected_submits, self.expected_rows = 2, 1, 1

    @contract
    def test_cancel_after_upload_cannot_create_intent(self):
        def cancel():
            with db.tx() as cur:
                cur.execute('UPDATE media_jobs SET cancel_requested=NOW(6) WHERE id=%s', (self.job['id'],))
        with self.after_upload(cancel):
            self.assertEqual(self.submit()['error']['code'], 'GENERATION_NOT_SUBMITTED')
        self.assertFalse(list(self.folder.glob('generation-input-*')))
        self.expected_calls, self.expected_submits, self.expected_rows = 1, 0, 0

    @contract
    def test_lease_expiry_after_upload_cannot_create_intent(self):
        def expire():
            with db.tx() as cur:
                cur.execute('UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s', (self.job['id'],))
        with self.after_upload(expire), self.assertRaises(db.LeaseLost): self.submit()
        self.assertFalse(list(self.folder.glob('generation-input-*')))
        self.expected_calls, self.expected_submits, self.expected_rows = 1, 0, 0

    @contract
    def test_concurrent_freezes_submit_once_and_keep_winning_input(self):
        barrier = Barrier(2, timeout=10)
        other = self.command.copy(); other[other.index('--prompt') + 1] = 'other contender'
        with self.after_upload(barrier.wait), ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(copy_context().run, self.submit, command) for command in (self.command, other)]
            replies = [future.result(timeout=20) for future in futures]
        self.assertTrue(any(reply.get('ok') for reply in replies))
        saved = self.metadata(self.rows()[0]['receipt']['generation_input_ref'])
        self.assertEqual(saved['submitted_prompt'], self.sent_prompt)
        self.assertFalse(list(self.folder.glob('generation-input-*')))
        self.expected_calls, self.expected_submits, self.expected_rows = 3, 1, 1

    @contract
    def test_corrupt_input_keeps_completed_fact_and_soft_deleted_reference(self):
        result = self.submit()
        ref = result['data']['generation_input_ref']
        path = objects.ObjectStore().local / objects.ObjectStore.key(ref)
        original = path.read_bytes(); path.write_bytes(b'corrupt')
        with self.assertRaises(OperationError) as failed: self.metadata(ref)
        self.assertEqual(failed.exception.failure.side_effect_state, 'completed')
        self.assertEqual(self.rows()[0]['state'], 'completed')
        path.write_bytes(original)
        self.assertEqual(self.metadata(ref)['submitted_prompt'], 'original wire prompt')
        with db.tx() as cur:
            cur.execute('UPDATE provider_attempts SET is_deleted=1 WHERE job_id=%s', (self.job['id'],))
        inventory = self.observed('storage_inventory.referenced', lambda: storage_inventory.referenced(
            database=self.folder / 'references.sqlite', batch_size=1, pause_ms=50))
        with inventory: self.assertIn(('default', objects.ObjectStore.key(ref)), inventory)
        self.assertEqual(path.read_bytes(), original)
        self.expected_calls, self.expected_submits, self.expected_rows = 4, 1, 1

    @contract
    def test_historical_missing_input_is_explicit_and_never_uses_current_plan(self):
        with db.tx() as cur:
            cur.execute("INSERT INTO provider_attempts(job_id,request_key,media_kind,item_id,conversation_id,state,task_id) "
                        "VALUES(%s,%s,'video','new-take',%s,'completed','owned-original-task')",
                        (self.job['id'], self.key, self.job['conversation_id']))
        self.params.unlink()
        result = self.submit()
        saved = self.metadata(result['data']['generation_input_ref'])
        self.assertEqual(saved['input_history_status'], 'unavailable')
        self.assertIsNone(saved['model']); self.assertIsNone(saved['prompt']); self.assertIsNone(saved['submitted_prompt'])
        self.expected_calls, self.expected_submits, self.expected_rows = 2, 0, 1

    @contract
    def test_invalid_input_and_storage_failure_leave_no_paid_intent(self):
        self.params.unlink()
        with self.assertRaises(OperationError) as invalid: self.submit()
        self.assertEqual(invalid.exception.failure.code, 'generation_input_invalid')
        self.assertEqual(invalid.exception.failure.side_effect_state, 'none')
        self.params.write_text('{}')
        # Actual child PUT fails because the owned object root is a file.
        (self.folder / 'objects').write_text('owned storage fault')
        with self.assertRaises(OperationError) as storage: self.submit()
        self.assertEqual(storage.exception.failure.phase, 'generation_input')
        self.assertEqual(storage.exception.failure.side_effect_state, 'none')
        self.assertFalse(list(self.folder.glob('generation-input-*')))
        self.expected_calls, self.expected_submits, self.expected_rows = 2, 0, 0

    @contract
    def test_poll_ignores_conflicting_nested_receipts_and_preserves_original(self):
        for status in ('completed', 'failed', 'cancelled'):
            def wrong(command):
                reply = self.runner(command)
                if 'generate' not in command:
                    reply['data']['task'] = {'id': 'foreign', 'status': status, 'credit_cost': 123}
                return reply
            response = self.submit(runner=wrong)
            self.assertEqual(response['error']['code'], 'PROVIDER_PENDING')
            row, = self.rows()
            self.assertEqual(row['state'], 'accepted')
            self.assertEqual(row['task_id'], 'owned-original-task')
            self.assertNotIn('credit_cost', row['receipt'])
        self.assertTrue(self.submit()['ok'])
        self.assertEqual(self.rows()[0]['state'], 'completed')
        self.expected_calls, self.expected_submits, self.expected_rows = 4, 1, 1

    @contract
    def test_executor_recovers_original_video_and_inputs_after_plan_edit(self):
        self.submit()
        sample = self.folder / 'original.mp4'
        subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','color=c=blue:s=32x32:d=1',
                        '-an','-threads','1','-pix_fmt','yuv420p',str(sample)], check=True, timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        self.params.unlink()
        item = {'shot_id':'new-take','prompt':'later changed plan','adapter_routes':{'primary':{'model':'removed-model'}},
                'takes':[{'task_id':'previous-other-task','version':1,'prompt':'previous take'}]}
        def upstream(command):
            self.assertNotIn('generate', command)
            reply = self.runner(command)
            reply['data']['result_url'] = address
            return reply
        originals = provider.attempts(self.job)
        with artifact(sample.read_bytes()) as address, patch.object(executor, 'default_updream_runner', upstream):
            result = self.observed('executor.recover_original', lambda: executor._recover_original_generation(
                self.folder, item, 'video', originals, upstream))
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['model'], 'paiwo-v7')
        self.assertEqual(result['prompt'], 'canonical prompt')
        self.assertEqual(result['submitted_prompt'], 'original wire prompt')
        self.assertEqual(result['version'], 2)
        self.assertEqual(Path(result['local_path']).read_bytes(), sample.read_bytes())
        self.assertEqual(item['takes'][0]['prompt'], 'previous take')
        self.assertGreater(result['duration_actual_sec'], 0)
        self.expected_calls, self.expected_submits, self.expected_rows = 2, 1, 1


if __name__ == '__main__': unittest.main()

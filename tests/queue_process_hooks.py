"""Measured direct-component evidence for the disposable queue SQL suites.

No Agent or provider runs here. Wrappers call the original component functions;
only JSON emission is serialized, never SQL or the tested concurrent operations.
"""
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar, copy_context
import os
import sys
from threading import Lock, RLock
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from shared import admission, db, director_queue, media, media_queue, telemetry, turns, lease

DEFAULT_POLICY = {'schema_version': 1, 'log_phases': ['execution'], 'agent_required': False, 'expected_errors': []}
POLICIES = {
    'test_account_four_slots_replay_and_release': {
        'schema_version': 1, 'log_phases': ['execution'], 'agent_required': False,
        'expected_errors': [{'code': 'fixture_queue_rejected', 'phase': 'admission',
            'injection_point': 'six_requests_four_account_slots', 'min_count': 4, 'max_count': 4,
            'expected_data_by_event': {'admission.rejected': {'limit': 4},
                                     'tool.end': {'result_revision': 429, 'result_count': 0}}}]},
    'test_account_ten_slots_replay_and_release': {
        'schema_version': 1, 'log_phases': ['execution'], 'agent_required': False,
        'expected_errors': [{'code': 'fixture_queue_rejected', 'phase': 'admission',
            'injection_point': 'twelve_requests_ten_account_slots', 'min_count': 4, 'max_count': 4,
            'expected_data_by_event': {'admission.rejected': {'limit': 10},
                                     'tool.end': {'result_revision': 429, 'result_count': 0}}}]},
    'test_all_sources_derive_owner_and_replay_is_idempotent': {
        'schema_version': 1, 'log_phases': ['execution'], 'agent_required': False,
        'expected_errors': [{'code': 'queue_input_key_conflict', 'phase': 'admission',
            'injection_point': 'changed_payload_same_key', 'min_count': 6, 'max_count': 6,
            'expected_data': {'result_count': 0, 'expected_count': 1}}]},
    'test_media_admission_uses_task_owner_without_join': {
        'schema_version': 1, 'log_phases': ['execution'], 'agent_required': False,
        'expected_errors': [{'code': 'fixture_queue_rejected', 'phase': 'admission',
            'injection_point': 'media_owner_limit_one', 'min_count': 2, 'max_count': 2,
            'expected_data_by_event': {'admission.rejected': {'limit': 1},
                                     'tool.end': {'result_revision': 429, 'result_count': 0}}}]},
    'test_expired_queue_rejects_but_old_running_does_not': {
        'schema_version': 1, 'log_phases': ['execution'], 'agent_required': False,
        'expected_errors': [{'code': 'fixture_queue_rejected', 'phase': 'admission',
            'injection_point': 'old_queued_deadline', 'min_count': 2, 'max_count': 2,
            'expected_data_by_event': {'admission.rejected': {'total': 1},
                                     'tool.end': {'result_revision': 503, 'result_count': 0}}}]},
    'test_internal_callbacks_do_not_consume_external_queue': {
        'schema_version': 1, 'log_phases': ['execution'], 'agent_required': False,
        'expected_errors': [{'code': 'fixture_queue_rejected', 'phase': 'admission',
            'injection_point': 'callback_owner_limit_one', 'min_count': 2, 'max_count': 2,
            'expected_data_by_event': {'admission.rejected': {'limit': 1},
                                     'tool.end': {'result_revision': 429, 'result_count': 0}}}]},
    'test_multi_api_competition_keeps_global_and_owner_bounds': {
        'schema_version': 1, 'log_phases': ['execution'], 'agent_required': False,
        'expected_errors': [{'code': 'fixture_queue_rejected', 'phase': 'admission',
            'injection_point': 'twelve_requests_five_slots', 'min_count': 14, 'max_count': 14,
            'expected_data_by_event': {'admission.rejected': {'expected_count': 1},
                                     'tool.end': {'result_count': 0, 'expected_count': 1}}}]},
    'test_sandbox_cleanup_and_expiry_rules_preserved': {
        'schema_version': 1, 'log_phases': ['execution'], 'agent_required': False,
        'expected_errors': [{'code': 'fixture_queue_deadline', 'phase': 'queue',
            'injection_point': 'expired_sandbox_queue', 'min_count': 1, 'max_count': 1,
            'expected_data': {'expected_count': 1}}]},
}


class QueueEvidence(DirectToolEvidence):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.write_lock = RLock()
        original_feed = self.collector.feed
        def feed(*args, **kwargs):
            with self.write_lock:
                return original_feed(*args, **kwargs)
        self.collector.feed = feed

    def _emit(self, event, **fields):
        # Preserve each JSON line when 12 real connections finish concurrently.
        with self.write_lock:
            return super()._emit(event, **fields)


class QueueProcessMixin:
    """Per-selector context; observations wrap operations, never the whole test."""
    def _callTestMethod(self, method):
        if not os.environ.get('XIAOBAI_DB_NAME', '').startswith('xiaobai_claim_check_queues_'):
            raise RuntimeError('Process hooks require the owned queue-suite database')
        self.queue_owners = {}
        self.queue_records = []
        self.queue_lock = Lock()
        self.queue_depth = ContextVar('queue_operation_depth', default=0)
        self.queue_calls = 0
        self.queue_expired_job = ContextVar('queue_expected_expired_job', default=None)
        # This is the actual isolated case execution, not a production job ID.
        with QueueEvidence(self._testMethodName, {'execution_id': db.ident()}, stream=sys.stderr) as evidence, ExitStack() as stack:
            self.queue_evidence = evidence
            original_event = telemetry.event
            def observed_event(name, **fields):
                expected = self.queue_expired_job.get()
                if (name == 'job.result.prepared' and expected and
                        fields.get('job_id') == expected and fields.get('status') == 'failed'):
                    # Bind only this exact runtime failure event. Do not label the
                    # successful completion callback or unrelated diagnostics.
                    with telemetry.bind(error_code='fixture_queue_deadline', error_phase='queue',
                                        injection_point='expired_sandbox_queue', expected_count=1,
                                        reason='owned_queue_deadline_expired'):
                        return original_event(name, **fields)
                return original_event(name, **fields)
            stack.enter_context(patch.object(telemetry, 'event', observed_event))
            for module, names in ((turns, ('claim', 'finish')), (media, ('claim', 'submit')),
                                  (director_queue, ('enqueue',)), (media_queue, ('enqueue',)),
                                  (db, ('enqueue',)), (admission, ('check',))):
                for name in names:
                    original = getattr(module, name)
                    operation = module.__name__.replace('shared.', '') + '.' + name
                    def wrapped(*args, _original=original, _operation=operation, **kwargs):
                        return self.queue_call(_operation, _original, *args, **kwargs)
                    stack.enter_context(patch.object(module, name, wrapped))
            original_heartbeat, original_thread = lease.heartbeat, lease.Thread
            @contextmanager
            def heartbeat(*args, **kwargs):
                context = original_heartbeat(*args, **kwargs)
                check = self.queue_call('lease.heartbeat_start', context.__enter__)
                try:
                    yield check
                finally:
                    self.queue_call('lease.heartbeat_stop', context.__exit__, *sys.exc_info())
            def thread(*args, **kwargs):
                target = kwargs['target']; context = copy_context()
                kwargs['target'] = lambda: context.run(target)
                return original_thread(*args, **kwargs)
            stack.enter_context(patch.object(lease, 'heartbeat', heartbeat))
            stack.enter_context(patch.object(lease, 'Thread', thread))
            method()
            if not self._outcome.success:
                raise AssertionError('Original queue subtest failed')
            evidence.assertion('dedicated_tools_first', self.queue_verify_path)
            evidence.assertion('no_duplicate_side_effects', self.queue_verify_duplicates)
            evidence.assertion('original_identity_preserved', self.queue_verify_identity)

    @contextmanager
    def queue_fault(self, job_id):
        token = self.queue_expired_job.set(job_id)
        try:
            yield
        finally:
            self.queue_expired_job.reset(token)

    def queue_call(self, operation, original, *args, **kwargs):
        policy = POLICIES.get(self._testMethodName, DEFAULT_POLICY)
        rule = next((r for r in policy['expected_errors'] if r['code'] == 'fixture_queue_rejected'), None)
        def actual():
            # Only the admission function logs rejection in this scope; successful
            # calls emit no falsely labelled errors. Real reason/limit stay intact.
            if operation == 'admission.check' and rule:
                with telemetry.bind(error_code=rule['code'], error_phase=rule['phase'],
                                    injection_point=rule['injection_point'], expected_count=1):
                    return original(*args, **kwargs)
            return original(*args, **kwargs)
        if self.queue_depth.get():
            return actual()
        point = rule['injection_point'] if rule else None
        conflict = self._testMethodName == 'test_all_sources_derive_owner_and_replay_is_idempotent'
        if conflict: point = 'changed_payload_same_key'
        def invoke():
            token = self.queue_depth.set(1)
            try:
                result = actual()
                record = {'operation': operation, 'result': result}
                # Keep original leases in memory for equality only, never log them.
                with self.queue_lock:
                    self.queue_records.append(record)
                    self.queue_calls += 1
                return result
            finally:
                self.queue_depth.reset(token)
        def failure(error):
            if isinstance(error, admission.Overloaded) and rule:
                self.assertIn(error.status, (429, 503))
                return {'error_code': rule['code'], 'error_phase': rule['phase'],
                        'reason': 'actual_queue_limit_rejected', 'side_effect_state': 'none',
                        'data': {'result_revision': error.status, 'result_count': 0, 'expected_count': 1}}
            if conflict and operation == 'db.enqueue' and isinstance(error, ValueError) and str(error) == 'Input idempotency key already used':
                return {'error_code': 'queue_input_key_conflict', 'error_phase': 'admission',
                        'reason': 'original_key_changed_payload', 'side_effect_state': 'none',
                        'data': {'result_count': 0, 'expected_count': 1}}
            return {}
        def summary(result):
            if operation == 'mysql.explain':
                return {'result_category': 'query_plan_returned', 'result_count': int(result)}
            if operation == 'queue.enqueue_callback_batch':
                return {'result_category': 'callback_batch_enqueued', 'submit_count': len(result),
                        'matched_count': len(set(result)), 'result_count': len(result)}
            return {'result_category': 'component_returned' if result is not None else 'component_empty_or_void',
                    'result_count': int(result is not None)}
        return self.queue_evidence.call(operation, invoke, summary, failure=failure, injection_point=point)

    def queue_execute(self, cur, sql, args=None):
        self.assertTrue(sql.startswith('EXPLAIN '))
        return self.queue_call('mysql.explain', cur.execute, sql, args)

    def queue_callback_batch(self, cur, cid):
        def invoke():
            pairs = [(('media:' + db.ident()), None) for _ in range(100)]
            submitted = [(key, db.enqueue(cur, cid, key, 'media', {})) for key, _ in pairs]
            self.assertEqual(len({tid for _, tid in submitted}), len(submitted))
            # Verify every original key/result against SQL without adding a replay.
            cur.execute('SELECT id,dedupe_key FROM turns WHERE conversation_id=%s ORDER BY sequence_id LIMIT 101', (cid,))
            rows = cur.fetchall()
            self.assertEqual({(r['dedupe_key'], r['id']) for r in rows}, set(submitted))
            return [tid for _, tid in submitted]
        return self.queue_call('queue.enqueue_callback_batch', invoke)

    def queue_snapshot(self):
        cids = tuple(self.queue_owners)
        self.assertLessEqual(len(cids), 16)
        if not cids: return [], []
        with db.tx() as cur:
            cur.execute('SELECT id,conversation_id,owner_id,dedupe_key FROM turns WHERE conversation_id IN %s LIMIT 257', (cids,))
            turn_rows = cur.fetchall()
            cur.execute('SELECT id,conversation_id,owner_id,dedupe_key FROM media_jobs WHERE conversation_id IN %s LIMIT 65', (cids,))
            job_rows = cur.fetchall()
        self.assertLess(len(turn_rows), 257); self.assertLess(len(job_rows), 65)
        return turn_rows, job_rows

    def queue_verify_path(self):
        self.assertGreater(self.queue_calls, 0)
        self.assertEqual(self.queue_calls, len(self.queue_records))
        allowed = {'turns.claim','turns.finish','media.claim','media.submit','director_queue.enqueue',
                   'media_queue.enqueue','db.enqueue','admission.check','api.message','mysql.explain',
                   'lease.heartbeat_start','lease.heartbeat_stop','queue.enqueue_callback_batch'}
        self.assertTrue(all(r['operation'] in allowed for r in self.queue_records))
        jobs = self.queue_snapshot()[1]
        external = []
        with db.tx() as cur:
            if self.queue_owners:
                cur.execute('SELECT task_id FROM provider_attempts WHERE conversation_id IN %s LIMIT 1', (tuple(self.queue_owners),))
                external.extend(cur.fetchall())
            if jobs:
                cur.execute('SELECT id FROM sandbox_allocation_attempts WHERE job_id IN %s LIMIT 1', (tuple(r['id'] for r in jobs),))
                external.extend(cur.fetchall())
        self.assertEqual(external, [])
        return {'result_count': self.queue_calls, 'matched_count': len(self.queue_records), 'resource_count': len(external)}

    def queue_verify_duplicates(self):
        turn_rows, job_rows = self.queue_snapshot()
        for rows in (turn_rows, job_rows):
            self.assertEqual(len(rows), len({(r['conversation_id'], r['dedupe_key']) for r in rows}))
        claims = []
        for record in self.queue_records:
            result = record['result']
            if record['operation'] == 'turns.claim' and result:
                claims.append(('turn', result[1]['id'], result[0]['lease']))
            if record['operation'] == 'media.claim' and result:
                claims.append(('job', result['id'], result['lease']))
        self.assertEqual(len(claims), len(set(claims)))
        return {'submit_count': len(turn_rows) + len(job_rows), 'matched_count': len(claims)}

    def queue_verify_identity(self):
        turn_rows, job_rows = self.queue_snapshot()
        for row in [*turn_rows, *job_rows]:
            self.assertEqual(row['owner_id'], self.queue_owners[row['conversation_id']])
        tids, jids = {r['id'] for r in turn_rows}, {r['id'] for r in job_rows}
        matched = 0
        for record in self.queue_records:
            result = record['result']
            if record['operation'] == 'turns.claim' and result:
                self.assertIn(result[1]['id'], tids); matched += 1
            if record['operation'] == 'media.claim' and result:
                self.assertIn(result['id'], jids); matched += 1
            if record['operation'] == 'media.submit':
                self.assertIn(result['job_id'], jids); matched += 1
        return {'matched_count': matched, 'result_count': len(turn_rows) + len(job_rows),
                'expected_count': len(self.queue_owners)}

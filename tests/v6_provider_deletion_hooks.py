"""Owned provider/deletion boundary evidence; no production routing changes."""
from collections import Counter
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
import os
import subprocess
from threading import RLock
from unittest.mock import patch

from fastapi import HTTPException
from high_risk_process_hooks import OriginalScopeEvidence
from shared import db, provider, telemetry
from shared.errors import OperationError


SELECTORS = {
    'test_api_preserves_pending_requests_and_authorization',
    'test_queued_and_finalizing_cleanup_preserve_unresolved_context',
    'test_archived_terminal_submission_consumes_rate_until_window_expires',
    'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
    'test_independent_connections_cannot_exceed_submission_rate',
    'test_index_migration_is_lossless_repeatable_and_rejects_drift',
    'test_delete_enqueue_rolls_back_with_parent',
}


class ConcurrentDeletionEvidence(OriginalScopeEvidence):
    """Serialize this collector's bytes, never the real SQL/transport calls."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.evidence_lock = RLock()
        original_feed = self.collector.feed

        def feed(*values, **fields):
            with self.evidence_lock:
                return original_feed(*values, **fields)

        # Capture(LogRecord) and _emit must use the same lock: different locks
        # could splice one thread's original JSON bytes into another's line.
        self.collector.feed = feed

    def _emit(self, event, **fields):
        with self.evidence_lock:
            return super()._emit(event, **fields)


@contextmanager
def visible_assert_logs(case):
    """Keep assertLogs assertions and deliver the SAME LogRecords to original sinks.

    unittest normally replaces all handlers. Tee at emission time, without
    synthesizing/reformatting old errors or printing exception argv/output.
    """
    telemetry.configure()
    handlers = tuple(telemetry.log.handlers)
    with case.assertLogs('xiaobai.events', level='INFO') as captured:
        for handler in handlers:
            telemetry.log.addHandler(handler)
        yield captured


class DeletionEvidence:
    def __init__(self, case, namespace):
        self.case, self.namespace = case, namespace
        self.jobs, self.transport, self.boundaries = {}, [], []
        self.cleanup_calls = 0
        self.lease_fault_jobs = set()
        self.depth = ContextVar('owned_deletion_boundary_depth', default=0)
        self.stack = ExitStack()

    def __enter__(self):
        self.evidence = self.stack.enter_context(ConcurrentDeletionEvidence(
            self.case._testMethodName, {'execution_id': db.ident()}))
        self.install(self.namespace, 'delete_conversation', 'delete_conversation')
        self.install(self.namespace['conversation_deletion'], 'enqueue', 'cleanup.enqueue')
        self.install(self.namespace['conversation_deletion'], 'process_one', 'cleanup.process_one')
        self.install(self.case, 'drain', 'cleanup.drain')
        self.install(provider, 'submit_and_wait', 'provider.submit_and_wait')
        self.install(provider, 'remember', 'provider.remember')
        self.install(provider, 'remember_partial', 'provider.remember_partial')
        self.install(self.namespace['migrate_provider_deletion_guard'], 'apply', 'migration.apply')
        original = provider.persist_receipt
        def persist(job, *args, **kwargs):
            if job['id'] in self.lease_fault_jobs:
                with telemetry.bind(error_code='lease_lost', error_phase='ownership', result_count=0):
                    return original(job, *args, **kwargs)
            return original(job, *args, **kwargs)
        self.stack.enter_context(patch.object(provider, 'persist_receipt', persist))
        return self

    def __exit__(self, *exc):
        return self.stack.__exit__(*exc)

    def register(self, job, key):
        self.case.assertLess(len(self.jobs), 16)
        self.jobs[job['id']] = (dict(job), key)

    def install(self, target, attribute, operation):
        original = target[attribute] if isinstance(target, dict) else getattr(target, attribute)
        def invoke(*args, **kwargs):
            if operation == 'cleanup.process_one':
                self.cleanup_calls += 1
                self.case.assertLessEqual(self.cleanup_calls, 243)
            if self.depth.get():
                return original(*args, **kwargs)
            job = None; key = None
            if operation == 'provider.submit_and_wait':
                job = self.jobs[os.environ['XIAOBAI_MEDIA_JOB_ID']][0]
                key = provider.request_key(job['id'], 'video', args[1], args[2])
                runner = args[3]
                def transport(command):
                    action = 'submit' if 'generate' in command else 'wait'
                    self.case.assertLess(len(self.transport), 32)
                    self.transport.append((job['id'], key, action, tuple(command)))
                    return runner(command)
                args = (*args[:3], transport, *args[4:])
            elif operation in ('provider.remember', 'provider.remember_partial'):
                job, key = args[:2]
            elif operation in ('delete_conversation', 'cleanup.enqueue'):
                cid = args[0] if operation == 'delete_conversation' else args[1]
                job, key = next(item for item in self.jobs.values() if item[0]['conversation_id'] == cid)
            else:
                job, key = next(reversed(self.jobs.values()))
            scope = {'conversation_id': job['conversation_id'], 'turn_id': job['turn_id'],
                     'job_id': job['id'], 'request_key': key}
            before_cleanup = self.cleanup_calls
            def summarize(result):
                value = self.summarize(result)
                if operation == 'cleanup.drain':
                    value['result_category'] = 'owned_cleanup_batches_completed'
                    value['result_count'] = self.cleanup_calls - before_cleanup
                return value
            token = self.depth.set(1)
            self.boundaries.append((operation, job['id'], key))
            try:
                with telemetry.bind(**scope, error_phase='provider_fixture', result_count=0, reason='owned_provider_fixture_boundary'):
                    return self.evidence.call(operation, lambda: original(*args, **kwargs),
                        summarize, failure=self.failure, injection_point=self.case._testMethodName)
            finally:
                self.depth.reset(token)
        if isinstance(target, dict):
            self.stack.enter_context(patch.dict(target, {attribute: invoke}))
        else:
            self.stack.enter_context(patch.object(target, attribute, invoke))

    @staticmethod
    def summarize(result):
        summary = {'result_category': 'original_boundary_result', 'result_count': int(result is not None)}
        if isinstance(result, dict) and isinstance(result.get('error'), dict):
            code = result['error']['code']
            summary['failure'] = {'error_code': code, 'error_phase': 'provider_fixture',
                                  'side_effect_state': 'unknown' if code == 'SUBMISSION_UNKNOWN' else 'none',
                                  'reason': code}
        return summary

    @staticmethod
    def failure(error):
        if isinstance(error, HTTPException):
            code = 'http_' + str(error.status_code)
        elif isinstance(error, db.LeaseLost): code = 'lease_lost'
        elif isinstance(error, subprocess.TimeoutExpired): code = 'provider_transport_timeout'
        elif isinstance(error, OperationError): code = error.failure.code
        elif isinstance(error, RuntimeError) and 'index drift' in str(error): code = 'migration_index_drift'
        else: raise error
        effect = error.failure.side_effect_state if isinstance(error, OperationError) else (
            'unknown' if isinstance(error, (db.LeaseLost, subprocess.TimeoutExpired)) else 'none')
        return {'error_code': code, 'error_phase': 'provider_fixture', 'side_effect_state': effect,
                'reason': code, 'data': {'result_count': 0}}

    def finish(self, expected_routes, expected_submissions, *, expected_jobs=None):
        case = self.case
        def routes():
            actual = Counter(item[0] for item in self.boundaries)
            case.assertEqual(actual, Counter(expected_routes))
            case.assertEqual(len(self.evidence.calls), len(self.boundaries))
            return {'result_count': len(self.boundaries), 'expected_count': sum(expected_routes.values())}
        def identities():
            checked = 0
            for job, _ in self.jobs.values():
                with db.tx() as cur:
                    cur.execute('SELECT conversation_id,turn_id,owner_id FROM media_jobs WHERE id=%s', (job['id'],))
                    row = cur.fetchone()
                    case.assertEqual(row, {k: job[k] for k in ('conversation_id', 'turn_id', 'owner_id')})
                    if expected_jobs is not None:
                        cur.execute('SELECT is_deleted FROM media_jobs WHERE id=%s', (job['id'],))
                        case.assertEqual(cur.fetchone()['is_deleted'],
                                         expected_jobs[job['id']] if isinstance(expected_jobs, dict) else expected_jobs)
                checked += 1
            case.assertGreater(checked, 0)
            return {'matched_count': checked, 'expected_count': len(self.jobs)}
        def duplicates():
            submits = [(jid, key) for jid, key, action, _ in self.transport if action == 'submit']
            case.assertEqual(len(submits), expected_submissions)
            case.assertEqual(len(submits), len(set(submits)))
            for jid, key, action, command in self.transport:
                case.assertIn(jid, self.jobs)
                if action == 'submit':
                    case.assertEqual(command[command.index('--idempotency-key') + 1], key)
                with db.tx() as cur:
                    cur.execute('SELECT request_key,task_id,project_id FROM provider_attempts WHERE job_id=%s AND request_key=%s LIMIT 2', (jid, key))
                    rows = cur.fetchall()
                    case.assertEqual(len(rows), 1)
                    case.assertEqual(rows[0]['request_key'], key)
                    if action == 'wait':
                        case.assertEqual(command[-3:], ('task', 'get', rows[0]['task_id']))
                        if rows[0]['project_id'] is not None:
                            case.assertEqual(command[command.index('--project') + 1], rows[0]['project_id'])
            return {'submit_count': len(submits), 'expected_count': expected_submissions,
                    'result_count': len(self.transport)}
        self.evidence.assertion('dedicated_tools_first', routes)
        self.evidence.assertion('original_identity_preserved', identities)
        self.evidence.assertion('no_duplicate_side_effects', duplicates)



# Literal manifest policy: counts are bound to the exact injected source branches.
POLICIES = {'test_api_preserves_pending_requests_and_authorization': {'agent_required': False,
                                                           'expected_errors': [{'code': 'http_404',
                                                                                'expected_data': {'result_count': 0},
                                                                                'injection_point': 'test_api_preserves_pending_requests_and_authorization',
                                                                                'max_count': 6,
                                                                                'min_count': 6,
                                                                                'phase': 'provider_fixture'},
                                                                               {'code': 'http_409',
                                                                                'expected_data': {'result_count': 0},
                                                                                'injection_point': 'test_api_preserves_pending_requests_and_authorization',
                                                                                'max_count': 6,
                                                                                'min_count': 6,
                                                                                'phase': 'provider_fixture'}],
                                                           'log_phases': ['execution'],
                                                           'schema_version': 1},
 'test_archived_terminal_submission_consumes_rate_until_window_expires': {'agent_required': False,
                                                                          'expected_errors': [{'code': 'PROVIDER_CAPACITY',
                                                                                               'expected_data': {'result_count': 1},
                                                                                               'injection_point': 'test_archived_terminal_submission_consumes_rate_until_window_expires',
                                                                                               'max_count': 1,
                                                                                               'min_count': 1,
                                                                                               'phase': 'provider_fixture'},
                                                                                              {'code': 'INVALID_ARGUMENT',
                                                                                               'expected_data_by_event': {'provider.submit.end': {'result_count': 0},
                                                                                                                          'tool.end': {'result_count': 1}},
                                                                                               'injection_point': 'test_archived_terminal_submission_consumes_rate_until_window_expires',
                                                                                               'max_count': 2,
                                                                                               'min_count': 2,
                                                                                               'phase': 'provider_fixture'}],
                                                                          'log_phases': ['execution'],
                                                                          'schema_version': 1},
 'test_delete_enqueue_rolls_back_with_parent': {'agent_required': False,
                                                'expected_errors': [],
                                                'log_phases': ['execution'],
                                                'schema_version': 1},
 'test_independent_connections_cannot_exceed_submission_rate': {'agent_required': False,
                                                                'expected_errors': [{'code': 'PROVIDER_CAPACITY',
                                                                                     'expected_data': {'result_count': 1},
                                                                                     'injection_point': 'test_independent_connections_cannot_exceed_submission_rate',
                                                                                     'max_count': 1,
                                                                                     'min_count': 1,
                                                                                     'phase': 'provider_fixture'},
                                                                                    {'code': 'INVALID_ARGUMENT',
                                                                                     'expected_data_by_event': {'provider.submit.end': {'result_count': 0},
                                                                                                                'tool.end': {'result_count': 1}},
                                                                                     'injection_point': 'test_independent_connections_cannot_exceed_submission_rate',
                                                                                     'max_count': 2,
                                                                                     'min_count': 2,
                                                                                     'phase': 'provider_fixture'}],
                                                                'log_phases': ['execution'],
                                                                'schema_version': 1},
 'test_index_migration_is_lossless_repeatable_and_rejects_drift': {'agent_required': False,
                                                                   'expected_errors': [{'code': 'migration_index_drift',
                                                                                        'expected_data': {'result_count': 0},
                                                                                        'injection_point': 'test_index_migration_is_lossless_repeatable_and_rejects_drift',
                                                                                        'max_count': 1,
                                                                                        'min_count': 1,
                                                                                        'phase': 'provider_fixture'}],
                                                                   'log_phases': ['execution'],
                                                                   'schema_version': 1},
 'test_late_terminal_receipt_races_cleanup_without_reopening': {'agent_required': False,
                                                                'expected_errors': [{'code': 'lease_lost',
                                                                                     'expected_data': {'result_count': 0},
                                                                                     'injection_point': 'late_terminal_receipt_fenced',
                                                                                     'max_count': 2,
                                                                                     'min_count': 2,
                                                                                     'phase': 'ownership'}],
                                                                'log_phases': ['execution'],
                                                                'schema_version': 1},
 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance': {'agent_required': False,
                                                                       'expected_errors': [{'code': 'PROVIDER_CAPACITY',
                                                                                            'expected_data': {'result_count': 1},
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'max_count': 1,
                                                                                            'min_count': 1,
                                                                                            'phase': 'provider_fixture'},
                                                                                           {'code': 'UPSTREAM_ERROR',
                                                                                            'expected_data': {'result_count': 0},
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'max_count': 1,
                                                                                            'min_count': 1,
                                                                                            'phase': 'provider_fixture'},
                                                                                           {'code': 'lease_lost',
                                                                                            'expected_data': {'result_count': 0},
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'max_count': 2,
                                                                                            'min_count': 2,
                                                                                            'phase': 'ownership'},
                                                                                           {'code': 'lease_lost',
                                                                                            'expected_data': {'result_count': 0},
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'max_count': 2,
                                                                                            'min_count': 2,
                                                                                            'phase': 'provider_fixture'},
                                                                                           {'code': 'provider_receipt_conflict',
                                                                                            'expected_data': {'result_count': 0},
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'max_count': 1,
                                                                                            'min_count': 1,
                                                                                            'phase': 'provider_fixture'},
                                                                                           {'code': 'PROVIDER_CALL_FAILED',
                                                                                            'expected_data': {'result_count': 0},
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'max_count': 2,
                                                                                            'min_count': 2,
                                                                                            'phase': 'provider_fixture'},
                                                                                           {'code': 'provider_transport_timeout',
                                                                                            'expected_data': {'result_count': 0},
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'max_count': 2,
                                                                                            'min_count': 2,
                                                                                            'phase': 'provider_fixture'},
                                                                                           {'code': 'SUBMISSION_UNKNOWN',
                                                                                            'expected_data': {'result_count': 1},
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'max_count': 1,
                                                                                            'min_count': 1,
                                                                                            'phase': 'provider_fixture'},
                                                                                           {'code': 'TASK_FAILED',
                                                                                            'expected_data': {'result_count': 0},
                                                                                            'expected_data_by_event': {'provider.wait.end': {'result_count': 0},
                                                                                                                       'tool.end': {'result_count': 1}},
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'max_count': 3,
                                                                                            'min_count': 3,
                                                                                            'phase': 'provider_fixture'}],
                                                                       'log_phases': ['execution'],
                                                                       'schema_version': 1},
 'test_queued_and_finalizing_cleanup_preserve_unresolved_context': {'agent_required': False,
                                                                    'expected_errors': [],
                                                                    'log_phases': ['execution'],
                                                                    'schema_version': 1}}

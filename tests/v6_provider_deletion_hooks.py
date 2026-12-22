"""Owned provider/deletion boundary evidence; no production routing changes."""
from collections import Counter
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
from dataclasses import replace
from threading import RLock
from unittest.mock import patch

from fastapi import HTTPException
from high_risk_process_hooks import OriginalScopeEvidence
from shared import db, direct_execution as direct, telemetry
from shared.direct_media import Result
from shared.media_routes import AcceptedRequest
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


DIRECT_SCHEMA = ('shared/credit_schema.sql', 'shared/direct_execution_schema.sql', 'shared/provider_cost_schema.sql')


def execution():
    """Own one approved video job and one frozen target, before admission."""
    from check_direct_execution import setup
    from test_direct_media_adapters import adapter
    with db.tx() as cur:
        original = setup(cur)
    route = adapter('ark-video').route
    quote = replace(original.approved.quote, route=route)
    return replace(original, approved=replace(original.approved, quote=quote))


def admit(e):
    with db.tx() as cur:
        return direct.intent(cur, e, authorize=lambda cursor, original: original.approved.quote.route)


def observe(e, result):
    with db.tx() as cur:
        return direct.observe(cur, e, result)


def accepted(e, task, *, state='accepted', tokens=None):
    values = {} if tokens is None else dict(reported=(('usage.total_tokens',tokens),), report_source='query')
    return Result(state, accepted=AcceptedRequest(e.route,e.request,task), **values)


def retained(e):
    with db.tx() as cur:
        cur.execute("""SELECT p.request_key,p.task_id,p.state,p.is_deleted,b.diagnostics,b.binding
                       FROM provider_attempts p JOIN direct_execution_bindings b ON b.attempt_id=p.pk_id
                       WHERE p.job_id=%s AND p.request_key=%s LIMIT 2""", (e.job_id,e.request))
        row, = cur.fetchall()
    row['diagnostics'] = db.decode(row['diagnostics']) or {}
    row['binding'] = db.decode(row['binding'])
    return row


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
        self.depth = ContextVar('owned_deletion_boundary_depth', default=0)
        self.stack = ExitStack()

    def __enter__(self):
        self.evidence = self.stack.enter_context(ConcurrentDeletionEvidence(
            self.case._testMethodName, {'execution_id': db.ident()}))
        self.install(self.namespace, 'delete_conversation', 'delete_conversation')
        self.install(self.namespace['conversation_deletion'], 'enqueue', 'cleanup.enqueue')
        self.install(self.namespace['conversation_deletion'], 'process_one', 'cleanup.process_one')
        self.install(self.case, 'drain', 'cleanup.drain')
        self.install(direct, 'intent', 'direct_execution.intent')
        self.install(direct, 'observe', 'direct_execution.observe')
        self.install(direct, 'settle', 'direct_execution.settle')
        self.install(self.namespace['migrate_provider_deletion_guard'], 'apply', 'migration.apply')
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
            if operation.startswith('direct_execution.'):
                e = args[1]
                job, key = self.jobs[e.job_id]
                self.case.assertEqual(key, e.request)
            elif operation in ('delete_conversation', 'cleanup.enqueue'):
                cid = args[0] if operation == 'delete_conversation' else args[1]
                job, key = next(item for item in self.jobs.values() if item[0]['conversation_id'] == cid)
            else:
                job, key = next(reversed(self.jobs.values()))
            scope = {'conversation_id': job['conversation_id'], 'turn_id': job['turn_id'],
                     'job_id': job['id'], 'request_key': key}
            before_cleanup = self.cleanup_calls
            def summarize(result):
                value = self.summarize(result, args[2].incident if operation == 'direct_execution.observe' else None)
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
    def summarize(result, incident):
        summary = {'result_category': 'original_boundary_result', 'result_count': int(result is not None)}
        if isinstance(result, direct.Attempt):
            summary['result_category'] = result.state
            summary['submit_count'] = int(result.fresh)
            if incident:
                failure = incident.failure()
                summary['failure'] = dict(error_code=failure.code, error_phase=failure.phase,
                                          reason=failure.code, side_effect_state=failure.side_effect_state)
        return summary

    @staticmethod
    def failure(error):
        if isinstance(error, HTTPException):
            code = 'http_' + str(error.status_code)
        elif isinstance(error, db.LeaseLost): code = 'lease_lost'
        elif isinstance(error, OperationError): code = error.failure.code
        elif isinstance(error, RuntimeError) and 'index drift' in str(error): code = 'migration_index_drift'
        else: raise error
        effect = error.failure.side_effect_state if isinstance(error, OperationError) else (
            'unknown' if isinstance(error, db.LeaseLost) else 'none')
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
            submits = [(e.job_id,e.request) for e,req in self.transport if req.method == 'POST']
            case.assertEqual(len(submits), expected_submissions)
            case.assertEqual(len(submits), len(set(submits)))
            for e, request in self.transport:
                case.assertIn(e.job_id, self.jobs)
                row = retained(e)
                case.assertEqual(row['binding'], e.binding())
                case.assertEqual(row['request_key'], e.request)
                path = '/contents/generations/tasks'
                if request.method == 'GET':
                    path += '/' + row['task_id']
                else:
                    case.assertEqual(request.method, 'POST')
                case.assertEqual(request.path, path)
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
                                                                          'expected_errors': [{'code': 'direct_capacity',
                                                                                               'phase': 'provider_fixture',
                                                                                               'min_count': 1,
                                                                                               'max_count': 1,
                                                                                               'injection_point': 'test_archived_terminal_submission_consumes_rate_until_window_expires',
                                                                                               'expected_data': {'result_count': 0}},
                                                                                              {'code': 'provider_invalid_arguments',
                                                                                               'phase': 'submission',
                                                                                               'min_count': 1,
                                                                                               'max_count': 1,
                                                                                               'injection_point': 'test_archived_terminal_submission_consumes_rate_until_window_expires',
                                                                                               'expected_data': {'result_count': 1}}],
                                                                          'log_phases': ['execution'],
                                                                          'schema_version': 1},
 'test_delete_enqueue_rolls_back_with_parent': {'agent_required': False,
                                                'expected_errors': [],
                                                'log_phases': ['execution'],
                                                'schema_version': 1},
 'test_independent_connections_cannot_exceed_submission_rate': {'agent_required': False,
                                                                'expected_errors': [{'code': 'direct_capacity',
                                                                                     'phase': 'provider_fixture',
                                                                                     'min_count': 1,
                                                                                     'max_count': 1,
                                                                                     'injection_point': 'test_independent_connections_cannot_exceed_submission_rate',
                                                                                     'expected_data': {'result_count': 0}},
                                                                                    {'code': 'provider_invalid_arguments',
                                                                                     'phase': 'submission',
                                                                                     'min_count': 1,
                                                                                     'max_count': 1,
                                                                                     'injection_point': 'test_independent_connections_cannot_exceed_submission_rate',
                                                                                     'expected_data': {'result_count': 1}}],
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
                                                                       'expected_errors': [{'code': 'direct_capacity',
                                                                                            'phase': 'provider_fixture',
                                                                                            'min_count': 1,
                                                                                            'max_count': 1,
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'expected_data': {'result_count': 0}},
                                                                                           {'code': 'provider_submission_unknown',
                                                                                            'phase': 'submission',
                                                                                            'min_count': 3,
                                                                                            'max_count': 3,
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'expected_data': {'result_count': 1}},
                                                                                           {'code': 'direct_identity_conflict',
                                                                                            'phase': 'provider_fixture',
                                                                                            'min_count': 1,
                                                                                            'max_count': 1,
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'expected_data': {'result_count': 0}},
                                                                                           {'code': 'lease_lost',
                                                                                            'phase': 'provider_fixture',
                                                                                            'min_count': 2,
                                                                                            'max_count': 2,
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'expected_data': {'result_count': 0}},
                                                                                           {'code': 'provider_transport_timeout',
                                                                                            'phase': 'submit',
                                                                                            'min_count': 1,
                                                                                            'max_count': 1,
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'expected_data': {'result_count': 0}},
                                                                                           {'code': 'provider_transport_timeout',
                                                                                            'phase': 'query',
                                                                                            'min_count': 1,
                                                                                            'max_count': 1,
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'expected_data': {'result_count': 0}},
                                                                                           {'code': 'provider_task_pending',
                                                                                            'phase': 'status',
                                                                                            'min_count': 1,
                                                                                            'max_count': 1,
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'expected_data': {'result_count': 1}},
                                                                                           {'code': 'provider_unclassified_error',
                                                                                            'phase': 'execution',
                                                                                            'min_count': 1,
                                                                                            'max_count': 1,
                                                                                            'injection_point': 'test_legacy_archived_unknown_retains_inflight_and_late_acceptance',
                                                                                            'expected_data': {'result_count': 1}}],
                                                                       'log_phases': ['execution'],
                                                                       'schema_version': 1},
 'test_queued_and_finalizing_cleanup_preserve_unresolved_context': {'agent_required': False,
                                                                    'expected_errors': [],
                                                                    'log_phases': ['execution'],
                                                                    'schema_version': 1}}

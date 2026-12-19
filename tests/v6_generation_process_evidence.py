"""Exact owned generation/discovery fixture evidence; never a cloud transport."""
from contextlib import contextmanager
import logging

from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, telemetry
from shared.errors import Cancelled, OperationError


COLLECTION = 'test_collection_retry_keeps_all_original_receipts_without_new_submissions'
UNKNOWN = 'test_unknown_video_submission_never_switches_route_or_resubmits'
CANCELLED = 'test_cancelled_task_keeps_original_request_until_late_receipt'
EXPIRED = 'test_expired_original_execution_cannot_start_another_model_request'


def failure(error):
    if isinstance(error, OperationError):
        detail = error.failure
        return {'error_code': detail.code, 'error_phase': detail.phase,
                'side_effect_state': detail.side_effect_state, 'reason': detail.code,
                'data': {'result_count': 0}}
    if isinstance(error, (db.LeaseLost, Cancelled)):
        return {'error_code': 'lease_lost' if isinstance(error, db.LeaseLost) else 'cancelled',
                'error_phase': 'ownership' if isinstance(error, db.LeaseLost) else 'cancellation',
                'side_effect_state': 'none', 'reason': 'original_owner_rejected',
                'data': {'result_count': 0}}
    raise error


@contextmanager
def evidence_for(case, job):
    if case._testMethodName not in {COLLECTION, UNKNOWN, CANCELLED, EXPIRED}:
        yield None
        return
    with DirectToolEvidence(case._testMethodName, {
            'conversation_id': job['conversation_id'], 'turn_id': job['turn_id'], 'job_id': job['id']}) as evidence:
        yield evidence


@contextmanager
def observed_logs():
    """Inspect original LogRecords without replacing output/capture handlers."""
    records = []
    class Capture(logging.Handler):
        def emit(self, record):
            if len(records) >= 512:
                raise AssertionError('Owned fixture log budget exceeded')
            records.append(record)
    telemetry.configure()
    handler = Capture()
    telemetry.log.addHandler(handler)
    try:
        yield records
    finally:
        telemetry.log.removeHandler(handler)


def call(evidence, name, invoke, summarize, *, phase=None):
    if evidence is None:
        return invoke()
    with telemetry.bind(error_phase=phase, result_count=0):
        return evidence.call(name, invoke, summarize, failure=failure,
                             injection_point=evidence.selector)


def rule(code, phase, count, data):
    return {'code': code, 'phase': phase, 'min_count': count, 'max_count': count,
            'expected_data': data}


# Declared from deliberately injected fixture branches, never inferred from logs.
EXPECTED_ERRORS = {
    COLLECTION: [rule('COLLECTION_FAILED', 'collection', 2, {'result_count': 7}),
                 rule('lease_lost', 'ownership', 2, {'result_count': 0})],
    UNKNOWN: [rule('UPSTREAM_ERROR', 'submission', 1, {'result_count': 0}),
              rule('SUBMISSION_UNKNOWN', 'reconciliation', 2, {'result_count': 1})],
    CANCELLED: [rule('cancelled', 'cancellation', 1, {'result_count': 0})],
    EXPIRED: [rule('discovery_timeout', 'reference_research', 1, {'result_count': 0})],
}
for selector, rules in EXPECTED_ERRORS.items():
    for item in rules:
        item['injection_point'] = selector


def batch_evidence(*, jobs=1):
    """Keep a single selector claim across multiple independent SQL fixtures."""
    from functools import wraps
    def decorate(method):
        @wraps(method)
        def run(case):
            with DirectToolEvidence(case._testMethodName, {'execution_id': db.ident()}) as evidence:
                verified = {}
                original_jobs = set()
                @contextmanager
                def part(job):
                    case.assertNotIn(job['id'], original_jobs)
                    original_jobs.add(job['id'])
                    offset = len(evidence.calls)
                    class Segment:
                        selector = evidence.selector
                        call = evidence.call
                        @property
                        def calls(self):
                            return evidence.calls[offset:]
                        def assertion(self, name, verify):
                            results = verified.setdefault(name, {})
                            case.assertNotIn(job['id'], results)
                            results[job['id']] = verify()
                    with telemetry.bind(job_id=job['id'], conversation_id=job['conversation_id'],
                                        turn_id=job['turn_id']):
                        yield Segment()
                case.batch_job = part
                try:
                    method(case)
                    case.assertEqual(len(original_jobs), jobs)
                    for name in ('dedicated_tools_first', 'no_duplicate_side_effects', 'original_identity_preserved'):
                        def summary():
                            results = verified[name]
                            case.assertEqual(set(results), original_jobs)
                            return {k:sum(row[k] for row in results.values()) for k in next(iter(results.values()))}
                        evidence.assertion(name, summary)
                finally:
                    del case.batch_job
        return run
    return decorate

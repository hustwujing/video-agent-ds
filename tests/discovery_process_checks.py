"""Original identities and direct component receipts for isolated discovery cases."""
from functools import wraps

from scripts.real_machine_hooks import DirectToolEvidence
from shared import db
from v6_generation_process_evidence import failure


def measured(result):
    return {'result_category':'component_returned', 'result_count':int(result is not None)}


def tracked_sql(jobs, states, required):
    """Keep unittest's original assertions. Also compare original rows after them."""
    def decorate(method):
        @wraps(method)
        def run(case):
            original_job = case.job
            original_ids = set()
            requests = {}
            with DirectToolEvidence(method.__name__, {'execution_id':db.ident()}) as evidence:
                def observe(name, invoke, summarize=measured):
                    return evidence.call(name, invoke, summarize, failure=failure,
                                         injection_point=method.__name__)
                def enqueue(kind):
                    key = observe('media_queue.enqueue', lambda:original_job(kind))
                    case.assertNotIn(key, original_ids)
                    original_ids.add(key)
                    return key
                case.job = enqueue
                case.observe = observe
                case.requests_seen = requests
                for attribute in ('job', 'observe', 'requests_seen'):
                    case.addCleanup(delattr, case, attribute)
                method(case)

                def route():
                    operations = [item['name'] for item in evidence.calls]
                    case.assertEqual(operations.count('media_queue.enqueue'), jobs)
                    case.assertIn(required, operations)
                    return {'matched_count':operations.count(required), 'submit_count':jobs}

                def identity():
                    with db.tx() as cur:
                        cur.execute('SELECT id,conversation_id FROM media_jobs ORDER BY pk_id LIMIT 9')
                        parents = {row['id']:row['conversation_id'] for row in cur.fetchall()}
                        cur.execute('SELECT job_id,conversation_id,request_key,state '
                                    'FROM discovery_model_attempts ORDER BY id LIMIT 5')
                        attempts = cur.fetchall()
                    case.assertEqual(len(original_ids), jobs)
                    case.assertEqual(set(parents), original_ids)
                    for row in attempts:
                        case.assertEqual(parents[row['job_id']], row['conversation_id'])
                    case.assertEqual({row['request_key']:row['job_id'] for row in attempts}, requests)
                    case.assertCountEqual([row['state'] for row in attempts], states)
                    return {'matched_count':len(parents), 'result_count':len(attempts)}

                def unique():
                    with db.tx() as cur:
                        cur.execute('SELECT job_id FROM media_job_queue ORDER BY id LIMIT 9')
                        queued = [row['job_id'] for row in cur.fetchall()]
                    case.assertCountEqual(queued, original_ids)
                    case.assertEqual(len(requests), len(states))
                    return {'result_count':len(queued), 'submit_count':len(requests)}

                evidence.assertion('dedicated_tools_first', route)
                evidence.assertion('original_identity_preserved', identity)
                evidence.assertion('no_duplicate_side_effects', unique)
        return run
    return decorate


# Per-selector controlled failures. A tuple describes code, phase, exact count and measured result.
FAULTS = {
    'test_audit_bound_exceeded_is_not_reported_as_reconciled': [('scan_limit','counters',1,3)],
    'test_bounded_audit_ignores_retained_zero_counters_and_fences_drift': [('counter_mismatch','comparison',1,1)],
    'test_expired_lease_recovers_original_slot_and_rejects_old_writer': [('lease_lost','ownership',1,0)],
    'test_expiry_releases_model_slot_without_replay_or_late_parent_mutation': [
        ('discovery_model_unknown','reference_research',2,0)],
    'test_receipt_reuse_survives_lease_change': [('lease_lost','ownership',1,0)],
    'test_unknown_blocks_replay_and_changed_input_until_late_receipt': [
        ('discovery_model_unknown','reference_research',2,0)],
    'test_concurrent_jobs_obey_global_inflight_budget': [('discovery_model_busy','admission',1,1)],
    'test_completed_calls_still_consume_rate_and_archived_unknown_consumes_capacity': [
        ('discovery_model_rate_limit','admission',1,0), ('discovery_model_busy','admission',1,0)],
    'test_invoker_does_not_resend_completed_call_or_exceed_task_budget': [
        ('discovery_model_budget','reference_research',1,0)],
    'test_expired_job_and_oversize_index_fail_before_storage': [
        ('discovery_timeout','reference_research',1,0), ('index_too_large','input_validation',1,0)],
    'test_stalled_object_request_cannot_outlive_job_deadline': [('discovery_timeout','reference_research',1,0)],
    'test_cancel_kills_stalled_staging_process': [('cancelled','cancellation',1,0)],
}

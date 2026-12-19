"""Measure real executor calls and owned SQL receipts; transport remains injected."""
from contextlib import ExitStack, contextmanager
from functools import wraps
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, telemetry


@contextmanager
def observed_logs(case, *args, **kwargs):
    """Keep assertLogs assertions while forwarding the original records to capture."""
    with case.assertLogs(*args, **kwargs) as logged:
        yield logged
    for record in logged.records:
        telemetry.log.handle(record)


def generation_evidence(*, submissions, calls, states=None, drained=False):
    """Exact predeclared admissions, original receipts and executed tool route."""
    def decorate(method):
        @wraps(method)
        def run(case):
            from core import executor
            actual_fixture, actual_run = case.fixture, executor.run_generation
            with ExitStack() as stack:
                evidence = None
                job = None
                results = []
                def fixture(*args, **kwargs):
                    nonlocal evidence, job
                    case.assertIsNone(evidence, 'one owned job per process-evidence case')
                    value = actual_fixture(*args, **kwargs)
                    job = value[0]
                    evidence = stack.enter_context(DirectToolEvidence(case._testMethodName,
                        {'conversation_id':job['conversation_id'], 'turn_id':job['turn_id'], 'job_id':job['id']}))
                    return value
                case.fixture = fixture
                def execute(*args, **kwargs):
                    case.assertIsNotNone(evidence)
                    def summarize(result):
                        case.assertIsInstance(result.get('ok'), bool)
                        results.append(result)
                        with db.tx() as cur:
                            cur.execute('SELECT request_key,state FROM provider_attempts WHERE job_id=%s LIMIT 17', (job['id'],))
                            accepted = cur.fetchall()
                            cur.execute('SELECT cancel_requested FROM media_jobs WHERE id=%s',(job['id'],))
                            stopped=cur.fetchone()['cancel_requested'] is not None
                        category='generation_completed' if result['ok'] else 'generation_cancelled' if stopped else 'generation_pending'
                        if drained and len(results) == calls:
                            case.assertFalse(result['ok'])
                            case.assertFalse(stopped)
                            case.assertEqual([row['state'] for row in accepted], ['completed'])
                            case.assertEqual(sorted(row['status'] for row in result['design_results']), ['completed','halted'])
                            category='generation_original_collected'
                        elif not result['ok'] and not stopped:
                            case.assertTrue(any(row['state']=='accepted' for row in accepted),
                                            'incomplete execution has neither cancellation nor original accepted work')
                        return {'result_category':category, 'submit_count':len(accepted), 'result_count':len(results)}
                    return evidence.call('run_generation', lambda:actual_run(*args, **kwargs), summarize,
                                         injection_point=case._testMethodName)
                stack.enter_context(patch.object(executor, 'run_generation', execute))
                try:
                    method(case)
                    with db.tx() as cur:
                        cur.execute('SELECT item_id,task_id,state,request_key,media_kind FROM provider_attempts '
                                    'WHERE job_id=%s LIMIT 17', (job['id'],))
                        rows=cur.fetchall()
                    def route():
                        case.assertEqual([entry['name'] for entry in evidence.calls], ['run_generation']*calls)
                        case.assertEqual(len(results), calls)
                        return {'result_count':len(results), 'expected_count':calls}
                    evidence.assertion('dedicated_tools_first',route)
                    def no_duplicates():
                        case.assertEqual(len(rows),submissions)
                        case.assertEqual(len({row['request_key'] for row in rows}),submissions)
                        case.assertEqual(len({row['item_id'] for row in rows}),submissions)
                        if states is not None:case.assertEqual(sorted(row['state'] for row in rows),sorted(states))
                        return {'submit_count':len(rows),'expected_count':submissions}
                    evidence.assertion('no_duplicate_side_effects',no_duplicates)
                    def identities():
                        from shared import provider
                        case.assertTrue(rows)
                        for row in rows:
                            case.assertEqual(row['task_id'],'original-'+row['item_id'])
                            case.assertEqual(row['request_key'],provider.request_key(job['id'],row['media_kind'],row['item_id'],'primary'))
                        return {'matched_count':len(rows),'expected_count':submissions}
                    evidence.assertion('original_identity_preserved',identities)
                finally:
                    case.fixture=actual_fixture
        return run
    return decorate


def job_protocol_evidence(*, operation, rows):
    """Measure the owned job even when admission is correctly rejected entirely."""
    def decorate(method):
        @wraps(method)
        def run(case):
            actual_fixture=case.fixture
            with ExitStack() as stack:
                job=None
                def fixture(*args,**kwargs):
                    nonlocal job
                    case.assertIsNone(job)
                    result=actual_fixture(*args,**kwargs);job=result[0]
                    case.process_evidence=stack.enter_context(DirectToolEvidence(case._testMethodName,
                        {'conversation_id':job['conversation_id'],'turn_id':job['turn_id'],'job_id':job['id']}))
                    return result
                case.fixture=fixture
                try:
                    method(case)
                    evidence=case.process_evidence
                    with db.tx() as cur:
                        cur.execute('SELECT item_id,task_id,request_key FROM provider_attempts WHERE job_id=%s LIMIT 3',(job['id'],))
                        accepted=cur.fetchall()
                        cur.execute('SELECT id,conversation_id,turn_id FROM media_jobs WHERE id=%s',(job['id'],));original=cur.fetchone()
                    def route():
                        case.assertEqual([call['name'] for call in evidence.calls],[operation])
                        return {'result_count':len(evidence.calls),'expected_count':1}
                    evidence.assertion('dedicated_tools_first',route)
                    def duplicates():
                        case.assertEqual(len(accepted),rows)
                        case.assertEqual(len({row['request_key'] for row in accepted}),rows)
                        return {'resource_count':len(accepted),'expected_count':rows}
                    evidence.assertion('no_duplicate_side_effects',duplicates)
                    def identities():
                        case.assertEqual(original,{key:job[key] for key in ('id','conversation_id','turn_id')})
                        for row in accepted:case.assertEqual(row['task_id'],'original-'+row['item_id'])
                        return {'matched_count':len(accepted)+1,'expected_count':rows+1}
                    evidence.assertion('original_identity_preserved',identities)
                finally:case.fixture=actual_fixture
        return run
    return decorate

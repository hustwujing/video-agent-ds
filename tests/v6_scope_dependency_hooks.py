"""Owned SQL/executor evidence; no Agent or real provider is exercised.

Each wrapper observes the existing test calls, then checks original SQL keys and
measured submissions. It never converts a final business assertion into a claim
about unexecuted cloud services.
"""
from contextlib import ExitStack
from functools import wraps
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, generation_scope, media, provider, telemetry


POLICY = {
    'schema_version': 1, 'log_phases': ['execution'], 'expected_errors': [],
    'agent_required': False, 'required_reviews': ['process_logs', 'tool_routing'],
    'missing_evidence': 'needs_review',
}
EXPECTED_ERRORS = {
    'test_per_target_invalidation_preserves_original_approval_history': [
        {'code': 'approval_scope_fixture_rejected', 'phase': 'approval',
         'injection_point': 'stale_scope_approval', 'min_count': 2, 'max_count': 2,
         'expected_data_by_event': {'http.server.end': {'status': 409}}}],
    'test_failed_parent_keeps_successful_sibling_and_blocks_child': [
        {'code': 'CONTENT_POLICY', 'phase': 'image_execution',
         'injection_point': 'test_failed_parent_keeps_successful_sibling_and_blocks_child',
         'min_count': 1, 'max_count': 1, 'expected_data_by_event': {
             'provider.submit.end': {'expected_count': 3}}}],
    'test_unknown_parent_keeps_original_ledger_and_blocks_child': [
        {'code': code, 'phase': 'image_execution',
         'injection_point': 'test_unknown_parent_keeps_original_ledger_and_blocks_child',
         'min_count': 1, 'max_count': 1, 'expected_data_by_event': {event: {'expected_count': 3}}}
        for code, event in [('PROVIDER_CALL_FAILED', 'provider.submit.end'),
                            ('WORKER_EXCEPTION', 'generation.image_worker_failed')]],
}


def dependency_evidence(*, attempts, executions, parent_state, repair=False, resume=False):
    def decorate(method):
        @wraps(method)
        def run(case):
            from core import executor
            original_fixture, original_run = case.fixture, executor.run_generation
            with ExitStack() as stack:
                evidence = job = None
                outputs = []

                def fixture(*args, **kwargs):
                    nonlocal evidence, job
                    case.assertIsNone(job)
                    value = original_fixture(*args, **kwargs)
                    job = value[0]
                    evidence = stack.enter_context(DirectToolEvidence(case._testMethodName, {
                        'conversation_id': job['conversation_id'], 'turn_id': job['turn_id'],
                        'job_id': job['id']}))
                    return value

                def execute(*args, **kwargs):
                    def summarize(result):
                        outputs.append(result)
                        case.assertIsInstance(result['ok'], bool)
                        values = result.get('design_results', [])
                        return {'result_category': 'image_batch_completed' if result['ok'] else 'image_batch_blocked',
                                'result_count': len(values), 'failed_attempt': sum(r.get('status') == 'failed' for r in values)}
                    # This is the real fixture execution boundary, not a rewrite
                    # of a runtime record. Existing event-specific fields win.
                    with telemetry.bind(phase='image_execution', expected_count=len(args[2]),
                                        reason='owned_dependency_fixture'):
                        return evidence.call('run_generation', lambda: original_run(*args, **kwargs), summarize,
                                             injection_point=case._testMethodName)

                case.fixture = fixture
                if resume:
                    claim, pause = media.claim, media.pause

                    def reclaim(*args, **kwargs):
                        return evidence.call('media.claim', lambda: claim(*args, **kwargs),
                            lambda value: {'result_category':'original_claimed','matched_count':int(value['id']==job['id'])})

                    def defer(*args, **kwargs):
                        return evidence.call('media.pause', lambda: pause(*args, **kwargs),
                            lambda _: {'result_category':'await_provider','result_count':1})

                    stack.enter_context(patch.object(media, 'claim', reclaim))
                    stack.enter_context(patch.object(media, 'pause', defer))
                stack.enter_context(patch.object(executor, 'run_generation', execute))
                try:
                    method(case)
                    measured = case.dependency_process_facts
                    with db.tx() as cur:
                        cur.execute('SELECT item_id,state,task_id,request_key,media_kind FROM provider_attempts '
                                    'WHERE job_id=%s LIMIT 4', (job['id'],))
                        rows = cur.fetchall()
                        cur.execute('SELECT id,conversation_id,turn_id,lease FROM media_jobs WHERE id=%s', (job['id'],))
                        original = cur.fetchone()

                    def routing():
                        expected = (['media.claim','run_generation','media.pause'] * 2 +
                                    ['media.claim','run_generation','run_generation'] if resume else
                                    ['run_generation'] * executions)
                        case.assertEqual([c['name'] for c in evidence.calls], expected)
                        case.assertEqual(len(outputs), executions)
                        case.assertEqual(measured['child_status'], 'completed' if parent_state == 'completed' else 'pending')
                        if parent_state != 'completed':
                            case.assertNotIn('child', measured['submissions'])
                        return {'result_count': len(outputs), 'expected_count': executions}
                    evidence.assertion('dedicated_tools_first', routing)

                    def duplicates():
                        case.assertEqual(sum(measured['submissions'].values()), attempts)
                        case.assertTrue(all(n == 1 for n in measured['submissions'].values()))
                        case.assertEqual(len(rows), attempts)
                        case.assertEqual(len({row['request_key'] for row in rows}), attempts)
                        case.assertEqual({r['item_id'] for r in rows}, set(measured['submissions']))
                        if attempts:
                            case.assertEqual(next(r['state'] for r in rows if r['item_id'] == 'parent'), parent_state)
                        else:
                            case.assertEqual(outputs[0]['error']['code'], 'DESIGN_DEPENDENCY_NOT_READY')
                            case.assertFalse(rows)
                        return {'submit_count': sum(measured['submissions'].values()), 'resource_count': len(rows),
                                'expected_count': attempts}
                    evidence.assertion('no_duplicate_side_effects', duplicates)

                    def identities():
                        case.assertEqual(original, {k: job[k] for k in ('id', 'conversation_id', 'turn_id', 'lease')})
                        for row in rows:
                            case.assertEqual(row['request_key'], provider.request_key(job['id'], 'image', row['item_id'], 'primary'))
                            if row['state'] == 'completed':
                                case.assertEqual(row['task_id'], row['item_id'])
                        if parent_state == 'completed':
                            case.assertEqual(measured['parent_take_ids'], ['old-parent', 'parent'] if repair else ['parent'])
                        else:
                            case.assertFalse(measured['parent_take_ids'])
                        case.assertEqual(measured['sibling_take_ids'], ['sibling'] if attempts else [])
                        return {'matched_count': len(rows) + 1, 'expected_count': attempts + 1}
                    evidence.assertion('original_identity_preserved', identities)
                finally:
                    case.fixture = original_fixture
        return run
    return decorate


def scope_evidence(*, concurrent=False):
    """Instrument existing SQL publication/HTTP approval/concurrent submission."""
    def decorate(method):
        @wraps(method)
        def run(case):
            from fastapi.testclient import TestClient
            original_context = case.approval_context if concurrent else case.context
            original_sync, original_submit, original_post = generation_scope.sync, media.submit, TestClient.post
            with ExitStack() as stack:
                evidence = None
                cid = None
                actor = None
                inputs, responses, submitted = [], [], []

                def context(*args, **kwargs):
                    nonlocal evidence, cid, actor
                    result = original_context(*args, **kwargs)
                    if concurrent:
                        actor, params = result
                        cid = actor[0]
                        ids = {'conversation_id': cid, 'turn_id': actor[2], 'run_id': 'scope_run'}
                    else:
                        cid = result
                        ids = {'conversation_id': cid, 'run_id': 'scope_run'}
                    evidence = stack.enter_context(DirectToolEvidence(case._testMethodName, ids))
                    return result

                def sync(cur, actual_cid, prepared, *args, **kwargs):
                    if evidence is None:
                        return original_sync(cur, actual_cid, prepared, *args, **kwargs)
                    case.assertEqual(actual_cid, cid)
                    def invoke():
                        result = original_sync(cur, actual_cid, prepared, *args, **kwargs)
                        inputs.append(prepared)
                        return result
                    return evidence.call('generation_scope_sync', invoke,
                                         lambda _: {'result_category': 'scope_published', 'result_count': len(inputs)})

                def submit(*args, **kwargs):
                    def summarize(result):
                        submitted.append(result)
                        return {'result_category': 'media_job_accepted', 'result_count': 1}
                    return evidence.call('media_submit', lambda: original_submit(*args, **kwargs), summarize)

                def post(client, url, *args, **kwargs):
                    def summarize(response):
                        responses.append(response)
                        return {'result_category': 'approval_accepted' if response.status_code == 200 else 'approval_rejected',
                                'result_count': 1, 'failed_attempt': int(response.status_code != 200)}
                    def invoke():
                        # Only the two deliberately invalidated/stale cards have
                        # a fixture classification; normal/extra requests do not.
                        if len(responses) in (2, 3):
                            with telemetry.bind(error_code='approval_scope_fixture_rejected', error_phase='approval',
                                                reason='owned_stale_scope_card', injection_point='stale_scope_approval'):
                                return original_post(client, url, *args, **kwargs)
                        return original_post(client, url, *args, **kwargs)
                    return evidence.call('approval_http_post', invoke, summarize,
                                         injection_point='stale_scope_approval')

                target = 'approval_context' if concurrent else 'context'
                setattr(case, target, context)
                stack.enter_context(patch.object(generation_scope, 'sync', sync))
                stack.enter_context(patch.object(media, 'submit', submit))
                stack.enter_context(patch.object(TestClient, 'post', post))
                try:
                    method(case)
                    with db.tx() as cur:
                        cur.execute('SELECT id,status,scope,consumed_job_id,is_deleted FROM approvals '
                                    'WHERE conversation_id=%s ORDER BY pk_id LIMIT 3', (cid,))
                        approvals = cur.fetchall()
                        cur.execute("SELECT id,conversation_id,turn_id,payload FROM media_jobs WHERE conversation_id=%s LIMIT 4", (cid,))
                        jobs = cur.fetchall()
                        cur.execute("SELECT id FROM turns WHERE conversation_id=%s AND source='approval' ORDER BY sequence_id LIMIT 3", (cid,))
                        turns = cur.fetchall()
                        cur.execute('SELECT request_key FROM provider_attempts WHERE conversation_id=%s LIMIT 1', (cid,))
                        provider_rows = cur.fetchall()

                    def routing():
                        expected = ['media_submit'] * 2 if concurrent else ['generation_scope_sync'] * 2 + [
                            'approval_http_post'] * 2 + ['generation_scope_sync'] + ['approval_http_post'] * 2
                        case.assertEqual([c['name'] for c in evidence.calls], expected)
                        if not concurrent:
                            case.assertEqual([r.status_code for r in responses], [200, 200, 409, 409])
                        return {'result_count': len(evidence.calls), 'expected_count': len(expected)}
                    evidence.assertion('dedicated_tools_first', routing)

                    def duplicates():
                        case.assertEqual(len(approvals), 1)
                        case.assertEqual(len(provider_rows), 0)
                        if concurrent:
                            case.assertEqual(len(jobs), 2)
                            case.assertEqual(len(submitted), 2)
                            case.assertEqual(submitted[0], submitted[1])
                            actual = [row for row in jobs if row['id'] == submitted[0]['job_id']]
                            case.assertEqual(len(actual), 1)
                            case.assertEqual(approvals[0]['consumed_job_id'], actual[0]['id'])
                            case.assertEqual(approvals[0]['status'], 'consumed')
                            return {'submit_count': len(submitted), 'resource_count': len(actual), 'expected_count': 1}
                        case.assertEqual(len(turns), 1)
                        case.assertEqual(len(jobs), 1)  # Original setup job only; HTTP confirmation never generates.
                        return {'submit_count': len(responses), 'resource_count': len(turns), 'expected_count': 1}
                    evidence.assertion('no_duplicate_side_effects', duplicates)

                    def identities():
                        frozen = generation_scope.freeze(generation_scope.prepare(case.state(), {}), 'image', 'design',
                                                         ['image_a'] if concurrent else ['image_b'])
                        case.assertEqual(db.decode(approvals[0]['scope']), frozen)
                        case.assertEqual(approvals[0]['is_deleted'], 0)
                        case.assertTrue(all(row['conversation_id'] == cid for row in jobs))
                        if concurrent:
                            actual = next(row for row in jobs if row['id'] == submitted[0]['job_id'])
                            case.assertEqual(actual['turn_id'], actor[2])
                        else:
                            case.assertEqual(approvals[0]['status'], 'pending')  # Deliberately injected stale card was rejected.
                            case.assertIsNone(approvals[0]['consumed_job_id'])
                        return {'matched_count': len(jobs) + len(approvals), 'expected_count': len(jobs) + 1}
                    evidence.assertion('original_identity_preserved', identities)
                finally:
                    setattr(case, target, original_context)
        return run
    return decorate


def admission_evidence(*expected, jobs):
    """Cross-check approval identity, actual calls, and SQL effects per conversation."""
    def decorate(method):
        @wraps(method)
        def run(case):
            from shared import admission
            from provider_outcome_evidence import validation_error
            with ExitStack() as stack:
                e = stack.enter_context(DirectToolEvidence(case._testMethodName, {'execution_id': db.ident()}))
                contexts, accepted, polls = {}, {}, []
                original = case.approval_context

                def fixture(*args, **kwargs):
                    actor, params = original(*args, **kwargs)
                    case.assertNotIn(actor[0], contexts)
                    contexts[actor[0]] = actor, params['approval_id']
                    return actor, params

                def classify(error):
                    if isinstance(error, admission.Overloaded):
                        case.assertEqual(error.status, 503)
                        return {'error_phase':'admission', 'error_code':'queue_full', 'reason':'owned_image_queue_full',
                                'side_effect_state':'none', 'data':{'result_count':0}}
                    return validation_error(error)

                def watch(module, name):
                    actual = getattr(module, name)
                    def observe(*args, **kwargs):
                        def invoke():
                            if name == 'submit':
                                actor, aid = contexts[args[0]]
                                case.assertEqual(args[:5], (actor[0], actor[3], actor[2], 'run_generation', 'scope_run'))
                                case.assertEqual(args[5]['approval_id'], aid)
                                if (e.selector == 'test_full_image_queue_rolls_back_consumption_then_accepts_after_release'
                                        and len(e.calls) == 1):
                                    with telemetry.bind(error_code='queue_full', error_phase='admission'):
                                        result = actual(*args, **kwargs)
                                else:
                                    result = actual(*args, **kwargs)
                                case.assertNotIn(aid, accepted)
                                accepted[aid] = result['job_id']
                                return result
                            if name == 'stage_execution':
                                job = args[0]
                                case.assertIn(job['id'], accepted.values())
                            if name == 'submit_and_wait':
                                def query(argv):
                                    polls.append(argv)
                                    return args[3](argv)
                                return actual(*args[:3], query, **kwargs)
                            return actual(*args, **kwargs)
                        return e.call(name, invoke, lambda result: {'result_category': name + '_returned',
                                      'result_count': int(result is not None)},
                                      failure=classify, injection_point=e.selector)
                    stack.enter_context(patch.object(module, name, observe))

                stack.enter_context(patch.object(case, 'approval_context', fixture))
                watch(media, 'submit')
                watch(generation_scope, 'stage_execution')
                watch(provider, 'submit_and_wait')
                method(case)
                persisted, attempts = {}, []
                with db.tx() as cur:
                    for cid, (actor, aid) in contexts.items():
                        cur.execute('SELECT status,consumed_job_id FROM approvals WHERE id=%s AND conversation_id=%s',
                                    (aid, cid))
                        row = cur.fetchone()
                        cur.execute("SELECT id,turn_id FROM media_jobs WHERE conversation_id=%s "
                                    "AND kind='run_generation' AND run_id='scope_run' LIMIT 2", (cid,))
                        rows = list(cur.fetchall())
                        if row['status'] == 'consumed':
                            case.assertEqual(rows, [{'id': row['consumed_job_id'], 'turn_id': actor[2]}])
                            persisted[aid] = row['consumed_job_id']
                        else:
                            case.assertEqual(row, {'status': 'approved', 'consumed_job_id': None})
                            case.assertFalse(rows)
                        cur.execute('SELECT job_id,request_key,task_id,state FROM provider_attempts '
                                    'WHERE conversation_id=%s LIMIT 2', (cid,))
                        attempts.extend(cur.fetchall())

                def routing():
                    case.assertEqual(tuple(c['name'] for c in e.calls), expected)
                    return {'result_count': len(e.calls), 'expected_count': len(expected)}
                e.assertion('dedicated_tools_first', routing)

                def duplicates():
                    case.assertEqual(len(persisted), jobs)
                    case.assertEqual(len(set(accepted.values())), jobs)
                    case.assertEqual(len(attempts), int('submit_and_wait' in expected))
                    return {'submit_count': len(accepted), 'resource_count': len(attempts)}
                e.assertion('no_duplicate_side_effects', duplicates)

                def identities():
                    case.assertEqual(persisted, accepted)
                    case.assertEqual(len(contexts), max(1, jobs))
                    if attempts:
                        jid = next(iter(accepted.values()))
                        case.assertEqual(attempts, [{'job_id': jid, 'task_id': 'original-paid-task',
                            'request_key': provider.request_key(jid, 'image', 'image_a', 'primary'), 'state': 'accepted'}])
                        case.assertEqual([cmd[-3:] for cmd in polls], [['task', 'get', attempts[0]['task_id']]])
                    else:
                        case.assertFalse(polls)
                    return {'matched_count': len(persisted), 'expected_count': jobs}
                e.assertion('original_identity_preserved', identities)
        return run
    return decorate


def release_evidence(method):
    @wraps(method)
    def run(case):
        from shared import materials
        release = materials.release_approvals
        observed = []
        with DirectToolEvidence(case._testMethodName, {'execution_id': db.ident()}) as e:
            def watch(cur, cid, ids):
                def invoke():
                    result = release(cur, cid, ids)
                    cur.execute("SELECT task_id,conversation_id,active FROM material_task_refs "
                                "WHERE ref_type='approval' AND task_id IN (%s,%s,%s) ORDER BY task_id LIMIT 4", tuple(ids))
                    observed.append((cid, tuple(ids), list(cur.fetchall())))
                    return result
                return e.call('release_approvals', invoke, lambda _: {'result_category':'scoped_release',
                    'resource_count':len(observed[-1][2])})
            with patch.object(materials, 'release_approvals', watch):
                method(case)

            def routing():
                case.assertEqual([c['name'] for c in e.calls], ['release_approvals'] * 3)
                return {'result_count': len(observed), 'expected_count': 3}
            e.assertion('dedicated_tools_first', routing)

            def duplicates():
                case.assertEqual(observed[0], observed[1])
                case.assertEqual(observed[1], observed[2])
                case.assertEqual(len(observed[2][2]), 3)
                return {'resource_count': len(observed[2][2]), 'expected_count': 3}
            e.assertion('no_duplicate_side_effects', duplicates)

            def identities():
                cid, ids, rows = observed[-1]
                case.assertEqual({r['task_id'] for r in rows}, set(ids))
                case.assertEqual({r['task_id'] for r in rows if r['conversation_id'] == cid}, set(ids[:2]))
                case.assertEqual([r['task_id'] for r in rows if r['active']], [ids[2]])
                return {'matched_count': len(rows), 'expected_count': len(ids)}
            e.assertion('original_identity_preserved', identities)
    return run

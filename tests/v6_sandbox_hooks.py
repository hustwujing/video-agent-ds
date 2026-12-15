"""Observe actual SQL journal commits, including every inner host tool event."""
from contextlib import ExitStack
from functools import wraps
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, sandbox_agents
from shared.errors import from_exception


def sandbox_sql_evidence(*, calls, cursors):
    def decorate(method):
        @wraps(method)
        def run(case):
            original_owned, original_commit = case.owned, sandbox_agents.commit_events
            jobs = {}; executions = {}; observed = []
            with ExitStack() as stack:
                evidence = None
                def owned(*args, **kwargs):
                    nonlocal evidence
                    job, execution = original_owned(*args, **kwargs)
                    jobs[job['id']] = dict(job); executions[job['id']] = execution
                    if evidence is None:
                        evidence = stack.enter_context(DirectToolEvidence(case._testMethodName,
                            {'conversation_id':job['conversation_id'], 'turn_id':job['turn_id']}))
                    return job, execution
                case.owned = owned
                def commit(job, events):
                    # SQL fixture identity, not a deliberately spoofed caller turn.
                    original = jobs[job['id']]
                    observed.append((job['id'], len(events)))
                    case.assertEqual(evidence.identities,
                        {'conversation_id':original['conversation_id'], 'turn_id':original['turn_id']})
                    def failure(error):
                        detail = from_exception(error)
                        return {'error_code':'lease_lost' if isinstance(error, db.LeaseLost) else detail.code,
                                'error_phase':'ownership' if isinstance(error, db.LeaseLost) else detail.phase,
                                'side_effect_state':'none',
                                'reason':'original_lease_rejected' if isinstance(error, db.LeaseLost) else detail.message,
                                'data':{'result_count':0}}
                    return evidence.call('sandbox_agents.commit_events', lambda:original_commit(job, events),
                        lambda result:{'result_category':'journal_batch_returned',
                                       'result_count':len(case.logs), 'expected_count':len(events)},
                        failure=failure, injection_point=case._testMethodName)
                stack.enter_context(patch.object(sandbox_agents, 'commit_events', commit))
                try:
                    method(case)
                    with db.tx() as cur:
                        cur.execute('SELECT id,conversation_id,turn_id FROM media_jobs WHERE id IN %s LIMIT 3', (tuple(jobs),))
                        authorities = {row['id']:row for row in cur.fetchall()}
                        cur.execute('SELECT job_id,execution_id,event_cursor FROM sandbox_agent_jobs WHERE job_id IN %s LIMIT 3', (tuple(jobs),))
                        states = {row['job_id']:row for row in cur.fetchall()}
                    def route():
                        case.assertEqual(len(observed), calls)
                        case.assertEqual([row['name'] for row in evidence.calls], ['sandbox_agents.commit_events'] * calls)
                        return {'result_count':len(observed), 'expected_count':calls}
                    evidence.assertion('dedicated_tools_first', route)
                    def duplicates():
                        actual = [states[job]['event_cursor'] for job in jobs]
                        case.assertEqual(actual, list(cursors))
                        projected = {(row['execution_id'], row['sequence']) for row in case.logs}
                        case.assertEqual(len(projected), len(case.logs))
                        case.assertEqual(len(case.logs), sum(cursors))
                        return {'result_count':len(projected), 'expected_count':sum(cursors)}
                    evidence.assertion('no_duplicate_side_effects', duplicates)
                    def identities():
                        case.assertEqual(set(authorities), set(jobs))
                        for identifier, job in jobs.items():
                            case.assertEqual(authorities[identifier], {key:job[key] for key in ('id','conversation_id','turn_id')})
                            case.assertEqual(states[identifier]['execution_id'], executions[identifier])
                        for row in case.logs:
                            original = jobs[row['job_id']]
                            case.assertEqual(row['conversation_id'], original['conversation_id'])
                            case.assertEqual(row['turn_id'], original['turn_id'])
                            case.assertEqual(row['execution_id'], executions[row['job_id']])
                        return {'matched_count':len(jobs)+len(case.logs), 'expected_count':len(jobs)+sum(cursors)}
                    evidence.assertion('original_identity_preserved', identities)
                    # The outer collector must review real inner calls too. Do not
                    # hide host logs or synthesize observations from final success.
                    inner = {}
                    for row in evidence.collector.observations:
                        if (row['event'] in {'tool.start','tool.end'} and
                                row['identities'].get('execution_id') in executions.values()):
                            inner.setdefault(row['identities']['call_id'], []).append(row)
                    for identity, rows in inner.items():
                        starts = [row for row in rows if row['event'] == 'tool.start']
                        ends = [row for row in rows if row['event'] == 'tool.end']
                        case.assertEqual(len(starts), 1); case.assertEqual(len(ends), 1)
                        end = ends[0]
                        case.assertEqual(end.get('result_category'), 'sandbox_tool_result')
                        case.assertEqual(end['outcome'], 'completed')
                        case.assertEqual(starts[0]['identities'], end['identities'])
                        evidence.calls.append({'id':identity, 'name':end['operation'], 'outcome':end['outcome'],
                            'observation_ref':end['sha256'], 'observation_refs':[row['sha256'] for row in rows],
                            **end['identities']})
                finally:
                    case.owned = original_owned
        return run
    return decorate

"""Observe real storyboard lifecycle entry points and bounded original SQL rows."""
from contextlib import ExitStack
from functools import wraps
from threading import local
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, storyboards
from shared.errors import from_exception


OPERATIONS=('prepare','reserve','started','receipt','response_receipt','recover_result','publish','fail')


def lifecycle_evidence(*, tasks=1, operations=1):
    def decorate(method):
        @wraps(method)
        def run(case):
            actual_scope=case.scope
            scopes=[]
            context=local()
            with ExitStack() as stack:
                evidence=None
                def scope():
                    nonlocal evidence
                    value=actual_scope();scopes.append(value)
                    if evidence is None:
                        evidence=stack.enter_context(DirectToolEvidence(case._testMethodName,
                            {'conversation_id':value[0],'turn_id':value[2]}))
                    return value
                case.scope=scope
                def wrap(name, actual):
                    def execute(*args, **kwargs):
                        # Nested domain calls belong to the same top-level invocation.
                        if getattr(context,'inside',False):return actual(*args,**kwargs)
                        context.inside=True
                        def summary(value):
                            if isinstance(value,dict):
                                row=value.get('prior') or value.get('task') or value
                                category='storyboard_'+str(row.get('state') or row.get('status') or 'prepared').replace('-','_')
                            else:category='storyboard_transition_recorded'
                            return {'result_category':category,'result_count':int(value is not None)}
                        def failure(error):
                            detail=from_exception(error)
                            if isinstance(error,db.LeaseLost):
                                code,phase,side,reason='lease_lost','fencing','none','original_lease_rejected'
                            else:code,phase,side,reason=detail.code,detail.phase,detail.side_effect_state,detail.message
                            with db.tx() as cur:
                                cur.execute('SELECT id FROM storyboard_operations WHERE conversation_id IN %s LIMIT 17',
                                            (tuple(value[0] for value in scopes),))
                                original=cur.fetchall()
                            return {'error_code':code,'error_phase':phase,'side_effect_state':side,'reason':reason,
                                    'data':{'resource_count':len(original)}}
                        try:return evidence.call('storyboards.'+name,lambda:actual(*args,**kwargs),summary,
                                                  failure=failure,injection_point=case._testMethodName)
                        finally:context.inside=False
                    return execute
                for name in OPERATIONS:stack.enter_context(patch.object(storyboards,name,wrap(name,getattr(storyboards,name))))
                try:
                    method(case)
                    cids=tuple(value[0] for value in scopes)
                    with db.tx() as cur:
                        cur.execute('SELECT task_id,conversation_id,revision,request_count FROM storyboard_tasks '
                                    'WHERE conversation_id IN %s LIMIT 17',(cids,)); task_rows=cur.fetchall()
                        cur.execute('SELECT task_id,conversation_id,input_id,revision FROM storyboard_operations '
                                    'WHERE conversation_id IN %s LIMIT 17',(cids,)); rows=cur.fetchall()
                    def route():
                        names={entry['name'] for entry in evidence.calls}
                        case.assertTrue(names)
                        case.assertLessEqual(names,{'storyboards.'+name for name in OPERATIONS})
                        case.assertIn('storyboards.prepare',names)
                        return {'result_count':len(evidence.calls)}
                    evidence.assertion('dedicated_tools_first',route)
                    def duplicates():
                        case.assertEqual(len(task_rows),tasks)
                        case.assertEqual(len(rows),operations)
                        case.assertEqual(sum(row['request_count'] for row in task_rows),operations)
                        case.assertEqual(len({(row['task_id'],row['revision']) for row in rows}),operations)
                        return {'resource_count':len(task_rows),'submit_count':len(rows),'expected_count':operations}
                    evidence.assertion('no_duplicate_side_effects',duplicates)
                    def identities():
                        owners={(value[0],value[2]) for value in scopes}
                        task_ids={row['task_id'] for row in task_rows}
                        case.assertEqual({row['task_id'] for row in rows},task_ids)
                        for row in rows:
                            case.assertIn((row['conversation_id'],row['input_id']),owners)
                            task=next(task for task in task_rows if task['task_id']==row['task_id'])
                            case.assertEqual(row['conversation_id'],task['conversation_id'])
                            case.assertLessEqual(row['revision'],task['revision'])
                        return {'matched_count':len(rows),'expected_count':operations}
                    evidence.assertion('original_identity_preserved',identities)
                finally:case.scope=actual_scope
        return run
    return decorate

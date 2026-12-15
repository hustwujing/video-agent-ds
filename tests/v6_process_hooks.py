"""Measured V6 test instrumentation; no runtime substitutions or verdict synthesis."""
from functools import wraps
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db
from shared.errors import Cancelled, OperationError, safe_reason
from shared.objects import ObjectStore, digest


def storyboard_success(*, operations, requests, injection_point=None, task_count=1, operation_states=None, model_states=None):
    """Instrument an actual successful tool scenario, retaining its own assertions.

    The caller declares the exact expected direct-tool route and model admission
    count before execution. Model transport may be explicitly injected by the
    suite; this hook never claims a real model or cloud provider was exercised.
    """
    def decorate(method):
        @wraps(method)
        def run(case):
            actual_tool = case.tool
            returns = []
            with DirectToolEvidence(case._testMethodName,
                    {'conversation_id':case.cid,'turn_id':case.tid}) as evidence:
                class Tool:
                    def __init__(self, wrapped):self.wrapped=wrapped
                    def __getattr__(self, key):return getattr(self.wrapped,key)
                    def call(self, name, args):
                        def summarize(result):
                            case.assertIsInstance(result,dict)
                            if name=='director_storyboard_a2a':
                                case.assertIn(result['a2a_state'],('completed','input-required','failed','unknown'))
                                returns.append((result['task_id'],result['revision']))
                                summary={'result_category':'storyboard_'+result['a2a_state'].replace('-','_'),'result_count':1,
                                         'result_revision':result['revision']}
                                if result.get('error_code'):
                                    failure=result['error']
                                    summary['failure']={'error_code':failure['code'],'error_phase':failure['phase'],
                                        'side_effect_state':failure['side_effect_state'],'reason':failure['message']}
                                    summary['model_completed']=failure['side_effect_state']=='completed'
                                return summary
                            return {'result_category':'compiled_plan','result_count':len(result)}
                        def failure(error):
                            with db.tx() as cur:
                                cur.execute('SELECT task_id,revision,failure FROM storyboard_operations WHERE input_id=%s ORDER BY id DESC LIMIT 1',(case.tid,))
                                original=cur.fetchone()
                            if original:returns.append((original['task_id'],original['revision']))
                            if isinstance(error,Cancelled) and original:
                                detail=db.decode(original['failure'])
                                code,phase,side,reason=detail['code'],detail['phase'],detail['side_effect_state'],detail['message']
                            elif isinstance(error,OperationError):
                                code,phase,side = error.failure.code,error.failure.phase,error.failure.side_effect_state
                                reason=error.failure.message
                            elif isinstance(error,ValueError):
                                code,phase,side,reason='invalid_input','input_validation','none',str(error)
                            else:
                                code,phase,side,reason='case_unexpected_exception','execution','unknown',type(error).__name__
                            with db.tx() as cur:
                                cur.execute('SELECT request_id FROM director_model_requests WHERE input_id=%s LIMIT 17',(case.tid,))
                                count=len(cur.fetchall())
                            return {'error_code':code,'error_phase':phase,'side_effect_state':side,'reason':safe_reason(reason),
                                    'data':{'model_completed':side=='completed','submit_count':count,
                                            'failed_attempt':self.wrapped.tool_correction_failures.get(name,0)}}
                        return evidence.call(name,lambda:self.wrapped.call(name,args),summarize,
                                             failure=failure,injection_point=injection_point)
                case.tool=lambda *args,**kwargs:Tool(actual_tool(*args,**kwargs))
                try:
                    method(case)
                    with db.tx() as cur:
                        cur.execute('SELECT task_id,revision,request_count,conversation_id FROM storyboard_tasks '
                                    'WHERE conversation_id=%s LIMIT 3',(case.cid,))
                        tasks=cur.fetchall()
                        cur.execute('SELECT task_id,revision,model_request_id,state,input_ref,response_ref,result_ref FROM storyboard_operations '
                                    'WHERE input_id=%s LIMIT 17',(case.tid,))
                        rows=cur.fetchall()
                        cur.execute('SELECT request_id,state FROM director_model_requests WHERE input_id=%s LIMIT 17',(case.tid,))
                        models=cur.fetchall()
                    def route():
                        observed=[call['name'] for call in evidence.calls]
                        case.assertEqual(observed,list(operations))
                        return {'result_count':len(observed),'expected_count':len(operations)}
                    evidence.assertion('dedicated_tools_first',route)
                    def no_duplicate():
                        case.assertEqual(len(tasks),task_count)
                        case.assertEqual(len(rows),requests)
                        case.assertEqual(len(models),requests)
                        case.assertEqual(sum(task['request_count'] for task in tasks),requests)
                        case.assertEqual(sorted(row['state'] for row in models),sorted(model_states or ['completed']*requests))
                        case.assertEqual(len({row['request_id'] for row in models}),requests)
                        return {'submit_count':len(models),'expected_count':requests,'resource_count':len(tasks)}
                    evidence.assertion('no_duplicate_side_effects',no_duplicate)
                    def identities():
                        case.assertTrue(returns)
                        case.assertTrue(all(task['conversation_id']==case.cid for task in tasks))
                        case.assertEqual({row['task_id'] for row in rows},{task['task_id'] for task in tasks})
                        case.assertEqual({row['model_request_id'] for row in rows},{row['request_id'] for row in models})
                        case.assertTrue(set(returns)<= {(row['task_id'],row['revision']) for row in rows})
                        case.assertEqual(sorted(row['state'] for row in rows),sorted(operation_states or ['completed']*requests))
                        for row in rows:
                            ref=db.decode(row['result_ref'] or row['response_ref'] or row['input_ref'])
                            case.assertIsNotNone(ref)
                            actual=digest(case.store.local/ObjectStore.key(ref))
                            case.assertEqual(actual['sha256'],ref['sha256'])
                            case.assertEqual(actual['size'],ref['size'])
                        return {'matched_count':len(rows),'result_revision':tasks[0]['revision']}
                    evidence.assertion('original_identity_preserved',identities)
                finally:
                    case.tool=actual_tool
        return run
    return decorate

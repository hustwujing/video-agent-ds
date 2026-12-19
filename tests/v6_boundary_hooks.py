"""Real local media/storage boundary evidence; explicitly no cloud model claim."""
from contextlib import ExitStack
from functools import wraps
from hashlib import sha256
from threading import local
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from shared.errors import OperationError, from_exception
from v6_generation_hooks import observed_logs


def storage_evidence(*, actions):
    def decorate(method):
        @wraps(method)
        def run(case):
            transfer,server=case.transfer,case.slow_server
            requests=[]; observed=[];references=[]
            with DirectToolEvidence(case._testMethodName,{'execution_id':case.root.name}) as evidence:
                def slow_server():
                    result=server();requests.append(result[2]);return result
                def call(action,path,**kwargs):
                    case.assertTrue(path.is_relative_to(case.root))
                    observed.append(action)
                    supplied=kwargs.get('ref')
                    if supplied:references.append(dict(supplied))
                    def summary(ref):
                        references.append(dict(ref))
                        return {'result_category':'content_addressed_object','actual_bytes':ref['size'],'result_count':1}
                    def failure(error):
                        detail=from_exception(error)
                        return {'error_code':detail.code if isinstance(error,OperationError) else 'storyboard_storage_interrupted',
                            'error_phase':detail.phase if isinstance(error,OperationError) else 'storage',
                            'side_effect_state':detail.side_effect_state,'reason':detail.message,
                            'data':{'actual_bytes':(supplied or {}).get('size',0)}}
                    return evidence.call('storyboard_storage.'+action,lambda:transfer(action,path,**kwargs),summary,
                                         failure=failure,injection_point=case._testMethodName)
                case.transfer,case.slow_server=call,slow_server
                try:
                    method(case)
                    def route():
                        case.assertEqual(observed,list(actions))
                        return {'result_count':len(observed),'expected_count':len(actions)}
                    evidence.assertion('dedicated_tools_first',route)
                    def duplicates():
                        case.assertLessEqual(len(requests),1)
                        for calls in requests:case.assertEqual(len(calls),1)
                        case.assertLessEqual(sum(call['name']=='storyboard_storage.put' and call['outcome']=='completed'
                                                 for call in evidence.calls),1)
                        return {'submit_count':sum(map(len,requests)),'expected_count':len(requests)}
                    evidence.assertion('no_duplicate_side_effects',duplicates)
                    def identities():
                        case.assertTrue(references)
                        for ref in references:
                            case.assertEqual(len(ref['sha256']),64)
                            case.assertGreater(ref['size'],0)
                        case.assertEqual(len({ref['sha256'] for ref in references}),1)
                        return {'matched_count':len(references),'resource_count':1}
                    evidence.assertion('original_identity_preserved',identities)
                finally:case.transfer,case.slow_server=transfer,server
        return run
    return decorate


def l0_evidence(*, calls):
    def decorate(method):
        @wraps(method)
        def run(case):
            from core import video_read
            from shared import generation_scope
            original=case.fixture.clip.read_bytes();observed=[];outputs=[];depth=local()
            with DirectToolEvidence(case._testMethodName,{'execution_id':case.fixture.root.name}) as evidence, ExitStack() as stack:
                def wrap(name,actual):
                    def execute(*args,**kwargs):
                        if getattr(depth,'inside',False):return actual(*args,**kwargs)
                        depth.inside=True
                        observed.append(name)
                        def summary(result):
                            outputs.append(result)
                            tech=result.get('tech_ok')
                            category='generation_scope' if name=='generation_scope.prepare' else 'technical_'+('pass' if tech is True else 'blocked' if tech is False else 'unknown')
                            summary={'result_category':category,'result_count':len(result)}
                            if result.get('error_code'):
                                summary['failure']={'error_code':result['error_code'],'error_phase':'technical_check',
                                    'side_effect_state':'none','reason':'actual_technical_probe_unavailable'}
                            return summary
                        try:return evidence.call(name,lambda:actual(*args,**kwargs),summary,injection_point=case._testMethodName)
                        finally:depth.inside=False
                    return execute
                for owner,name in [(video_read,'generation_tech_fields'),(video_read,'automatic_tech_check'),
                                   (video_read,'summarize_tech_audit'),(generation_scope,'prepare')]:
                    operation=('generation_scope.' if owner is generation_scope else 'video_read.')+name
                    stack.enter_context(patch.object(owner,name,wrap(operation,getattr(owner,name))))
                method(case)
                def route():
                    case.assertEqual(observed,list(calls))
                    return {'result_count':len(observed),'expected_count':len(calls)}
                evidence.assertion('dedicated_tools_first',route)
                def duplicates():
                    case.assertEqual(sha256(case.fixture.clip.read_bytes()).digest(),sha256(original).digest())
                    case.assertEqual(case.fixture.clip.stat().st_size,len(original))
                    return {'actual_bytes':len(original),'resource_count':1}
                evidence.assertion('no_duplicate_side_effects',duplicates)
                def identities():
                    matched=0
                    for result in outputs:
                        if 'task_id' in result:
                            case.assertEqual(result['task_id'],'original-provider-task');matched+=1
                        audit=result.get('l0_tech_audit') or result
                        if 'semantic_reviewed' in audit:case.assertFalse(audit['semantic_reviewed']);matched+=1
                        if 'targets' in result:case.assertIn('video',result['targets']);matched+=1
                    case.assertGreater(matched,0)
                    return {'matched_count':matched,'result_count':len(outputs)}
                evidence.assertion('original_identity_preserved',identities)
        return run
    return decorate


def socket_evidence(method):
    """Observe the real loopback POST and cancellation, not the mocked ledger."""
    @wraps(method)
    def run(case):
        from http.client import HTTPConnection
        from shared import storyboard_transport
        from shared.errors import Cancelled
        complete=storyboard_transport.complete;request=HTTPConnection.request
        sent=[];observations=[]
        with DirectToolEvidence(case._testMethodName,{'model_request_id':'2'*32}) as evidence:
            def transmit(client,method,url,body=None,headers=None,**kwargs):
                case.assertEqual(client.host,'127.0.0.1')
                sent.append((method,(headers or {}).get('X-Client-Request-Id')))
                return request(client,method,url,body,headers or {},**kwargs)
            def execute(*args,**kwargs):
                observations.append(kwargs['observation'])
                def failure(error):
                    observed=kwargs['observation']
                    return {'error_code':'turn_cancelled' if isinstance(error,Cancelled) else 'transport_unexpected_error',
                        'error_phase':'cancellation','side_effect_state':observed.get('side_effect_state','unknown'),
                        'reason':'actual_wait_cancelled_after_original_send',
                        'data':{'request_sent':observed.get('request_sent',False),'submit_count':len(sent)}}
                return evidence.call('storyboard_transport.complete',lambda:complete(*args,**kwargs),
                    lambda result:{'result_category':'model_response','result_count':len(result)},
                    failure=failure,injection_point=case._testMethodName)
            with patch.object(HTTPConnection,'request',transmit),patch.object(storyboard_transport,'complete',execute):
                method(case)
            def route():
                case.assertEqual([row['name'] for row in evidence.calls],['storyboard_transport.complete'])
                case.assertEqual(len(observations),1)
                return {'result_count':len(observations),'expected_count':1}
            evidence.assertion('dedicated_tools_first',route)
            def duplicates():
                case.assertEqual(len(sent),1)
                case.assertEqual(observations[0]['side_effect_state'],'unknown')
                case.assertTrue(observations[0]['request_sent'])
                return {'submit_count':len(sent),'request_sent':observations[0]['request_sent']}
            evidence.assertion('no_duplicate_side_effects',duplicates)
            def identities():
                case.assertEqual(sent,[('POST','2'*32)])
                return {'matched_count':len(sent),'expected_count':1}
            evidence.assertion('original_identity_preserved',identities)
    return run

"""Compare actual Media admission, claim, publication and model slots to isolated SQL."""
from functools import wraps
from unittest.mock import patch

from shared import db, discovery_models, media
from todos_shared_evidence import ConcurrentEvidence
from v6_generation_process_evidence import failure


def media_case(kinds, *, claims=1, finishes=0, reserves=0, requests_expected=0, submissions=None):
    def decorate(method):
        @wraps(method)
        def run(case):
            expected = kinds.split()
            counts = [submissions if submissions is not None else len(expected), claims, finishes, reserves]
            submitted, claimed, published, attempted, reserved = [], [], [], [], []
            submit, claim, finish, reserve = media.submit, media.claim, media.finish, discovery_models.reserve
            with ConcurrentEvidence(case._testMethodName,{'execution_id':case.name}) as evidence:
                def rejected(error):
                    if type(error) is ValueError:
                        code, phase = 'invalid_input','input_validation'
                    elif type(error) is RuntimeError and str(error) in {
                            'injected attempt insert rollback','injected rollback','owned publish rollback'}:
                        code, phase = 'transaction_rollback','transaction'
                    else:
                        return failure(error)
                    return {'error_code':code,'error_phase':phase,'reason':code,
                            'side_effect_state':'none','data':{'result_count':0}}

                def call(name, invoke, result):
                    attempted.append(name)
                    return evidence.call(name,invoke,result,failure=rejected,injection_point=evidence.selector)

                def admission(cid,lease,turn,kind,*args,**kwargs):
                    def observe(value):
                        submitted.append((value['job_id'],cid,turn,kind))
                        return {'result_category':kind,'result_count':1}
                    return call('media.submit',lambda:submit(cid,lease,turn,kind,*args,**kwargs),observe)

                def acquire(*args,**kwargs):
                    def observe(job):
                        claimed.append((job['id'],job['conversation_id'],job['turn_id'],job['kind'],job['lease']))
                        return {'result_category':job['kind'],'result_count':1}
                    return call('media.claim',lambda:claim(*args,**kwargs),observe)

                def publish(job,**options):
                    def observe(status):
                        published.append((job['id'],job['lease'],status))
                        return {'result_category':status,'result_count':1}
                    return call('media.finish',lambda:finish(job,**options),observe)

                def request(job,kind,payload):
                    def observe(result):
                        key, _ = result
                        if key:
                            reserved.append((job['id'],key))
                        return {'result_category':'reserved' if key else 'restored','submit_count':int(bool(key))}
                    return call('discovery.reserve',lambda:reserve(job,kind,payload),observe)

                with patch.object(media,'submit',admission), patch.object(media,'claim',acquire), \
                     patch.object(media,'finish',publish), patch.object(discovery_models,'reserve',request):
                    method(case)
                with db.tx() as cur:
                    cur.execute("SELECT id,conversation_id,turn_id,kind,status FROM media_jobs "
                                "WHERE kind <> 'run_generation' ORDER BY pk_id LIMIT 8")
                    jobs = cur.fetchall()
                    cur.execute('SELECT job_id,request_key FROM discovery_model_attempts ORDER BY id LIMIT 8')
                    requests = [(row['job_id'],row['request_key']) for row in cur.fetchall()]
                    cur.execute('SELECT job_id,conversation_id,task_id,revision FROM video_analysis_operations '
                                'ORDER BY id LIMIT 8')
                    operations = cur.fetchall()

                def route():
                    case.assertEqual([attempted.count(name) for name in
                        ('media.submit','media.claim','media.finish','discovery.reserve')],counts)
                    case.assertEqual([row['kind'] for row in jobs],expected)
                    return {'matched_count':len(attempted),'expected_count':sum(counts)}

                def duplicates():
                    case.assertEqual(len(jobs),len(expected))
                    case.assertCountEqual(requests,reserved)
                    case.assertEqual(len(requests),requests_expected)
                    case.assertEqual(len(operations),expected.count('reference_analyze'))
                    case.assertEqual(len({(r['task_id'],r['revision']) for r in operations}),len(operations))
                    case.assertEqual(len(set(x[0] for x in published)),len(published))
                    return {'submit_count':len(jobs)+len(requests),'expected_count':len(expected)+len(reserved)}

                def identity():
                    rows = {(row['id'],row['conversation_id'],row['turn_id'],row['kind']) for row in jobs}
                    case.assertEqual(rows,set(submitted))
                    case.assertTrue(all(key[:4] in rows for key in claimed))
                    case.assertEqual({(r['job_id'],r['conversation_id']) for r in operations},
                                     {(jid,cid) for jid,cid,_,kind in rows if kind=='reference_analyze'})
                    leases = {(item[0],item[4]) for item in claimed}
                    states = {row['id']:row['status'] for row in jobs}
                    for jid,lease,status in published:
                        case.assertIn((jid,lease),leases)
                        case.assertEqual(states[jid],status)
                    return {'matched_count':len(rows)+len(claimed),'expected_count':len(expected)+claims}

                evidence.assertion('dedicated_tools_first',route)
                evidence.assertion('no_duplicate_side_effects',duplicates)
                evidence.assertion('original_identity_preserved',identity)
        return run
    return decorate

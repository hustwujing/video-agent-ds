"""Observe director refresh, SQL scope and outbound intents independently."""
from functools import wraps
from unittest.mock import patch

from shared import db, director_context, scriptwriters, telemetry
from todos_shared_evidence import ConcurrentEvidence
from v6_generation_process_evidence import failure


def context_calls(reads, *, focuses=0, direct=False, rejected_input=0, models=0):
    def decorate(method):
        @wraps(method)
        def run(case):
            from tools import Tools
            identity = {'conversation_id':case.cid, 'turn_id':case.tid}
            original, snapshot, focus = Tools.context_memory, director_context.snapshot, scriptwriters.focus
            snapshots = []
            with ConcurrentEvidence(case._testMethodName, identity) as evidence:
                def classify(error):
                    if isinstance(error, ValueError):
                        return {'error_code':'context_identity_invalid','error_phase':'context_refresh',
                                'reason':'original_context_rejected','side_effect_state':'none',
                                'data':{'result_count':0}}
                    return failure(error)

                def observe(name, invoke):
                    def summary(value):
                        return {'result_category':'observed' if value else 'empty','result_count':int(bool(value))}
                    return evidence.call(name,invoke,summary,failure=classify,injection_point=evidence.selector)

                def read(instance,*args,**kwargs):
                    case.assertEqual((instance.cid,instance.lease),(case.cid,case.lease))
                    return observe('director.context_memory',lambda:original(instance,*args,**kwargs))

                def capture(cid,lease,**kwargs):
                    snapshots.append((cid,lease))
                    if direct:
                        return observe('director.snapshot',lambda:snapshot(cid,lease,**kwargs))
                    return snapshot(cid,lease,**kwargs)

                def select(*args,**kwargs):
                    return observe('writer.focus',lambda:focus(*args,**kwargs))

                with patch.object(Tools,'context_memory',read), patch.object(director_context,'snapshot',capture), \
                        patch.object(scriptwriters,'focus',select), telemetry.bind(injection_point=evidence.selector):
                    method(case)

                def route():
                    names = [c['name'] for c in evidence.calls]
                    expected = ['writer.focus'] * focuses + ['director.snapshot' if direct else 'director.context_memory'] * reads
                    case.assertEqual(names,expected)
                    return {'matched_count':len(names),'expected_count':len(expected)}

                def duplicates():
                    with db.tx() as cur:
                        cur.execute('SELECT input_id,lease_token,state FROM director_model_requests '
                                    'WHERE conversation_id=%s ORDER BY id LIMIT 4',(case.cid,))
                        requests=cur.fetchall()
                    case.assertEqual([(r['input_id'],r['lease_token'],r['state']) for r in requests],
                                     [(case.tid,case.lease,'completed')]*models)
                    return {'submit_count':len(requests),'expected_count':models}

                def identities():
                    case.assertEqual(snapshots,[(case.cid,case.lease)]*(reads-rejected_input))
                    with db.tx() as cur:
                        cur.execute('SELECT conversation_id FROM turns WHERE id=%s',(case.tid,))
                        case.assertEqual(cur.fetchone()['conversation_id'],case.cid)
                    return {'matched_count':1+len(snapshots),'expected_count':1+reads-rejected_input}

                evidence.assertion('dedicated_tools_first',route)
                evidence.assertion('no_duplicate_side_effects',duplicates)
                evidence.assertion('original_identity_preserved',identities)
        return run
    return decorate

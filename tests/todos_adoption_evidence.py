"""Bind compiler paths and selection receipts to the original SQL conversation."""
from functools import wraps
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from shared import db
from v6_generation_process_evidence import failure


def adoption(path, *, decisions=0, models=0, approvals=0):
    def decorate(method):
        @wraps(method)
        def run(case):
            from tools import Tools
            call, ask = Tools.call, Tools.ask_user
            cards, observed, scopes = [], [], []
            identity = {'conversation_id':case.cid,'turn_id':case.tid}
            with DirectToolEvidence(case._testMethodName,identity) as evidence:
                def classify(error):
                    if isinstance(error,ValueError):
                        return {'error_code':'invalid_input','error_phase':'input_validation',
                                'reason':'selection_or_review_rejected','side_effect_state':'none',
                                'data':{'result_count':0}}
                    return failure(error)

                def invoke(instance,name,action):
                    observed.append(name)
                    scopes.append((instance.cid,instance.turn,instance.lease))
                    def summary(value):
                        if name == 'ask_user':
                            cards.append(value['id'])
                        return {'result_category':'returned','result_count':int(value is not None)}
                    return evidence.call(name,action,summary,failure=classify,injection_point=evidence.selector)

                def tool(instance,name,args,**options):
                    if name == 'ask_user':
                        return call(instance,name,args,**options)
                    return invoke(instance,name,lambda:call(instance,name,args,**options))

                def card(instance,*args,**options):
                    return invoke(instance,'ask_user',lambda:ask(instance,*args,**options))

                with patch.object(Tools,'call',tool), patch.object(Tools,'ask_user',card):
                    method(case)
                with db.tx() as cur:
                    cur.execute('SELECT gate_id FROM interaction_receipts WHERE conversation_id=%s LIMIT 6',(case.cid,))
                    receipts = [r['gate_id'] for r in cur.fetchall()]
                    cur.execute('SELECT input_id,lease_token,state FROM director_model_requests '
                                'WHERE conversation_id=%s LIMIT 3',(case.cid,))
                    requests = cur.fetchall()
                    cur.execute('SELECT status FROM approvals WHERE conversation_id=%s LIMIT 3',(case.cid,))
                    fees = [r['status'] for r in cur.fetchall()]
                    cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 1',(case.cid,))
                    case.assertIsNone(cur.fetchone())

                def route():
                    case.assertEqual(observed,path.split())
                    return {'matched_count':len(observed),'expected_count':len(path.split())}

                def duplicates():
                    case.assertEqual(fees,['pending'] * approvals)
                    case.assertEqual(len(receipts),decisions)
                    case.assertEqual(len(set(receipts)),decisions)
                    case.assertEqual(len(requests),models)
                    return {'submit_count':len(requests)+len(fees),'expected_count':models+approvals}

                def identities():
                    case.assertEqual(scopes,[(case.cid,case.tid,case.lease)]*len(observed))
                    case.assertTrue(set(receipts).issubset(cards))
                    case.assertEqual([(row['input_id'],row['lease_token'],row['state']) for row in requests],
                                     [(case.tid,case.lease,'completed')]*models)
                    return {'matched_count':len(scopes)+len(receipts),'expected_count':len(path.split())+decisions}

                evidence.assertion('dedicated_tools_first',route)
                evidence.assertion('no_duplicate_side_effects',duplicates)
                evidence.assertion('original_identity_preserved',identities)
        return run
    return decorate

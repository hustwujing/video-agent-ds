"""Reconcile each real card response with its committed continuation and job IDs."""
import os
from collections import Counter
from contextlib import ExitStack
from functools import wraps
from unittest.mock import patch

from shared import db, design_reviews, generation_scope, interactions, media, telemetry
from todos_shared_evidence import ConcurrentEvidence
from v6_generation_process_evidence import failure


def decisions(cards, responses, receipts, *, submits=0, jobs=0, syncs=0, inputs=0, conversions=0, groups=0):
    def decorate(method):
        @wraps(method)
        def run(case):
            from scripts import convert_catalog_selection, convert_design_reviews, convert_reference_dispatch
            conversion = {'CatalogSelection':convert_catalog_selection, 'DesignReviews':convert_design_reviews,
                          'ReferenceDispatch':convert_reference_dispatch}[type(case).__name__]
            expected = Counter(create=cards,respond=responses,submit=submits,sync=syncs,
                               user_input=inputs,run=conversions,_url_groups=groups)
            calls, owners, created, returned, accepted, touched = [], {}, set(), set(), set(), []
            original, make_job = case.actor, case.job
            fixtures = set()

            def job(kind):
                jid = make_job(kind)
                fixtures.add(jid)
                return jid

            def actor():
                identity = original()
                owners[identity[0]] = identity[1]
                return identity

            with ConcurrentEvidence(case._testMethodName,{'execution_id':case.name}) as evidence:
                def observe(module,name):
                    target = getattr(module,name)
                    def tracked(*args,**kwargs):
                        calls.append(name)
                        if module is not conversion:
                            touched.append(args[0] if name=='submit' else args[1])

                        def capture(value):
                            if name=='create':
                                created.add((args[1],value['id']))
                            elif name=='respond':
                                _,cid,owner,gate,request = args
                                case.assertEqual(value['id'],gate)
                                case.assertEqual(owner,owners[cid])
                                returned.add((cid,gate,request['request_id'],value['turn_id']))
                            elif name=='submit':
                                accepted.add((args[0],args[2],args[3],value['job_id']))
                            return dict(result_category='returned',result_count=int(value is not None))

                        def rejected(error):
                            if isinstance(error,ValueError):
                                code,phase = 'decision_rejected','input_validation'
                            elif type(error) is RuntimeError and module is conversion:
                                code,phase = 'conversion_rejected','offline_conversion'
                            elif type(error) is RuntimeError and str(error)=='injected':
                                code,phase = 'transaction_rollback','transaction'
                            else:
                                return failure(error)
                            return dict(error_code=code,error_phase=phase,reason=code,side_effect_state='none')

                        return evidence.call(module.__name__.split('.')[-1]+'.'+name,
                            lambda:target(*args,**kwargs),capture,failure=rejected,injection_point=evidence.selector)
                    return patch.object(module,name,tracked)

                with ExitStack() as stack:
                    stack.enter_context(telemetry.bind(injection_point=evidence.selector))
                    stack.enter_context(patch.object(case,'actor',actor))
                    stack.enter_context(patch.object(case,'job',job))
                    for module,name in ((interactions,'create'),(interactions,'respond'),(media,'submit'),
                                        (generation_scope,'sync'),(design_reviews,'user_input'),(conversion,'run')):
                        stack.enter_context(observe(module,name))
                    if groups:
                        stack.enter_context(observe(conversion,'_url_groups'))
                    method(case)

                with db.tx() as cur:
                    cur.execute('SELECT conversation_id,gate_id FROM interaction_gates LIMIT 16')
                    gates = [(r['conversation_id'],r['gate_id']) for r in cur.fetchall()]
                    cur.execute('SELECT conversation_id,gate_id,request_id,result FROM interaction_receipts LIMIT 16')
                    rows = [(r['conversation_id'],r['gate_id'],r['request_id'],db.decode(r['result'])['turn_id'])
                            for r in cur.fetchall()]
                    cur.execute("SELECT conversation_id,id FROM turns WHERE source='interaction' LIMIT 16")
                    turns = [(r['conversation_id'],r['id']) for r in cur.fetchall()]
                    cur.execute("SELECT conversation_id,turn_id,kind,id FROM media_jobs LIMIT 16")
                    media_rows = cur.fetchall()
                    case.assertTrue(fixtures <= {r['id'] for r in media_rows})
                    queued = [(r['conversation_id'],r['turn_id'],r['kind'],r['id'])
                              for r in media_rows if r['id'] not in fixtures]

                def route():
                    case.assertEqual(Counter(calls),expected)
                    return dict(matched_count=len(calls),expected_count=sum(expected.values()))

                def effects():
                    case.assertEqual(len(rows),receipts)
                    case.assertEqual(len({r[2] for r in rows}),receipts)
                    case.assertCountEqual(turns,[(r[0],r[3]) for r in rows])
                    case.assertEqual(len(queued),jobs)
                    case.assertCountEqual(queued,accepted)
                    case.assertCountEqual(gates,created)
                    return dict(submit_count=len(rows)+len(queued),expected_count=receipts+jobs)

                def identity():
                    case.assertTrue(set(touched)<=owners.keys())
                    case.assertTrue(set(rows)<=returned)
                    case.assertTrue(all(r[:2] in created for r in rows))
                    case.assertEqual(os.environ['XIAOBAI_DB_NAME'],case.name)
                    return dict(matched_count=len(rows)+len(queued)+1,expected_count=receipts+jobs+1)

                evidence.assertion('dedicated_tools_first',route)
                evidence.assertion('no_duplicate_side_effects',effects)
                evidence.assertion('original_identity_preserved',identity)
        return run
    return decorate

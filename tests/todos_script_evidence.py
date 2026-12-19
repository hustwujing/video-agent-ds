"""Observe the original card, workspace and compiled versions in owned script tests."""
from contextlib import ExitStack
from functools import wraps
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, interactions
from v6_generation_process_evidence import failure


def script_tools(path, versions):
    def decorate(method):
        @wraps(method)
        def run(case):
            import run_real_material_shoot as fixture
            from tools import Tools
            identities, observed, receipts = [], [], []
            with DirectToolEvidence(case._testMethodName, {'conversation_id':case.cid, 'turn_id':case.tid}) as evidence:
                def rejected(error):
                    if isinstance(error, ValueError):
                        code = 'script_input_rejected'
                    elif isinstance(error, RuntimeError) and str(error).startswith(('Stage fixture ', 'Creative consent fixture ')):
                        code = 'fixture_rejected'
                    else:
                        return failure(error)
                    return {'error_code':code, 'error_phase':'input_validation', 'side_effect_state':'none',
                            'reason':code, 'data':{'result_count':0}}

                def track(target, name):
                    original = getattr(target, name)
                    def invoke(*args, **kwargs):
                        action = args[1] if name == 'call' else name
                        if target is Tools:
                            cid = args[0].cid
                        elif name == 'respond':
                            cid = args[1]
                            receipts.append(args[4]['request_id'])
                        else:
                            cid = args[0]['cid']
                        identities.append(cid)
                        observed.append(action)
                        return evidence.call(action, lambda: original(*args, **kwargs),
                            lambda value: {'result_category':action, 'result_count':1},
                            failure=rejected, injection_point=evidence.selector)
                    return patch.object(target, name, invoke)

                with ExitStack() as stack:
                    for target, name in ((Tools,'call'), (Tools,'ask_user'), (interactions,'respond'),
                                         (fixture,'confirm_fixture_script')):
                        stack.enter_context(track(target, name))
                    method(case)

                with db.tx() as cur:
                    cur.execute('SELECT run_id,plan_version FROM creative_plans WHERE conversation_id=%s '
                                'AND is_deleted=0 ORDER BY run_id LIMIT 4', (case.cid,))
                    plans = cur.fetchall()
                    cur.execute('SELECT request_id FROM interaction_receipts WHERE conversation_id=%s LIMIT 4', (case.cid,))
                    saved = [row['request_id'] for row in cur.fetchall()]
                    for table in ('approvals','media_jobs'):
                        cur.execute(f'SELECT id FROM {table} WHERE conversation_id=%s LIMIT 1', (case.cid,))
                        case.assertIsNone(cur.fetchone())

                def route():
                    case.assertEqual(observed, path.split())
                    return {'matched_count':len(observed), 'expected_count':len(path.split())}

                def duplicate():
                    case.assertCountEqual(receipts, saved)
                    case.assertCountEqual([p['plan_version'] for p in plans], versions)
                    return {'submit_count':len(saved), 'expected_count':len(receipts)}

                def identity():
                    case.assertEqual(identities, [case.cid] * len(path.split()))
                    if 'plan_init' not in observed:
                        case.assertEqual([p['run_id'] for p in plans], [case.run])
                    return {'matched_count':len(identities), 'expected_count':len(path.split())}

                evidence.assertion('dedicated_tools_first', route)
                evidence.assertion('no_duplicate_side_effects', duplicate)
                evidence.assertion('original_identity_preserved', identity)
        return run
    return decorate

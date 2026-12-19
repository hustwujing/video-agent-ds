"""Trace original object selection and the killable transfer separately."""
from functools import wraps
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from v6_generation_process_evidence import failure


def uploads(selections, transfers, *, rejected=0):
    def decorate(method):
        @wraps(method)
        def run(case):
            import plan_uploads
            select, transfer = plan_uploads.selected, plan_uploads.transfer
            seen, chosen, downloads = [], [], []
            with DirectToolEvidence(case._testMethodName,{'execution_id':case.root.name}) as evidence:
                def classify(error):
                    if isinstance(error,ValueError):
                        code,phase = 'upload_rejected','input_validation'
                    elif type(error) is RuntimeError and str(error)=='owned cancellation':
                        code,phase = 'plan_upload_storage_interrupted','storage'
                    else:
                        return failure(error)
                    return dict(error_code=code,error_phase=phase,side_effect_state='none',reason=code)

                def selected(args,root,manifest):
                    seen.append((root,manifest))
                    def summary(value):
                        chosen.append(value)
                        return dict(result_category='selected',result_count=len(value))
                    return evidence.call('plan_upload.selected',lambda:select(args,root,manifest),summary,
                        failure=classify,injection_point=evidence.selector)

                def restore(store,action,path,**options):
                    downloads.append((store,action,path.parent.parent,dict(options['ref']),options['purpose']))
                    return evidence.call('plan_upload.transfer',lambda:transfer(store,action,path,**options),
                        lambda _:dict(result_category='restored',actual_bytes=path.stat().st_size),
                        failure=classify,injection_point=evidence.selector)

                with patch.object(plan_uploads,'selected',selected),patch.object(plan_uploads,'transfer',restore):
                    method(case)

                def route():
                    case.assertEqual((len(seen),len(chosen)),(selections,selections-rejected))
                    return dict(matched_count=len(seen),expected_count=selections)

                def effects():
                    case.assertEqual(len(downloads),transfers)
                    case.assertFalse(list(case.root.glob('.plan-upload-*')))
                    return dict(submit_count=len(downloads),expected_count=transfers)

                def scope():
                    case.assertTrue(all(r==case.root and m in ({},{case.name:case.ref}) for r,m in seen))
                    case.assertTrue(all(row in ({},{case.name:case.ref}) for row in chosen))
                    case.assertEqual(downloads,[(case.store,'get',case.root,case.ref,'plan_upload')]*transfers)
                    return dict(matched_count=len(seen)+len(downloads),expected_count=selections+transfers)

                evidence.assertion('dedicated_tools_first',route)
                evidence.assertion('no_duplicate_side_effects',effects)
                evidence.assertion('original_identity_preserved',scope)
        return run
    return decorate

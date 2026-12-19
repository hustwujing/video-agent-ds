"""Observe actual SQL ownership checks and persisted child progress events."""
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from shared import media, storyboards, telemetry
from v6_generation_process_evidence import failure


def observe_progress(case, original, attempts, writes, *, child=False):
    cid = original['conversation_id']
    key = 'task_id' if child else 'id'
    target, name = (storyboards,'fence') if child else (media,'progress')
    identity = (cid, original['input_id' if child else 'turn_id'], original['lease'])
    evidence = case.enterContext(DirectToolEvidence(case._testMethodName,{'execution_id':original[key]}))
    case.enterContext(telemetry.bind(injection_point=evidence.selector))
    invoke, observed = getattr(target,name), []

    def record(*args,**kwargs):
        if child:
            observed.append(args[1:4])
        else:
            job = args[0]
            case.assertEqual(job['id'],original[key])
            observed.append((job['conversation_id'],job['turn_id'],job['lease']))
        return evidence.call('storyboard.fence' if child else 'media.progress',
            lambda:invoke(*args,**kwargs),lambda _:dict(result_category='checked',result_count=1),
            failure=failure,injection_point=evidence.selector)

    case.enterContext(patch.object(target,name,record))

    def verify():
        events = case.events(cid if child else original)

        def route():
            case.assertEqual(observed,[identity]*attempts)
            return dict(matched_count=len(observed),expected_count=attempts)

        def duplicates():
            case.assertEqual(len(events),writes)
            case.assertEqual(len({row['output_bytes' if child else 'stage'] for row in events}),writes)
            return dict(result_count=len(events),expected_count=writes)

        def scope():
            for row in events:
                case.assertEqual(row['child_task_id' if child else 'job_id'],original[key])
                if child:
                    case.assertEqual(row['child_revision'],original['revision'])
            case.assertEqual({item[0] for item in observed},{cid})
            return dict(matched_count=len(events)+1,expected_count=writes+1)

        evidence.assertion('dedicated_tools_first',route)
        evidence.assertion('no_duplicate_side_effects',duplicates)
        evidence.assertion('original_identity_preserved',scope)

    case.addCleanup(verify)

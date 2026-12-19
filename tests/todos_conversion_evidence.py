"""Observe offline conversion attempts and compare original task identity across every call."""
from functools import wraps
from unittest.mock import patch

from scripts import convert_media_workspace
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db


def conversion(*results):
    """Expect the exact converted count for each run, or None on an injected rejection."""
    def decorate(method):
        @wraps(method)
        def run(case):
            is_board = hasattr(case,'converter')
            target, name = (case.converter,'run') if is_board else (convert_media_workspace,'convert')
            original = getattr(target,name)
            database = case.database if is_board else case.name
            outcomes, comparisons, changes = [], [], []
            def facts():
                with db.tx() as cur:
                    cur.execute('SELECT DATABASE() AS name')
                    case.assertEqual(cur.fetchone()['name'],database)
                    if is_board:
                        cur.execute('SELECT t.task_id,t.conversation_id,t.status,t.revision,o.model_request_id,'
                                    'o.input_id,o.lease_token,o.state,t.effective_settings IS NOT NULL AS converted '
                                    'FROM storyboard_tasks t JOIN storyboard_operations o ON o.task_id=t.task_id '
                                    'ORDER BY t.id,o.id LIMIT 4')
                    else:
                        cur.execute("SELECT id,conversation_id,turn_id,kind,status,phase,started_at,lease,"
                                    "JSON_CONTAINS_PATH(payload,'one','$._workspace') AS converted "
                                    "FROM media_jobs WHERE kind IN ('image_search','reference_analyze','reference_discover') "
                                    "ORDER BY pk_id LIMIT 4")
                    rows = cur.fetchall()
                    case.assertLess(len(rows),4)
                    count = sum(row.pop('converted') for row in rows)
                    return list(rows),count

            with DirectToolEvidence(case._testMethodName,{'execution_id':database}) as evidence:
                def reject(error):
                    if not isinstance(error,(ValueError,RuntimeError,OSError)):
                        raise error
                    return {'error_code':'conversion_rejected','error_phase':'offline_conversion',
                            'reason':type(error).__name__,'side_effect_state':'none',
                            'data':{'result_count':0}}

                def observe():
                    before, count = facts()
                    outcomes.append(None)
                    try:
                        def summarize(value):
                            outcomes[-1] = value['converted']
                            return {'result_category':'converted','result_count':outcomes[-1]}
                        return evidence.call('storyboard.convert' if is_board else 'media.convert',original,
                                             summarize,failure=reject,injection_point=evidence.selector)
                    finally:
                        after, updated = facts()
                        comparisons.append((before,after))
                        changes.append(updated-count)

                with patch.object(target,name,observe):
                    method(case)

                def route():
                    case.assertEqual(outcomes,list(results))
                    return {'matched_count':len(outcomes),'expected_count':len(results)}

                def duplicate():
                    expected = [count or 0 for count in results]
                    case.assertEqual(changes,expected)
                    return {'submit_count':sum(changes),'expected_count':sum(expected)}

                def identity():
                    case.assertEqual(len(comparisons),len(results))
                    for before,after in comparisons:
                        case.assertEqual(before,after)
                    return {'matched_count':len(comparisons),'expected_count':len(results)}

                evidence.assertion('dedicated_tools_first',route)
                evidence.assertion('no_duplicate_side_effects',duplicate)
                evidence.assertion('original_identity_preserved',identity)
        return run
    return decorate

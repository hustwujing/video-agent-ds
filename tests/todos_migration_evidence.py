"""Observe real maintenance calls and verify the original SQL owners after each case."""
from contextlib import ExitStack
from functools import wraps
import os
from unittest.mock import patch

from scripts import migrate_source_todos as migration
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, maintenance


def migration_case(*calls, missing=None):
    def decorate(method):
        @wraps(method)
        def run(case):
            recorded = []
            with DirectToolEvidence(case._testMethodName, {'execution_id':case.database}) as evidence, ExitStack() as stack:
                def watch(module, name):
                    actual = getattr(module, name)
                    def operation(*args, **kwargs):
                        recorded.append((name, os.environ['XIAOBAI_DB_NAME']))
                        def failure(error):
                            if not isinstance(error, RuntimeError):
                                raise error
                            if 'schema drift; no persistent DDL applied' in str(error):
                                code = 'schema_drift'
                            elif str(error) == 'Offline maintenance exclusion required':
                                code = 'offline_required'
                            else:
                                raise error
                            return {'error_code':code,'error_phase':'schema_validation',
                                    'reason':code,'data':{'result_count':0},'side_effect_state':'none'}
                        return evidence.call(name, lambda: actual(*args, **kwargs),
                            lambda result: {'result_category':'maintenance_completed',
                                            'resource_count':len(result['counts']) if result else 0},
                            failure=failure, injection_point=evidence.selector)
                    stack.enter_context(patch.object(module, name, operation))
                watch(migration, 'apply')
                watch(maintenance, 'snapshot')
                watch(maintenance, 'restore_into_empty')
                method(case)

                def routing():
                    case.assertEqual([c['name'] for c in evidence.calls], list(calls))
                    case.assertEqual([name for name, _ in recorded], list(calls))
                    return {'expected_count':len(calls), 'result_count':len(recorded)}
                evidence.assertion('dedicated_tools_first', routing)

                def duplicates():
                    names = set(migration.TABLES)
                    if missing:
                        names.remove(missing)
                    with db.tx() as cur:
                        params = ','.join(['%s'] * len(migration.TABLES))
                        cur.execute('SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() '
                                    'AND TABLE_NAME IN (' + params + ') LIMIT 32', migration.TABLES)
                        tables = cur.fetchall()
                    case.assertEqual(len(tables), len(names))
                    case.assertEqual({table['TABLE_NAME'] for table in tables}, names)
                    return {'resource_count':len(tables), 'expected_count':len(names)}
                evidence.assertion('no_duplicate_side_effects', duplicates)

                def identities():
                    case.assertEqual(os.environ['XIAOBAI_DB_NAME'], case.database)
                    for name, original in recorded:
                        case.assertEqual(original, case.restore_database if name == 'restore_into_empty' else case.database)
                    with db.tx() as cur:
                        cur.execute('SELECT id,owner_id FROM conversations WHERE id IN (%s,%s) LIMIT 2',
                                    (case.cid, case.other_cid))
                        owners = {row['id']:row['owner_id'] for row in cur.fetchall()}
                    case.assertEqual(owners, {case.cid:case.owner, case.other_cid:case.other})
                    return {'matched_count':len(owners), 'expected_count':2}
                evidence.assertion('original_identity_preserved', identities)
        return run
    return decorate

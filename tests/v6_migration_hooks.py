"""Observe owned offline DDL/backup operations without persisting business rows."""
from contextlib import ExitStack
from functools import wraps
import os
from unittest.mock import patch

from scripts.real_machine_hooks import DirectToolEvidence
from scripts import migrate_storyboards
from shared import db, maintenance
from shared.errors import safe_reason


def migration_evidence(*, calls, table_count):
    def decorate(method):
        @wraps(method)
        def run(case):
            records=[];owned=[];actual_fixture=case.fixture
            with DirectToolEvidence(case._testMethodName,{'execution_id':case.name}) as evidence, ExitStack() as stack:
                def fixture(*args,**kwargs):
                    result=actual_fixture(*args,**kwargs);owned.append(result);return result
                case.fixture=fixture
                def tables():
                    with db.connect() as connection,connection.cursor() as cur:
                        cur.execute('SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() '
                                    "AND TABLE_NAME IN ('storyboard_tasks','storyboard_operations') LIMIT 3")
                        return cur.fetchall()
                def wrap(name,actual):
                    def execute(*args,**kwargs):
                        records.append((name,os.environ['XIAOBAI_DB_NAME']))
                        def failure(error):
                            drift=isinstance(error,RuntimeError) and 'schema drift' in str(error)
                            return {'error_code':'schema_drift' if drift else 'maintenance_operation_failed',
                                    'error_phase':'schema_validation' if drift else 'maintenance',
                                    'side_effect_state':'none' if drift else 'unknown','reason':safe_reason(str(error)),
                                    'data':{'resource_count':len(tables())}}
                        return evidence.call(name,lambda:actual(*args,**kwargs),
                            lambda result:{'result_category':'offline_operation_complete','resource_count':len(tables())},
                            failure=failure,injection_point=case._testMethodName)
                    return execute
                for owner,name in ((migrate_storyboards,'apply'),(maintenance,'snapshot'),(maintenance,'restore_into_empty')):
                    operation=('migrate_storyboards.' if owner is migrate_storyboards else 'maintenance.')+name
                    stack.enter_context(patch.object(owner,name,wrap(operation,getattr(owner,name))))
                try:
                    method(case)
                    def route():
                        case.assertEqual([entry[0] for entry in records],list(calls))
                        return {'result_count':len(records),'expected_count':len(calls)}
                    evidence.assertion('dedicated_tools_first',route)
                    def duplicates():
                        found=tables();case.assertEqual(len(found),table_count)
                        case.assertEqual(len({next(iter(row.values())) for row in found}),table_count)
                        return {'resource_count':len(found),'expected_count':table_count}
                    evidence.assertion('no_duplicate_side_effects',duplicates)
                    def identities():
                        case.assertTrue(records)
                        for _,database in records:case.assertIn(database,case.names)
                        for uid,cid,tid in owned:
                            with db.tx() as cur:
                                cur.execute('SELECT owner_id FROM conversations WHERE id=%s',(cid,));conversation=cur.fetchone()
                                cur.execute('SELECT id FROM accounts WHERE id=%s',(uid,));account=cur.fetchone()
                            case.assertEqual(conversation['owner_id'],uid);case.assertEqual(account['id'],uid)
                        return {'matched_count':len(records)+len(owned),'resource_count':len(case.names)}
                    evidence.assertion('original_identity_preserved',identities)
                finally:case.fixture=actual_fixture
        return run
    return decorate

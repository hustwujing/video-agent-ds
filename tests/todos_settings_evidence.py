"""Reconcile settings API calls, SQL receipt creation and offline migration attempts."""
from functools import wraps
from unittest.mock import patch

from scripts import migrate_agent_settings
from shared import agent_settings, db
from todos_shared_evidence import ConcurrentEvidence


def settings_case(receipts, selections=0, *, requests='', migrations=0):
    def decorate(method):
        @wraps(method)
        def run(case):
            save, apply = agent_settings._receipt, migrate_agent_settings.apply
            http = getattr(case, 'request', None)
            recorded, applied, responses, accepted = [], [], [], set()
            with ConcurrentEvidence(case._testMethodName, {'conversation_id':case.cid}) as evidence:
                def record(cur, owner, cid, request, digest, result):
                    def write():
                        value = save(cur, owner, cid, request, digest, result)
                        recorded.append((owner,cid,request,digest,value))
                        return value
                    return evidence.call('agent_settings.receipt',write,
                        lambda value:{'result_category':'inserted','result_count':int(bool(value))})

                def request(verb, path, **options):
                    def summarize(response):
                        status = response.status_code
                        responses.append(verb+str(status))
                        if status == 200 and verb in ('POST','PUT'):
                            accepted.add(options['json']['request_id'])
                        return {'result_category':'http_'+str(status),'response_bytes':len(response.content)}
                    return evidence.call('agent_settings.http.'+verb,lambda:http(verb,path,**options),summarize,
                                         injection_point=evidence.selector)

                def migrate():
                    def failed(error):
                        if not isinstance(error,RuntimeError):
                            raise error
                        return {'error_code':'settings_migration_rejected','error_phase':'preflight',
                                'reason':'offline_guard_or_schema_drift','side_effect_state':'none',
                                'data':{'result_count':0}}
                    applied.append(case.database)
                    return evidence.call('agent_settings.migrate',apply,
                        lambda value:{'result_category':'checked','result_count':1},
                        failure=failed,injection_point=evidence.selector)

                with patch.object(agent_settings,'_receipt',record), patch.object(migrate_agent_settings,'apply',migrate):
                    if http:
                        with patch.object(case,'request',request):
                            method(case)
                    else:
                        method(case)
                with db.tx() as cur:
                    cur.execute('SELECT DATABASE() AS database_name')
                    database = cur.fetchone()['database_name']
                    cur.execute('SELECT owner_id,conversation_id,request_id,request_hash,result '
                                'FROM agent_settings_receipts ORDER BY id LIMIT 8')
                    rows = [(r['owner_id'],r['conversation_id'],r['request_id'],r['request_hash'],db.decode(r['result']))
                            for r in cur.fetchall()]

                def route():
                    case.assertEqual(responses,requests.split())
                    case.assertEqual(applied,[case.database]*migrations)
                    case.assertEqual(len(recorded),receipts)
                    return {'matched_count':len(responses)+len(applied)+len(recorded),
                            'expected_count':len(requests.split())+migrations+receipts}

                def duplicates():
                    case.assertEqual(len(rows),receipts)
                    case.assertEqual(len({r[2] for r in rows}),receipts)
                    case.assertEqual(sum(r[1] is not None for r in rows),selections)
                    return {'submit_count':len(rows),'expected_count':receipts}

                def identity():
                    case.assertEqual(database,case.database)
                    case.assertEqual(rows,recorded)
                    if http:
                        case.assertEqual({r[2] for r in rows},accepted)
                    for owner, cid, *_ in rows:
                        case.assertEqual(owner,case.owner)
                        case.assertIn(cid,(case.cid,None))
                    return {'matched_count':1+len(rows),'expected_count':1+receipts}

                evidence.assertion('dedicated_tools_first',route)
                evidence.assertion('no_duplicate_side_effects',duplicates)
                evidence.assertion('original_identity_preserved',identity)
        return run
    return decorate

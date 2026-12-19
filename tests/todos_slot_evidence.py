"""Trace exact immutable keys, preflight, projection and query-plan boundaries."""
from functools import wraps
from unittest.mock import patch

from pymysql.cursors import DictCursor
from scripts.real_machine_hooks import DirectToolEvidence
from shared import catalog_service, db


def slot_reads(*expected):
    def decorate(method):
        @wraps(method)
        def run(case):
            execute, publish, search = DictCursor.execute, case.publish, catalog_service.search
            published, reads = [], []
            with DirectToolEvidence(case._testMethodName,{'execution_id':db.ident()}) as evidence:
                def track(*args,**kwargs):
                    doc = publish(*args,**kwargs)
                    published.append((doc['_material_item_id'],doc['_material_item_version']))
                    return doc

                def query(cur,sql,args=None):
                    if 'FROM material_item_versions FORCE INDEX' not in sql:
                        return execute(cur,sql,args)
                    mode = 'explain' if sql.startswith('EXPLAIN') else 'body' if ' AS slots' in sql else 'sizes'
                    keys,limit = args[-2:]
                    case.assertEqual(len(keys),limit)
                    reads.append((mode,keys))
                    return evidence.call('catalog.'+mode,lambda:execute(cur,sql,args),
                        lambda count:dict(result_category=mode,result_count=count,expected_count=limit))

                def empty(*args,**kwargs):
                    reads.append(('search',()))
                    return evidence.call('catalog.search',lambda:search(*args,**kwargs),
                        lambda result:dict(result_category='searched',result_count=len(result['results'])))

                with patch.object(case,'publish',track),patch.object(DictCursor,'execute',query), \
                     patch.object(catalog_service,'search',empty if expected==('search',) else search):
                    method(case)

                def route():
                    case.assertEqual([name for name,_ in reads],list(expected))
                    return dict(matched_count=len(reads),expected_count=len(expected))

                def effects():
                    case.assertEqual(len(set(reads)),len(reads))
                    for index,(name,pairs) in enumerate(reads):
                        case.assertEqual(len(set(pairs)),len(pairs))
                        if name=='body':
                            case.assertEqual(reads[index-1],('sizes',pairs))
                    return dict(result_count=len(set(reads)),expected_count=len(expected))

                def scope():
                    originals = {key for key in published if key[1]==1}
                    fetched = {key for _,pairs in reads for key in pairs}
                    case.assertEqual(fetched,originals)
                    return dict(matched_count=len(fetched),expected_count=len(originals))

                evidence.assertion('dedicated_tools_first',route)
                evidence.assertion('no_duplicate_side_effects',effects)
                evidence.assertion('original_identity_preserved',scope)
        return run
    return decorate

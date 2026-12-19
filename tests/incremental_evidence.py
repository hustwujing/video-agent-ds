"""Run one bounded indexing scenario and verify only its random names are released."""
from contextlib import contextmanager, ExitStack
import json
import os
from pathlib import Path
import re
from unittest.mock import patch

from pymilvus import decorators
from pymilvus.exceptions import MilvusException
from scripts.real_machine_hooks import DirectToolEvidence
from shared import material_indexer, material_search, telemetry
from shared.settings import DATA
from v6_milvus_hooks import sdk_capture


def absent(alias):
    try:
        material_search.client().describe_alias(alias=alias, timeout=material_search.timeout())
    except MilvusException as exc:
        if exc.code==1600 and f'[alias={alias}]' in str(exc):
            return True
        raise
    raise AssertionError('Expected absent exact owned alias')


@contextmanager
def index_calls(case):
    selector, alias = case._testMethodName, case.alias
    case.assertRegex(alias,r'^xiaobai_incremental_test_[a-f0-9]{32}$')
    errors, published = [], []
    case.sdk_errors = errors
    logger = decorators.LOGGER
    directory = DATA/'real-machine-evidence'/'incremental'
    directory.mkdir(mode=0o700,parents=True,exist_ok=True)
    with ExitStack() as stack:
        trace = stack.enter_context(DirectToolEvidence(selector,{'execution_id':alias}))
        stack.enter_context(telemetry.bind(injection_point=selector))
        stack.enter_context(patch.object(logger,'handlers',[sdk_capture({'alias':alias},errors,selector)]))
        stack.enter_context(patch.object(logger,'propagate',False))
        journal = stack.enter_context((directory/(alias+'.jsonl')).open('x'))
        def record(phase,name):
            journal.write(json.dumps(dict(phase=phase,name=name))+'\n')
            journal.flush()
            os.fsync(journal.fileno())
        def observe(name,invoke):
            def classify(exc):
                code = ('incremental_lease_lost' if isinstance(exc,material_indexer.LeaseLost) else
                        'incremental_write_unknown' if isinstance(exc,TimeoutError) else 'unexpected_index_error')
                return dict(error_code=code,error_phase='index_apply',reason=code,
                            side_effect_state='unknown',data={'result_count':0})
            return trace.call(name,invoke,lambda value:dict(result_category='returned',result_count=int(bool(value))),
                              failure=classify,injection_point=selector)
        observe('milvus.preflight',lambda:absent(alias))
        create, switch = material_search.create_collection, material_search.switch_alias
        apply = material_indexer.Indexer.apply_active
        def owned_create(name):
            case.assertTrue(re.fullmatch(r'xiaobai_materials_s\d+_r\d+_[0-9a-f]{24}',name))
            case.assertLess(len(case.created),2)
            case.assertFalse(material_search.has_collection(name))
            record('create_intent',name)
            case.created.append(name)
            return observe('milvus.create',lambda:create(name))
        def publish(name):
            case.assertIn(name,case.created)
            case.assertEqual(material_search.alias_name(),alias)
            record('alias_intent',name)
            observe('milvus.switch_alias',lambda:switch(name))
            published.append(name)
        def delta(indexer):
            return observe('material_indexer.apply_active',lambda:apply(indexer))
        stack.enter_context(patch.object(material_search,'create_collection',owned_create))
        stack.enter_context(patch.object(material_search,'switch_alias',publish))
        stack.enter_context(patch.object(material_indexer.Indexer,'apply_active',delta))
        try:
            yield
        finally:
            try:
                if case.created:
                    try:
                        row = material_search.client().describe_alias(alias=alias,timeout=material_search.timeout())
                    except MilvusException as error:
                        if error.code!=1600 or f'[alias={alias}]' not in str(error):
                            raise
                    else:
                        case.assertIn(row['collection_name'],case.created)
                        record('drop_alias_intent',alias)
                        observe('milvus.drop_alias',lambda:material_search.client().drop_alias(
                            alias=alias,timeout=material_search.timeout()))
                    for name in case.created:
                        if material_search.has_collection(name):
                            record('drop_collection_intent',name)
                            observe('milvus.drop_collection',lambda:material_search.drop_collection(name))
                        case.assertFalse(material_search.has_collection(name))
                        record('collection_removed',name)
                    observe('milvus.verify_absent',lambda:absent(alias))
                    record('alias_removed',alias)
            finally:
                material_search.reset_client()
                material_search._state_cache=None
        def route():
            expected = 2 if selector.startswith('test_full_snapshot_') else 1
            case.assertEqual(len(published),expected)
            case.assertEqual([c['name'] for c in trace.calls].count('milvus.create'),expected)
            return dict(matched_count=len(published),expected_count=expected)
        def effects():
            case.assertEqual(len(errors),3)
            case.assertTrue(all(exact for exact,_ in errors))
            case.assertEqual(len(set(published)),len(published))
            case.assertEqual([c['name'] for c in trace.calls].count('milvus.drop_alias'),1)
            return dict(resource_count=len(published),expected_count=len(case.created))
        def identity():
            case.assertEqual(published,case.created)
            state = case.state()
            case.assertEqual(state['active_collection'],published[-1])
            case.assertGreater(state['applied_change_id'],0)
            case.assertLessEqual(state['applied_change_id'],case.indexer.target()['change_id'])
            return dict(matched_count=len(published),expected_count=len(case.created))
        trace.assertion('dedicated_tools_first',route)
        trace.assertion('no_duplicate_side_effects',effects)
        trace.assertion('original_identity_preserved',identity)

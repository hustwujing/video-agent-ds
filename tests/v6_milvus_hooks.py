"""Actual owned Milvus calls and exact SDK failures; no inferred remote success."""
from contextlib import ExitStack
from functools import wraps
import hashlib
import logging
import os
from pathlib import Path
import sys
from unittest.mock import patch

from owned_milvus_resources import OwnedMilvusResources, append_failure, cleanup_client

from pymilvus import decorators
from pymilvus.exceptions import MilvusException
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, material_indexer, material_search, telemetry


EXPECTED_ERRORS = {
    'test_two_indexers_and_real_milvus_candidate_publish': [{
        'code':'milvus_alias_absent','phase':'milvus_lookup',
        'injection_point':'test_two_indexers_and_real_milvus_candidate_publish',
        'min_count':3,'max_count':3,'expected_data':{'result_count':0,'matched_count':1}}],
}


def owned_milvus_evidence(method):
    @wraps(method)
    def run(case):
        selector=case._testMethodName
        owned={};acquisitions=[];sdk_errors=[];calls=[];journal=None
        logger=decorators.LOGGER
        handlers,propagate,level=logger.handlers[:],logger.propagate,logger.level
        with ExitStack() as stack:
            evidence=stack.enter_context(DirectToolEvidence(selector,{'run_id':case.name}))
            class SDKCapture(logging.Handler):
                def emit(self,record):
                    raw=record.getMessage()
                    if len(raw.encode())>16384 or len(sdk_errors)>=16:
                        raise AssertionError('Milvus SDK evidence budget exceeded')
                    if record.levelno<logging.ERROR:
                        telemetry.event('milvus.sdk_record',level=record.levelno,sdk_record=raw,
                            sdk_record_sha256=hashlib.sha256(raw.encode()).hexdigest())
                        return
                    error=sys.exc_info()[1]
                    exact=(isinstance(error,MilvusException) and error.code==1600 and
                           owned.get('alias') and f'[alias={owned["alias"]}]' in str(error) and
                           telemetry.context.get().get('injection_point')==selector)
                    sdk_errors.append((exact,raw))
                    # Preserve the complete bounded original SDK record as JSON,
                    # so its embedded traceback cannot lose the original call ID.
                    telemetry.event('milvus.sdk_record',level=record.levelno,
                        error_code='milvus_alias_absent' if exact else 'milvus_unexpected_sdk_error',
                        error_phase='milvus_lookup',side_effect_state='none',
                        reason='exact_owned_alias_absent' if exact else 'unexpected_sdk_record',
                        result_count=0,matched_count=int(bool(exact)),sdk_record=raw,
                        sdk_record_sha256=hashlib.sha256(raw.encode()).hexdigest())
            logger.handlers=[SDKCapture()];logger.propagate=False
            stack.callback(lambda:(setattr(logger,'handlers',handlers),setattr(logger,'propagate',propagate),logger.setLevel(level)))
            original_acquire=material_indexer.Indexer.acquire
            def acquire(indexer):
                result=evidence.call('material_indexer.acquire',lambda:original_acquire(indexer),
                    lambda value:{'result_category':'lease_attempt','result_count':int(value)})
                acquisitions.append((indexer,result));return result
            stack.enter_context(patch.object(material_indexer.Indexer,'acquire',acquire))
            names=('create_collection','insert','flush','collection_count','get_documents','switch_alias','drop_collection')
            for name in names:
                original=getattr(material_search,name)
                def observed(*args,_name=name,_original=original,**kwargs):
                    nonlocal journal
                    if _name=='create_collection':
                        case.assertNotIn('collection',owned)
                        owned.update(collection=args[0],alias=material_search.alias_name())
                        case.assertTrue(owned['collection'].startswith('xiaobai_case_'))
                        case.assertTrue(owned['alias'].startswith('xiaobai_case_alias_'))
                        case.assertEqual(os.environ.get('XIAOBAI_MILVUS_URI'),'http://127.0.0.1:19530')
                        case.assertEqual(os.environ.get('XIAOBAI_MILVUS_DATABASE'),'default')
                        journal=OwnedMilvusResources(Path(os.environ['XIAOBAI_DATA'])/'milvus-owned',
                            owned['collection'],owned['alias'])
                        instance=material_search.client()
                        evidence.call('milvus.preflight',lambda:journal.preflight(
                            lambda name:instance.has_collection(collection_name=name,timeout=5),
                            lambda name:instance.describe_alias(alias=name,timeout=5),exact_absent),
                            lambda _: {'result_category':'original_names_absent','result_count':0},
                            injection_point=selector)
                    if _name=='switch_alias':journal.alias_intent()
                    case.assertEqual(args[0],owned['collection']);calls.append(_name)
                    def summary(result):
                        count=len(result) if _name=='get_documents' else int(result) if _name=='collection_count' else 1
                        return {'result_category':'milvus_operation_returned','result_count':count}
                    return evidence.call('material_search.'+_name,lambda:_original(*args,**kwargs),summary,
                                         injection_point=selector)
                stack.enter_context(patch.object(material_search,name,observed))
            def exact_absent(error, alias):
                return isinstance(error,MilvusException) and error.code==1600 and f'[alias={alias}]' in str(error)
            original_error=None;cleanup_errors=[];exists=None;code=None;cleanup_instance=None
            try:
                method(case)
            except BaseException as error:
                original_error=error
            finally:
                try:
                    # Original identities remain available even if create/load/switch
                    # failed. Queries and cleanup never enumerate unrelated objects.
                    if journal is not None:
                        instance=None
                        try:
                            instance=cleanup_client();cleanup_instance=instance
                            # Original drop_collection uses this exact independent client too.
                            stack.enter_context(patch.object(material_search,'client',lambda instance=instance:instance))
                            evidence.call('milvus.owned_cleanup',lambda:journal.cleanup(
                                lambda name:instance.has_collection(collection_name=name,timeout=5),
                                lambda name:instance.describe_alias(alias=name,timeout=5),
                                lambda name:instance.drop_alias(alias=name,timeout=5),
                                material_search.drop_collection,exact_absent),
                                lambda _: {'result_category':'owned_cleanup_returned','result_count':1},
                                injection_point=selector)
                        except BaseException as error:
                            cleanup_errors.append(error)
                        try:
                            if journal.authorized:
                                if instance is None:raise RuntimeError('Original Milvus client unavailable for absence check')
                                exists=evidence.call('milvus.has_collection',
                                    lambda:instance.has_collection(collection_name=owned['collection'],timeout=5),
                                    lambda value:{'result_category':'collection_presence','result_count':int(value)})
                                case.assertIs(type(exists),bool)
                                case.assertFalse(exists)
                                def alias_absent():
                                    try:instance.describe_alias(alias=owned['alias'],timeout=5)
                                    except MilvusException as error:
                                        case.assertTrue(exact_absent(error,owned['alias']))
                                        return error.code
                                    raise AssertionError('Owned Milvus alias remains after cleanup')
                                code=evidence.call('milvus.describe_alias',alias_absent,
                                    lambda value:{'result_category':'exact_alias_absence','result_count':0,'result_revision':value},
                                    injection_point=selector)
                                journal.record('absence_verified',collection_exists=exists,alias_absent_code=code)
                        except BaseException as error:
                            append_failure(cleanup_errors,error,lambda:journal.record('absence_unverified',exception_class=type(error).__name__))
                finally:
                    if cleanup_instance is not None:
                        try:cleanup_instance.close()
                        except BaseException as error:cleanup_errors.append(error)
                    if journal is not None:
                        try:journal.close()
                        except BaseException as error:cleanup_errors.append(error)
                    try:material_search.reset_client()
                    except BaseException as error:cleanup_errors.append(error)
            if original_error or cleanup_errors:
                failures=([original_error] if original_error is not None else [])+cleanup_errors
                if len(failures)==1:raise failures[0]
                raise BaseExceptionGroup('Original fixture and exact resource cleanup failures',failures)
            def routes():
                case.assertEqual(calls,list(names))
                case.assertEqual([result for _,result in acquisitions],[True,False])
                return {'result_count':len(calls),'expected_count':len(names)}
            evidence.assertion('dedicated_tools_first',routes)
            def duplicates():
                case.assertEqual(calls.count('insert'),1);case.assertEqual(calls.count('switch_alias'),1)
                case.assertEqual(len(sdk_errors),3);case.assertTrue(all(exact for exact,_ in sdk_errors))
                case.assertFalse(exists);case.assertEqual(code,1600)
                return {'submit_count':calls.count('insert'),'resource_count':int(exists),'expected_count':1}
            evidence.assertion('no_duplicate_side_effects',duplicates)
            def identity():
                first,second=[item for item,_ in acquisitions]
                case.assertNotEqual(first.token,second.token)
                case.assertEqual(first.current['lease_token'],first.token)
                with db.tx() as cur:
                    cur.execute("SELECT lease_token FROM material_search_index_state WHERE scope_key='global' AND is_deleted=0")
                    row=cur.fetchone()
                case.assertIsNone(row['lease_token'])
                for _,raw in sdk_errors:case.assertIn(f'[alias={owned["alias"]}]',raw)
                return {'matched_count':len(sdk_errors),'expected_count':3}
            evidence.assertion('original_identity_preserved',identity)
    return run

"""Owned SQL/local object transfers, concurrent cold loads and failure recovery."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

import check_real_machine_expansion as lab
from scripts.real_machine_hooks import DirectToolEvidence
from shared import catalog_encoder_store as cache, db
from shared.catalog_encoder import Encoder
from shared.catalog_training import Spool
from shared.objects import ObjectStore
from shared.runtime_config import value


class EncoderCache(lab.RealMySQL):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory(prefix='encoder-cache-')))
        (self.root/'tmp').mkdir()
        self.enterContext(patch.dict(os.environ,{'XIAOBAI_BOS_BUCKET':'',
            'XIAOBAI_LIBRARY_SEARCH_STATE_CACHE_SECONDS':'.1'}))
        self.store=ObjectStore();self.store.local=self.root/'objects'
        self.enterContext(patch.object(cache,'DATA',self.root))
        self.storage = self.enterContext(patch.object(cache,'ObjectStore',return_value=self.store))
        self.collections = {}
        self.requested = []
        self.evidence = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id':self.root.name}))
        cache.reset();self.addCleanup(cache.reset)

    def tearDown(self):
        # Include every cache lookup, including the two explicitly batched concurrent probes.
        expected, transfers, operations = {
            'test_concurrent_cold_load_transfers_once_and_other_requests_leave_promptly': (49,1,3),
            'test_failure_backoff_keeps_old_encoder_and_recovery_uses_exact_new_object': (21,3,6),
            'test_reference_bounds_reject_before_transfer_and_do_not_return_other_collection': (5,0,5),
            'test_corrupt_object_never_publishes_and_expired_request_does_not_load': (2,1,2),
            'test_collection_lookup_uses_unique_index_with_history': (1,1,1),
        }[self._testMethodName]

        def route():
            self.assertEqual(len(self.requested),expected)
            self.assertEqual(len(self.evidence.calls),operations)
            self.assertTrue(all(row['name'].startswith('catalog_encoder.get') for row in self.evidence.calls))
            return {'matched_count':len(self.requested), 'expected_count':expected}

        def duplicates():
            self.assertEqual(self.storage.call_count,transfers)
            self.assertEqual(list((self.root/'tmp').iterdir()),[])
            return {'submit_count':self.storage.call_count, 'expected_count':transfers}

        def identity():
            self.assertEqual(set(self.requested),set(self.collections))
            with db.tx() as cur:
                cur.execute('SELECT collection_name,encoder_ref FROM material_search_index_builds '
                            'WHERE collection_name IN %s LIMIT 6',(tuple(self.collections),))
                saved={r['collection_name']:db.decode(r['encoder_ref']) for r in cur.fetchall()}
            self.assertEqual(saved,self.collections)
            return {'matched_count':len(saved), 'expected_count':len(self.collections)}

        self.evidence.assertion('dedicated_tools_first',route)
        self.evidence.assertion('no_duplicate_side_effects',duplicates)
        self.evidence.assertion('original_identity_preserved',identity)

    def artifact(self,word):
        spool=Spool(self.root/(db.ident()+'.sqlite'))
        try:
            spool.add({'entity_type':'blueprint','id':'fixture','title':word})
            raw=Encoder(spool.initial_model()).to_bytes()
        finally:spool.close()
        path=self.root/(db.ident()+'.json');path.write_bytes(raw)
        return self.store.put(path)

    def build(self,ref):
        name='owned_encoder_'+db.ident()
        with db.tx() as cur:
            cur.execute('INSERT INTO material_search_index_builds(collection_name,schema_version,analyzer_version,'
                "base_revision,state,encoder_ref) VALUES(%s,3,'owned',1,'ready',%s)",(name,db.encode(ref)))
        self.collections[name]=ref
        return name

    def lookup(self,name,timeout=10):
        self.requested.append(name)
        result=cache.get(name,deadline=monotonic()+timeout)
        self.assertEqual(cache._cached[0],name)
        self.assertIs(cache._cached[1],result)
        return result

    def get(self,name,timeout=10):
        def failure(error):
            codes = {TimeoutError:'encoder_transfer_timeout', ValueError:'encoder_corrupt',
                     RuntimeError:'encoder_unavailable'}
            if type(error) not in codes:
                raise error
            return {'error_code':codes[type(error)],'error_phase':'encoder_load',
                    'reason':codes[type(error)],'side_effect_state':'none','data':{'result_count':0}}
        return self.evidence.call('catalog_encoder.get',lambda:self.lookup(name,timeout),
            lambda result:{'result_category':'loaded','result_count':int(isinstance(result,Encoder))},
            failure=failure,injection_point=self._testMethodName)

    def batch(self,pool,fn,count,reason=None):
        def invoke():
            def probe(index):
                if not reason:
                    return fn(index)
                with self.assertRaisesRegex(RuntimeError,reason):
                    fn(index)
            return list(pool.map(probe,range(count)))
        def summary(results):
            self.assertEqual(len(results),count)
            info={'result_category':'warm' if not reason else 'rejected_batch','result_count':len(results)}
            if reason:
                info['failure']={'error_code':'encoder_busy' if reason=='loading' else 'encoder_backoff',
                                 'error_phase':'encoder_load','side_effect_state':'none',
                                 'reason':'concurrent_probe_rejected'}
            return info
        return self.evidence.call('catalog_encoder.get_batch',invoke,summary,injection_point=self._testMethodName)

    def test_concurrent_cold_load_transfers_once_and_other_requests_leave_promptly(self):
        name=self.build(self.artifact('森林散步'));entered=Event();release=Event();actual=cache.transfer
        def blocked(*args,**kwargs):
            entered.set()
            if not release.wait(5):raise TimeoutError('owned transfer barrier')
            return actual(*args,**kwargs)
        with patch.object(cache,'transfer',side_effect=blocked) as transfer,ThreadPoolExecutor(max_workers=25) as pool:
            first=pool.submit(self.get,name)
            self.assertTrue(entered.wait(3))
            try:
                started=monotonic()
                self.batch(pool,lambda _:self.lookup(name),24,'loading')
                self.assertLess(monotonic()-started,1)
                self.assertEqual(transfer.call_count,1)
            finally:release.set()
            original=first.result(timeout=10)
            for result in self.batch(pool,lambda _:self.lookup(name),24):self.assertIs(result,original)
            self.assertEqual(transfer.call_count,1)
        self.assertEqual(list((self.root/'tmp').iterdir()),[])

    def test_failure_backoff_keeps_old_encoder_and_recovery_uses_exact_new_object(self):
        old=self.build(self.artifact('森林散步'));original=self.get(old)
        new=self.build(self.artifact('城市赛车'));actual=cache.transfer
        with patch.object(cache,'transfer',side_effect=TimeoutError('owned unavailable')) as transfer:
            with self.assertRaises(TimeoutError):self.get(new)
            with ThreadPoolExecutor(max_workers=16) as pool:
                self.batch(pool,lambda _:self.lookup(new),16,'backing off')
            self.assertEqual(transfer.call_count,1)
            self.assertIs(self.get(old),original)
        sleep(.12)
        with patch.object(cache,'transfer',wraps=actual) as transfer:
            replacement=self.get(new)
            self.assertIsNot(replacement,original)
            self.assertNotEqual(replacement.vocabulary,original.vocabulary)
            self.assertEqual(cache._cached[0],new)
            self.assertIs(self.get(new),replacement)
            self.assertEqual(transfer.call_count,1)
        self.assertEqual(list((self.root/'tmp').iterdir()),[])

    def test_reference_bounds_reject_before_transfer_and_do_not_return_other_collection(self):
        for ref in ({'sha256':'a'*64,'size':1,'padding':'x'*20000},
                    {'sha256':'a'*64,'size':value('LIBRARY_SEMANTIC_MODEL_BYTES')+1},
                    {'sha256':'not-a-digest','size':1}, {'sha256':'a'*64,'size':True},None):
            with self.subTest(ref_type=type(ref).__name__):
                cache.reset();name=self.build(ref)
                with patch.object(cache,'transfer',side_effect=AssertionError('invalid reference downloaded')):
                    with self.assertRaisesRegex(RuntimeError,'frozen encoder'):self.get(name)
                self.assertIsNone(cache._cached)

    def test_corrupt_object_never_publishes_and_expired_request_does_not_load(self):
        path=self.root/'corrupt.json';path.write_bytes(b'{"algorithm":"wrong"}')
        name=self.build(self.store.put(path))
        with self.assertRaises(ValueError):self.get(name)
        self.assertIsNone(cache._cached)
        self.assertEqual(list((self.root/'tmp').iterdir()),[])
        cache.reset()
        with patch.object(cache,'transfer',side_effect=AssertionError('expired request downloaded')):
            with self.assertRaisesRegex(RuntimeError,'loading'):
                self.get(name,timeout=-1)

    def test_collection_lookup_uses_unique_index_with_history(self):
        name=self.build(self.artifact('森林散步'))
        with db.tx() as cur:
            cur.executemany('INSERT INTO material_search_index_builds(collection_name,schema_version,analyzer_version,'
                "base_revision,state) VALUES(%s,3,'owned',1,'retired')",[(db.ident(),) for _ in range(1024)])
            sql=('SELECT CASE WHEN OCTET_LENGTH(encoder_ref)<=16384 THEN encoder_ref END AS encoder_ref '
                 'FROM material_search_index_builds WHERE collection_name=%s AND is_deleted=0 LIMIT 1')
            cur.execute('EXPLAIN '+sql,(name,))
            self.assertEqual(cur.fetchone()['key'],'uk_material_search_collection')
            cur.execute('EXPLAIN ANALYZE '+sql,(name,))
            plan='\n'.join(str(next(iter(row.values()))) for row in cur.fetchall())
        self.assertIn('rows=1 loops=1',plan)
        self.get(name)


if __name__ == '__main__':
    import unittest
    unittest.main()

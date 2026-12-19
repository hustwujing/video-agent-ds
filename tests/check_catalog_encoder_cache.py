"""Owned SQL/local object transfers, concurrent cold loads and failure recovery."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import tempfile
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

import check_real_machine_expansion as lab
from shared import catalog_encoder_store as cache, db
from shared.catalog_encoder import Encoder
from shared.catalog_training import Spool
from shared.objects import ObjectStore
from shared.runtime_config import value


class EncoderCache(lab.RealMySQL):
    def setUp(self):
        self.root=Path(self.enterContext(tempfile.TemporaryDirectory(prefix='encoder-cache-')))
        (self.root/'tmp').mkdir()
        self.enterContext(patch.dict(os.environ,{'XIAOBAI_S3_BUCKET':'',
            'XIAOBAI_LIBRARY_SEARCH_STATE_CACHE_SECONDS':'.1'}))
        self.store=ObjectStore();self.store.local=self.root/'objects'
        self.enterContext(patch.object(cache,'DATA',self.root))
        self.enterContext(patch.object(cache,'ObjectStore',return_value=self.store))
        cache.reset();self.addCleanup(cache.reset)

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
        return name

    def get(self,name):return cache.get(name,deadline=monotonic()+10)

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
                def competing(_):
                    started=monotonic()
                    with self.assertRaisesRegex(RuntimeError,'loading'):self.get(name)
                    return monotonic()-started
                elapsed=list(pool.map(competing,range(24)))
                self.assertLess(max(elapsed),1)
                self.assertEqual(transfer.call_count,1)
            finally:release.set()
            original=first.result(timeout=10)
            for _ in range(24):self.assertIs(self.get(name),original)
            self.assertEqual(transfer.call_count,1)
        self.assertEqual(list((self.root/'tmp').iterdir()),[])

    def test_failure_backoff_keeps_old_encoder_and_recovery_uses_exact_new_object(self):
        old=self.build(self.artifact('森林散步'));original=self.get(old)
        new=self.build(self.artifact('城市赛车'));actual=cache.transfer
        with patch.object(cache,'transfer',side_effect=TimeoutError('owned unavailable')) as transfer:
            with self.assertRaises(TimeoutError):self.get(new)
            with ThreadPoolExecutor(max_workers=16) as pool:
                def denied(_):
                    with self.assertRaisesRegex(RuntimeError,'backing off'):self.get(new)
                list(pool.map(denied,range(16)))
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
                cache.get(name,deadline=monotonic()-1)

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

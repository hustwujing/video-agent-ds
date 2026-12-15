"""Offline component verification, not a real Milvus/process acceptance case."""
from pathlib import Path
import tempfile
import unittest
import os
from unittest.mock import patch
from owned_milvus_resources import OwnedMilvusResources, audit_journals, append_failure


class Absent(Exception):
    pass


class ResourceJournal(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1]/'.data')
        self.addCleanup(self.temp.cleanup)
        self.owner=OwnedMilvusResources(self.temp.name,'xiaobai_case_'+'a'*32,'xiaobai_case_alias_'+'b'*32)
        self.addCleanup(self.owner.close)
        self.collection=False;self.alias=None;self.calls=[]

    def describe(self, name):
        self.assertEqual(name,self.owner.alias)
        if self.alias is None:raise Absent(name)
        return {'collection_name':self.alias}

    def has(self, name):
        self.assertEqual(name,self.owner.collection)
        return self.collection

    def absent(self, error, name):
        return isinstance(error,Absent) and str(error)==name

    def drop_alias(self, name):
        self.assertEqual(name,self.owner.alias);self.calls.append(('alias',name));self.alias=None

    def drop_collection(self, name):
        self.assertEqual(name,self.owner.collection);self.calls.append(('collection',name));self.collection=False

    def cleanup(self):
        return self.owner.cleanup(self.has,self.describe,self.drop_alias,self.drop_collection,self.absent)

    def preflight(self):
        self.owner.preflight(self.has,self.describe,self.absent)

    def test_normal_identity_absence_and_original_journal(self):
        self.preflight();self.collection=True;self.owner.alias_intent();self.alias=self.owner.collection
        self.cleanup()
        self.assertFalse(self.has(self.owner.collection))
        with self.assertRaises(Absent):self.describe(self.owner.alias)
        self.owner.record('absence_verified',collection_exists=False,alias_absent_code=1600)
        self.assertEqual(audit_journals(self.temp.name)['state'],'exact_original_objects_absent')
        self.assertEqual(self.calls,[('alias',self.owner.alias),('collection',self.owner.collection)])

    def test_unknown_create_retains_intent_and_exact_cleanup(self):
        self.preflight();self.collection=True  # Accepted create whose response was lost.
        with self.assertRaisesRegex(RuntimeError,'closure unverified'):audit_journals(self.temp.name)
        self.cleanup()
        self.owner.record('absence_verified',collection_exists=False,alias_absent_code=1600)
        self.assertEqual(audit_journals(self.temp.name)['state'],'exact_original_objects_absent')
        self.assertEqual(self.calls,[('collection',self.owner.collection)])

    def test_foreign_existing_collection_never_deleted(self):
        self.collection=True
        with self.assertRaisesRegex(AssertionError,'existed'):self.preflight()
        self.cleanup();self.assertEqual(self.calls,[])
        self.assertEqual(audit_journals(self.temp.name)['state'],'no_mutation_authorized')

    def test_foreign_existing_alias_never_changed_or_deleted(self):
        self.alias='some_other_collection'
        with self.assertRaisesRegex(AssertionError,'existed'):self.preflight()
        self.cleanup();self.assertEqual(self.calls,[])
        self.assertEqual(audit_journals(self.temp.name)['state'],'no_mutation_authorized')

    def test_alias_rebound_elsewhere_is_not_deleted(self):
        self.preflight();self.collection=True;self.owner.alias_intent();self.alias='other'
        with self.assertRaises(ExceptionGroup):self.cleanup()
        self.assertEqual(self.calls,[('collection',self.owner.collection)])
        with self.assertRaisesRegex(RuntimeError,'closure unverified'):audit_journals(self.temp.name)

    def test_cleanup_unknown_not_swallowed_even_if_later_absence(self):
        self.preflight();self.collection=True
        def failed(name):raise TimeoutError('original owned drop unknown')
        with self.assertRaises(ExceptionGroup):
            self.owner.cleanup(self.has,self.describe,self.drop_alias,failed,self.absent)
        self.owner.record('absence_verified',collection_exists=False,alias_absent_code=1600)
        with self.assertRaisesRegex(RuntimeError,'closure unverified'):audit_journals(self.temp.name)

    def test_corrupted_identity_or_truncated_journal_rejected(self):
        self.preflight()
        self.owner.record('absence_verified',collection_exists=False,alias_absent_code=1600)
        original=self.owner.path.read_bytes()
        self.owner.path.write_bytes(original.replace(b'"sequence": 3',b'"sequence": 7'))
        with self.assertRaisesRegex(RuntimeError,'sequence'):audit_journals(self.temp.name)
        self.owner.path.write_bytes(original[:-4])
        with self.assertRaises(ValueError):audit_journals(self.temp.name)

    def test_non_boolean_presence_cannot_authorize_or_prove_absence(self):
        for value in (None,0,1,'false'):
            with self.subTest(value=value),self.assertRaises(ValueError):
                self.owner.preflight(lambda _:value,self.describe,self.absent)
        self.assertFalse(self.owner.authorized)
        self.preflight()
        with self.assertRaises(BaseExceptionGroup) as caught:
            self.owner.cleanup(lambda _:None,self.describe,self.drop_alias,self.drop_collection,self.absent)
        self.assertIsInstance(caught.exception.exceptions[0],ValueError)
        self.assertEqual(self.calls,[])

    def test_original_and_receipt_io_errors_both_retained(self):
        original=TimeoutError('original accepted request');receipt=OSError('local journal unavailable')
        errors=[]
        append_failure(errors,original,lambda:(_ for _ in ()).throw(receipt))
        self.assertEqual(errors,[original,receipt])
        self.preflight()
        with patch.object(self.owner,'record',side_effect=receipt),self.assertRaises(BaseExceptionGroup) as caught:
            self.owner.cleanup(lambda _:(_ for _ in ()).throw(original),self.describe,self.drop_alias,self.drop_collection,self.absent)
        self.assertEqual(list(caught.exception.exceptions),[original,receipt])
        self.assertEqual(self.calls,[])

    def test_hook_preserves_method_and_client_failures_and_always_closes(self):
        # Deliberate offline doubles: verify finally control flow, not remote truth.
        from v6_milvus_hooks import owned_milvus_evidence
        from shared import material_search
        from pymilvus.exceptions import MilvusException
        class Evidence:
            def __init__(self,*args,**kwargs):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def call(self,operation,callback,summary,**kwargs):return callback()
        class Client:
            def has_collection(self,**kwargs):return False
            def describe_alias(self,alias,**kwargs):raise MilvusException(code=1600,message='[alias='+alias+']')
        original=RuntimeError('original test failure')
        reconnect=OSError('fixture reconnect failure')
        journals=[]
        class Journal(OwnedMilvusResources):
            def __init__(journal,*args):super().__init__(*args);journals.append(journal)
        self.name='offline-fixture'
        @owned_milvus_evidence
        def fail(case):
            material_search.create_collection('xiaobai_case_'+'c'*32)
            raise original
        with patch.dict(os.environ,{'XIAOBAI_DATA':self.temp.name,'XIAOBAI_MILVUS_URI':'http://127.0.0.1:19530',
             'XIAOBAI_MILVUS_DATABASE':'default','XIAOBAI_MILVUS_ALIAS':'xiaobai_case_alias_'+'d'*32}), \
             patch('v6_milvus_hooks.DirectToolEvidence',Evidence),patch('v6_milvus_hooks.OwnedMilvusResources',Journal), \
             patch.object(material_search,'create_collection',return_value=None), \
             patch.object(material_search,'client',return_value=Client()),patch('v6_milvus_hooks.cleanup_client',side_effect=reconnect), \
             patch.object(material_search,'reset_client') as reset,self.assertRaises(BaseExceptionGroup) as caught:
            fail(self)
        self.assertIs(caught.exception.exceptions[0],original)
        self.assertIn(reconnect,caught.exception.exceptions)
        reset.assert_called_once()
        self.assertEqual(len(journals),1)
        with self.assertRaises(OSError):os.fstat(journals[0].fd)
        with self.assertRaisesRegex(RuntimeError,'closure unverified'):audit_journals(Path(self.temp.name)/'milvus-owned')

    def test_hook_cleanup_stays_original_after_foreign_env_and_cache_reset(self):
        from v6_milvus_hooks import owned_milvus_evidence
        from shared import material_search
        from pymilvus.exceptions import MilvusException
        class Evidence:
            def __init__(self,*args,**kwargs):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def call(self,operation,callback,summary,**kwargs):return callback()
        class Client:
            def __init__(client):client.closed=False;client.exists=False;client.drops=[]
            def has_collection(client,**kwargs):return client.exists
            def describe_alias(client,alias,**kwargs):raise MilvusException(code=1600,message='[alias='+alias+']')
            def drop_collection(client,collection_name,**kwargs):client.drops.append(collection_name);client.exists=False
            def close(client):client.closed=True
        original=RuntimeError('original method failed after reset')
        first=Client();last=Client()
        original_cached=getattr(material_search._local,'client',None)
        self.addCleanup(setattr,material_search._local,'client',original_cached)
        material_search._local.client=first
        self.name='offline-fixture'
        @owned_milvus_evidence
        def fail(case):
            with patch.dict(os.environ,{'XIAOBAI_MILVUS_URI':'http://127.0.0.1:19530',
                 'XIAOBAI_MILVUS_DATABASE':'default','XIAOBAI_MILVUS_ALIAS':'xiaobai_case_alias_'+'e'*32}):
                material_search.create_collection('xiaobai_case_'+'f'*32)
                last.exists=True
            material_search.reset_client()  # Indexer.close's real cache reset path.
            raise original
        with patch.dict(os.environ,{'XIAOBAI_DATA':self.temp.name,'XIAOBAI_MILVUS_URI':'https://foreign.invalid',
             'XIAOBAI_MILVUS_DATABASE':'foreign','XIAOBAI_MILVUS_TOKEN_FILE':'/must/not/read'}), \
             patch('v6_milvus_hooks.DirectToolEvidence',Evidence), \
             patch.object(material_search,'create_collection',return_value=None), \
             patch('pymilvus.MilvusClient',return_value=last) as factory,self.assertRaises(RuntimeError) as caught:
            fail(self)
        self.assertIs(caught.exception,original)
        factory.assert_called_once_with(uri='http://127.0.0.1:19530',db_name='default',timeout=5)
        self.assertTrue(first.closed);self.assertTrue(last.closed)
        self.assertEqual(last.drops,['xiaobai_case_'+'f'*32])
        self.assertEqual(audit_journals(Path(self.temp.name)/'milvus-owned')['state'],'exact_original_objects_absent')

    def test_record_budget_and_symlink_refused(self):
        for _ in range(31):self.owner.record('bounded_probe')
        with self.assertRaisesRegex(RuntimeError,'record limit'):self.owner.record('overflow')
        original=self.owner.path;target=original.with_suffix('.saved');original.rename(target);original.symlink_to(target)
        with self.assertRaises(RuntimeError):audit_journals(self.temp.name)


if __name__=='__main__':unittest.main(verbosity=2)

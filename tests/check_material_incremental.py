"""Real MySQL and Milvus; owned collections, injected lease/RPC timing faults."""
import os
import unittest
from unittest.mock import patch
from shared import db, materials, material_indexer, material_search


class MaterialIncremental(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.environ.get('XIAOBAI_DB_NAME','').startswith('xiaobai_claim_check_incremental_'):
            raise RuntimeError('Owned incremental database required')

    def setUp(self):
        self.created=[]
        self.alias='xiaobai_incremental_test_'+db.ident()[:12]
        env=patch.dict(os.environ,{'XIAOBAI_MILVUS_ALIAS':self.alias});env.start();self.addCleanup(env.stop)
        original=material_search.create_collection
        def create(name):
            self.created.append(name)
            return original(name)
        wrapper=patch.object(material_search,'create_collection',side_effect=create);wrapper.start();self.addCleanup(wrapper.stop)
        self.addCleanup(self.cleanup_remote)
        with db.tx() as cur:
            for table in ('material_search_index_builds','material_search_documents','material_release_changes','material_item_versions','material_item_files','material_version_usage','material_field_values','material_items'):
                cur.execute('DELETE FROM '+table)
            cur.execute("UPDATE material_release_state SET current_revision=0,search_document_count=0,search_checksum='0000000000000000' WHERE scope_key='global'")
            cur.execute("UPDATE material_search_index_state SET active_collection=NULL,base_change_id=0,applied_change_id=0,applied_revision=0,lease_token=NULL,lease_until=NULL,state='empty',schema_version=0,rebuild_requested=0,last_full_rebuild_at=NULL WHERE scope_key='global'")
        self.indexer=material_indexer.Indexer();self.assertTrue(self.indexer.acquire())
        self.addCleanup(self.indexer.close)
        material_search._state_cache=None

    def cleanup_remote(self):
        try:
            aliases=material_search.client().list_aliases(timeout=material_search.timeout()).get('aliases',[])
            if self.alias in aliases:material_search.client().drop_alias(alias=self.alias,timeout=material_search.timeout())
        finally:
            for name in self.created:
                if material_search.has_collection(name):material_search.drop_collection(name)
            material_search.reset_client();material_search._state_cache=None

    def release(self,item=None,keys=('hero',),title='新版中文素材',deleted=False):
        with db.tx() as cur:
            state=materials.locked_state(cur);revision=state['current_revision']+1
            if item is None:
                identity=db.ident()
                cur.execute("INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,file_index,file_count,size_bytes,revision) "
                            "VALUES(%s,'character',%s,%s,%s,'','[]','ready','{}','{}','[]',0,0,%s)",(identity,identity,identity,title,revision))
                item=cur.lastrowid;version=1
            else:
                cur.execute('SELECT current_version FROM material_items WHERE id=%s',(item,))
                version=cur.fetchone()['current_version']+(0 if deleted else 1)
            cur.execute('UPDATE material_items SET current_version=%s,revision=%s,is_deleted=%s WHERE id=%s',(version,revision,deleted,item))
            descriptor={'kind':'character','title':title,'description':'测试素材','tags':[],'readiness':'ready','metadata':{},'file_index':[],
                'package_ref':{},'search_documents':[{'entity_type':'character','id':key,'title':title} for key in keys]}
            materials.record_item_version(cur,descriptor,item,version,revision,'delete' if deleted else 'upsert')
            materials.update_search_projection(cur,state,item,version,None if deleted else descriptor)
            materials.record_release(cur,revision)
        return item,material_search.index_documents(descriptor,item,version,revision)

    def state(self):return self.indexer.index_state()

    def live(self):
        material_search._state_cache=None
        return {row['id']:row for row in material_search.candidates('',limit=20)}

    def assert_reconciled(self):
        state=self.state();self.assertTrue(self.indexer.reconcile(state))
        target=self.indexer.target()
        self.assertEqual((state['applied_change_id'],state['applied_revision']),(target['change_id'],target['current_revision']))

    def test_add_modify_delete_recreate_and_late_old_writes(self):
        item,old_docs=self.release(keys=('hero','removed-child'),title='旧版中文素材')
        self.indexer.full_rebuild();collection=self.state()['active_collection']
        self.release(item,keys=('hero','new-child'));other,_=self.release(keys=('other',))
        self.assertTrue(self.indexer.apply_active())
        self.assertEqual(self.state()['active_collection'],collection)
        self.assertEqual(set(self.live()),{'hero','new-child','other'})
        self.assertEqual(self.live()['hero']['_material_item_version'],2)
        self.release(item,deleted=True);self.indexer.apply_active()
        self.assertEqual(set(self.live()),{'other'})
        material_search.upsert(collection,old_docs)  # former leader completes after deletion
        self.assertEqual(set(self.live()),{'other'})
        self.indexer.sweep_obsolete()
        self.release(item,keys=('hero',),title='删除后重建的新版本');self.indexer.apply_active()
        material_search.delete_obsolete(collection,[{'id':item,'current_version':2,'is_deleted':1}])
        material_search.upsert(collection,old_docs)  # same logical doc key cannot overwrite v3
        self.assertEqual(self.live()['hero']['_material_item_version'],3)
        self.assertNotIn('removed-child',self.live())
        self.indexer.obsolete_after=0
        self.indexer.sweep_obsolete();self.assert_reconciled()
        self.assertEqual(material_search.collection_count(collection),len(self.live()))
        self.assertEqual({row['id'] for row in material_search.candidates('素材',limit=20)},{'hero','other'})

    def test_full_snapshot_position_switch_then_catch_up_and_release_old(self):
        item,_=self.release(keys=('stable',));removed,_=self.release(keys=('deleted-during-build',))
        self.indexer.full_rebuild();previous=self.state()['active_collection'];start=self.state()['applied_change_id']
        create=material_search.create_collection
        def arrivals(name):
            create(name)
            self.release(item,keys=('stable','added-child'))
            self.release(removed,deleted=True)
            self.release(keys=('new-material',))
        with patch.object(material_search,'create_collection',side_effect=arrivals):self.indexer.full_rebuild()
        state=self.state();self.assertNotEqual(state['active_collection'],previous)
        self.assertEqual((state['base_change_id'],state['applied_change_id']),(start,start))
        self.assertGreater(self.indexer.target()['change_id'],start)
        self.indexer.apply_active()
        self.assertEqual(set(self.live()),{'stable','added-child','new-material'})
        self.assert_reconciled()
        with db.tx() as cur:
            cur.execute("UPDATE material_search_index_builds SET retired_at=NOW(6)-INTERVAL 2 DAY WHERE collection_name=%s",(previous,))
        self.indexer.release_retired()
        loaded=str(material_search.client().get_load_state(collection_name=previous,timeout=5)['state']).lower()
        self.assertNotIn('loaded',loaded)
        self.assertEqual(set(self.live()),{'stable','added-child','new-material'})

    def test_cursor_not_advanced_on_unknown_write_and_takeover_replays_idempotently(self):
        item,_=self.release();self.indexer.full_rebuild();before=self.state()['applied_change_id']
        self.release(item,title='需要重试的新版本')
        upsert=material_search.upsert
        def unknown(name,documents):
            upsert(name,documents)
            raise TimeoutError('owned fault after server accepted')
        with patch.object(material_search,'upsert',side_effect=unknown):
            with self.assertRaises(TimeoutError):self.indexer.apply_active()
        self.assertEqual(self.state()['applied_change_id'],before)
        with db.tx() as cur:cur.execute("UPDATE material_search_index_state SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE scope_key='global'")
        replacement=material_indexer.Indexer();self.assertTrue(replacement.acquire());self.addCleanup(replacement.close)
        self.assertTrue(replacement.apply_active())
        with self.assertRaises(material_indexer.LeaseLost):self.indexer.apply_active()
        self.assertEqual(self.live()['hero']['_material_item_version'],2)
        self.indexer=replacement;self.assert_reconciled()
        self.assertEqual(material_search.collection_count(self.state()['active_collection']),1)

    def test_bounded_batches_persist_shared_cursor_and_only_confirm_complete_revision(self):
        item,_=self.release();self.indexer.full_rebuild();initial=self.state()
        for number in range(12):self.release(item,title='批次版本 '+str(number))
        target=self.indexer.target()
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_INDEX_CHANGE_BATCH_SIZE':'10'}):
            self.indexer.apply_active();partial=self.state()
            self.assertLess(partial['applied_change_id'],target['change_id'])
            self.assertEqual(partial['applied_revision'],initial['applied_revision'])
            self.assertEqual(partial['base_change_id'],initial['base_change_id'])
            self.assertEqual(partial['last_full_rebuild_at'],initial['last_full_rebuild_at'])
            self.indexer.apply_active()
        self.assert_reconciled()
        self.assertEqual(self.live()['hero']['_material_item_version'],13)
        self.assertEqual(len(self.created),1)

    def test_lease_loss_after_remote_write_cannot_advance_shared_cursor(self):
        item,_=self.release();self.indexer.full_rebuild();before=self.state()['applied_change_id']
        self.release(item)
        replacement=material_indexer.Indexer();self.addCleanup(replacement.close)
        upsert=material_search.upsert
        def takeover(name,documents):
            upsert(name,documents)
            with db.tx() as cur:cur.execute("UPDATE material_search_index_state SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE scope_key='global'")
            self.assertTrue(replacement.acquire())
        with patch.object(material_search,'upsert',side_effect=takeover):
            with self.assertRaises(material_indexer.LeaseLost):self.indexer.apply_active()
        self.assertEqual(self.state()['applied_change_id'],before)
        replacement.apply_active();self.indexer=replacement;self.assert_reconciled()

    def test_weekly_schedule_does_not_rebuild_for_an_ordinary_release(self):
        item,_=self.release();self.indexer.full_rebuild()
        self.release(item)
        self.assertFalse(self.indexer.should_rebuild(self.state()))
        with db.tx() as cur:cur.execute("UPDATE material_search_index_state SET last_full_rebuild_at=NOW(6)-INTERVAL 8 DAY WHERE scope_key='global'")
        self.assertTrue(self.indexer.should_rebuild(self.state()))


if __name__=='__main__':unittest.main(verbosity=2)

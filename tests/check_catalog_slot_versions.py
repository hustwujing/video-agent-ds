"""Real SQL: browse slots come from the returned immutable material version."""
import os
from todos_slot_evidence import slot_reads
from unittest.mock import patch

import check_real_machine_expansion as lab
from shared import catalog_service, db, material_search, materials


class CatalogSlotVersions(lab.RealMySQL):
    def descriptor(self, role='旧版主演'):
        return {'kind':'blueprint','entity_id':'template','title':'模板','metadata':{'slots':[
            {'slot_id':'actor','layer_kind':'primary_cast','role_name':role,'private':'DO_NOT_COPY'},
            {'slot_id':'room','layer_kind':'environment','role_name':'房间'}]}}

    def publish(self, descriptor, *, item=None, version=1):
        item=item or int(db.ident()[:12],16)
        with db.tx() as cur:
            cur.execute('INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor) VALUES(%s,%s,1,%s)',
                        (item,version,db.encode(descriptor)))
        doc=materials.indexed_document(materials.search_documents(descriptor)[0])
        doc.update(_material_item_id=item,_material_item_version=version)
        return doc

    @slot_reads('sizes','body')
    def test_browse_restores_actor_and_environment_without_mixing_current_version(self):
        first=self.publish(self.descriptor())
        self.publish(self.descriptor('新版主演'),item=first['_material_item_id'],version=2)
        original_hash=materials.document_hash(first)
        with patch.object(material_search,'candidates',return_value=[first]):
            result=catalog_service.search('',['blueprint'])
        slots=result['results'][0]['slots']
        self.assertEqual([slot['role_name'] for slot in slots],['旧版主演','房间'])
        self.assertEqual(slots[0].keys(),{'slot_id','layer_kind','role_name'})
        self.assertNotIn('DO_NOT_COPY',str(result))
        self.assertEqual(materials.document_hash(first),original_hash)

    @slot_reads('search')
    def test_empty_query_only_and_index_only_rows_do_not_hydrate_metadata(self):
        with patch.object(material_search,'candidates',return_value=[]), \
                patch.object(catalog_service,'add_slots',side_effect=AssertionError('query hydrated slots')):
            catalog_service.search('非空检索',['blueprint'])
        row={'entity_type':'blueprint','id':'index-only','is_index_only':True}
        with patch.object(db,'tx',side_effect=AssertionError('index-only read SQL')):
            catalog_service.add_slots([row],[])

    @slot_reads('sizes','body','sizes','body')
    def test_absent_and_null_slot_lists_are_empty(self):
        for metadata in ({},{'slots':None}):
            with self.subTest(metadata=metadata):
                doc=self.publish({'kind':'blueprint','entity_id':'empty','title':'空模板','metadata':metadata})
                with patch.object(material_search,'candidates',return_value=[doc]):
                    self.assertEqual(catalog_service.search('',['blueprint'])['results'][0]['slots'],[])

    @slot_reads('sizes','sizes')
    def test_page_and_document_budgets_fail_before_body_query(self):
        descriptor=self.descriptor('大'*2000)
        doc=self.publish(descriptor)
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_SEARCH_DOCUMENT_BYTES':'4096'}), \
                patch.object(material_search,'candidates',return_value=[doc]):
            with self.assertRaisesRegex(ValueError,'byte budget'):
                catalog_service.search('',['blueprint'])
        docs=[self.publish(self.descriptor('大'*1000)) for _ in range(25)]
        rows=[{'entity_type':'blueprint','id':doc['id']} for doc in docs]
        # Distinct identifiers ensure the batch covers all page versions.
        for number,(row,doc) in enumerate(zip(rows,docs)):
            row['id']=doc['id']=str(number)
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_SEARCH_PAYLOAD_BYTES':'65536'}):
            with self.assertRaisesRegex(ValueError,'byte budget'):
                catalog_service.add_slots(rows,docs)

    @slot_reads('sizes')
    def test_missing_exact_version_never_falls_back_to_new_version(self):
        doc=self.publish(self.descriptor())
        self.publish(self.descriptor('新'),item=doc['_material_item_id'],version=2)
        with db.tx() as cur:
            cur.execute('UPDATE material_item_versions SET is_deleted=1 WHERE item_id=%s AND item_version=1',
                        (doc['_material_item_id'],))
        with patch.object(material_search,'candidates',return_value=[doc]):
            with self.assertRaisesRegex(ValueError,'version unavailable'):
                catalog_service.search('',['blueprint'])

    @slot_reads('explain')
    def test_slot_reads_use_exact_unique_version_keys(self):
        docs=[self.publish(self.descriptor()) for _ in range(4)]
        pairs=tuple((doc['_material_item_id'],doc['_material_item_version']) for doc in docs)
        with db.connect() as conn,conn.cursor() as cur:
            cur.execute('EXPLAIN SELECT item_id,item_version,OCTET_LENGTH(JSON_EXTRACT(descriptor,%s)) '
                'FROM material_item_versions FORCE INDEX(uk_material_item_version) '
                'WHERE (item_id,item_version) IN %s AND is_deleted=0 LIMIT %s',('$.metadata.slots',pairs,len(pairs)))
            plan=cur.fetchone()
        self.assertEqual(plan['key'],'uk_material_item_version')
        self.assertEqual(plan['type'],'range')
        self.assertLessEqual(plan['rows'],4)


if __name__ == '__main__':
    import unittest
    unittest.main()

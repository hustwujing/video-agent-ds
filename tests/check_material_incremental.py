"""Real MySQL and Milvus; owned collections, injected lease/RPC timing faults."""
import os
import unittest
from unittest.mock import patch
from shared import db, materials, material_indexer, material_search, catalog_encoder_store, catalog_service


class MaterialIncremental(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.environ.get('XIAOBAI_DB_NAME','').startswith('xiaobai_claim_check_incremental_'):
            raise RuntimeError('Owned incremental database required')

    def setUp(self):
        catalog_encoder_store.reset()
        self.created=[]
        self.alias='xiaobai_incremental_test_'+db.ident()
        env=patch.dict(os.environ,{'XIAOBAI_MILVUS_ALIAS':self.alias});env.start();self.addCleanup(env.stop)
        from incremental_evidence import index_calls
        self.enterContext(index_calls(self))
        with db.tx() as cur:
            for table in ('material_search_index_builds','material_search_documents','material_release_changes','material_item_versions','material_item_files','material_version_usage','material_field_values','material_items'):
                cur.execute('DELETE FROM '+table)
            cur.execute("UPDATE material_release_state SET current_revision=0,search_document_count=0,search_checksum='0000000000000000' WHERE scope_key='global'")
            cur.execute("UPDATE material_search_index_state SET active_collection=NULL,base_change_id=0,applied_change_id=0,applied_revision=0,lease_token=NULL,lease_until=NULL,state='empty',schema_version=0,rebuild_requested=0,last_full_rebuild_at=NULL WHERE scope_key='global'")
        self.indexer=material_indexer.Indexer();self.assertTrue(self.indexer.acquire())
        self.addCleanup(self.indexer.close)
        material_search._state_cache=None

    def release(self,item=None,keys=('hero',),title='新版中文素材',deleted=False,documents=None,metadata=None):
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
            descriptor={'kind':'character','title':title,'description':'测试素材','tags':[],'readiness':'ready','metadata':metadata or {},'file_index':[],
                'package_ref':{},'search_documents':documents if documents is not None else
                [{'entity_type':'character','id':key,'title':title} for key in keys]}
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

    def test_real_browse_restores_exact_template_slots_outside_milvus_payload(self):
        slots=[{'slot_id':'actor','layer_kind':'primary_cast','role_name':'演员','private':'not returned'},
               {'slot_id':'prop','layer_kind':'prop','role_name':'花束'}]
        doc={'entity_type':'blueprint','id':'slot-template','title':'双人舞台','required_slots':['actor','prop'],
             'full_metadata':{'slots':slots}}
        self.release(documents=[doc],metadata={'slots':slots})
        self.indexer.full_rebuild()
        material_search._state_cache=None
        raw=material_search.candidates('',['blueprint'],limit=5)
        self.assertEqual(len(raw),1)
        self.assertNotIn('full_metadata',raw[0])
        result=catalog_service.search('',['blueprint'])
        self.assertEqual(result['results'][0]['slots'],[
            {'slot_id':'actor','layer_kind':'primary_cast','role_name':'演员'},
            {'slot_id':'prop','layer_kind':'prop','role_name':'花束'}])
        self.assertNotIn('private',str(result))
        self.assert_reconciled()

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
        def check_alias(version):
            result=material_search.client().search(
                collection_name=self.alias, data=['豆包'], anns_field='sparse', limit=1,
                output_fields=['item_id','item_version'], search_params={'metric_type':'BM25'},
                consistency_level='Strong', timeout=material_search.timeout())
            row=result[0][0]['entity']
            self.assertEqual((row['item_id'],row['item_version']),(item,version))

        item,_=self.release(keys=('stable',),title='豆包版本 X')
        removed,_=self.release(keys=('deleted-during-build',))
        self.indexer.full_rebuild();previous=self.state()['active_collection'];start=self.state()['applied_change_id']
        check_alias(1)
        create=material_search.create_collection
        def arrivals(name):
            create(name)
            self.release(item,keys=('stable','added-child'),title='豆包版本 Y')
            self.release(removed,deleted=True)
            added,_=self.release(keys=('new-material',))
            created.append(added)
        created=[]
        with patch.object(material_search,'create_collection',side_effect=arrivals):self.indexer.full_rebuild()
        state=self.state();self.assertNotEqual(state['active_collection'],previous)
        self.assertEqual((state['base_change_id'],state['applied_change_id']),(start,start))
        self.assertGreater(self.indexer.target()['change_id'],start)
        check_alias(1)
        self.indexer.apply_active()
        check_alias(2)
        self.assertEqual(set(self.live()),{'stable','added-child','new-material'})
        self.assert_reconciled()
        with db.tx() as cur:
            cur.execute("UPDATE material_search_index_builds SET retired_at=NOW(6)-INTERVAL 2 DAY WHERE collection_name=%s",(previous,))
        self.indexer.release_retired()
        loaded=str(material_search.client().get_load_state(collection_name=previous,timeout=5)['state']).lower()
        self.assertNotIn('loaded',loaded)
        self.assertEqual(set(self.live()),{'stable','added-child','new-material'})
        self.release(item,deleted=True)
        self.release(created[0],deleted=True)
        self.indexer.apply_active()
        self.assertEqual(self.live(),{})
        self.assert_reconciled()
        self.assertEqual(material_search.collection_checksum(state['active_collection']),(0,'0000000000000000'))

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

    def test_semantic_recall_relevance_gate_and_exact_encoder_survive_incremental_changes(self):
        documents = [
            {'entity_type':'blueprint','id':'argument','title':'办公室质问','summary':'打工人当面对质，愤怒互怼。'},
            {'entity_type':'blueprint','id':'dance','title':'热舞卡点','summary':'双人跳舞，跟随鼓点快速切镜。'},
            {'entity_type':'blueprint','id':'rain','title':'雨中告白','summary':'浪漫唯美，情侣追爱。'},
        ]
        self.release(documents=documents)
        # A fresh owned alias deliberately does not exist. Assert that this is
        # the sole expected SDK error; successful output cannot hide another RPC failure.
        start = len(self.sdk_errors)
        self.indexer.full_rebuild()
        first_alias = self.sdk_errors[start:]
        self.assertEqual(len(first_alias),1)
        exact, message = first_alias[0]
        self.assertTrue(exact)
        self.assertIn('alias not found',message)
        self.assertIn(self.alias,message)
        original = self.state()['active_collection']
        material_search._state_cache = None
        reply = catalog_service.search('社畜向甲方讨说法',['blueprint'])
        self.assertEqual(reply['results'][0]['id'],'argument')
        self.assertTrue(any('语义' in reason for reason in reply['results'][0]['match_reasons']))
        self.assertEqual(catalog_service.search('量子发动机保险精算建筑招标',['blueprint'])['results'],[])
        with db.tx() as cur:
            cur.execute('SELECT encoder_ref FROM material_search_index_builds WHERE collection_name=%s',(original,))
            ref = db.decode(cur.fetchone()['encoder_ref'])
        self.release(documents=[{'entity_type':'blueprint','id':'new','title':'全新独特素材名称'}])
        self.indexer.apply_active()
        catalog_encoder_store.reset()  # force a second process-equivalent immutable download
        self.assertEqual(catalog_service.search('全新独特素材名称',['blueprint'])['results'][0]['id'],'new')
        self.assertEqual(self.state()['active_collection'],original)
        with db.tx() as cur:
            cur.execute('SELECT encoder_ref FROM material_search_index_builds WHERE collection_name=%s',(original,))
            self.assertEqual(db.decode(cur.fetchone()['encoder_ref']),ref)

    def test_payload_budget_rejects_before_body_fetch_and_preserves_active_cursor(self):
        docs=[{'entity_type':'character','id':str(i),'title':'大字段素材','unused':'x'*40000} for i in range(2)]
        self.release(documents=docs)
        self.indexer.full_rebuild()
        before=self.state()
        material_search._state_cache=None
        query=material_search.client().query
        outputs=[]
        def inspect(*args,**kwargs):
            outputs.append(kwargs.get('output_fields',[]))
            return query(*args,**kwargs)
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_SEARCH_PAYLOAD_BYTES':'65536'}), \
                patch.object(material_search.client(),'query',side_effect=inspect):
            with self.assertRaisesRegex(RuntimeError,'payload byte budget'):
                material_search.candidates('',limit=20)
        self.assertTrue(outputs)
        self.assertTrue(all('payload' not in fields for fields in outputs))
        self.assertEqual(self.state()['applied_change_id'],before['applied_change_id'])
        self.assertEqual(self.state()['active_collection'],before['active_collection'])

    @unittest.skipUnless(os.environ.get('XIAOBAI_TEST_CATALOG_CORPUS'), 'Explicit private corpus fixture required')
    def test_published_corpus_quality_through_real_shared_search(self):
        import json
        import time
        from pathlib import Path
        fixture=Path(os.environ['XIAOBAI_TEST_CATALOG_CORPUS'])
        if fixture.stat().st_size>64*1024**2:
            raise RuntimeError('Quality corpus fixture exceeds byte bound')
        documents=[]
        with fixture.open() as stream:
            for line in stream:
                documents.append(json.loads(line))
                if len(documents)>10000:
                    raise RuntimeError('Quality corpus fixture exceeds document bound')
        reference=Path(os.environ['XIAOBAI_TEST_CATALOG_REFERENCE'])
        if reference.stat().st_size>1024*1024:
            raise RuntimeError('Reference fixture exceeds byte bound')
        expected=json.loads(reference.read_text())
        self.assertTrue(0<len(expected['results'])<=100)
        self.assertEqual(len(documents),expected['documents'])
        for start in range(0,len(documents),128):
            self.release(documents=documents[start:start+128])
            self.indexer.renew()
        started=time.monotonic()
        self.indexer.full_rebuild()
        elapsed=time.monotonic()-started
        material_search._state_cache=None
        comparisons=[]
        for case in expected['results']:
            started=time.monotonic()
            reply=catalog_service.search(case['query'],[case['kind']],top_k=5)
            actual=[row['id'] for row in reply['results']]
            comparisons.append({'kind':case['kind'],'source':case['source'],'actual':actual,
                'top1_equal':case['source'][:1]==actual[:1],
                'seconds':round(time.monotonic()-started,4)})
        report={'documents':len(documents),'build_seconds':round(elapsed,3),'queries':len(comparisons),
                'top1_equal':sum(row['top1_equal'] for row in comparisons),'results':comparisons}
        from shared.settings import DATA
        (DATA/'real-machine-evidence'/'incremental'/(self.alias+'-quality.json')).write_text(json.dumps(report,ensure_ascii=False,indent=2))
        self.assertEqual(report['top1_equal'],report['queries'])
        expected_count=sum(len(row['source']) for row in comparisons)
        retained=sum(len(set(row['source'])&set(row['actual'])) for row in comparisons)
        self.assertGreaterEqual(retained/max(1,expected_count),.9)
        self.assert_reconciled()


    def test_optional_embeddings_cross_instance_dedup_and_rebuild_identity(self):
        from catalog_embedding_lab import gateway
        from shared import catalog_embeddings
        from concurrent.futures import ThreadPoolExecutor
        from time import monotonic

        with gateway(maximum=6) as calls:
            item,_=self.release(keys=('ink',),title='墨砚')
            self.release(keys=('other',),title='铜镜')
            self.indexer.full_rebuild()
            original=self.state()
            self.assertEqual(len(calls),1)
            self.assertEqual(set(calls[0][1]),{'墨砚','铜镜'})
            for _ in range(2):
                catalog_encoder_store.reset()
                reply=catalog_service.search('天鹅座',['character'])
                self.assertEqual([row['id'] for row in reply['results']],['ink'])
                self.assertIn('稠密语义',' '.join(reply['results'][0]['match_reasons']))
            self.assertEqual(len(calls),2)
            self.release(item,keys=('ink',),title='新版本')
            self.indexer.apply_active()
            self.assertEqual(self.state()['active_collection'],original['active_collection'])
            self.assertEqual(calls[-1][1],['新版本'])
            config=catalog_embeddings.profile()
            def request():
                return catalog_embeddings.vectors(config,'query',['并发'],monotonic()+5)
            with ThreadPoolExecutor(max_workers=4) as pool:
                values=list(pool.map(lambda _:request(),range(4)))
            self.assertTrue(any(result[0] for result in values))
            self.assertTrue(request()[0])
            for _ in range(2):
                self.assertEqual(catalog_embeddings.vectors(config,'query',['断开'],monotonic()+5),[None])
            self.assertEqual(catalog_embeddings.vectors(config,'query',['超额'],monotonic()+5),[None])
            self.assertEqual(len(calls),5)
            self.assertEqual(len({key for key,_ in calls}),5)
            self.assertEqual(catalog_service.search('铜镜',['character'])['results'][0]['id'],'other')
            self.assertEqual(len(calls),5)
            with db.tx() as cur:
                cur.execute("SELECT charged FROM material_embedding_budget WHERE scope_key='global'")
                self.assertEqual(cur.fetchone()['charged'],6)
                cur.execute('SELECT request_id,provider_id,vector_bytes,state,error_code,input_hash '
                            'FROM material_embedding_inputs ORDER BY id LIMIT 7')
                rows=cur.fetchall()
                self.assertEqual(len(rows),6)
                self.assertEqual({row['request_id'] for row in rows},{key for key,_ in calls})
                unknown=rows[-1]
                self.assertEqual((unknown['request_id'],unknown['state'],unknown['error_code'],unknown['vector_bytes']),
                                 (calls[-1][0],'unknown','embedding_transport',None))
                self.assertTrue(all(len(row['vector_bytes'])==16 and row['provider_id'] for row in rows[:-1]))
                cur.execute('EXPLAIN ANALYZE SELECT input_hash,vector_bytes FROM material_embedding_inputs '
                            'WHERE input_hash=%s LIMIT 64',(rows[0]['input_hash'],))
                plan=next(iter(cur.fetchone().values()))
                self.assertIn('actual time',plan)
                self.assertIn('rows=1 loops=1',plan)
                cur.execute('EXPLAIN SELECT id FROM material_embedding_inputs WHERE request_id=%s '
                            'AND item_position>=0 AND item_position<2 FOR UPDATE',(calls[0][0],))
                self.assertEqual(cur.fetchone()['key'],'uk_embedding_request_position')
            with patch.dict(os.environ,{'XIAOBAI_LIBRARY_EMBEDDING_MODEL':'lab-v2'}):
                self.assertTrue(self.indexer.should_rebuild(self.state()))
                self.assertEqual(catalog_service.search('天鹅座',['character'])['results'],[])
                self.assertEqual(len(calls),5)


    def test_work_title_cloud_views_and_stable_library_pages(self):
        from time import monotonic
        from api import materials as library, studio
        cards = {}
        for i, name in enumerate(('海星', '松鼠', '雨燕')):
            key = 'char_sky_' + str(i)
            url = f'https://i1.hdslb.com/bfs/archive/poses/bird_{i}.png'
            metadata = dict(canonical_name=name, aliases=['晴空'+name], asset_readiness='ready',
                retrieval=dict(trigger_scenarios=['用户明确要求《晴空》中的角色']), views=[dict(cloud_asset_id=url)])
            docs = materials.search_documents(dict(kind='character',title=name,entity_id=key,metadata=metadata))
            item,_ = self.release(title=name,documents=docs,metadata=metadata)
            with db.tx() as cur:
                cur.execute('UPDATE material_items SET metadata=%s,entity_id=%s WHERE id=%s',(db.encode(metadata),key,item))
            cards[key] = url
        self.indexer.full_rebuild()
        material_search._state_cache=None
        query = '晴空'
        result = catalog_service.search(query,['character'])['results']
        self.assertEqual({row['id'] for row in result},set(cards))
        for row in result:
            self.assertTrue(row['has_ready_media'] and row['has_cloud_media'])
            self.assertFalse(row.get('preview_url'))
            detail,ident,version = catalog_service.get_located('character',row['id'])
            pinned = catalog_service.get_version('character',row['id'],ident,version)
            self.assertTrue(detail['has_ready_media'] and pinned['has_cloud_media'])
        for listing,field in [(library.listing,'entity_id'),(studio.catalog,'id')]:
            cursor = None
            found = {}
            for _ in range(3):
                page = listing(q=query,kind='character',page_size=1,uid='0'*32,cursor=cursor)
                row, = page['items']
                self.assertNotIn(row[field],found)
                found[row[field]] = row['preview_url']
                self.assertNotIn('cloud_view',row)
                cursor = page['next_cursor']
            self.assertIsNone(cursor)
            self.assertEqual(found,cards)

        # No role has a concept or LSA vector. The query has an active concept
        # but no frozen vocabulary entry, so zero-IP neighbors must not fill a page.
        original = self.state()['active_collection']
        encoder = catalog_encoder_store.get(original, deadline=monotonic()+material_search.timeout())
        vectors = encoder.query('风景')
        self.assertTrue(any(vectors['concept']))
        self.assertFalse(vectors['bm25f'] or any(vectors['lsa']))
        empty = library.listing(q='风景',kind='character',page_size=1,uid='0'*32)
        self.assertEqual(empty['items'], [])
        self.assertFalse(empty['has_more'])
        self.assertIsNone(empty['next_cursor'])

        # Same query and encoder. Only BM25 can now recall the new title.
        self.release(title='风景',documents=[
            {'entity_type':'character','id':'landscape','title':'风景','tags':['海星']}])
        self.assertTrue(self.indexer.apply_active())
        self.assertEqual(self.state()['active_collection'], original)
        hit = library.listing(q='风景',kind='character',page_size=1,uid='0'*32)
        self.assertEqual([row['title'] for row in hit['items']], ['风景'])
        self.assertFalse(hit['has_more'])
        self.assertIsNone(hit['next_cursor'])


if __name__=='__main__':unittest.main(verbosity=2)

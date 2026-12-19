"""Real disposable SQL; Milvus faults are injected, never sent to production."""
from concurrent.futures import ThreadPoolExecutor
import os
import unittest
from unittest.mock import patch
from fastapi import HTTPException
from api.event_reads import page
from shared import db, material_indexer


class MemoryResources(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not os.environ.get('XIAOBAI_DB_NAME','').startswith('xiaobai_claim_check_'):
            raise RuntimeError('Disposable database required')

    def setUp(self):
        self.indexer=material_indexer.Indexer()
        with db.tx() as cur:
            cur.execute('DELETE FROM material_search_index_builds')
            cur.execute("UPDATE material_search_index_state SET active_collection='serving',lease_token=NULL,lease_until=NULL,state='ready' WHERE scope_key='global'")
        self.assertTrue(self.indexer.acquire())

    def build(self,name,state,old=True):
        with db.tx() as cur:
            cur.execute('INSERT INTO material_search_index_builds(collection_name,schema_version,analyzer_version,base_revision,state,retired_at) '
                        'VALUES(%s,1,\'fixture\',1,%s,IF(%s,NOW(6)-INTERVAL 2 DAY,NOW(6)))',(name,state,old))

    def states(self):
        with db.tx() as cur:
            cur.execute('SELECT collection_name,state FROM material_search_index_builds ORDER BY id LIMIT 100')
            return {row['collection_name']:row['state'] for row in cur.fetchall()}

    def test_old_retired_unloads_without_drop_or_touching_active(self):
        self.build('serving','ready');self.build('previous','retired');self.build('recent','retired',False)
        with patch.object(material_indexer.material_search,'has_collection',return_value=True), \
             patch.object(material_indexer.material_search,'release_collection') as release, \
             patch.object(material_indexer.material_search,'drop_collection') as drop:
            self.assertFalse(self.indexer.release_retired())
            release.assert_called_once_with('previous');drop.assert_not_called()
        self.assertEqual(self.states(),{'serving':'ready','previous':'unloaded','recent':'retired'})

    def test_release_failure_blocks_new_candidate_and_retries_original(self):
        self.build('previous','retired')
        with patch.object(material_indexer.material_search,'has_collection',return_value=True), \
             patch.object(material_indexer.material_search,'release_collection',side_effect=TimeoutError()) as release, \
             patch.object(self.indexer,'snapshot') as snapshot:
            for _ in range(3):
                with self.assertRaises(TimeoutError):self.indexer.full_rebuild()
            self.assertEqual(release.call_count,3);snapshot.assert_not_called()
        self.assertEqual(self.states(),{'previous':'retired'})

    def test_failed_candidate_does_not_grow_across_retries_and_leader_takeover(self):
        snapshot=self.indexer.snapshot()
        projection=snapshot[1]
        self.addCleanup(projection.close)
        self.enterContext(patch.object(projection,'close',wraps=projection.close))
        with patch.object(self.indexer,'snapshot',return_value=snapshot), \
             patch.object(self.indexer,'report'), \
             patch.object(material_indexer.material_search,'create_collection',side_effect=TimeoutError()) as create:
            with self.assertRaises(TimeoutError):self.indexer.full_rebuild()
            for _ in range(5):self.assertFalse(self.indexer.full_rebuild())
            self.assertEqual(create.call_count,1)
            projection.close.assert_called_once()
            self.assertFalse(os.path.exists(projection.path))
        self.assertEqual(list(self.states().values()),['abandoned'])
        with db.tx() as cur:
            cur.execute("UPDATE material_search_index_state SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE scope_key='global'")
        replacement=material_indexer.Indexer();self.assertTrue(replacement.acquire())
        with self.assertRaises(material_indexer.LeaseLost):self.indexer.release_retired()
        with db.tx() as cur:cur.execute("UPDATE material_search_index_builds SET retired_at=NOW(6)-INTERVAL 2 DAY")
        with patch.object(material_indexer.material_search,'has_collection',return_value=True),patch.object(material_indexer.material_search,'release_collection') as release:
            replacement.release_retired();release.assert_called_once()
        self.assertEqual(list(self.states().values()),['unloaded'])

    def test_active_guard_and_late_load_audit(self):
        self.build('serving','retired')
        with patch.object(material_indexer.material_search,'release_collection') as release:
            with self.assertRaisesRegex(RuntimeError,'Active collection'):self.indexer.release_retired()
            release.assert_not_called()
        with db.tx() as cur:cur.execute("DELETE FROM material_search_index_builds WHERE collection_name='serving'")
        self.build('late','unloaded')
        with patch.object(material_indexer.material_search,'has_collection',return_value=True),patch.object(material_indexer.material_search,'release_collection') as release:
            for _ in range(3):self.indexer.audit_unloaded()
            self.assertEqual(release.call_count,2)

    def test_events_large_payload_forward_and_backward_without_gaps(self):
        cid=db.ident();uid=db.ident()
        with db.tx() as cur:
            cur.execute("INSERT INTO accounts(id,username,password_hash) VALUES(%s,%s,'unused')",(uid,uid))
            cur.execute("INSERT INTO conversations(id,owner_id,title,session_id) VALUES(%s,%s,'memory',%s)",(cid,uid,cid))
            cur.executemany("INSERT INTO conversation_events(conversation_id,seq,kind,payload) VALUES(%s,%s,'assistant.message',%s)",
                            [(cid,i,db.encode({'text':'x'*40000})) for i in range(1,7)])
        with patch.dict(os.environ,{'XIAOBAI_EVENT_PAGE_BYTES':'65536'}):
            for descending in (False,True):
                after=7 if descending else 0;seen=[]
                while True:
                    with db.tx() as cur:
                        rows=page(cur,cid,'FROM conversation_events e FORCE INDEX(ix_event_live) WHERE e.conversation_id=%s AND e.is_deleted=0 AND e.seq'+('<' if descending else '>')+'%s ORDER BY e.seq '+('DESC' if descending else 'ASC')+' LIMIT %s',(cid,after,4),3)
                    self.assertEqual(len(rows),1)
                    seen.extend(row['seq'] for row in rows);after=rows[-1]['seq']
                    self.assertEqual(len(db.decode(rows[0]['payload'])['text']),40000)
                    if not rows.more:break
                self.assertEqual(seen,list(range(6,0,-1) if descending else range(1,7)))
            with db.tx() as cur:
                cur.execute('EXPLAIN SELECT e.seq,OCTET_LENGTH(e.payload) FROM conversation_events e FORCE INDEX(ix_event_live) WHERE e.conversation_id=%s AND e.is_deleted=0 AND e.seq>%s ORDER BY e.seq LIMIT 201',(cid,0))
                self.assertEqual(cur.fetchone()['key'],'ix_event_live')


if __name__=='__main__':unittest.main(verbosity=2)

"""Bounded SQL behavior on owned disposable MySQL; no production fixture writes."""
from contextlib import contextmanager
from unittest.mock import patch
import os
import unittest

import check_real_machine_expansion as lab
from api import materials as api
from shared import db, materials


class SQLBounded(lab.RealMySQL):
    def setUp(self):
        self.uid, self.other = db.ident(), db.ident()
        with db.tx() as cur:
            cur.execute('DELETE FROM material_items')
            cur.execute('DELETE FROM material_upload_attempts')
            cur.execute('DELETE FROM material_release_changes')
            cur.execute('DELETE FROM material_item_versions')
            cur.execute('DELETE FROM material_sync_status')

    def item(self, key, slug, entity=None, owner=None):
        with db.tx() as cur:
            cur.execute('INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,file_index,file_count,size_bytes,revision,owner_id) '
                        "VALUES(%s,'character',%s,%s,%s,'','[]','ready','{}','{}','[]',0,0,1,%s)",
                        (key, slug, entity or slug, slug, owner or self.uid))
            return cur.lastrowid

    def pages(self, fetch):
        cursor = None
        rows = []
        for _ in range(20):
            page = fetch(cursor)
            rows.extend(page['items'])
            if not page['has_more']:
                return rows
            self.assertTrue(page['next_cursor'])
            self.assertNotEqual(cursor, page['next_cursor'])
            cursor = page['next_cursor']
        self.fail('pagination did not terminate')

    def test_material_same_timestamp_and_inverse_business_keys_do_not_skip(self):
        keys = [format(i, '032x') for i in (8, 2, 7, 1, 6, 3, 5, 4)]
        for i, key in enumerate(keys):
            self.item(key, 'material-'+str(i))
        with db.tx() as cur:
            cur.execute("UPDATE material_items SET mtime='2026-01-01 00:00:00'")
        rows = self.pages(lambda cursor: api.listing(uid=self.uid, page_size=3, cursor=cursor))
        self.assertEqual([row['id'] for row in rows], list(reversed(keys)))

    def test_upload_same_timestamp_and_inverse_keys_do_not_skip(self):
        keys = [format(i, '032x') for i in (5, 1, 4, 2, 3)]
        with db.tx() as cur:
            for key in keys:
                cur.execute("INSERT INTO material_upload_attempts(attempt_key,actor_id,actor_name,filename,status,ctime) VALUES(%s,%s,'fixture','file.zip','completed','2026-01-01 00:00:00')", (key, self.uid))
        rows = self.pages(lambda cursor: api.upload_records(uid=self.uid, page_size=2, cursor=cursor, mine=True))
        self.assertEqual([row['id'] for row in rows], list(reversed(keys)))

    def test_slug_collision_cannot_overwrite_foreign_owner(self):
        self.item(db.ident(), 'slug', owner=self.other)
        with self.assertRaises(PermissionError):
            materials.authorize_update({'kind': 'character', 'slug': 'slug', 'entity_id': 'new'}, self.uid)

    def test_entity_collision_cannot_overwrite_archived_owner(self):
        ident = self.item(db.ident(), 'slug', entity='entity', owner=self.other)
        with db.tx() as cur:
            cur.execute('UPDATE material_items SET is_deleted=1 WHERE id=%s', (ident,))
        with self.assertRaises(PermissionError):
            materials.authorize_update({'kind': 'character', 'slug': 'new', 'entity_id': 'entity'}, self.uid)

    def test_distinct_slug_and_entity_matches_both_require_authority(self):
        self.item(db.ident(), 'first', entity='first-entity')
        self.item(db.ident(), 'second', entity='second-entity', owner=self.other)
        with self.assertRaises(PermissionError):
            materials.authorize_update({'kind': 'character', 'slug': 'first', 'entity_id': 'second-entity'}, self.uid)

    def test_full_list_queries_use_ordered_index_without_filesort(self):
        self.item(db.ident(), 'fixture')
        captured = []
        original = db.tx
        @contextmanager
        def capture():
            with original() as cur:
                class Cursor:
                    def execute(self, sql, args=None):
                        captured.append((sql, args))
                        return cur.execute(sql, args)
                    def __getattr__(self, key):
                        return getattr(cur, key)
                yield Cursor()
        with patch.object(db, 'tx', capture):
            for kind, readiness in (('', ''), ('character', ''), ('', 'ready'), ('character', 'ready')):
                api.listing(uid=self.uid, page_size=3, kind=kind, readiness=readiness)
            api.upload_records(uid=self.uid, page_size=3, mine=False)
        queries = [(sql,args) for sql,args in captured if ' AS row_id' in sql and 'ORDER BY' in sql]
        self.assertEqual(len(queries), 5)
        with original() as cur:
            for sql,args in queries:
                cur.execute('EXPLAIN FORMAT=JSON '+sql, args)
                plan = next(iter(cur.fetchone().values()))
                self.assertNotIn('"using_filesort": true', plan)
                self.assertNotIn('"access_type": "ALL"', plan)

    def test_upload_search_empty_page_continues_without_skipping_old_match(self):
        with db.tx() as cur:
            cur.execute("INSERT INTO material_upload_attempts(attempt_key,actor_id,actor_name,filename,status) VALUES(%s,%s,'fixture','目标.zip','completed')", (db.ident(), self.uid))
            cur.executemany("INSERT INTO material_upload_attempts(attempt_key,actor_id,actor_name,filename,status) VALUES(%s,%s,'fixture','unmatched.zip','completed')", [(db.ident(),self.uid) for _ in range(20)])
        with patch.dict(os.environ, XIAOBAI_LIBRARY_UPLOAD_SCAN_ROWS='16'):
            first=api.upload_records(uid=self.uid,page_size=3,q='目标')
            self.assertEqual(first['items'],[])
            self.assertTrue(first['has_more'])
            self.assertTrue(first['search_incomplete'])
            second=api.upload_records(uid=self.uid,page_size=3,q='目标',cursor=first['next_cursor'])
            self.assertEqual([row['filename'] for row in second['items']],['目标.zip'])
            self.assertFalse(second['has_more'])

    def test_upload_search_match_overflow_and_owner_scope_are_complete(self):
        own=[]
        with db.tx() as cur:
            for i in range(35):
                key=db.ident();owner=self.other if i%3==0 else self.uid
                if owner==self.uid:own.append(key)
                cur.execute("INSERT INTO material_upload_attempts(attempt_key,actor_id,actor_name,filename,status) VALUES(%s,%s,'fixture','MATCH.zip','completed')",(key,owner))
        with patch.dict(os.environ, XIAOBAI_LIBRARY_UPLOAD_SCAN_ROWS='16'):
            rows=self.pages(lambda cursor:api.upload_records(uid=self.uid,page_size=3,q='match',status='completed',cursor=cursor))
        self.assertEqual([row['id'] for row in rows],list(reversed(own)))

    def test_snapshot_keeps_revision_across_concurrent_publish_and_releases_transaction(self):
        ids=[self.item(db.ident(),'snapshot-'+str(i)) for i in range(3)]
        with db.tx() as cur:
            for i,ident in enumerate(ids):
                cur.execute("INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor) VALUES(%s,1,10,%s)",(ident,db.encode({'kind':'character','slug':'snapshot-'+str(i),'title':'original'})))
                cur.execute("INSERT INTO material_release_changes(revision,change_seq,item_id,item_version,action) VALUES(10,%s,%s,1,'upsert')",(i,ident))
        pauses=[]
        def publish(seconds):
            pauses.append(seconds)
            if len(pauses)!=1:return
            # A separate connection writes while the reader is between batches.
            with db.tx() as cur:
                cur.execute("INSERT INTO material_release_changes(revision,change_seq,item_id,item_version,action) VALUES(11,0,%s,1,'delete')",(ids[-1],))
            self.item(db.ident(),'too-new')
        with patch.dict(os.environ,XIAOBAI_LIBRARY_SNAPSHOT_BATCH_SIZE='1'),patch.object(materials.time,'sleep',side_effect=publish):
            revision,rows=materials.snapshot(10)
        self.assertEqual(revision,10)
        self.assertEqual([row['row_id'] for row in rows],ids)
        self.assertEqual(len(pauses),2)
        self.assertEqual({row['title'] for row in rows},{'original'})

    def test_recent_sync_reports_exclude_old_history_and_keep_true_totals(self):
        with db.tx() as cur:
            cur.executemany("INSERT INTO material_sync_status(node,service,pid,state,revision,checked_at) VALUES(%s,'api',1,'ready',1,NOW(6)-INTERVAL 1 DAY)", [('old-'+str(i),) for i in range(100)])
            cur.execute("INSERT INTO material_sync_status(node,service,pid,state,revision,checked_at) VALUES('live','api',1,'ready',1,NOW(6))")
            self.assertEqual([row['node'] for row in api.recent_sync_nodes(cur)],['live'])

    def test_indexer_count_is_bounded_and_does_not_report_truncated_total(self):
        from fastapi import HTTPException
        with patch.dict(os.environ,XIAOBAI_LIBRARY_SYNC_ACTIVE_SCAN_LIMIT='16'),db.tx() as cur:
            cur.execute('DELETE FROM material_indexer_process_status')
            cur.execute("INSERT INTO material_indexer_process_status(node,pid,state,heartbeat_at) VALUES('old',1,'leader',NOW(6)-INTERVAL 1 DAY),('live',2,'leader',NOW(6))")
            self.assertEqual(api.active_indexer_count(cur),1)
            cur.executemany("INSERT INTO material_indexer_process_status(node,pid,state,heartbeat_at) VALUES(%s,1,'standby',NOW(6))",[(str(i),) for i in range(16)])
            with self.assertRaises(HTTPException) as error:api.active_indexer_count(cur)
            self.assertEqual(error.exception.status_code,503)

    def test_recent_sync_overflow_is_explicit_not_a_truncated_count(self):
        from fastapi import HTTPException
        with db.tx() as cur:
            cur.executemany("INSERT INTO material_sync_status(node,service,pid,state,revision,checked_at) VALUES(%s,'api',1,'ready',1,NOW(6))", [('live-'+str(i),) for i in range(17)])
        with patch.dict(os.environ,XIAOBAI_LIBRARY_SYNC_ACTIVE_SCAN_LIMIT='16'),db.tx() as cur,self.assertRaises(HTTPException) as error:
            api.recent_sync_nodes(cur)
        self.assertEqual(error.exception.status_code,503)

    def test_item_progress_lookup_uses_generated_index_and_rejects_expired_lease(self):
        from shared import media
        uid,cid,tid,_=self.conversation();self.raw_turn(uid,cid,tid)
        jid=self.raw_job(uid,cid,tid,kind='video_read',status='running',phase='running');token=db.ident()
        with db.tx() as cur:
            cur.execute('UPDATE media_jobs SET lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR WHERE id=%s',(token,jid))
        job={'id':jid,'lease':token,'conversation_id':cid}
        media.progress(job,'processing_inputs',item_id='first',percent=25)
        media.progress(job,'processing_inputs',item_id='second',percent=25)
        with db.tx() as cur:
            cur.execute('SELECT next_seq FROM conversations WHERE id=%s',(cid,));before=cur.fetchone()['next_seq']
        media.progress(job,'processing_inputs',item_id='first',percent=25)
        with db.tx() as cur:
            cur.execute('SELECT next_seq FROM conversations WHERE id=%s',(cid,));self.assertEqual(cur.fetchone()['next_seq'],before)
            cur.execute('UPDATE media_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(jid,))
        with self.assertRaises(db.LeaseLost):media.progress(job,'publishing',item_id='first')

    def test_storage_inventory_checkpoint_resumes_and_retains_archived_refs(self):
        import tempfile
        from pathlib import Path
        from scripts.storage_inventory import referenced
        from shared.settings import DATA
        _,cid,_,_=self.conversation(workspace={'file':{'storage':'bos','sha256':'a'*64,'size':1}})
        with db.tx() as cur:cur.execute('UPDATE conversations SET is_deleted=1 WHERE id=%s',(cid,))
        with tempfile.TemporaryDirectory(dir=DATA/'tmp',prefix='storage-checkpoint-') as folder:
            file=Path(folder)/'refs.sqlite'
            with referenced(database=file,batch_size=1,pause_ms=50) as first:expected=set(first)
            self.assertTrue(expected)
            with referenced(database=file,batch_size=1,pause_ms=50) as second:self.assertEqual(set(second),expected)

    def test_exact_projection_audit_refuses_online_execution(self):
        from scripts.audit_db_projections import audit
        def barrier():
            with db.tx() as cur:
                cur.execute("SELECT state,lease_token,expires_at FROM database_maintenance "
                            "WHERE scope_key='global' AND is_deleted=0 LIMIT 1")
                return cur.fetchone()
        before = barrier()
        self.assertEqual(before, dict(state='open', lease_token=None, expires_at=None))
        with self.assertRaisesRegex(RuntimeError,'Offline maintenance'):audit()
        self.assertEqual(barrier(), before)


if __name__ == '__main__':
    from sql_case_capture import sql_evidence
    sql_evidence(SQLBounded)
    unittest.main(verbosity=2)

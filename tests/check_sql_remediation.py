"""Disposable MySQL, real transactions. No upstream submissions."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest
from unittest.mock import patch
import os

from fastapi import HTTPException
import check_director_model_lifecycle as fixtures
import check_real_machine_expansion as lab
from shared import db, turns, workspace_projection, materials


class Remediation(lab.RealMySQL):
    fixture = fixtures.DirectorModelLifecycle.fixture
    scope = fixtures.DirectorModelLifecycle.scope
    reserve = fixtures.DirectorModelLifecycle.reserve

    def test_missing_foreign_and_stale_inputs(self):
        cid, lease, tid = self.scope()
        foreign = self.scope()[2]
        with db.tx() as cur:
            for invalid in (db.ident(), foreign):
                with self.assertRaises(db.LeaseLost):
                    turns.assert_running(cur, cid, invalid, lease)
            turns.assert_running(cur, cid, tid, lease)
            cur.execute("UPDATE turns SET status='completed' WHERE id=%s", (tid,))
            with self.assertRaises(db.LeaseLost):
                turns.assert_running(cur, cid, tid, lease)

    def test_waiting_conversation_does_not_hold_capacity(self):
        a, b = self.scope(), self.scope()
        with ThreadPoolExecutor(2) as pool, db.connect() as conn, conn.cursor() as cur:
            cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE', (a[0],))
            try:
                first = pool.submit(self.reserve, a)
                import time
                with db.connect(autocommit=True) as monitor, monitor.cursor() as check:
                    for _ in range(100):
                        check.execute("SELECT 1 FROM performance_schema.data_locks WHERE OBJECT_SCHEMA=%s "
                                      "AND OBJECT_NAME='conversations' AND LOCK_STATUS='WAITING' LIMIT 1", (self.name,))
                        if check.fetchone():
                            break
                        time.sleep(.01)
                    else:
                        self.fail('first reservation did not reach the held lock')
                self.assertTrue(pool.submit(self.reserve, b).result(timeout=2))
            finally:
                conn.rollback()
            self.assertTrue(first.result(timeout=3))

    def test_copy_replay_and_conflict(self):
        with patch.dict(os.environ):
            for key in ('XIAOBAI_PROVIDER_INFLIGHT_LIMIT','XIAOBAI_PROVIDER_REQUESTS_PER_MINUTE'):
                os.environ.pop(key, None)
            from api.main import create, Conversation
        uid = db.ident()
        source = create(Conversation(), uid)['id']
        request = db.ident()
        body = Conversation(copy_from=source, request_id=request)
        barrier = Barrier(2)
        def copy():
            barrier.wait(timeout=3)
            return create(body, uid)
        with ThreadPoolExecutor(2) as pool:
            a, b = [future.result() for future in [pool.submit(copy) for _ in range(2)]]
        self.assertEqual(a, b)
        with self.assertRaises(HTTPException) as error:
            create(Conversation(title='other', request_id=request), uid)
        self.assertEqual(error.exception.status_code, 409)
        with db.tx() as cur:
            cur.execute("SELECT id FROM turns WHERE conversation_id=%s AND source='copy'", (a['id'],))
            self.assertEqual(len(cur.fetchall()), 1)

    def test_same_workspace_no_rewrite(self):
        cid = db.ident()
        content = {str(i): {'size':i} for i in range(600)}
        with db.tx() as cur:
            workspace_projection.replace(cur, cid, content)
            cur.execute('SELECT MAX(mtime) AS t FROM conversation_workspace_files')
            stamp = cur.fetchone()['t']
            workspace_projection.replace(cur, cid, content)
            cur.execute('SELECT MAX(mtime) AS t FROM conversation_workspace_files')
            self.assertEqual(cur.fetchone()['t'], stamp)



    def test_settings_and_claim_queue_behind_parent(self):
        from check_agent_settings import AgentSettings
        import time
        test = AgentSettings()
        test.owner, test.cid, _, _ = self.conversation()
        test.database = self.name
        self.enterContext(patch.dict(os.environ, {
            'XIAOBAI_STORYBOARD_MODEL':'hy4-flash',
            'XIAOBAI_STORYBOARD_ALLOWED_MODELS':'hy4-flash,hy4-pro',
            'XIAOBAI_CONVERSATION_MODEL_OVERRIDES_ENABLED':'1'}))
        with db.tx() as cur:
            db.enqueue(cur, test.cid, db.ident(), 'user', {'text':'test'})
        with ThreadPoolExecutor(2) as pool, db.connect() as conn, conn.cursor() as held:
            try:
                held.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE', (test.cid,))
                pending = pool.submit(test.selection)
                with db.connect(autocommit=True) as monitor, monitor.cursor() as check:
                    for _ in range(100):
                        check.execute("SELECT 1 FROM performance_schema.data_locks WHERE OBJECT_SCHEMA=%s "
                                      "AND OBJECT_NAME='conversations' AND LOCK_STATUS='WAITING' LIMIT 1",
                                      (test.database,))
                        if check.fetchone():
                            break
                        time.sleep(.01)
                    else:
                        self.fail('settings did not reach the held lock')
                held.execute('SELECT id FROM accounts WHERE id=%s FOR UPDATE NOWAIT', (test.owner,))
                claim = pool.submit(turns.claim)
            finally:
                conn.rollback()
            self.assertTrue(pending.result(timeout=5))
            # A concurrent SKIP LOCKED claim can legitimately return no row.
            claim.result(timeout=5)
            with db.tx() as cur:
                cur.execute('SELECT revision FROM conversation_agent_settings WHERE conversation_id=%s',(test.cid,))
                self.assertEqual(cur.fetchone()['revision'],1)


    def test_replayed_squad_reads_each_binding_set_once(self):
        from pymysql.cursors import Cursor
        uid,cid,tid,_ = self.conversation()
        members = []
        for _ in range(8):
            descriptor = lab.MaterialVersionCases.descriptor(self)
            members.append(descriptor['entity_id'])
            materials.publish_item(descriptor,uid)
        descriptor = lab.MaterialVersionCases.descriptor(self)
        descriptor['kind'] = 'squad'
        descriptor['metadata'].update(member_pack_ids=members,entry_type='多人小队')
        key = lab.MaterialVersionCases.item_id(self,materials.publish_item(descriptor,uid))
        original = Cursor.execute
        queries = []
        def record(cursor,sql,args=None):
            if isinstance(sql,str) and sql.startswith('SELECT'):
                queries.append(sql)
            return original(cursor,sql,args)
        for _ in range(2):
            with db.tx() as cur:
                cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
                self.assertIsNotNone(cur.fetchone())
                queries.clear()
                with patch.object(Cursor,'execute',record):
                    materials.pin_current(cur,cid,'turn',tid,key)
                for table in ('conversation_material_refs','material_task_refs'):
                    self.assertEqual(sum('FROM '+table+' ' in q for q in queries),1)
                cur.execute('SELECT u.active_count,u.retained_count FROM conversation_material_refs r '
                            'JOIN material_version_usage u USING(item_id,item_version) '
                            'WHERE r.conversation_id=%s AND r.is_deleted=0 LIMIT 10',(cid,))
                self.assertEqual(list(cur.fetchall()),[dict(active_count=1,retained_count=1)]*9)

    def test_no_wrong_kind_example_upload(self):
        from scripts import build_material_examples
        uid,_,_,_ = self.conversation()
        d = lab.MaterialVersionCases.descriptor(self)
        d.update(slug='dafeiyu_pet_comedy')
        materials.publish_item(d,uid)
        with patch.object(materials,'store') as store:
            with self.assertRaisesRegex(RuntimeError,'Missing example source dafeiyu_pet_comedy'):
                build_material_examples.main()
            store.assert_not_called()

    def test_retire_only_matching_media(self):
        uid,cid,tid,_ = self.conversation()
        self.raw_turn(uid,cid,tid)
        with db.tx() as cur:
            for _ in range(4):
                db.enqueue(cur,cid,db.ident(),'media',dict(kind='edit_script',origin_turn_id=tid))
            db.enqueue(cur,cid,db.ident(),'media',dict(kind='edit_script',origin_turn_id=tid,continue_after=True))
            turns.retire_script_receipts(cur,cid,tid)
            turns.retire_script_receipts(cur,cid,tid)
            cur.execute("SELECT seq,turn_id FROM conversation_events WHERE conversation_id=%s "
                        "AND kind='turn.completed' ORDER BY seq LIMIT 5",(cid,))
            events = cur.fetchall()
            self.assertEqual(len(set(e['turn_id'] for e in events)),4)
            self.assertEqual([e['seq'] for e in events],list(range(events[0]['seq'],events[0]['seq']+4)))
            cur.execute("SELECT status,COUNT(*) AS n FROM turns WHERE conversation_id=%s GROUP BY status",(cid,))
            self.assertEqual({r['status']:r['n'] for r in cur.fetchall()},dict(completed=5,queued=1))

    def test_queue_percentiles(self):
        import io
        import json
        from contextlib import redirect_stdout
        from scripts import media_queue_report
        uid,cid,tid,_ = self.conversation()
        with db.tx() as cur:
            cur.executemany("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,"
                            "payload,status,created_at,started_at,finished_at) VALUES(%s,%s,%s,%s,'','video_read',"
                            "%s,'{}','completed',NOW(6)-INTERVAL %s MICROSECOND,NOW(6)-INTERVAL %s MICROSECOND,NOW(6))",
                            [(db.ident(),cid,uid,tid,db.ident(),21999,i*1000) for i in range(1,21)])
        with redirect_stdout(io.StringIO()) as buf:
            media_queue_report.main()
        row = next(x for x in json.loads(buf.getvalue())['last_24h'] if x['kind']=='video_read')
        self.assertEqual((row['samples'],row['queue_p95_ms'],row['elapsed_p95_ms']),(20,19,19))

    def test_preview_same_object(self):
        from api import main as web
        uid,cid,_,_ = self.conversation()
        import asyncio
        from tempfile import TemporaryDirectory
        from pathlib import Path
        async def receive():
            return {'type':'http.request','body':b'BM'+bytes(121),'more_body':False}
        request = web.Request({'type':'http','method':'POST','path':'/'},receive)
        with patch.dict(os.environ,XIAOBAI_BOS_BUCKET=''), TemporaryDirectory(dir=web.DATA/'tmp') as local:
            private = web.ObjectStore()
            private.local = Path(local)
            with ThreadPoolExecutor(max_workers=web.private_upload._LIMIT) as pool, \
                    patch.object(web.private_upload, '_POOL', pool), \
                    patch.object(web.ObjectStore,'attachments',return_value=private):
                aid = asyncio.run(web.upload(cid,request,'local.bmp',uid=uid))['id']
        with patch.object(web,'ObjectStore') as store:
            store.attachments.return_value.put.return_value = {'sha256':'b'*64,'size':12}
            barrier = Barrier(2)
            def read(*args):
                barrier.wait(6)
                yield b'BM'
            store.return_value.iter_bytes.side_effect = read
            def download(_):
                return web.download(cid,aid,None,preview=True,uid=uid)
            with patch.object(web,'parse',return_value='unused'), patch.object(web,'media_response',return_value='ok'):
                with ThreadPoolExecutor(2) as pool:
                    self.assertEqual(list(pool.map(download, range(2))),['ok','ok'])
                self.assertEqual(download(None),'ok')
                with self.assertRaises(HTTPException) as error:
                    web.download(cid,db.ident(),None,preview=True,uid=uid)
                self.assertEqual(error.exception.status_code,404)



    def test_pending_cursor_does_not_construct_projection(self):
        from check_material_incremental import MaterialIncremental
        from shared import material_indexer
        for i in range(5):
            MaterialIncremental.release(None, keys=('owned'+str(i),))
        indexer = material_indexer.Indexer()
        try:
            for cursor in (0,1,2,3):
                target,projection = indexer.snapshot(applied_until=cursor)
                self.assertGreater(target['change_id'],cursor)
                self.assertIsNone(projection)
                self.assertTrue(indexer.reconcile(dict(active_collection='unused',applied_change_id=cursor)))
        finally:
            indexer.close()

    def test_rare_active_rows_and_late_pages(self):
        import re
        from shared import conversation_deletion, provider
        from api import studio
        cid = db.ident()
        captured = []
        with db.connect(autocommit=True) as conn, conn.cursor() as cur:
            class Page:
                def execute(self,sql,args):
                    captured.append((sql,args))
                    cur.execute(sql,args)
                fetchone = cur.fetchone
                fetchall = cur.fetchall
            page = Page()
            for start in range(0,10000,500):
                batch = [(db.ident(),cid,db.ident()) for _ in range(500)]
                cur.executemany("INSERT INTO media_jobs(id,conversation_id,owner_id,turn_id,run_id,kind,dedupe_key,payload,status) "
                                "VALUES(%s,%s,'1','1','','reference_analyze',%s,'{}','completed')",batch)
                cur.executemany("INSERT INTO approvals(id,conversation_id,run_id,phase,dedupe_key,status,summary,scope) "
                                "VALUES(%s,%s,'r','prep',%s,'invalidated','a','{}')",batch)
                cur.executemany("INSERT INTO conversation_events(conversation_id,seq,kind,payload) VALUES(%s,%s,'job.test','{}')",
                                [(cid,i) for i in range(start,start+500)])
                cur.executemany("INSERT INTO provider_attempts(job_id,conversation_id,media_kind,item_id,request_key,state) "
                                "VALUES(%s,%s,'video','old',%s,'completed')",batch)
            manifest = {f'still/{i:06}.png':{'size':i} for i in range(9999)}
            manifest['runs/main/run_state.json'] = {'size':1}
            workspace_projection.replace(cur,cid,manifest)
            cur.execute('ANALYZE TABLE provider_attempts,conversation_events,media_jobs,approvals,conversation_workspace_files')
            cur.fetchall()
            self.assertFalse(provider.unresolved_for_conversation(page,cid))
            for state in ('unknown','accepted','submitting'):
                cur.execute("INSERT INTO provider_attempts(job_id,conversation_id,media_kind,item_id,request_key,state,is_deleted) "
                            "VALUES(%s,%s,'video','old','probe',%s,1) ON DUPLICATE KEY UPDATE state=VALUES(state)",(cid,cid,state))
                self.assertTrue(provider.unresolved_for_conversation(page,cid))
            self.assertEqual(len(studio._workspace_page(page,cid,None,50,runs=True)),1)
            files = studio._workspace_page(page,cid,None,50)
            self.assertEqual(len(files),51)
            cursor = studio.encode_cursor(files[49]['path'],files[49]['id'])
            self.assertEqual(studio._workspace_page(page,cid,cursor,50)[0],files[50])
            for table,key in conversation_deletion.TABLES:
                if table not in ('conversation_events','media_jobs','approvals','conversation_workspace_files'):
                    continue
                for after in (0,9500):
                    rows = conversation_deletion._page(page,cid,table,key,after,500)
                    self.assertEqual(len(rows),500)
            for sql,args in captured:
                cur.execute('EXPLAIN ANALYZE '+sql,args)
                plan = next(iter(cur.fetchone().values()))
                counts = re.findall(r'actual time=[^)]*?rows=([\d.e+]+)',plan)
                self.assertTrue(counts,plan)
                self.assertNotIn('Sort:',plan)
                maximum = 1 if 'provider_attempts' in sql else 51 if 'page_path' in sql else 500
                self.assertLessEqual(max(map(float,counts)),maximum,plan)
                print('scan',sql.split('FROM ')[1].split()[0],max(map(float,counts)),maximum)

    def test_long_paths_pages_and_delta(self):
        from api import studio
        cid = db.ident()
        files = {'z'*520+str(n):{'size':n} for n in (3,2,1)}
        with db.tx() as cur:
            workspace_projection.replace(cur,cid,files)
            a,b = studio._workspace_page(cur,cid,None,1)
            self.assertEqual(a['path'],min(files))
            self.assertEqual(studio._workspace_page(cur,cid,studio.encode_cursor(a['path'],a['id']),1)[0],b)
            files.pop(a['path'])
            files[b['path']] = {'size':999}
            workspace_projection.replace(cur,cid,files)
            rows = studio._workspace_page(cur,cid,None,50)
            self.assertEqual({r['path']:db.decode(r['ref']) for r in rows},files)



    def test_cycle_and_shared_child_revoke_after_binding(self):
        uid,cid,tid,_ = self.conversation()
        desc = lab.MaterialVersionCases.descriptor(self)
        child = lab.MaterialVersionCases.item_id(self,materials.publish_item(desc,uid))
        squad = lab.MaterialVersionCases.descriptor(self)
        squad['kind'] = 'squad'
        squad['metadata'].update(member_pack_ids=[desc['entity_id']],entry_type='多人小队')
        root = lab.MaterialVersionCases.item_id(self,materials.publish_item(squad,uid))
        with db.tx() as cur:
            cur.execute("UPDATE material_item_versions SET descriptor=JSON_SET(descriptor,"
                        "'$.metadata.member_pack_ids',JSON_ARRAY(%s,%s)) WHERE item_id=%s AND item_version=1",
                        (squad['entity_id'],desc['entity_id'],child))
            cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
            self.assertTrue(cur.fetchone())
            materials.pin_current(cur,cid,'turn',tid,root)
            cur.execute('SELECT COUNT(*) n FROM material_task_refs WHERE task_id=%s',(tid,))
            self.assertEqual(cur.fetchone()['n'],2)
            cur.execute("INSERT INTO material_revocations(item_id,item_version,reason) VALUES(%s,1,'test')",(child,))
        new = db.ident()
        with self.assertRaises(materials.MaterialError):
            with db.tx() as cur:
                cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
                self.assertTrue(cur.fetchone())
                materials.pin_current(cur,cid,'turn',new,root)
        with db.tx() as cur:
            cur.execute('SELECT COUNT(*) n FROM material_task_refs WHERE task_id=%s',(new,))
            self.assertEqual(cur.fetchone()['n'],0)

    def test_delta_and_terminal_counter_rollback(self):
        uid,cid,tid,_ = self.conversation()
        self.raw_turn(uid,cid,tid)
        with db.tx() as cur:
            workspace_projection.replace(cur,cid,{'before.png':{'size':1}})
            db.enqueue(cur,cid,db.ident(),'media',dict(kind='edit_script',origin_turn_id=tid))
            cur.execute('SELECT next_seq FROM conversations WHERE id=%s',(cid,))
            before = cur.fetchone()['next_seq']
        with self.assertRaisesRegex(RuntimeError,'owned rollback'):
            with db.tx() as cur:
                cur.execute('SELECT id FROM conversations WHERE id=%s FOR UPDATE',(cid,))
                self.assertTrue(cur.fetchone())
                workspace_projection.replace(cur,cid,{'renamed.png':{'size':2}})
                turns.retire_script_receipts(cur,cid,tid)
                raise RuntimeError('owned rollback')
        with db.tx() as cur:
            cur.execute('SELECT next_seq FROM conversations WHERE id=%s',(cid,))
            self.assertEqual(cur.fetchone()['next_seq'],before)
            cur.execute('SELECT path FROM conversation_workspace_files WHERE conversation_id=%s AND is_deleted=0',(cid,))
            self.assertEqual([r['path'] for r in cur.fetchall()],['before.png'])
            cur.execute("SELECT COUNT(*) n FROM turns WHERE conversation_id=%s AND status='queued'",(cid,))
            self.assertEqual(cur.fetchone()['n'],1)


if __name__ == '__main__':
    from sql_case_capture import sql_evidence
    sql_evidence(Remediation)
    unittest.main(verbosity=2)

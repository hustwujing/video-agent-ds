"""Owned real MySQL, subprocess, file-byte and blocked export failure cases."""
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from threading import Barrier, Event
import time
import unittest
from unittest.mock import patch
import zipfile

import check_real_machine_expansion as lab
from shared import db, material_exports as exports, material_export_worker as worker, objects


class ExportFixture(lab.RealMySQL):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.temp = tempfile.TemporaryDirectory(prefix='export-check-', dir=lab.ROOT/'.data')
        cls.folder = Path(cls.temp.name).resolve()
        cls.original_objects_data = objects.DATA
        cls.original_worker_root = worker.ROOT
        objects.DATA = cls.folder
        worker.ROOT = cls.folder/'material-exports'
        os.environ.update(XIAOBAI_DATA=str(cls.folder), XIAOBAI_LIBRARY_SYNC_ENABLED='0', XIAOBAI_SERVICE='export-test',
                          XIAOBAI_LIBRARY_EXPORT_MAX_BYTES=str(64*1024**2), XIAOBAI_CLUSTER_LIBRARY_EXPORT_SLOTS='2',
                          XIAOBAI_LIBRARY_EXPORT_QUEUE_LIMIT='4', XIAOBAI_LIBRARY_EXPORT_TIMEOUT_SECONDS='30',
                          XIAOBAI_LIBRARY_MAX_ITEMS='100000')
        for name in ('XIAOBAI_BOS_BUCKET','XIAOBAI_BOS_PREFIX','XIAOBAI_BOS_ENDPOINT',
                     'XIAOBAI_BOS_ACCESS_KEY_ID','XIAOBAI_BOS_SECRET_ACCESS_KEY'):
            os.environ.pop(name,None)

    @classmethod
    def tearDownClass(cls):
        objects.DATA = cls.original_objects_data
        worker.ROOT = cls.original_worker_root
        cls.temp.cleanup()
        super().tearDownClass()

    def setUp(self):
        with db.tx() as cur:
            for table in ('material_export_transfers','material_export_jobs','material_revocations','material_release_changes','material_item_versions','material_items'):
                cur.execute('DELETE FROM '+table)
            cur.execute("UPDATE material_release_state SET current_revision=1,item_count=0,kind_counts=JSON_OBJECT() WHERE scope_key='global'")
        self.uid, self.other = db.ident(), db.ident()
        self.items = [self.material(kind, slug) for kind, slug in (
            ('blueprint','story'), ('character','hero'), ('squad','team'), ('shared','shared_assets'), ('shared','platform'))]

    def material(self, kind, slug, payload=None):
        source = io.BytesIO()
        with zipfile.ZipFile(source, 'w') as archive:
            archive.writestr('中文目录/说明.txt', '原样导出')
            archive.writestr('image.png', bytes(range(256)))
            archive.writestr('sound.wav', b'RIFF\x00\xffaudio')
            archive.writestr('video.mp4', b'\x00\x00\x00\x18ftypisom')
            archive.writestr('empty', b'')
            archive.writestr('opaque.bin', payload or os.urandom(8192))
        content=source.getvalue(); path=self.folder/'fixture.zip';path.write_bytes(content)
        ref=objects.ObjectStore().put(path);key=db.ident()
        descriptor={'id':key,'kind':kind,'slug':slug,'title':'导出 '+slug,'package_ref':ref}
        with db.tx() as cur:
            cur.execute('INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,file_index,file_count,size_bytes,revision) '
                        "VALUES(%s,%s,%s,%s,%s,'','[]','ready','{}',%s,'[]',6,%s,1)", (key,kind,slug,slug,descriptor['title'],db.encode(ref),len(content)))
            ident=cur.lastrowid
            cur.execute('INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor,content_sha256) VALUES(%s,1,1,%s,%s)', (ident,db.encode(descriptor),ref['sha256']))
            cur.execute("INSERT INTO material_release_changes(revision,change_seq,item_id,item_version,action) VALUES(1,%s,%s,1,'upsert')", (ident,ident))
            cur.execute("UPDATE material_release_state SET item_count=item_count+1 WHERE scope_key='global'")
        return {'id':key,'row_id':ident,'ref':ref,'content':content,'descriptor':descriptor}

    def submit(self, owner=None, scope='all', ids=None, key=None):
        return exports.submit(owner or self.uid, key or db.ident(), scope, ids or [])


class ExportSQL(ExportFixture):
    def test_concurrent_duplicate_request_and_conflict_preserve_one_job(self):
        key=db.ident();barrier=Barrier(2)
        def post():
            barrier.wait(timeout=5)
            return self.submit(key=key)
        with ThreadPoolExecutor(2) as pool:
            results=list(pool.map(lambda _:post(),range(2)))
        self.assertEqual(results[0]['id'],results[1]['id'])
        with self.assertRaises(exports.ExportError) as raised:
            self.submit(scope='selected',ids=[self.items[0]['id']],key=key)
        self.assertEqual(raised.exception.code,'export_request_conflict')
        self.assertEqual(len(exports.listing(self.uid)['items']),1)

    def test_concurrent_admission_and_worker_claims_release_for_next_batch(self):
        barrier=Barrier(8)
        def post(_):
            barrier.wait(timeout=5)
            try:return self.submit(owner=db.ident())
            except exports.ExportError as error:
                self.assertEqual(error.status,429)
        with ThreadPoolExecutor(8) as pool:
            admitted=[row for row in pool.map(post,range(8)) if row]
        self.assertEqual(len(admitted),4)
        command=[sys.executable,'-c','import json; from shared import material_exports as e; j=e.claim(); print(json.dumps({"id":j["id"],"lease":j["lease"]}) if j else "null")']
        processes=[subprocess.Popen(command,stdout=subprocess.PIPE,stderr=subprocess.PIPE) for _ in range(4)]
        claims=[]
        for process in processes:
            out,err=process.communicate(timeout=15);self.assertEqual(process.returncode,0,err.decode());row=json.loads(out)
            if row:claims.append(row)
        self.assertEqual(len(claims),2);self.assertEqual(len({row['id'] for row in claims}),2)
        for row in claims:self.assertTrue(exports.finish(row,error=exports.failure('injected','controlled failure')))
        next_job=exports.claim();self.assertIsNotNone(next_job)
        exports.finish(next_job,error=exports.failure('injected','controlled failure'))
        self.assertIsNotNone(exports.claim())

    def test_all_types_real_subprocess_archive_preserves_every_original_byte(self):
        submitted=self.submit();job=exports.claim();worker.execute(job,Event())
        row=exports.get(self.uid,submitted['id']);self.assertEqual(row['status'],'completed',row.get('error'))
        ref=exports.download(self.uid,submitted['id']);output=self.folder/'download.zip';objects.ObjectStore().get(ref,output)
        with zipfile.ZipFile(output) as archive:
            lines=[json.loads(line) for line in archive.read('manifest.jsonl').splitlines()]
            self.assertEqual(lines[0]['total'],5)
            by_id={item['id']:item for item in self.items}
            for entry in lines[1:]:
                content=archive.read(entry['path']);self.assertEqual(content,by_id[entry['id']]['content'])
                self.assertEqual(hashlib.sha256(content).hexdigest(),entry['sha256'])
            self.assertEqual(len(archive.namelist()),6)
        self.assertEqual(row['processed'],5)
        self.assertEqual(list(worker.ROOT.glob('export-*')),[])

    def test_selected_export_freezes_versions_across_updates_and_soft_delete(self):
        picked=self.items[:2];submitted=self.submit(scope='selected',ids=[item['id'] for item in picked]);job=exports.claim()
        with db.tx() as cur:
            cur.execute("UPDATE material_release_state SET current_revision=2,item_count=item_count-1 WHERE scope_key='global'")
            cur.execute('UPDATE material_items SET current_version=2,revision=2 WHERE id=%s',(picked[0]['row_id'],))
            newer={**picked[0]['descriptor'],'title':'new version'}
            cur.execute('INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor) VALUES(%s,2,2,%s)',(picked[0]['row_id'],db.encode(newer)))
            cur.execute("INSERT INTO material_release_changes(revision,change_seq,item_id,item_version,action) VALUES(2,1,%s,2,'upsert'),(2,2,%s,1,'delete')",(picked[0]['row_id'],picked[1]['row_id']))
            cur.execute('UPDATE material_items SET is_deleted=1 WHERE id=%s',(picked[1]['row_id'],))
        worker.execute(job,Event());row=exports.get(self.uid,submitted['id']);self.assertEqual(row['status'],'completed')
        output=self.folder/'selected.zip';objects.ObjectStore().get(exports.download(self.uid,submitted['id']),output)
        with zipfile.ZipFile(output) as archive:
            entries=[json.loads(line) for line in archive.read('manifest.jsonl').splitlines()][1:]
            self.assertEqual({entry['id'] for entry in entries},{item['id'] for item in picked})
            self.assertEqual([entry['version'] for entry in entries],[1,1])

    def test_cancel_and_late_completion_never_publish_or_release_twice(self):
        queued=self.submit();self.assertEqual(exports.cancel(self.uid,queued['id'])['status'],'cancelled')
        self.assertEqual(exports.cancel(self.uid,queued['id'])['status'],'cancelled')
        running=self.submit();job=exports.claim();exports.cancel(self.uid,running['id'])
        with self.assertRaises(exports.ExportError):self.submit()
        self.assertTrue(exports.finish(job,ref={'sha256':'0'*64,'size':0}))
        self.assertEqual(exports.get(self.uid,running['id'])['status'],'cancelled')
        self.assertFalse(exports.finish(job,ref={'size':99}))
        self.assertIsNotNone(self.submit())

    def test_expired_lease_fences_progress_and_late_result(self):
        submitted=self.submit();job=exports.claim()
        with db.tx() as cur:cur.execute('UPDATE material_export_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(job['id'],))
        self.assertFalse(exports.heartbeat(job));self.assertFalse(exports.finish(job,ref={'size':1}))
        with self.assertRaises(exports.ExportError):exports.progress(job,1,10)
        self.assertIsNone(exports.claim())
        self.assertEqual(exports.get(self.uid,submitted['id'])['status'],'failed')
        self.assertIsNotNone(self.submit())

    def test_corrupt_missing_and_over_budget_sources_fail_without_download(self):
        for mode in ('corrupt','missing','budget'):
            with self.subTest(mode=mode):
                item=self.items[0];ref=item['ref'];store=objects.ObjectStore();path=store.local/store.key(ref)
                path.write_bytes(item['content'])
                if mode=='corrupt':path.write_bytes(b'x'*len(item['content']))
                if mode=='missing':path.unlink()
                submitted=self.submit(scope='selected',ids=[item['id']]);job=exports.claim()
                env={'XIAOBAI_LIBRARY_EXPORT_MAX_BYTES':'1048576'} if mode=='budget' else {}
                if mode=='budget':
                    with db.tx() as cur:
                        altered={**item['descriptor'],'package_ref':{**ref,'size':2*1024**2}}
                        cur.execute('UPDATE material_item_versions SET descriptor=%s WHERE item_id=%s',(db.encode(altered),item['row_id']))
                with patch.dict(os.environ,env):worker.execute(job,Event())
                row=exports.get(self.uid,submitted['id']);self.assertEqual(row['status'],'failed',row)
                self.assertIsNone(row['result_ref'])
                with self.assertRaises(exports.ExportError):exports.download(self.uid,submitted['id'])
                self.assertEqual(list(worker.ROOT.glob('export-*')),[])

    def test_revocation_blocks_packaging_and_previously_completed_download(self):
        submitted=self.submit();job=exports.claim();worker.execute(job,Event())
        self.assertEqual(exports.get(self.uid,submitted['id'])['status'],'completed')
        with db.tx() as cur:cur.execute("INSERT INTO material_revocations(item_id,reason) VALUES(%s,'owned test revocation')",(self.items[0]['row_id'],))
        with self.assertRaises(exports.ExportError):exports.download(self.uid,submitted['id'])
        second=self.submit();job=exports.claim();worker.execute(job,Event())
        self.assertEqual(exports.get(self.uid,second['id'])['status'],'failed')

    def test_owner_isolation_pagination_head_range_and_http_idempotency(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from api.material_exports import router
        from api.auth import owner
        app=FastAPI();app.include_router(router,prefix='/api/library');app.dependency_overrides[owner]=lambda:self.uid
        with TestClient(app) as client:
            body={'request_id':db.ident(),'scope':'all','item_ids':[]}
            created=client.post('/api/library/exports',json=body);self.assertEqual(created.status_code,202)
            key=created.json()['id'];self.assertEqual(client.post('/api/library/exports',json=body).json()['id'],key)
            job=exports.claim();worker.execute(job,Event())
            from run_real_material_exports import validate_location
            from test_private_export import SIGNING
            ref=exports.download(self.uid,key)
            # The real ZIP above used the offline file fixture. Bind its digest
            # into a test-only prefixed job for independent signing without I/O.
            bound={**ref,'prefix':'owned/fixture/'+ref['prefix']}
            with db.tx() as cur:
                cur.execute('UPDATE material_export_jobs SET result_ref=%s WHERE job_key=%s',(db.encode(bound),key))
                cur.execute('UPDATE material_export_transfers SET local_ref=%s WHERE job_key=%s',(db.encode(bound),key))
            with patch.dict(os.environ,SIGNING), patch('botocore.httpsession.URLLib3Session.send',side_effect=AssertionError):
                for method,headers in [('HEAD',{}),('GET',{'Range':'bytes=0-31'})]:
                    result=client.request(method,'/api/library/exports/'+key+'/download',headers=headers,follow_redirects=False)
                    self.assertEqual(result.status_code,307)
                    self.assertFalse(result.content)
                    validate_location(result.headers['location'],key,bound)
                invalid=client.get('/api/library/exports/'+key+'/download',headers={'Range':'bytes=99999999-'},follow_redirects=False)
                self.assertEqual(invalid.status_code,416)
                self.assertNotIn('location',invalid.headers)
            self.assertEqual(len(b''.join(objects.ObjectStore().iter_bytes(ref,0,31))),32)
            app.dependency_overrides[owner]=lambda:self.other
            for suffix in ('','/download'):
                self.assertEqual(client.get('/api/library/exports/'+key+suffix).status_code,404)
            self.assertEqual(client.post('/api/library/exports/'+key+'/cancel').status_code,404)
            self.assertEqual(client.get('/api/library/exports').json()['items'],[])
        for _ in range(3):
            item=self.submit();exports.cancel(self.uid,item['id'])
        first=exports.listing(self.uid,size=2);second=exports.listing(self.uid,after=int(first['next_cursor']),size=2)
        self.assertEqual(len(first['items'])+len(second['items']),4)
        self.assertFalse({row['id'] for row in first['items']}&{row['id'] for row in second['items']})

    def test_transaction_rollback_preserves_authoritative_admission(self):
        submitted=self.submit()
        with self.assertRaisesRegex(RuntimeError,'rollback'):
            with db.tx() as cur:
                cur.execute("UPDATE material_export_jobs SET status='cancelled' WHERE job_key=%s",(submitted['id'],))
                raise RuntimeError('rollback')
        with self.assertRaises(exports.ExportError):self.submit()
        self.assertEqual(exports.get(self.uid,submitted['id'])['status'],'queued')

    def test_configured_batches_pause_without_holding_database_connections(self):
        for number in range(33):self.material('character','batch-'+str(number))
        self.submit();job=exports.claim();sizes=[];pauses=[];connections=0
        original_tx=db.tx;original_page=exports.source_page;original_sleep=time.sleep
        @contextmanager
        def observed_tx(*args,**kwargs):
            nonlocal connections
            with original_tx(*args,**kwargs) as cur:
                connections+=1
                try:yield cur
                finally:connections-=1
        def page(*args):
            rows,cursor=original_page(*args);sizes.append(len(rows));return rows,cursor
        def pause(seconds):
            self.assertEqual(connections,0,'batch wait retained a database connection')
            started=time.monotonic();original_sleep(seconds);pauses.append(time.monotonic()-started)
        folder=self.folder/'batch-output';folder.mkdir()
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_EXPORT_BATCH_SIZE':'16','XIAOBAI_LIBRARY_EXPORT_BATCH_PAUSE_MS':'100'}), \
                patch.object(db,'tx',observed_tx),patch.object(exports,'source_page',page),patch.object(worker.time,'sleep',pause):
            worker.build(job,folder)
        self.assertEqual(sizes,[16,16,6,0]);self.assertEqual(len(pauses),3)
        self.assertTrue(all(elapsed>=.09 for elapsed in pauses));self.assertTrue((folder/'result.json').is_file())

    def test_migration_reentry_and_backup_restore_keep_original_rows(self):
        from shared import maintenance
        from scripts import migrate_material_exports
        self.submit();target='xiaobai_claim_check_export_restore_'+db.ident()[:8]
        backup=self.folder/('backup-'+db.ident())
        with maintenance.offline(test_database=True):
            before=maintenance.data_fingerprints();before.pop('database_maintenance',None)
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('ALTER TABLE material_revocations DROP INDEX idx_material_revocation_active, DROP INDEX idx_material_revocation_export')
            migrate_material_exports.apply();migrate_material_exports.apply()
            after=maintenance.data_fingerprints();after.pop('database_maintenance',None)
            self.assertEqual(before,after);maintenance.snapshot(backup)
        with self.admin.cursor() as cur:cur.execute('CREATE DATABASE `'+target+'` CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_ai_ci')
        try:
            with patch.dict(os.environ,{'XIAOBAI_DB_NAME':target}),maintenance.offline(test_database=True):
                maintenance.restore_into_empty(backup);exports.require_ready()
                after=maintenance.data_fingerprints();after.pop('database_maintenance',None);self.assertEqual(before,after)
                with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                    cur.execute("ALTER TABLE material_export_jobs MODIFY active TINYINT GENERATED ALWAYS AS (IF(is_deleted=0 AND status='running',1,0)) STORED")
                with self.assertRaisesRegex(RuntimeError,'expression drift'):exports.require_ready()
        finally:
            with self.admin.cursor() as cur:cur.execute('DROP DATABASE `'+target+'`')


    @contextmanager
    def slow_store(self):
        # A worker opening this owned FIFO cannot finish before its supervisor
        # interrupts it. The child still uses the normal process and lease path.
        ref=self.items[0]['ref']
        store=objects.ObjectStore()
        path=store.local/store.key(ref)
        path.unlink()
        os.mkfifo(path,0o600)
        class Started:
            @staticmethod
            def wait(timeout):
                deadline=time.monotonic()+timeout
                while time.monotonic()<deadline:
                    if next(worker.ROOT.glob('export-*/materials.zip'),None):
                        time.sleep(.2)
                        return True
                    time.sleep(.05)
                return False
        try:
            yield Started()
        finally:
            path.unlink(missing_ok=True)

    def test_blocked_read_cancel_kills_child_and_releases_capacity(self):
        submitted=self.submit(scope='selected',ids=[self.items[0]['id']]);job=exports.claim()
        with self.slow_store() as started,ThreadPoolExecutor(1) as pool:
            future=pool.submit(worker.execute,job,Event());self.assertTrue(started.wait(10))
            exports.cancel(self.uid,submitted['id']);future.result(timeout=15)
        self.assertEqual(exports.get(self.uid,submitted['id'])['status'],'cancelled')
        self.assertEqual(list(worker.ROOT.glob('export-*')),[])
        self.assertIsNotNone(self.submit())

    def test_supervisor_crash_stops_child_then_expiry_allows_next_owner(self):
        submitted=self.submit(scope='selected',ids=[self.items[0]['id']])
        with self.slow_store() as started:
            command=[sys.executable,'-c','from threading import Event; from shared import material_exports as e,material_export_worker as w; w.execute(e.claim(),Event())']
            process=subprocess.Popen(command,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                self.assertTrue(started.wait(10))
                children=Path(f'/proc/{process.pid}/task/{process.pid}/children').read_text().split();self.assertEqual(len(children),1)
                child=int(children[0]);process.kill();process.wait(timeout=5)
                deadline=time.monotonic()+5
                while time.monotonic()<deadline:
                    status=Path(f'/proc/{child}/stat')
                    if not status.exists() or status.read_text().split()[2]=='Z':break
                    time.sleep(.1)
                else:self.fail('orphan export child remained alive')
            finally:
                if process.poll() is None:process.kill();process.wait(timeout=5)
        with db.tx() as cur:cur.execute('UPDATE material_export_jobs SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE job_key=%s',(submitted['id'],))
        exports.claim();self.assertEqual(exports.get(self.uid,submitted['id'])['status'],'failed')
        with worker.workspace():pass
        self.assertEqual(list(worker.ROOT.glob('export-*')),[])
        self.submit(owner=self.other);self.assertIsNotNone(exports.claim())

    def test_hard_deadline_and_failed_publish_do_not_make_download_available(self):
        submitted=self.submit();job=exports.claim()
        with db.tx() as cur:cur.execute('UPDATE material_export_jobs SET deadline_at=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(job['id'],))
        self.assertFalse(exports.heartbeat(job));self.assertTrue(exports.finish(job,ref={'size':100}))
        row=exports.get(self.uid,submitted['id']);self.assertEqual(row['status'],'failed');self.assertEqual(db.decode(row['error'])['code'],'export_timeout')
        with self.assertRaises(exports.ExportError):exports.download(self.uid,submitted['id'])

    def test_pagination_and_snapshot_probe_use_bounded_indexes(self):
        with db.tx() as cur:
            cur.execute("INSERT INTO material_revocations(item_id,item_version,reason) VALUES(999999,1,'owned unrelated fixture')")
        submitted=self.submit();job=exports.claim()
        with db.tx() as cur:
            probes=[('SELECT id FROM material_export_jobs FORCE INDEX(idx_export_owner) WHERE owner_id=%s AND is_deleted=0 AND id<999999 ORDER BY id DESC LIMIT 21',(self.uid,),'idx_export_owner'),
                    ('SELECT id FROM material_export_jobs FORCE INDEX(idx_export_active) WHERE active=1 ORDER BY id LIMIT 33',(),'idx_export_active'),
                    ('SELECT item_version FROM material_release_changes FORCE INDEX(idx_material_change_snapshot) WHERE item_id=%s AND is_deleted=0 AND revision<=%s ORDER BY revision DESC,change_seq DESC LIMIT 1',(self.items[0]['row_id'],job['revision']),'idx_material_change_snapshot'),
                    ('SELECT id FROM material_items FORCE INDEX(PRIMARY) WHERE id>0 AND id<=%s ORDER BY id LIMIT 64',(job['upper_item_id'],),'PRIMARY'),
                    ('SELECT descriptor FROM material_item_versions FORCE INDEX(uk_material_item_version) WHERE (item_id,item_version) IN ((%s,1),(%s,1)) AND is_deleted=0',(self.items[0]['row_id'],self.items[1]['row_id']),'uk_material_item_version'),
                    ('SELECT id FROM material_revocations FORCE INDEX(idx_material_revocation_active) WHERE id>0 AND is_deleted=0 ORDER BY id LIMIT 1',(),'idx_material_revocation_active'),
                    ('SELECT item_id,item_version FROM material_revocations FORCE INDEX(idx_material_revocation_export) WHERE item_id IN (%s,999999) AND is_deleted=0 LIMIT 65',(self.items[0]['row_id'],),'idx_material_revocation_export')]
            for statement,args,index in probes:
                cur.execute('EXPLAIN '+statement,args);plan=cur.fetchone();self.assertEqual(plan['key'],index);self.assertNotIn('filesort',plan['Extra'] or '');self.assertNotEqual(plan['type'],'ALL')
        rows,after=exports.source_page(job,0);self.assertEqual(len(rows),5);self.assertGreater(after,0)


if __name__ == '__main__':
    from background_case_capture import install
    install(ExportSQL)
    unittest.main(verbosity=2)

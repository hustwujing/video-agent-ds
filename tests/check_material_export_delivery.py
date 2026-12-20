"""Real SQL/local bytes with controlled BOSS faults; never touches production objects."""
import hashlib
import os
from contextlib import contextmanager
from pathlib import Path
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from check_material_exports import ExportFixture
from shared import db, material_exports as exports, material_export_worker as packing
from shared import material_export_delivery as delivery
from shared.objects import ObjectStore
from shared import material_export_delivery_worker as upload_worker
from export_boss_fixture import boss_fixture


class DeliverySQL(ExportFixture):
    def packed(self, owner=None):
        submitted=self.submit(owner=owner);packing.execute(exports.claim(),Event())
        row=exports.get(owner or self.uid,submitted['id'])
        self.assertEqual(row['status'],'completed',row['error'])
        return row,db.decode(row['result_ref'])

    def test_download_ready_before_transfer_and_failed_upload_keeps_local(self):
        row,ref=self.packed()
        self.assertEqual(exports.download(self.uid,row['job_key']),ref)
        claimed=delivery.claim();self.assertEqual(claimed['job_key'],row['job_key'])
        delivery.failed(claimed,'controlled_upload_failure')
        self.assertEqual(exports.download(self.uid,row['job_key']),ref)
        ObjectStore().verify_size(ref)
        self.assertIsNone(delivery.claim())

    def test_late_upload_cannot_switch_reference_or_delete_local(self):
        row,ref=self.packed();old=delivery.claim()
        with db.tx() as cur:cur.execute('UPDATE material_export_transfers SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(old['id'],))
        delivery.claim()
        remote={**ref,'storage':'bos','prefix':'owned-test/exports/'+row['job_key']}
        self.assertFalse(delivery.verified(old,remote))
        self.assertEqual(exports.download(self.uid,row['job_key']),ref)
        ObjectStore().verify_size(ref)

    def test_verified_switch_precedes_cleanup_and_open_reader_survives(self):
        row,ref=self.packed();job=delivery.claim()
        stream=ObjectStore().iter_bytes(ref,0,ref['size']-1);first=next(stream)
        remote={**ref,'storage':'bos','prefix':'owned-test/exports/'+row['job_key']}
        delivery.target(job,remote)
        self.assertTrue(delivery.verified(job,remote))
        self.assertEqual(exports.download(self.uid,row['job_key']),remote)
        ObjectStore().verify_size(ref)
        cleanup=delivery.claim();self.assertTrue(cleanup['verified'])
        delivery.remove_local(cleanup);self.assertTrue(delivery.finished(cleanup))
        content=first+b''.join(stream)
        self.assertEqual(hashlib.sha256(content).hexdigest(),ref['sha256'])
        self.assertFalse((ObjectStore().local/ObjectStore.key(ref)).exists())
        for material in self.items:ObjectStore().verify_size(material['ref'])

    def test_same_archive_different_jobs_have_independent_cleanup(self):
        one,ref1=self.packed();two,ref2=self.packed(self.other)
        self.assertEqual(ref1['sha256'],ref2['sha256']);self.assertNotEqual(ObjectStore.key(ref1),ObjectStore.key(ref2))
        job=delivery.claim();remote={**ref1,'storage':'bos','prefix':'owned-test/exports/'+one['job_key']}
        delivery.target(job,remote);delivery.verified(job,remote)
        # The other upload is older than cleanup; claim it without running it.
        other=delivery.claim();self.assertEqual(other['job_key'],two['job_key'])
        cleanup=delivery.claim();delivery.remove_local(cleanup);delivery.finished(cleanup)
        ObjectStore().verify_size(ref2)

    def test_transfer_capacity_concurrent_claims_and_retention_admission(self):
        self.packed();self.packed(self.other)
        barrier=Barrier(4)
        def claim():barrier.wait(timeout=5);return delivery.claim()
        with ThreadPoolExecutor(4) as pool:rows=list(pool.map(lambda _:claim(),range(4)))
        self.assertEqual(len([row for row in rows if row]),2)
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_EXPORT_QUEUE_LIMIT':'2'}):
            with self.assertRaises(exports.ExportError) as raised:self.submit(owner=db.ident())
            self.assertEqual(raised.exception.status,429)

    def test_cancelled_pack_only_removes_its_private_staging_object(self):
        submitted=self.submit();job=exports.claim()
        local={**self.items[0]['ref'],'prefix':delivery.local_prefix(job['job_key'])}
        delivery.stage_local(job,local)
        store=ObjectStore();source=store.local/store.key(self.items[0]['ref']);dest=store.local/store.key(local)
        dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(source.read_bytes())
        exports.cancel(self.uid,submitted['id']);exports.finish(job,error=exports.failure('cancelled','cancelled'))
        cleanup=delivery.claim();self.assertTrue(cleanup['discard'])
        delivery.remove_local(cleanup);delivery.finished(cleanup)
        self.assertFalse(dest.exists());ObjectStore().verify_size(self.items[0]['ref'])

    def test_interrupted_local_multipart_aborts_known_identity_and_retains_unknown(self):
        submitted=self.submit();job=exports.claim()
        local={**self.items[0]['ref'],'prefix':delivery.local_prefix(job['job_key']),'size':70*1024**2}
        delivery.stage_local(job,local);delivery.local_upload(job,pending=True)
        exports.finish(job,error=exports.failure('interrupted','controlled interruption'))
        self.assertIsNone(delivery.claim())
        with db.tx() as cur:cur.execute('UPDATE material_export_transfers SET next_at=NOW(6) WHERE job_key=%s',(submitted['id'],))
        cleanup=delivery.claim()
        with boss_fixture() as remote:
            store=ObjectStore('bos')
            with patch.object(delivery,'ObjectStore',lambda:store):
                with self.assertRaisesRegex(RuntimeError,'Unknown local multipart'):delivery.remove_local(cleanup)
                self.assertEqual(remote['aborts'],0)
                created=store.client.create_multipart_upload(Bucket=store.bucket,Key=store.key(local))
                cleanup['local_upload_id']=created['UploadId']
                delivery.remove_local(cleanup)
                self.assertEqual(remote['aborts'],1)
                self.assertTrue(delivery.finished(cleanup))

    def test_real_http_multipart_verify_cleanup_and_direct_links(self):
        import json
        from shared import telemetry
        from scripts.real_machine_acceptance import ProcessCollector, export_lifecycle
        with patch.object(telemetry, 'service', 'media-worker'), self.assertLogs(telemetry.log, 'INFO') as observed:
            key = self._verified_handoff()
        collector = ProcessCollector()
        collector.add_source('service_log_0', 'journal')
        for record in observed.records:
            data = json.loads(record.getMessage())
            if data.get('event') == 'material.export.stage':
                self.assertNotIn('lease', data)
                collector.feed('service_log_0', (record.getMessage() + '\n').encode())
        collector.finish_source('service_log_0')
        self.assertEqual(len(export_lifecycle(collector.observations, [key])), 6)

    def _verified_handoff(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from api.auth import owner
        from api.material_exports import router
        row,ref=self.packed()
        app=FastAPI();app.include_router(router,prefix='/api/library');app.dependency_overrides[owner]=lambda:self.uid
        with boss_fixture() as remote,TestClient(app) as client:
            first=client.get('/api/library/exports/'+row['job_key']+'/download');self.assertEqual(first.status_code,200)
            upload_worker.execute(delivery.claim(),Event())
            updated=exports.get(self.uid,row['job_key']);boss=db.decode(updated['result_ref'])
            self.assertEqual(boss['storage'],'bos');self.assertEqual(remote['creates'],1)
            self.assertEqual(remote['objects'][ObjectStore.key(boss)],first.content)
            for method in ('get','head'):
                response=getattr(client,method)('/api/library/exports/'+row['job_key']+'/download',follow_redirects=False)
                self.assertEqual(response.status_code,302);self.assertTrue(response.headers['location'].startswith('https://boss.example.test/'))
                self.assertEqual(response.headers['cache-control'],'private, no-store')
            detail=client.get('/api/library/exports/'+row['job_key']).json()
            listing=client.get('/api/library/exports').json()['items'][0]
            self.assertTrue(detail['download_url'].startswith('https://boss.example.test/'))
            self.assertTrue(listing['download_url'].startswith('https://boss.example.test/'))
            self.assertIsInstance(detail['download_expires_at'],int)
            upload_worker.execute(delivery.claim(),Event())
            self.assertFalse((ObjectStore().local/ObjectStore.key(ref)).exists())
            app.dependency_overrides[owner]=lambda:self.other
            self.assertEqual(client.get('/api/library/exports/'+row['job_key']).status_code,404)
            self.assertEqual(client.get('/api/library/exports/'+row['job_key']+'/download',follow_redirects=False).status_code,404)

        return row['job_key']

    def test_remote_same_size_corruption_never_switches_or_deletes_local(self):
        row,ref=self.packed()
        with boss_fixture(corrupt=True):upload_worker.execute(delivery.claim(),Event())
        self.assertEqual(exports.download(self.uid,row['job_key']),ref);ObjectStore().verify_size(ref)
        with db.tx() as cur:
            cur.execute('SELECT state,verified FROM material_export_transfers WHERE job_key=%s',(row['job_key'],));state=cur.fetchone()
        self.assertEqual(state,{'state':'retry','verified':0})

    def test_unknown_completion_reconciles_without_second_upload(self):
        row,ref=self.packed()
        with boss_fixture(lost_complete=True) as remote:
            upload_worker.execute(delivery.claim(),Event())
            self.assertEqual(exports.download(self.uid,row['job_key']),ref)
            with db.tx() as cur:cur.execute('UPDATE material_export_transfers SET next_at=NOW(6) WHERE job_key=%s',(row['job_key'],))
            upload_worker.execute(delivery.claim(),Event())
            self.assertEqual(remote['creates'],1)
            self.assertEqual(exports.download(self.uid,row['job_key'])['storage'],'bos')

    def test_unknown_multipart_creation_reconciles_only_owned_identity(self):
        row,ref=self.packed()
        with boss_fixture() as remote:
            key='owned-export-fixture/material-exports/'+row['job_key']+'/objects/'+ref['sha256'][:2]+'/'+ref['sha256'][2:]
            remote['uploads']['lost-receipt']={'key':key,'parts':{}}
            remote['uploads']['unrelated']={'key':'someone-else/original','parts':{}}
            upload_worker.execute(delivery.claim(),Event())
            self.assertEqual(remote['aborts'],1);self.assertIn('unrelated',remote['uploads'])
            self.assertEqual(exports.download(self.uid,row['job_key'])['storage'],'bos')

    def test_lost_create_receipt_never_replays_inside_sdk(self):
        row,ref=self.packed()
        with boss_fixture(lost_create=True) as remote,patch.dict(os.environ,{'XIAOBAI_BOS_RETRIES':'3'}):
            upload_worker.execute(delivery.claim(),Event())
            self.assertEqual(remote['creates'],1);self.assertEqual(exports.download(self.uid,row['job_key']),ref)
            with db.tx() as cur:cur.execute('UPDATE material_export_transfers SET next_at=NOW(6) WHERE job_key=%s',(row['job_key'],))
            upload_worker.execute(delivery.claim(),Event())
            self.assertEqual(remote['creates'],2);self.assertEqual(remote['aborts'],1)
            self.assertEqual(exports.download(self.uid,row['job_key'])['storage'],'bos')

    def test_revocation_blocks_new_signatures_and_old_api_link(self):
        row,_=self.packed()
        with boss_fixture():
            upload_worker.execute(delivery.claim(),Event())
            with db.tx() as cur:cur.execute("INSERT INTO material_revocations(item_id,item_version,reason) VALUES(%s,1,'owned test')",(self.items[0]['row_id'],))
            self.assertIsNone(exports.public(exports.get(self.uid,row['job_key']))['download_url'])
            self.assertIsNone(exports.listing(self.uid)['items'][0]['download_url'])
            with self.assertRaises(exports.ExportError):exports.download(self.uid,row['job_key'])

    def test_cleanup_between_authorization_and_open_redirects_once(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from api.auth import owner
        from api import material_exports as route
        row,ref=self.packed();app=FastAPI();app.include_router(route.router,prefix='/api/library');app.dependency_overrides[owner]=lambda:self.uid
        original=exports.download;calls=[]
        with boss_fixture(),TestClient(app) as client:
            upload_worker.execute(delivery.claim(),Event());upload_worker.execute(delivery.claim(),Event())
            def raced(uid,key):
                calls.append(key)
                return ref if len(calls)==1 else original(uid,key)
            with patch.object(exports,'download',raced):
                response=client.get('/api/library/exports/'+row['job_key']+'/download',follow_redirects=False)
            self.assertEqual(response.status_code,302);self.assertEqual(len(calls),2)

    def test_retry_exhaustion_manual_recovery_and_indexed_queries(self):
        row,ref=self.packed()
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_EXPORT_UPLOAD_ATTEMPTS':'1'}):
            delivery.failed(delivery.claim(),'controlled_failure');self.assertIsNone(delivery.claim())
        self.assertTrue(delivery.retry(row['job_key']));self.assertFalse(delivery.retry(row['job_key']))
        with db.tx() as cur:
            queries=[('SELECT id FROM material_export_transfers FORCE INDEX(idx_export_transfer_ready) WHERE ready=1 AND next_at<=NOW(6) ORDER BY next_at,id LIMIT 1','idx_export_transfer_ready'),
                     ('SELECT id FROM material_export_transfers FORCE INDEX(idx_export_transfer_retained) WHERE retained=1 ORDER BY id LIMIT 33','idx_export_transfer_retained'),
                     ("SELECT id FROM material_export_transfers FORCE INDEX(idx_export_transfer_lease) WHERE state='running' AND is_deleted=0 AND lease_until<=NOW(6) ORDER BY lease_until,id LIMIT 64",'idx_export_transfer_lease')]
            for query,key in queries:
                cur.execute('EXPLAIN '+query);plan=cur.fetchone();self.assertNotEqual(plan['type'],'ALL');self.assertEqual(plan['key'],key);self.assertNotIn('filesort',plan['Extra'] or '')
        self.assertIsNotNone(delivery.claim());ObjectStore().verify_size(ref)

    def test_switch_rollback_preserves_both_authorities_and_local_copy(self):
        row,ref=self.packed();job=delivery.claim();remote={**ref,'storage':'bos','prefix':'owned-test/exports/'+row['job_key']}
        delivery.target(job,remote);original_tx=db.tx
        @contextmanager
        def rollback():
            with original_tx() as cur:
                yield cur
                raise RuntimeError('controlled transaction rollback')
        with patch.object(db,'tx',rollback),self.assertRaisesRegex(RuntimeError,'controlled transaction rollback'):
            delivery.verified(job,remote)
        self.assertEqual(exports.download(self.uid,row['job_key']),ref)
        ObjectStore().verify_size(ref);self.assertTrue(delivery.verified(job,remote))

    def test_parent_exit_kills_upload_child_and_reconciles_original_multipart(self):
        row,ref=self.packed()
        with boss_fixture(block=True) as remote:
            command=[sys.executable,'-c','from threading import Event; from shared import material_export_delivery as d,material_export_delivery_worker as w; w.execute(d.claim(),Event())']
            parent=subprocess.Popen(command,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try:
                self.assertTrue(remote['entered'].wait(10))
                child_ids=Path(f'/proc/{parent.pid}/task/{parent.pid}/children').read_text().split();self.assertEqual(len(child_ids),1)
                parent.kill();parent.wait(timeout=5)
                for _ in range(30):
                    state_path=Path('/proc',child_ids[0],'stat')
                    if not state_path.exists() or state_path.read_text().split()[2]=='Z':break
                    time.sleep(.1)
                else:self.fail('Upload child survived supervisor death')
            finally:
                if parent.poll() is None:parent.kill();parent.wait(timeout=5)
                remote['release'].set()
            self.assertEqual(exports.download(self.uid,row['job_key']),ref)
            with db.tx() as cur:cur.execute('UPDATE material_export_transfers SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE job_key=%s',(row['job_key'],))
            self.assertIsNone(delivery.claim())
            with db.tx() as cur:cur.execute('UPDATE material_export_transfers SET next_at=NOW(6) WHERE job_key=%s',(row['job_key'],))
            upload_worker.execute(delivery.claim(),Event())
            self.assertEqual(remote['aborts'],1)
            self.assertEqual(exports.download(self.uid,row['job_key'])['storage'],'bos')

    def test_original_deadline_and_cleanup_failure_remain_recoverable(self):
        row,ref=self.packed();job=delivery.claim()
        with db.tx() as cur:cur.execute('UPDATE material_export_transfers SET deadline_at=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(job['id'],))
        self.assertFalse(delivery.heartbeat(job))
        self.assertFalse(delivery.verified(job,{**ref,'storage':'bos'}))
        self.assertEqual(exports.download(self.uid,row['job_key']),ref)
        with db.tx() as cur:cur.execute('UPDATE material_export_transfers SET lease_until=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(job['id'],))
        delivery.claim()
        with db.tx() as cur:cur.execute('UPDATE material_export_transfers SET next_at=NOW(6) WHERE id=%s',(job['id'],))
        with boss_fixture():
            upload_worker.execute(delivery.claim(),Event());cleanup=delivery.claim()
            delivery.failed(cleanup,'controlled_delete_failure')
            self.assertEqual(exports.download(self.uid,row['job_key'])['storage'],'bos');ObjectStore().verify_size(ref)

    def test_delivery_migration_and_generated_index_drift(self):
        from shared import maintenance
        from scripts.migrate_material_exports import apply
        with maintenance.offline(test_database=True):
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute('DROP TABLE material_export_transfers')
            apply();apply();exports.require_ready()
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute("ALTER TABLE material_export_transfers MODIFY retained TINYINT GENERATED ALWAYS AS (IF(is_deleted=0 AND state='running',1,0)) STORED")
            with self.assertRaisesRegex(RuntimeError,'expression drift'):exports.require_ready()
            with db.connect(autocommit=True) as connection,connection.cursor() as cur:
                cur.execute("ALTER TABLE material_export_transfers MODIFY retained TINYINT GENERATED ALWAYS AS (IF(is_deleted=0 AND state NOT IN ('packing','done'),1,0)) STORED")


if __name__ == '__main__':
    from background_case_capture import install
    install(DeliverySQL)
    unittest.main(verbosity=2)

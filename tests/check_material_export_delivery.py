"""Owned SQL, process and local file tests with isolated botocore call stubs."""
import hashlib
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
import unittest
from unittest.mock import patch

from check_material_exports import ExportFixture
from shared import db, material_exports as exports, material_export_worker as packing
from shared import material_export_delivery as delivery
from shared.objects import ObjectStore
from shared import material_export_delivery_worker as cleanup_worker
from botocore.stub import ANY, Stubber
from test_private_export import SIGNING


class DeliverySQL(ExportFixture):
    def packed(self, owner=None):
        submitted=self.submit(owner=owner);packing.execute(exports.claim(),Event())
        row=exports.get(owner or self.uid,submitted['id'])
        self.assertEqual(row['status'],'completed',row['error'])
        return row,db.decode(row['result_ref'])

    def aborted(self, owner=None):
        submitted=self.submit(owner=owner)
        job=exports.claim()
        ref={**self.items[0]['ref'],'prefix':delivery.local_prefix(job['job_key'])}
        delivery.stage_local(job,ref)
        exports.cancel(owner or self.uid,submitted['id'])
        exports.finish(job,error=exports.failure('cancelled','cancelled'))
        return job, ref

    def test_verified_private_archive_has_no_further_handoff(self):
        row,ref=self.packed()
        self.assertEqual(ref['prefix'],'material-exports/v2/'+row['job_key'])
        self.assertEqual(exports.download(self.uid,row['job_key']),ref)
        store=ObjectStore()
        self.assertEqual(hashlib.sha256((store.local/store.key(ref)).read_bytes()).hexdigest(),ref['sha256'])
        with db.tx() as cur:
            cur.execute('SELECT state,verified,discard,local_pending,local_ref FROM material_export_transfers WHERE job_key=%s',(row['job_key'],))
            record=cur.fetchone()
        self.assertEqual(db.decode(record.pop('local_ref')),ref)
        self.assertEqual(record,dict(state='done',verified=1,discard=0,local_pending=0))
        self.assertIsNone(delivery.claim())
        self.assertFalse(delivery.retry(row['job_key']))
        url='./api/library/exports/'+row['job_key']+'/download'
        self.assertEqual(exports.public(row)['download_url'],url)
        self.assertEqual(exports.listing(self.uid)['items'][0]['download_url'],url)

    def test_same_archive_different_jobs_have_independent_keys(self):
        one,ref1=self.packed()
        two,ref2=self.packed(self.other)
        self.assertEqual(ref1['sha256'],ref2['sha256'])
        self.assertNotEqual(ObjectStore.key(ref1),ObjectStore.key(ref2))
        self.assertIsNone(delivery.claim())
        for ref in (ref1,ref2):ObjectStore().verify_size(ref)

    def test_corrupt_private_readback_only_cleans_failed_archive(self):
        # An unchanged snapshot yields byte-identical ZIPs. Seed a damaged,
        # same-size object under only the second job's content-addressed key.
        # The real child must detect the mismatch even when the file exists.
        _, original = self.packed(self.other)
        key = self.submit()['id']
        job = exports.claim()
        self.assertEqual(job['job_key'], key)
        store = ObjectStore()
        self.assertFalse(store.bucket)
        ref = {**original, 'prefix': delivery.local_prefix(key)}
        source = store.local / store.key(original)
        damaged = store.local / store.key(ref)
        self.assertNotEqual(source, damaged)
        self.assertLess(original['size'], 1024**2)
        content = source.read_bytes()
        self.assertEqual(hashlib.sha256(content).hexdigest(), original['sha256'])
        damaged.parent.mkdir(parents=True, exist_ok=True)
        with damaged.open('xb') as stream:
            stream.write(bytes([content[0] ^ 1]) + content[1:])
        store.verify_size(ref)
        packing.execute(job, Event())
        row = exports.get(self.uid, key)
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(db.decode(row['error'])['code'], 'export_result_corrupt')
        self.assertIsNone(row['result_ref'])
        cleanup = delivery.claim()
        self.assertEqual(cleanup['job_key'], key)
        self.assertTrue(cleanup['discard'])
        cleanup_worker.execute(cleanup, Event())
        self.assertFalse(damaged.exists())
        self.assertEqual(source.read_bytes(), content)
        for item in self.items:
            store.verify_size(item['ref'])
        self.assertIsNone(delivery.claim())

    def test_transfer_capacity_concurrent_claims_and_retention_admission(self):
        self.aborted();self.aborted(self.other)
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

    @patch.dict(os.environ,SIGNING)
    def test_interrupted_local_multipart_aborts_known_identity_and_retains_unknown(self):
        submitted=self.submit();job=exports.claim()
        local={**self.items[0]['ref'],'prefix':delivery.local_prefix(job['job_key']),'size':70*1024**2}
        delivery.stage_local(job,local);delivery.local_upload(job,pending=True)
        exports.finish(job,error=exports.failure('interrupted','controlled interruption'))
        self.assertIsNone(delivery.claim())
        with db.tx() as cur:cur.execute('UPDATE material_export_transfers SET next_at=NOW(6) WHERE job_key=%s',(submitted['id'],))
        cleanup=delivery.claim()
        store=ObjectStore(retry_attempts=0)
        params=dict(Bucket=store.bucket,Key=store.key(local))
        with Stubber(store.client) as stub, patch.object(delivery,'ObjectStore',return_value=store):
            with self.assertRaisesRegex(RuntimeError,'Unknown private multipart'):delivery.remove_local(cleanup)
            cleanup['local_upload_id']='owned'
            with self.assertRaisesRegex(RuntimeError,'identity or lease lost'):
                delivery.remove_local(cleanup)
            with db.tx() as cur:
                cur.execute('UPDATE material_export_transfers SET local_upload_id=%s WHERE id=%s',
                            (cleanup['local_upload_id'],cleanup['id']))
            stub.add_response('abort_multipart_upload',{},dict(params,UploadId='owned'))
            stub.add_response('delete_object',{},params)
            stub.add_client_error('head_object','NoSuchKey',http_status_code=404,expected_params=params)
            delivery.remove_local(cleanup)
            stub.assert_no_pending_responses()
            self.assertTrue(delivery.finished(cleanup))

    @patch.dict(os.environ,SIGNING)
    def test_private_multipart_attempts_have_no_sdk_replay(self):
        from shared.objects import digest
        from shared.errors import OperationError
        source=self.folder/'multipart.bin'
        with source.open('wb') as out:out.truncate(64*1024**2+17)
        data=digest(source)
        for mode in ('success','lost_create','lost_complete'):
            store=ObjectStore(retry_attempts=0)
            with self.subTest(mode=mode), Stubber(store.client) as stub, patch.object(packing,'ObjectStore',return_value=store) as factory:
                key=self.submit()['id']
                job=exports.claim()
                ref={**data,'prefix':delivery.local_prefix(key)}
                delivery.stage_local(job,ref)
                params=dict(Bucket=store.bucket,Key=store.key(ref))
                create=dict(params,ContentType='application/zip')
                if mode=='lost_create':
                    stub.add_client_error('create_multipart_upload','InternalError',http_status_code=500,expected_params=create)
                else:
                    stub.add_response('create_multipart_upload',{'UploadId':'owned'},create)
                    parts=[]
                    for n in (1,2):
                        tag='"part-'+str(n)+'"'
                        stub.add_response('upload_part',dict(ETag=tag),dict(params,UploadId='owned',PartNumber=n,Body=ANY))
                        parts.append(dict(ETag=tag,PartNumber=n))
                    complete=dict(params,UploadId='owned',MultipartUpload={'Parts':parts})
                    if mode=='lost_complete':
                        stub.add_client_error('complete_multipart_upload','InternalError',http_status_code=500,expected_params=complete)
                    else:
                        stub.add_response('complete_multipart_upload',{},complete)
                if mode=='success':
                    packing.publish_local(job,source,ref)
                else:
                    with self.assertRaises(OperationError):
                        packing.publish_local(job,source,ref)
                factory.assert_called_once_with(retry_attempts=0)
                stub.assert_no_pending_responses()
                exports.finish(job,error=exports.failure('interrupted','controlled interruption'))
                with self.assertRaises(exports.ExportError):exports.download(self.uid,key)

    def test_revocation_blocks_public_history_and_download(self):
        row,_=self.packed()
        with db.tx() as cur:cur.execute("INSERT INTO material_revocations(item_id,item_version,reason) VALUES(%s,1,'owned test')",(self.items[0]['row_id'],))
        self.assertIsNone(exports.public(exports.get(self.uid,row['job_key']))['download_url'])
        self.assertIsNone(exports.listing(self.uid)['items'][0]['download_url'])
        with self.assertRaises(exports.ExportError):exports.download(self.uid,row['job_key'])

    def test_publish_requires_committed_exact_staging_identity(self):
        self.submit()
        job=exports.claim()
        ref={**self.items[0]['ref'],'prefix':delivery.local_prefix(job['job_key'])}
        delivery.stage_local(job,ref)
        with self.assertRaises(RuntimeError):exports.finish(job,{**ref,'size':ref['size']+1})
        delivery.local_upload(job,pending=True)
        with self.assertRaises(RuntimeError):exports.finish(job,ref)
        self.assertEqual(exports.get(self.uid,job['job_key'])['status'],'running')
        self.assertIsNone(delivery.claim())

    def test_retry_exhaustion_manual_recovery_and_indexed_queries(self):
        row,ref=self.aborted()
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_EXPORT_UPLOAD_ATTEMPTS':'1'}):
            delivery.failed(delivery.claim(),'controlled_failure');self.assertIsNone(delivery.claim())
        self.assertTrue(delivery.retry(row['job_key']));self.assertFalse(delivery.retry(row['job_key']))
        with db.tx() as cur:
            queries=[('SELECT id FROM material_export_transfers FORCE INDEX(idx_export_transfer_ready) WHERE ready=1 AND next_at<=NOW(6) ORDER BY next_at,id LIMIT 1','idx_export_transfer_ready'),
                     ('SELECT id FROM material_export_transfers FORCE INDEX(idx_export_transfer_retained) WHERE retained=1 ORDER BY id LIMIT 33','idx_export_transfer_retained'),
                     ("SELECT id FROM material_export_transfers FORCE INDEX(idx_export_transfer_lease) WHERE state='running' AND is_deleted=0 AND lease_until<=NOW(6) ORDER BY lease_until,id LIMIT 64",'idx_export_transfer_lease')]
            for query,key in queries:
                cur.execute('EXPLAIN '+query);plan=cur.fetchone();self.assertNotEqual(plan['type'],'ALL');self.assertEqual(plan['key'],key);self.assertNotIn('filesort',plan['Extra'] or '')
        self.assertIsNotNone(delivery.claim());ObjectStore().verify_size(self.items[0]['ref'])

    def test_cleanup_lease_expiry_cannot_remove_or_publish(self):
        job,ref=self.aborted()
        cleanup=delivery.claim()
        with db.tx() as cur:
            cur.execute('UPDATE material_export_transfers SET deadline_at=NOW(6)-INTERVAL 1 SECOND WHERE id=%s',(cleanup['id'],))
        with self.assertRaisesRegex(RuntimeError,'lease lost'):delivery.remove_local(cleanup)
        self.assertFalse(delivery.finished(cleanup))
        self.assertFalse(exports.finish(job,ref))
        for item in self.items:ObjectStore().verify_size(item['ref'])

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

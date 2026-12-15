"""Owned package bytes/SQL/SQLite/HTTP; fail only optional reporting writes."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import pymysql
import check_real_machine_expansion as lab
from distributed_lab import HTTPServices
from shared import db, material_cache, materials, material_search, material_sync
from shared.objects import ObjectStore


class CacheSideEffects(lab.RealMySQL):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=lab.ROOT/'.data')
        self.addCleanup(temporary.cleanup); self.root = Path(temporary.name)
        self.cache = self.root/'cache'
        self.http = HTTPServices(); self.addCleanup(self.http.close)
        env = patch.dict(os.environ, {'XIAOBAI_S3_BUCKET': 'cache-owned', 'XIAOBAI_S3_ENDPOINT': self.http.url,
            'AWS_ACCESS_KEY_ID': 'owned', 'AWS_SECRET_ACCESS_KEY': 'owned', 'AWS_DEFAULT_REGION': 'us-east-1',
            'AWS_EC2_METADATA_DISABLED': 'true', 'AWS_REQUEST_CHECKSUM_CALCULATION': 'when_required',
            'AWS_RESPONSE_CHECKSUM_VALIDATION': 'when_required'})
        env.start(); self.addCleanup(env.stop)
        paths = patch.multiple('shared.material_cache', cache_root=lambda: self.cache,
                               _node='owned-'+db.ident(), _service='cache-test', _pid=os.getpid())
        paths.start(); self.addCleanup(paths.stop)
        material_cache.initialize()
        self.content = b'owned immutable package bytes\x00\xff'
        archive = self.root/'source.zip'
        with zipfile.ZipFile(archive, 'w') as package: package.writestr('files/input.bin', self.content)
        ref = ObjectStore().put(archive)
        descriptor = {'kind': 'shared', 'slug': 'owned', 'package_ref': ref, 'size_bytes': len(self.content)}
        with db.tx() as cur:
            ident = db.ident()
            cur.execute("INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,file_index,file_count,size_bytes,revision) VALUES(%s,'shared',%s,%s,'owned','','[]','ready','{}',%s,'[]',1,%s,1)",
                        (ident, ident, ident, db.encode(ref), len(self.content)))
            self.item = cur.lastrowid
            cur.execute('INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor,content_sha256) VALUES(%s,1,1,%s,%s)',
                        (self.item, db.encode(descriptor), ref['sha256']))

    def report_failure(self):
        execute = pymysql.cursors.DictCursor.execute
        def injected(cursor, query, args=None):
            if query.startswith('INSERT INTO material_process_cache_status'):
                raise pymysql.err.OperationalError(2013, 'owned reporting connection fault')
            return execute(cursor, query, args)
        return patch.object(pymysql.cursors.DictCursor, 'execute', injected)

    def state(self):
        with material_cache.connect() as connection:
            return dict(connection.execute('SELECT state,error_code FROM package_cache WHERE item_id=? AND item_version=1', (self.item,)).fetchone())

    def test_warm_package_survives_access_report_failure(self):
        package = material_cache.ensure(self.item, 1)
        with material_cache.connect() as connection:
            with connection: connection.execute('UPDATE package_cache SET last_access_at=0 WHERE item_id=?', (self.item,))
        with self.report_failure(): result = material_cache.ensure(self.item, 1)
        self.assertEqual(result, package)
        self.assertEqual((result/'input.bin').read_bytes(), self.content)
        self.assertEqual(self.state(), {'state': 'ready', 'error_code': None})

    def test_cold_package_survives_downloading_and_ready_report_failures(self):
        with self.report_failure(): result = material_cache.ensure(self.item, 1)
        self.assertEqual((result/'input.bin').read_bytes(), self.content)
        self.assertEqual(self.state(), {'state': 'ready', 'error_code': None})
        self.assertEqual(list((self.cache/'package-staging').iterdir()), [])

    def test_integrity_error_is_preserved_when_error_reporting_also_fails(self):
        with db.tx() as cur:
            cur.execute('UPDATE material_item_versions SET content_sha256=%s WHERE item_id=%s AND item_version=1', ('0'*64, self.item))
        with self.report_failure():
            with self.assertRaisesRegex(materials.MaterialError, '校验值不一致'):
                material_cache.ensure(self.item, 1)
        self.assertEqual(self.state(), {'state': 'error', 'error_code': 'MaterialError'})

    def test_revocation_still_blocks_an_existing_package(self):
        material_cache.ensure(self.item, 1)
        with db.tx() as cur:
            cur.execute("INSERT INTO material_revocations(item_id,item_version,reason) VALUES(%s,1,'owned revoked')", (self.item,))
        with self.report_failure():
            with self.assertRaisesRegex(materials.MaterialError, '强制下架'):
                material_cache.ensure(self.item, 1)

    def test_sync_catchup_uses_real_revision_and_reports_pending_until_ready(self):
        with db.tx() as cur:
            cur.execute("UPDATE material_release_state SET current_revision=9 WHERE scope_key='global'")
            cur.execute("UPDATE material_search_index_state SET state='building',applied_revision=8,active_collection='owned',error=NULL WHERE scope_key='global'")
        sync=material_sync.Synchronizer();sync.next_cleanup=float('inf')
        observed=[]
        def advance(_):
            with db.tx() as cur:
                cur.execute('SELECT state,revision,error FROM material_sync_status WHERE node=%s',(sync.node,))
                observed.append(cur.fetchone())
                if len(observed)==1:
                    self.assertFalse(sync.ready.is_set())
                    cur.execute("UPDATE material_search_index_state SET state='ready',applied_revision=9 WHERE scope_key='global'")
                    material_search._state_cache=None
                else:sync.stop.set()
        with patch.object(material_sync,'cache_root',lambda:self.cache), \
             patch.object(material_search,'_state_cache',None), \
             patch.object(material_search,'health',return_value=True), \
             patch.object(material_sync,'collect_abandoned'), \
             patch.object(sync.stop,'wait',side_effect=advance):
            sync.run()
        self.assertEqual(observed,[{'state':'pending','revision':8,'error':None},
                                   {'state':'ready','revision':9,'error':None}])
        self.assertTrue(sync.ready.is_set())


if __name__ == '__main__': unittest.main(verbosity=2)

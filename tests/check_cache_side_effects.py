"""Owned package bytes/SQL/SQLite/HTTP; fail only optional reporting writes."""
from contextlib import closing
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import pymysql
import check_real_machine_expansion as lab
from distributed_lab import HTTPServices
from shared import db, material_cache, materials, material_search, material_sync, telemetry
from shared.objects import ObjectStore
from scripts.real_machine_hooks import DirectToolEvidence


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

    def check_access(self, expected_states, verify_result, rejection=None):
        execute = pymysql.cursors.DictCursor.execute
        event = telemetry.event
        requests = []
        failures = []
        node = material_cache._node

        def injected(cursor, query, args=None):
            if query.startswith('INSERT INTO material_process_cache_status'):
                requests.append((args[0], args[3], args[4], args[5]))
                raise pymysql.err.OperationalError(2013, 'owned reporting connection fault')
            return execute(cursor, query, args)

        def observe(name, **fields):
            if name == 'material.cache_report_failed' and fields.get('error_type') == 'OperationalError':
                failures.append((fields['item_id'], fields['item_version'], fields['cache_state']))
                with telemetry.bind(error_code='cache_report_failed', error_phase='cache_report',
                                    injection_point='owned_cache_write', failed_count=len(failures), revision=fields['item_version'],
                                    reason='owned_reporting_connection_fault'):
                    return event(name, **fields)
            return event(name, **fields)

        def access():
            if rejection:
                with self.assertRaisesRegex(materials.MaterialError, rejection):
                    material_cache.ensure(self.item, 1)
                return None
            return material_cache.ensure(self.item, 1)

        def verify_owner():
            database = str(material_cache.path().resolve())
            for descriptor in Path('/proc/self/fd').iterdir():
                try:
                    target = os.readlink(descriptor)
                except FileNotFoundError:
                    continue
                self.assertFalse(target.startswith(database), target)
            self.assertEqual(requests, [(node, self.item, 1, state) for state in expected_states])
            return {'matched_count': len(requests)}

        def verify_reports():
            self.assertEqual(failures, [(self.item, 1, state) for state in expected_states])
            return {'result_count': len(failures)}

        with (patch.object(pymysql.cursors.DictCursor, 'execute', injected),
              patch.object(telemetry, 'event', observe),
              DirectToolEvidence(self._testMethodName, {'execution_id': node}) as evidence):
            result = evidence.call('material_cache.ensure', access, lambda path: {
                'result_category': 'package' if path else 'expected_rejection', 'result_count': int(bool(path))})
            evidence.assertion('dedicated_tools_first', lambda: verify_result(result))
            evidence.assertion('original_identity_preserved', verify_owner)
            evidence.assertion('no_duplicate_side_effects', verify_reports)

    def state(self):
        with closing(material_cache.connect()) as connection:
            return dict(connection.execute('SELECT state,error_code FROM package_cache WHERE item_id=? AND item_version=1', (self.item,)).fetchone())

    def test_warm_package_survives_access_report_failure(self):
        package = material_cache.ensure(self.item, 1)
        with closing(material_cache.connect()) as connection:
            with connection: connection.execute('UPDATE package_cache SET last_access_at=0 WHERE item_id=?', (self.item,))
        def verify(result):
            self.assertEqual(result, package)
            self.assertEqual((result/'input.bin').read_bytes(), self.content)
            self.assertEqual(self.state(), {'state': 'ready', 'error_code': None})
            return {'actual_bytes': (result/'input.bin').stat().st_size}
        self.check_access(['ready'], verify)

    def test_cold_package_survives_downloading_and_ready_report_failures(self):
        def verify(result):
            self.assertEqual((result/'input.bin').read_bytes(), self.content)
            self.assertEqual(self.state(), {'state': 'ready', 'error_code': None})
            self.assertEqual(list((self.cache/'package-staging').iterdir()), [])
            return {'actual_bytes': (result/'input.bin').stat().st_size}
        self.check_access(['downloading', 'ready'], verify)

    def test_integrity_error_is_preserved_when_error_reporting_also_fails(self):
        with db.tx() as cur:
            cur.execute('UPDATE material_item_versions SET content_sha256=%s WHERE item_id=%s AND item_version=1', ('0'*64, self.item))

        def verify(result):
            self.assertIsNone(result)
            self.assertEqual(self.state(), {'state': 'error', 'error_code': 'MaterialError'})
            return {'result_count': int(bool(result))}
        self.check_access(['downloading', 'error'], verify, '校验值不一致')

    def test_revocation_still_blocks_an_existing_package(self):
        material_cache.ensure(self.item, 1)
        with db.tx() as cur:
            cur.execute("INSERT INTO material_revocations(item_id,item_version,reason) VALUES(%s,1,'owned revoked')", (self.item,))

        def verify(result):
            self.assertIsNone(result)
            return {'result_count': int(bool(result))}
        self.check_access([], verify, '强制下架')

    def test_sync_catchup_uses_real_revision_and_reports_pending_until_ready(self):
        with db.tx() as cur:
            cur.execute("UPDATE material_release_state SET current_revision=9 WHERE scope_key='global'")
            cur.execute("UPDATE material_search_index_state SET state='building',applied_revision=8,active_collection='owned',error=NULL WHERE scope_key='global'")
        sync = material_sync.Synchronizer()
        sync.next_cleanup = float('inf')
        observed = []
        node = sync.node

        def advance(_):
            with db.tx() as cur:
                cur.execute('SELECT state,revision,error FROM material_sync_status WHERE node=%s', (node,))
                observed.append(cur.fetchone())
                if len(observed) == 1:
                    self.assertFalse(sync.ready.is_set())
                    cur.execute("UPDATE material_search_index_state SET state='ready',applied_revision=9,"
                                "schema_version=%s WHERE scope_key='global'", (material_search.SCHEMA_VERSION - 1,))
                else:
                    sync.stop.set()
                    return
            material_search._state_cache = None
            self.assertFalse(material_search.ready_state()['ready'])
            with db.tx() as cur:
                cur.execute("UPDATE material_search_index_state SET schema_version=%s,analyzer_version=%s "
                            "WHERE scope_key='global'", (material_search.SCHEMA_VERSION, material_search.analyzer_version()))
            material_search._state_cache = None

        def verify_transition():
            self.assertEqual(observed, [{'state': 'pending', 'revision': 8, 'error': None},
                                        {'state': 'ready', 'revision': 9, 'error': None}])
            self.assertTrue(sync.ready.is_set())
            return {'result_count': len(observed)}

        def verify_node():
            self.assertEqual(sync.node, node)
            with db.tx() as cur:
                cur.execute("SELECT revision FROM material_sync_status WHERE node=%s AND state='ready' LIMIT 2", (node,))
                rows = cur.fetchall()
            self.assertEqual(list(rows), [{'revision': 9}])
            return {'matched_count': len(rows)}

        def verify_health():
            health.assert_called_once_with(raise_errors=True)
            return {'result_count': health.call_count}

        with (patch.object(material_sync, 'cache_root', lambda: self.cache),
              patch.object(material_search, '_state_cache', None),
              patch.object(material_search, '_state_cached_at', 0.0),
              patch.object(material_search, 'health', return_value=True) as health,
              patch.object(material_sync, 'collect_abandoned'),
              patch.object(sync.stop, 'wait', side_effect=advance),
              DirectToolEvidence(self._testMethodName, {'execution_id': node}) as evidence):
            evidence.call('Synchronizer.run', sync.run,
                          lambda _: {'result_category': 'sync_reports', 'result_count': len(observed)})
            evidence.assertion('dedicated_tools_first', verify_transition)
            evidence.assertion('original_identity_preserved', verify_node)
            evidence.assertion('no_duplicate_side_effects', verify_health)


if __name__ == '__main__':
    unittest.main(verbosity=2)

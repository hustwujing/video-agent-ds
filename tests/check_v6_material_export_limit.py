"""Owned MySQL/local object export at production batch/byte/slot budgets.

No cloud calls; wrapper observations delegate to the original implementation.
This is a data-size and admission contract, not 100,000-user certification.
"""
from contextlib import contextmanager
import hashlib
import json
import os
import resource
import time
import unittest
from unittest.mock import patch
import zipfile

from check_material_exports import ExportFixture
from scripts.real_machine_hooks import DirectToolEvidence
from shared import db, material_exports as exports, material_export_worker as worker
from shared.runtime_config import value

POLICY = {'agent_required': False, 'expected_errors': [
    {'code': 'export_too_large', 'phase': 'material_export',
     'injection_point': 'historical_limit_2000', 'min_count': 1, 'max_count': 1,
     'expected_data': {'result_count': 0, 'expected_count': 2000, 'matched_count': 3175}},
    {'code': 'export_too_large', 'phase': 'material_export',
     'injection_point': 'limit_plus_one_5001', 'min_count': 1, 'max_count': 1,
     'expected_data': {'result_count': 0, 'expected_count': 5000, 'matched_count': 5001}},
]}


CURRENT_POLICY = {'agent_required': False, 'expected_errors': [
    {'code': 'export_too_large', 'phase': 'material_export',
     'injection_point': 'historical_limit_5000', 'min_count': 1, 'max_count': 1,
     'expected_data': {'result_count': 0, 'expected_count': 5000, 'matched_count': 6000}},
    {'code': 'export_too_large', 'phase': 'material_export',
     'injection_point': 'limit_plus_one_6001', 'min_count': 1, 'max_count': 1,
     'expected_data': {'result_count': 0, 'expected_count': 6000, 'matched_count': 6001}},
]}


EXPANDED_POLICY = {'agent_required': False, 'expected_errors': [
    {'code': 'export_too_large', 'phase': 'material_export',
     'injection_point': 'historical_limit_6000', 'min_count': 1, 'max_count': 1,
     'expected_data': {'result_count': 0, 'expected_count': 6000, 'matched_count': 10000}},
    {'code': 'export_too_large', 'phase': 'material_export',
     'injection_point': 'limit_plus_one_10001', 'min_count': 1, 'max_count': 1,
     'expected_data': {'result_count': 0, 'expected_count': 10000, 'matched_count': 10001}},
]}


PRODUCTION_POLICY = {'agent_required': False, 'expected_errors': [
    {'code': 'export_too_large', 'phase': 'material_export',
     'injection_point': 'historical_limit_6000', 'min_count': 1, 'max_count': 1,
     'expected_data': {'result_count': 0, 'expected_count': 6000, 'matched_count': 100000}},
    {'code': 'export_too_large', 'phase': 'material_export',
     'injection_point': 'limit_plus_one_100001', 'min_count': 1, 'max_count': 1,
     'expected_data': {'result_count': 0, 'expected_count': 100000, 'matched_count': 100001}},
]}


class MaterialExportLimit(ExportFixture):
    def test_3175_export_exact_batches_and_5001_admission_rejection(self):
        self.check_export(2000, 3175, 5000, 20)

    def test_6000_export_at_limit_and_6001_admission_rejection(self):
        self.check_export(5000, 6000, 6000, 32)

    def test_10000_export_at_limit_and_10001_admission_rejection(self):
        self.check_export(6000, 10000, 10000, 32)

    def test_100000_export_at_limit_and_100001_admission_rejection(self):
        self.check_export(6000, 100000, 100000, 32)

    def check_export(self, old_limit, total, limit, source_gib):
        previous_umask = os.umask(0o077)
        self.addCleanup(os.umask, previous_umask)
        settings = {'XIAOBAI_LIBRARY_MAX_ITEMS': str(limit),
                    'XIAOBAI_LIBRARY_EXPORT_MAX_BYTES': str(source_gib*1024**3),
                    'XIAOBAI_LIBRARY_EXPORT_BATCH_SIZE': '64',
                    'XIAOBAI_LIBRARY_EXPORT_BATCH_PAUSE_MS': '500',
                    'XIAOBAI_LIBRARY_EXPORT_TIMEOUT_SECONDS': '3600',
                    'XIAOBAI_LIBRARY_EXPORT_QUEUE_LIMIT': '32',
                    'XIAOBAI_CLUSTER_LIBRARY_EXPORT_SLOTS': '2',
                    'XIAOBAI_CLUSTER_LIBRARY_EXPORT_UPLOAD_SLOTS': '2',
                    'XIAOBAI_MEDIA_WORKER_COUNT': '2'}
        with patch.dict(os.environ, settings), DirectToolEvidence(
                self._testMethodName, {'execution_id': db.ident()}) as evidence:
            originals = {item['id']: item for item in self.items}
            def populate(target):
                # Many distinct material versions may legitimately reference
                # the same immutable package. Reuse five actual fixture
                # objects; this tests item scale without redundant PUTs.
                for number in range(len(originals), target):
                    source = self.items[number % len(self.items)]
                    key, slug = db.ident(), 'limit-'+str(number)
                    descriptor = {**source['descriptor'], 'id': key, 'kind': 'character', 'slug': slug}
                    with db.tx() as cur:
                        cur.execute("INSERT INTO material_items(item_key,kind,slug,entity_id,title,description,tags,readiness,metadata,package_ref,file_index,file_count,size_bytes,revision) "
                                    "VALUES(%s,'character',%s,%s,'Owned limit fixture','','[]','ready','{}',%s,'[]',6,%s,1)",
                                    (key, slug, slug, db.encode(source['ref']), len(source['content'])))
                        ident = cur.lastrowid
                        cur.execute('INSERT INTO material_item_versions(item_id,item_version,release_revision,descriptor,content_sha256) VALUES(%s,1,1,%s,%s)',
                                    (ident, db.encode(descriptor), source['ref']['sha256']))
                        cur.execute("INSERT INTO material_release_changes(revision,change_seq,item_id,item_version,action) VALUES(1,%s,%s,1,'upsert')", (ident, ident))
                        cur.execute("UPDATE material_release_state SET item_count=item_count+1 WHERE scope_key='global'")
                    item = {**source, 'id': key, 'row_id': ident, 'descriptor': descriptor}
                    originals[item['id']] = item
                return len(originals)
            evidence.call('fixture.materials', lambda: populate(total),
                          lambda count: {'result_category': 'owned_materials', 'result_count': count})

            def reject(limit, total, injection):
                key = db.ident()
                def failure(error):
                    self.assertIsInstance(error, exports.ExportError)
                    self.assertEqual((error.code, error.status), ('export_too_large', 413))
                    return {'error_code': error.code, 'error_phase': 'material_export',
                            'side_effect_state': 'none', 'reason': 'material_count_exceeds_configured_limit',
                            'data': {'result_count': 0, 'expected_count': limit, 'matched_count': total}}
                with patch.dict(os.environ, {'XIAOBAI_LIBRARY_MAX_ITEMS': str(limit)}):
                    with self.assertRaises(exports.ExportError):
                        evidence.call('material_export.submit',
                                      lambda: exports.submit_row(self.other, key, 'all', []),
                                      lambda _: {}, failure=failure, injection_point=injection)
                with db.tx() as cur:
                    cur.execute('SELECT job_key FROM material_export_jobs WHERE owner_id=%s AND request_key=%s LIMIT 1',
                                (self.other, key))
                    self.assertIsNone(cur.fetchone(), 'rejection persisted a job')

            reject(old_limit, total, f'historical_limit_{old_limit}')
            submitted = evidence.call('material_export.submit', lambda: self.submit(),
                                      lambda row: {'result_category': 'queued', 'result_count': row['total']})
            job = evidence.call('material_export.claim', exports.claim,
                                lambda row: {'result_category': 'running', 'result_count': row['total']})
            self.assertEqual(job['job_key'], submitted['id'])
            sizes, pauses = [], []
            connections = 0
            original_tx, original_page, original_sleep = db.tx, exports.source_page, time.sleep
            @contextmanager
            def observed_tx(*args, **kwargs):
                nonlocal connections
                with original_tx(*args, **kwargs) as cur:
                    connections += 1
                    try:
                        yield cur
                    finally:
                        connections -= 1
            def page(*args):
                rows, cursor = original_page(*args)
                sizes.append(len(rows))
                return rows, cursor
            # Direct build has no supervisor. Renew the original lease at page
            # boundaries with the same fenced heartbeat used by execute().
            next_heartbeat = 0.
            def pause(seconds):
                nonlocal next_heartbeat
                if time.monotonic() >= next_heartbeat:
                    self.assertTrue(exports.heartbeat(job))
                    next_heartbeat = time.monotonic() + 5
                self.assertEqual(connections, 0)
                self.assertEqual(seconds, .5)
                started = time.monotonic()
                original_sleep(seconds)
                pauses.append(time.monotonic()-started)
            def build_and_verify():
                # Verify each deployment budget including its per-item allowance.
                with worker.workspace() as (folder, _):
                    reservation = int((folder/'.lease').read_text())
                    self.assertEqual(reservation, 3*(source_gib*1024**3+limit*2048+1024**2))
                    with patch.object(db, 'tx', observed_tx), patch.object(exports, 'source_page', page), \
                            patch.object(worker.time, 'sleep', pause):
                        worker.build(job, folder)
                    ref = json.loads((folder/'result.json').read_text())['ref']
                    seen = set()
                    with zipfile.ZipFile(folder/'materials.zip') as archive:
                        lines = archive.read('manifest.jsonl').splitlines()
                        self.assertEqual(json.loads(lines[0])['total'], total)
                        self.assertEqual(len(archive.namelist()), total+1)
                        for line in lines[1:]:
                            entry = json.loads(line)
                            self.assertNotIn(entry['id'], seen)
                            seen.add(entry['id'])
                            original = originals[entry['id']]
                            content = archive.read(entry['path'])
                            self.assertEqual(content, original['content'])
                            self.assertEqual(hashlib.sha256(content).hexdigest(), entry['sha256'])
                            self.assertEqual(entry['version'], 1)
                        self.assertEqual(seen, set(originals))
                    self.assertTrue(exports.heartbeat(job))
                    self.assertTrue(exports.finish(job, ref))
                return ref
            ref = evidence.call('material_export.build', build_and_verify,
                                lambda result: {'result_category': 'verified_archive',
                                                'result_count': total, 'actual_bytes': result['size']})
            evidence.call('fixture.materials', lambda: populate(limit+1),
                          lambda count: {'result_category': 'owned_materials', 'result_count': count})
            reject(limit, limit+1, f'limit_plus_one_{limit+1}')
            def batches():
                pages, remainder = divmod(total, 64)
                expected = [64]*pages + ([remainder] if remainder else [])
                self.assertEqual(sizes, expected+[0])
                self.assertEqual(len(pauses), len(expected))
                self.assertTrue(all(elapsed >= .5 for elapsed in pauses))
                self.assertEqual(connections, 0)
                return {'result_count': len(sizes), 'expected_count': len(expected)+1}
            def no_duplicates():
                with db.tx() as cur:
                    cur.execute('SELECT job_key FROM material_export_jobs WHERE owner_id=%s ORDER BY id LIMIT 2', (self.uid,))
                    rows = cur.fetchall()
                self.assertEqual([row['job_key'] for row in rows], [submitted['id']])
                self.assertEqual(list(worker.ROOT.glob('export-*')), [])
                return {'submit_count': len(rows), 'resource_count': 0}
            def identity():
                row = exports.get(self.uid, submitted['id'])
                self.assertEqual((row['status'], row['processed'], row['total']), ('completed', total, total))
                self.assertEqual(db.decode(row['result_ref']), ref)
                self.assertEqual(value('CLUSTER_LIBRARY_EXPORT_SLOTS'), 2)
                self.assertEqual(value('CLUSTER_LIBRARY_EXPORT_UPLOAD_SLOTS'), 2)
                return {'result_count': row['processed'], 'result_revision': row['revision']}
            evidence.assertion('dedicated_tools_first', batches)
            evidence.assertion('no_duplicate_side_effects', no_duplicates)
            evidence.assertion('original_identity_preserved', identity)
            print(json.dumps({'export_limit_measurement': {'items': total, 'batch_size': 64,
                'pause_count': len(pauses), 'pause_seconds': sum(pauses),
                'archive_bytes': ref['size'], 'peak_rss_kib_including_fixture': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}}))


if __name__ == '__main__':
    unittest.main()

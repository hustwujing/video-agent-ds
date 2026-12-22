"""Real subprocess/storage boundary; slow file reads in the isolated child."""
from blocked_child import stall
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from shared import storyboard_storage as storage
from shared.errors import OperationError
from shared.objects import ObjectStore
from v6_boundary_hooks import storage_evidence, observed_logs


class StorageBoundary(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='storyboard-storage-')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.environment = patch.dict(os.environ, {'XIAOBAI_BOS_BUCKET': '',
                                                   'XIAOBAI_STORYBOARD_STORAGE_SECONDS': '2'})
        self.environment.start(); self.addCleanup(self.environment.stop)
        self.store = ObjectStore()
        self.store.local = self.root / 'objects'

    def transfer(self, action, path, **kwargs):
        return storage.run(self.store, action, path, deadline=time.monotonic() + 10, **kwargs)

    @storage_evidence(actions=['put', 'get'])
    def test_director_memory_child_file_limit_matches_configured_archive_limit(self):
        source = self.root / 'large-history.snapshot'
        with source.open('wb') as stream:
            for _ in range(9): stream.write(b'x' * 1024**2)
        with patch.dict(os.environ, {'XIAOBAI_STORYBOARD_REVISION_STATE_BYTES':str(16 * 1024**2)}):
            ref = self.transfer('put', source, purpose='director_memory')
            target = self.root / 'restored.snapshot'
            self.transfer('get', target, ref=ref, purpose='director_memory')
        from shared.objects import digest
        self.assertEqual(digest(target), ref)
        self.assertEqual(target.stat().st_size, 9 * 1024**2)

    @storage_evidence(actions=['put', 'get', 'get'])
    def test_immutable_roundtrip_and_corruption_are_checked_in_child(self):
        source = self.root / 'session.json'
        source.write_bytes(b'{"revision":2}')
        ref = self.transfer('put', source)
        target = self.root / 'restored.json'
        self.transfer('get', target, ref=ref)
        self.assertEqual(target.read_bytes(), source.read_bytes())
        (self.store.local / self.store.key(ref)).write_bytes(b'X' * ref['size'])
        with self.assertRaises(OperationError) as error:
            self.transfer('get', target, ref=ref)
        self.assertEqual(error.exception.failure.code, 'stored_file_corrupt')
        self.assertFalse(target.exists())

    @storage_evidence(actions=['get'])
    def test_oversize_reference_does_not_create_output(self):
        target = self.root / 'too-big'
        with self.assertRaises(OperationError) as caught:
            self.transfer('get', target, ref={'sha256': 'a' * 64, 'size': storage.MAX_OBJECT_BYTES + 1})
        self.assertEqual(caught.exception.failure.code, 'storyboard_object_size_invalid')
        self.assertFalse(target.exists())

    @storage_evidence(actions=['get'])
    def test_missing_original_logs_specific_cause_and_bounded_data(self):
        with observed_logs(self, 'xiaobai.events', level='ERROR') as logged, self.assertRaises(OperationError) as caught:
            self.transfer('get', self.root / 'missing', ref={'sha256': 'e' * 64, 'size': 23})
        self.assertEqual(caught.exception.failure.code, 'stored_file_missing')
        self.assertIn('存储中找不到文件', caught.exception.failure.message)
        for hidden in ('23', 'e' * 64, 'OperationError', 'stored_file_missing'):
            self.assertNotIn(hidden, caught.exception.failure.message)
        self.assertIn('原文件', caught.exception.failure.guidance)
        import json
        event = json.loads(logged.records[-1].getMessage())
        self.assertEqual(event['object_bytes'], 23)
        self.assertEqual(event['sha256'], 'e' * 64)
        self.assertEqual(event['boundary']['exception_type'], 'OperationError')
        self.assertEqual(event['maximum_bytes'], storage.MAX_OBJECT_BYTES)
        self.assertIn('存储中找不到文件', event['reason'])
        self.assertNotIn(str(self.root), caught.exception.failure.message)

    def slow_read(self):
        marker = self.root / 'read-started'
        return marker, stall(self, marker, 'iter_bytes')

    @storage_evidence(actions=['get'])
    def test_slow_trickle_has_total_deadline_and_no_retry(self):
        requested, calls = self.slow_read()
        started = time.monotonic()
        with self.assertRaises(OperationError) as error:
            self.transfer('get', self.root / 'slow', ref={'sha256': 'a' * 64, 'size': 100000})
        self.assertEqual(error.exception.failure.code, 'storyboard_storage_timeout')
        self.assertTrue(requested.exists())
        self.assertLess(time.monotonic() - started, 4)
        self.assertIsNotNone(calls[0].poll())
        self.assertEqual(len(calls), 1)

    @storage_evidence(actions=['get'])
    def test_cancellation_reaps_inflight_transfer(self):
        requested, calls = self.slow_read()

        def check():
            if requested.exists():
                raise RuntimeError('owned cancellation')

        with self.assertRaisesRegex(RuntimeError, 'owned cancellation'):
            self.transfer('get', self.root / 'cancelled', check=check,
                          ref={'sha256': 'b' * 64, 'size': 100000})
        self.assertIsNotNone(calls[0].poll())
        self.assertEqual(len(calls), 1)

    @storage_evidence(actions=['put', 'put', 'get', 'get'])
    def test_catalog_encoder_uses_its_own_bound_and_keeps_storyboard_limit(self):
        source=self.root/'encoder.json'
        source.write_bytes(b'x'*(storage.MAX_OBJECT_BYTES+1))
        with self.assertRaises(OperationError) as initial:
            self.transfer('put',source)
        self.assertEqual(initial.exception.failure.code, 'storyboard_object_size_invalid')
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_SEMANTIC_MODEL_BYTES':str(10*1024**2)}):
            ref=self.transfer('put',source,purpose='catalog_encoder')
            target=self.root/'encoder-restored.json'
            self.transfer('get',target,ref=ref,purpose='catalog_encoder')
            self.assertEqual(target.stat().st_size,source.stat().st_size)
        with self.assertRaises(OperationError) as lowered:
            self.transfer('get',self.root/'over-budget',ref=ref,purpose='catalog_encoder')
        self.assertEqual(lowered.exception.failure.code, 'catalog_encoder_object_size_invalid')


if __name__ == '__main__':
    unittest.main()

"""Real subprocess/storage boundary; slow HTTP server replaces BOSS explicitly."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import tempfile
import threading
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
        self.environment = patch.dict(os.environ, {'XIAOBAI_S3_BUCKET': '', 'XIAOBAI_BOS_BUCKET': '',
                                                   'XIAOBAI_STORYBOARD_STORAGE_SECONDS': '2'})
        self.environment.start(); self.addCleanup(self.environment.stop)
        self.store = ObjectStore()
        self.store.local = self.root / 'objects'

    def transfer(self, action, path, **kwargs):
        return storage.run(self.store, action, path, deadline=time.monotonic() + 10, **kwargs)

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
        with self.assertRaises(OperationError):
            self.transfer('get', target, ref={'sha256': 'a' * 64, 'size': storage.MAX_OBJECT_BYTES + 1})
        self.assertFalse(target.exists())

    @storage_evidence(actions=['get'])
    def test_missing_original_logs_specific_cause_and_bounded_data(self):
        with observed_logs(self, 'xiaobai.events', level='ERROR') as logged, self.assertRaises(OperationError) as caught:
            self.transfer('get', self.root / 'missing', ref={'sha256': 'e' * 64, 'size': 23})
        self.assertEqual(caught.exception.failure.code, 'stored_file_missing')
        self.assertIn('存储中找不到文件', caught.exception.failure.message)
        self.assertIn('23', caught.exception.failure.message)
        import json
        event = json.loads(logged.records[-1].getMessage())
        self.assertEqual(event['object_bytes'], 23)
        self.assertEqual(event['maximum_bytes'], storage.MAX_OBJECT_BYTES)
        self.assertIn('存储中找不到文件', event['reason'])
        self.assertNotIn(str(self.root), caught.exception.failure.message)

    def slow_server(self):
        requested = threading.Event()
        disconnected = threading.Event()
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                calls.append(self.path)
                requested.set()
                self.send_response(206)
                self.send_header('Content-Length', '100000')
                self.end_headers()
                try:
                    for _ in range(1000):
                        self.wfile.write(b'x')
                        self.wfile.flush()
                        if disconnected.wait(.02):
                            break
                except (BrokenPipeError, ConnectionResetError):
                    disconnected.set()

        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(disconnected.set)
        patcher = patch.dict(os.environ, {
            'XIAOBAI_S3_BUCKET': 'owned-test', 'XIAOBAI_S3_ENDPOINT': f'http://127.0.0.1:{server.server_port}',
            'AWS_ACCESS_KEY_ID': 'owned-test', 'AWS_SECRET_ACCESS_KEY': 'owned-test',
            'AWS_EC2_METADATA_DISABLED': 'true'})
        patcher.start(); self.addCleanup(patcher.stop)
        return requested, disconnected, calls

    @storage_evidence(actions=['get'])
    def test_slow_trickle_has_total_deadline_and_no_retry(self):
        requested, disconnected, calls = self.slow_server()
        started = time.monotonic()
        with self.assertRaises(OperationError) as error:
            self.transfer('get', self.root / 'slow', ref={'sha256': 'a' * 64, 'size': 100000})
        self.assertEqual(error.exception.failure.code, 'storyboard_storage_timeout')
        self.assertTrue(requested.is_set())
        self.assertLess(time.monotonic() - started, 4)
        self.assertTrue(disconnected.wait(1), 'transport must die with its process')
        self.assertEqual(len(calls), 1)

    @storage_evidence(actions=['get'])
    def test_cancellation_reaps_inflight_transfer(self):
        requested, disconnected, calls = self.slow_server()

        def check():
            if requested.is_set():
                raise RuntimeError('owned cancellation')

        with self.assertRaisesRegex(RuntimeError, 'owned cancellation'):
            self.transfer('get', self.root / 'cancelled', check=check,
                          ref={'sha256': 'b' * 64, 'size': 100000})
        self.assertTrue(disconnected.wait(1))
        self.assertEqual(len(calls), 1)


if __name__ == '__main__':
    unittest.main()

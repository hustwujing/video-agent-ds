"""Actual pinned DS process; loopback model stub, no external model requests."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from check_dsh_multiplex import Stub
from check_shared_runtime import Store
from director_model_fixture import protocol_only_ledger
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dsh-worker'))
from shared_runtime import Pool


class NativeInbox(unittest.TestCase):
    @contextmanager
    def runtime(self):
        with tempfile.TemporaryDirectory(dir='.data', prefix='native-inbox-') as temp:
            root = Path(temp).resolve()
            Stub.workspace = root; Stub.release.clear(); Stub.blocked.clear(); Stub.requests = []
            server = ThreadingHTTPServer(('127.0.0.1', 0), Stub)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            with protocol_only_ledger(), patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'local-stub-only',
                    'DEEPSEEK_BASE_URL': f'http://127.0.0.1:{server.server_port}'}):
                pool = Pool(root, str(root / 'unused.sock'))
                runtime = pool.turn({'session_id': 'native-inbox'})
                try:
                    session = runtime.session(runtime.sid, None, Store(), input_id='a' * 32)
                    yield runtime, session
                finally:
                    Stub.release.set(); runtime.close(); pool.close(); server.shutdown(); server.server_close()

    def blocked(self):
        deadline = time.monotonic() + 8
        while not Stub.blocked and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(Stub.blocked)

    def test_busy_append_is_idempotent_and_reaches_next_step_before_turn_ends(self):
        with self.runtime() as (runtime, session), ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(session.run, 'MUX:lane0 BLOCK-ROUND')
            try:
                self.blocked()
                message_id = 'b' * 32
                before = time.monotonic()
                first = runtime.append(message_id, 'APPENDED-USER-MESSAGE')
                second = runtime.append(message_id, 'APPENDED-USER-MESSAGE')
                self.assertEqual(first['status'], 'accepted')
                self.assertEqual(second['status'], 'accepted')
                self.assertLess(time.monotonic() - before, 1)
                self.assertFalse(future.done())
                self.assertFalse(runtime.seal())
                with self.assertRaises(Exception): runtime.append(message_id, 'CHANGED-CONTENT')
                reply = runtime.harness.client._request_raw('xiaobai/session/append', {
                    'sessionId': runtime.sid, 'lease': 'wrong-lease', 'messageId': 'c' * 32, 'text': 'stale'},
                    timeout_seconds=3)
                self.assertEqual(reply['status'], 'stale')
            finally:
                Stub.release.set()
            result = future.result(timeout=12)
            self.assertEqual(result.finish_reason, 'completed')
            self.assertEqual(len(Stub.requests), 2)
            self.assertIn('APPENDED-USER-MESSAGE', Stub.requests[-1]['latest'])
            self.assertEqual(sum(e['type'] == 'turn/start' for e in result.events), 1)
            starts = [e for e in result.events if e['type'] == 'step/start']
            self.assertEqual(starts[-1]['data']['inputTurnId'], message_id)
            self.assertTrue(runtime.seal())
            self.assertEqual(runtime.append('d' * 32, 'after seal')['status'], 'closed')

    def test_idle_append_then_seal_waits_for_the_accepted_message(self):
        with self.runtime() as (runtime, session):
            self.assertEqual(session.run('MUX:lane0 INITIAL').finish_reason, 'completed')
            with runtime.harness.client.subscribe_session_notifications(runtime.sid) as subscription:
                self.assertEqual(runtime.append('b' * 32, 'BLOCK-ROUND APPEND-WHILE-IDLE')['status'], 'accepted')
                self.blocked(); self.assertFalse(runtime.seal())
                Stub.release.set()
                while True:
                    notification = subscription.next()
                    if notification.method == 'session.status' and notification.payload.get('status') == 'idle':
                        break
            self.assertTrue(runtime.seal())
            self.assertEqual(len(Stub.requests), 2)

    def test_checkpoint_restore_binds_new_input_instead_of_old_appended_identity(self):
        with self.runtime() as (runtime, session):
            self.assertEqual(session.run('MUX:lane0 INITIAL').finish_reason, 'completed')
            with runtime.harness.client.subscribe_session_notifications(runtime.sid) as subscription:
                runtime.append('b' * 32, 'APPENDED-BEFORE-CHECKPOINT')
                while True:
                    notification = subscription.next()
                    if notification.method == 'session.status' and notification.payload.get('status') == 'idle': break
            self.assertTrue(runtime.seal())
            runtime.stop(); store = Store(); manifest = runtime.checkpoint(runtime.sid, store)
            runtime.close()
            restored = runtime.pool.turn({'session_id': runtime.sid})
            try:
                session = restored.session(restored.sid, manifest, store, input_id='c' * 32)
                result = session.run('NEW-USER-AFTER-RESTORE')
                self.assertEqual(result.finish_reason, 'completed')
                starts = [event for event in result.events if event['type'] == 'step/start']
                self.assertTrue(starts)
                self.assertTrue(all(event['data']['inputTurnId'] == 'c' * 32 for event in starts))
            finally:
                restored.close()


if __name__ == '__main__': unittest.main(verbosity=2)

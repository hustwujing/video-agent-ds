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
import uuid
from deepseek_harness.errors import JsonRpcError
from scripts.real_machine_hooks import DirectToolEvidence
from unittest.mock import patch

from check_dsh_multiplex import Stub
from check_shared_runtime import Store
from director_model_fixture import protocol_only_ledger
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dsh-worker'))
from shared_runtime import Pool


class NativeInbox(unittest.TestCase):
    def setUp(self):
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName,{'execution_id':uuid.uuid4().hex}))
        self.sessions = []

    def run_input(self, session, text):
        return self.trace.call('native.run',lambda: session.run(text),lambda result:dict(
            result_category=result.finish_reason,result_count=len(result.events)))

    def append(self, runtime, mid, message):
        def failure(error):
            if isinstance(error, JsonRpcError) and error.message == 'Inbox message identity conflict':
                return dict(error_code='append_conflict',error_phase='inbox',reason='same_id_different_body')
            return {}
        return self.trace.call('native.append',lambda:runtime.append(mid,message),
            lambda result:dict(result_category=result['status'],result_count=int(result['status']=='accepted')),
            failure=failure,injection_point=self._testMethodName)

    def seal(self, runtime):
        return self.trace.call('native.seal',runtime.seal,lambda sealed:dict(
            result_category='sealed' if sealed else 'busy',result_count=int(sealed)))

    def wait_idle(self, subscription):
        deadline = time.monotonic()+12
        for _ in range(256):
            remaining = deadline-time.monotonic()
            self.assertGreater(remaining,0)
            notification = subscription.next(timeout_seconds=remaining)
            if notification.method=='session.status' and notification.payload.get('status')=='idle':
                return
        self.fail('Expected idle notification within event budget')

    def tearDown(self):
        restored = self._testMethodName.startswith('test_checkpoint')
        busy = self._testMethodName.startswith('test_busy')
        expected = 3 if restored else 2

        def route():
            names = [call['name'] for call in self.trace.calls]
            routes = ['native.run']*(2 if restored else 1)+['native.append']*(4 if busy else 1)
            routes += ['native.seal']*(1 if restored else 2)
            if busy:
                routes.append('native.stale_append')
            if restored:
                routes.extend(['native.checkpoint','native.restore'])
            self.assertCountEqual(names,routes)
            self.assertEqual(sum(c['outcome']=='failed' for c in self.trace.calls),int(busy))
            return dict(result_count=len(names),expected_count=len(routes))

        def identity():
            self.assertEqual(self.sessions,['native-inbox']*(1+int(restored)))
            self.assertEqual({row['lane'] for row in Stub.requests},{'lane0'})
            return dict(matched_count=len(self.sessions))

        def unique():
            messages = [row['latest'] for row in Stub.requests]
            self.assertEqual(len(messages),expected)
            self.assertEqual(len(set(messages)),expected)
            self.assertTrue(all('CHANGED-CONTENT' not in text and 'after seal' not in text for text in messages))
            return dict(request_sent=len(messages),expected_count=expected)

        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('original_identity_preserved',identity)
        self.trace.assertion('no_duplicate_side_effects',unique)

    @contextmanager
    def runtime(self):
        with tempfile.TemporaryDirectory(dir='.data', prefix='native-inbox-') as temp:
            root = Path(temp).resolve()
            Stub.workspace = root; Stub.release.clear(); Stub.blocked.clear(); Stub.requests = []
            server = ThreadingHTTPServer(('127.0.0.1', 0), Stub)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            with protocol_only_ledger(), patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'local-stub-only',
                    'DEEPSEEK_BASE_URL': f'http://127.0.0.1:{server.server_port}',
                    'XIAOBAI_DSH_MODEL': 'deepseek-chat', 'XIAOBAI_LIBRARY_SYNC_ENABLED': '0'}):
                pool = Pool(root, str(root / 'unused.sock'))
                runtime = pool.turn({'session_id': 'native-inbox'})
                try:
                    session = runtime.session(runtime.sid, None, Store(), input_id='a' * 32)
                    self.sessions.append(runtime.sid)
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
            future = executor.submit(self.run_input, session, 'MUX:lane0 BLOCK-ROUND')
            try:
                self.blocked()
                message_id = 'b' * 32
                before = time.monotonic()
                first = self.append(runtime,message_id, 'APPENDED-USER-MESSAGE')
                second = self.append(runtime,message_id, 'APPENDED-USER-MESSAGE')
                self.assertEqual(first['status'], 'accepted')
                self.assertEqual(second['status'], 'accepted')
                self.assertLess(time.monotonic() - before, 1)
                self.assertFalse(future.done())
                self.assertFalse(self.seal(runtime))
                with self.assertRaises(JsonRpcError) as conflict:
                    self.append(runtime,message_id, 'CHANGED-CONTENT')
                self.assertEqual(conflict.exception.message, 'Inbox message identity conflict')
                self.assertIsInstance(conflict.exception.code, int)
                reply = self.trace.call('native.stale_append',lambda: runtime.harness.client._request_raw('xiaobai/session/append', {
                    'sessionId': runtime.sid, 'lease': 'wrong-lease', 'messageId': 'c' * 32, 'text': 'stale'},
                    timeout_seconds=3),lambda result:dict(result_category=result['status'],result_count=int(result['status']=='accepted')))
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
            self.assertTrue(self.seal(runtime))
            self.assertEqual(self.append(runtime,'d' * 32, 'after seal')['status'], 'closed')

    def test_idle_append_then_seal_waits_for_the_accepted_message(self):
        with self.runtime() as (runtime, session):
            self.assertEqual(self.run_input(session,'MUX:lane0 INITIAL').finish_reason, 'completed')
            with runtime.harness.client.subscribe_session_notifications(runtime.sid) as subscription:
                self.assertEqual(self.append(runtime,'b' * 32, 'BLOCK-ROUND APPEND-WHILE-IDLE')['status'], 'accepted')
                self.blocked(); self.assertFalse(self.seal(runtime))
                Stub.release.set()
                self.wait_idle(subscription)
            self.assertTrue(self.seal(runtime))
            self.assertEqual(len(Stub.requests), 2)

    def test_checkpoint_restore_binds_new_input_instead_of_old_appended_identity(self):
        with self.runtime() as (runtime, session):
            self.assertEqual(self.run_input(session,'MUX:lane0 INITIAL').finish_reason, 'completed')
            with runtime.harness.client.subscribe_session_notifications(runtime.sid) as subscription:
                self.append(runtime,'b' * 32, 'APPENDED-BEFORE-CHECKPOINT')
                self.wait_idle(subscription)
            self.assertTrue(self.seal(runtime))
            runtime.stop(); store = Store(); manifest = self.trace.call('native.checkpoint',
                lambda:runtime.checkpoint(runtime.sid,store),lambda data:dict(result_category='checkpoint',resource_count=len(data)))
            runtime.close()
            restored = runtime.pool.turn({'session_id': runtime.sid})
            try:
                self.sessions.append(restored.sid)
                session = self.trace.call('native.restore',lambda:restored.session(restored.sid,manifest,store,input_id='c'*32),
                    lambda result:dict(result_category='session',resource_count=int(result is not None)))
                result = self.run_input(session,'NEW-USER-AFTER-RESTORE')
                self.assertEqual(result.finish_reason, 'completed')
                starts = [event for event in result.events if event['type'] == 'step/start']
                self.assertTrue(starts)
                self.assertTrue(all(event['data']['inputTurnId'] == 'c' * 32 for event in starts))
            finally:
                restored.close()


if __name__ == '__main__': unittest.main(verbosity=2)

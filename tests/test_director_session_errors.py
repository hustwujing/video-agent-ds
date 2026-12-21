"""Isolated native receipts and failure settlement, without external calls."""
from contextlib import nullcontext
from pathlib import Path
import runpy
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

worker = Path(__file__).resolve().parents[1] / 'dsh-worker'
sys.path.insert(0, str(worker))
import inbox
from shared import db
from shared.errors import Cancelled, Failure, OperationError
from notification_spool import SpoolOverflow


class SessionErrors(unittest.TestCase):
    def setUp(self):
        self.runtime = Mock(inbox_lock=threading.RLock())
        self.box = inbox.Inbox(self.runtime, {'id': 'cid'}, {'id': 'parent'})
        self.box.tools = Mock()
        self.original = OperationError(Failure('context_restore_failed', '上下文读取失败', 'context_restore', '核对记录'))

    def test_transport_preserves_domain_errors(self):
        for error in (self.original, Cancelled(), db.LeaseLost()):
            with self.assertRaises(type(error)) as raised:
                self.box.transport(Mock(side_effect=error))
            self.assertIs(raised.exception, error)

    def test_spool_error_is_not_network_failure(self):
        with self.assertRaises(OperationError) as raised:
            self.box.transport(Mock(side_effect=SpoolOverflow('private')))
        failure = raised.exception.failure
        self.assertEqual(failure.code, 'director_notification_buffer_failed')
        self.assertFalse(failure.retryable)
        self.assertEqual(failure.side_effect_state, 'unknown')

    def test_closed_receipt_requires_no_conflicting_identity(self):
        for reply, reason in [
            ({'status': 'closed', 'messageId': 'other'}, 'append_identity_mismatch'),
            ({'status': 'closed', 'messageId': None}, 'append_identity_mismatch'),
            ({'status': 'accepted'}, 'append_identity_missing'),
            ({}, 'append_status_invalid'), (None, 'invalid_append_receipt'),
            ({'status': 'closed'}, None), ({'status': 'closed', 'messageId': 'child'}, None)
        ]:
            with self.subTest(reply=reply), patch.object(inbox, 'director_inbox') as store, \
                    patch.object(inbox, 'value', return_value=1), patch.object(inbox.turns, 'input_text', return_value='x'), \
                    patch.object(inbox.obs, 'event') as event:
                store.reserve.return_value = {'id': 'child', 'expired': False}
                self.runtime.append.return_value = reply
                if reason:
                    with self.assertRaises(OperationError) as raised:
                        self.box.drain()
                    self.assertEqual(raised.exception.failure.code, 'director_append_unknown')
                    self.assertEqual(event.call_args.kwargs['reason'], reason)
                    store.reject_closed.assert_not_called()
                else:
                    self.box.drain()
                    store.reject_closed.assert_called_once()
                store.acknowledge.assert_not_called()

    def test_secondary_stop_failure_does_not_prevent_settlement(self):
        execute = runpy.run_path(str(worker / 'main.py'))['execute_turn']
        self.runtime.stop.side_effect = TimeoutError('private')
        with tempfile.TemporaryDirectory() as self.runtime.directory, patch.dict(execute.__globals__, {
            'heartbeat': Mock(return_value=nullcontext()), 'library_paths': Mock(pinned_task=Mock(return_value=nullcontext())),
            'watch_stop': Mock(return_value=nullcontext()), 'ObjectStore': Mock(side_effect=self.original),
            'obs': Mock(), 'turns': Mock()
        }):
            finish = execute.__globals__['turns'].finish
            execute(self.runtime, Mock(), {'id':'cid','lease':'l','session_id':'s'}, {'id':'tid'})
            self.assertEqual(finish.call_args.kwargs['failure']['code'], self.original.failure.code)
            self.runtime.close.assert_called_once()

    def test_context_restore_errors_are_not_user_input(self):
        classify = runpy.run_path(str(worker / 'main.py'))['context_failure']
        for error, code in [(ValueError('private'), 'director_context_invalid'),
                            (TimeoutError('private'), 'director_context_timeout'),
                            (FileNotFoundError('private'), 'director_context_missing')]:
            result = classify(error)
            self.assertEqual(result.code, code)
            self.assertNotIn('private', str(result.public()))
        self.assertIs(classify(self.original), self.original.failure)

    def test_missing_terminal_reason_cannot_be_erased_by_later_success(self):
        client = self.runtime.harness.client
        subscription = Mock()
        client.subscribe_session_notifications.return_value = nullcontext(subscription)
        subscription.next.side_effect = [
            Mock(method='session.event', payload={'event': {'type': 'turn/end', 'data': {}}}),
            Mock(method='session.event', payload={'event': {'type': 'turn/end', 'data': {'reason': {'kind':'success'}}}}),
            Mock(method='session.status', payload={'status':'idle'})]
        with patch.object(inbox, '_is_inbox_receipt', return_value=True), patch.object(self.box, 'drain'), \
                patch.object(inbox.director_diagnostics, 'record') as record:
            result = self.box.run(Mock(), 'x', on_notification=Mock())
            self.assertEqual(result.finish_reason, 'invalid_terminal_reason')
            record.assert_called_once()
        validate = runpy.run_path(str(worker / 'main.py'))['require_terminal_success']
        for reason in (result.finish_reason, None):
            with self.assertRaises(OperationError) as raised:
                validate(reason)
            self.assertEqual(raised.exception.failure.code, 'director_terminal_invalid')

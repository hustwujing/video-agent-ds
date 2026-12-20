import runpy
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from inbox import Inbox
from shared import director_inbox, director_model_requests
from shared.errors import Failure, OperationError


class AppendDiagnostics(unittest.TestCase):
    def test_unconfirmed_reply_never_requeues_or_acknowledges(self):
        for reply in (None, [], {}, {'status': 'accepted', 'messageId': 'wrong'}):
            with self.subTest(reply=reply), patch.object(director_inbox, 'reserve',
                    return_value={'expired': False, 'id': 'child'}), patch.object(director_inbox, 'acknowledge') as ack, \
                    patch.object(director_inbox, 'reject_closed') as reject, patch('inbox.turns.input_text', return_value='text'), \
                    patch('inbox.value', return_value=1), patch('inbox.obs.event') as log:
                runtime = SimpleNamespace(inbox_lock=threading.RLock(), append=Mock(return_value=reply))
                inbox = Inbox(runtime, {'id': 'conversation'}, {'id': 'parent'})
                inbox.tools = Mock()
                with self.assertRaises(OperationError) as caught:
                    inbox.drain()
                self.assertEqual(caught.exception.failure.code, 'director_append_unknown')
                self.assertEqual(log.call_args.kwargs['reason'], 'invalid_append_receipt')
                self.assertEqual(log.call_args.kwargs['turn_id'], 'child')
                runtime.append.assert_called_once()
                ack.assert_not_called()
                reject.assert_not_called()

    def test_diagnostic_lookup_does_not_hide_original_append_failure(self):
        resolve = runpy.run_path('dsh-worker/main.py')['execution_error']
        failure = Failure('director_append_unknown', '追加消息回执待核对', 'reconciliation', side_effect_state='unknown')
        pending = SimpleNamespace(error=OperationError(failure))
        with patch.object(director_model_requests, 'execution_failure', return_value=None) as lookup:
            self.assertEqual(resolve(ConnectionError(), pending, 'cid', 'lease'), failure)
            lookup.side_effect = RuntimeError('unavailable')
            self.assertEqual(resolve(ConnectionError(), pending, 'cid', 'lease'), failure)
            self.assertEqual(lookup.call_count, 2)

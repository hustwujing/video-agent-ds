"""Owned child receipts, no real provider or SQL."""
from contextlib import nullcontext
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'dsh-worker'))
import scriptwriter
import storyboard
from shared import storyboard_transport as transport
from shared.errors import OperationError


class ChildErrors(unittest.TestCase):
    def test_completed_unusable_content(self):
        for role, prefix in [('storyboard','storyboard'), ('script_writer','scriptwriter')]:
            for stream, fields in [(False, {}), (False, {'message':{'content':' '}}),
                                   (True, {'delta':{}}), (True, {'delta':{'content':[]}})]:
                with self.subTest(role=role, stream=stream, fields=fields):
                    client = MagicMock()
                    response = client.getresponse.return_value.__enter__.return_value
                    response.status = 200
                    response.getheader.return_value = 'text/event-stream' if stream else 'application/json'
                    raw = json.dumps({'choices':[dict(index=0, finish_reason='stop', **fields)]}).encode()
                    response.read1.side_effect = [b'data: '+raw+b'\n\n' if stream else raw, b'']
                    with patch.object(transport, 'HTTPSConnection', return_value=client), \
                            patch.object(transport, 'interruptible', return_value=nullcontext([None])), \
                            patch.object(transport, '_remaining'), patch.object(transport, 'ledger') as ledger, \
                            self.assertRaises(OperationError) as raised:
                        transport.complete([], request_id='1'*32, role=role,
                            configuration=('test', urlsplit('https://model.invalid'), 'dummy'))
                    failure = raised.exception.failure
                    self.assertEqual(failure.code, prefix+'_output_incomplete')
                    self.assertIn('模型已结束', failure.message)
                    self.assertFalse(failure.retryable)
                    self.assertEqual(failure.side_effect_state, 'completed')
                    ledger.finish.assert_called_once_with('1'*32, 'completed', failure.code)
                    client.request.assert_called_once()

    def test_original_result_is_bound_to_task_and_revision(self):
        for module, effect in [(storyboard,'completed'), (scriptwriter,'completed'), (scriptwriter,'none')]:
            for obj in [None, {'task_id':'other','revision':1}, {'task_id':'t','revision':2}]:
                with self.subTest(module=module, effect=effect, obj=obj):
                    runtime = object.__new__(module.Runtime)
                    runtime.get = MagicMock(return_value=obj)
                    runtime.view = MagicMock()
                    with self.assertRaises(OperationError) as raised:
                        runtime.prior(dict(state='completed', task_id='t', revision=1,
                                           result_ref={'size':5}, side_effect_state=effect))
                    failure = raised.exception.failure
                    self.assertEqual((failure.phase, failure.side_effect_state), ('recovery', effect))
                    self.assertIn('task_id=t', failure.guidance)
                    runtime.view.assert_not_called()

    def test_publication_cause_survives_receipt_failure_and_view_does_not_republish(self):
        from child_failure import result_error
        from shared.errors import Failure, Cancelled
        for role in ('storyboard', 'scriptwriter'):
            operation = dict(task_id='t', revision=3)
            save = MagicMock(side_effect=TimeoutError('private'))
            original = OperationError(Failure('revision_conflict', '版本冲突', 'publication'))
            with self.assertRaises(OperationError) as raised:
                result_error(operation, role, 'completed', 'publication', original, save)
            save.assert_called_once()
            failure = raised.exception.failure
            self.assertEqual((failure.code, failure.side_effect_state), ('revision_conflict', 'completed'))
            self.assertFalse(failure.retryable)
            with self.assertRaises(OperationError) as raised:
                result_error(operation, role, 'completed', 'presentation', ValueError('private'), save)
            self.assertNotIn('private', str(raised.exception.failure))
            with self.assertRaises(Cancelled):
                result_error(operation, role, 'completed', 'presentation', Cancelled(), save)
            save.assert_called_once()

    def test_secondary_ledger_errors_do_not_replace_http_status(self):
        for status, effect in [(429, 'none'), (503, 'unknown'), (200, 'completed')]:
            client = MagicMock()
            response = client.getresponse.return_value.__enter__.return_value
            response.status = status
            response.getheader.return_value = 'application/json'
            response.read1.side_effect = [b'{"choices":[{"finish_reason":"stop","message":{"content":"ok"}}]}', b'']
            with patch.object(transport, 'HTTPSConnection', return_value=client), \
                    patch.object(transport, 'interruptible', return_value=nullcontext([None])), \
                    patch.object(transport, '_remaining'), patch.object(transport, 'ledger') as ledger, \
                    self.assertRaises(OperationError) as raised:
                if status != 200:
                    ledger.record_identity.side_effect = RuntimeError('private')
                ledger.finish.side_effect = RuntimeError('private')
                transport.complete([], request_id='1'*32,
                    configuration=('test', urlsplit('https://model.invalid'), 'dummy'))
            failure = raised.exception.failure
            self.assertEqual(failure.side_effect_state, effect)
            self.assertIn(str(status) if status != 200 else '账本', failure.message)
            self.assertNotIn('private', failure.message)
            client.request.assert_called_once()

    def test_corrupt_response_identity_blocks_recovery_before_apply(self):
        task = dict(task_id='t', revision=3, effective_settings={'settings_hash':'s'})
        original = dict(model_request_id='m', response_ref={}, input_ref={}, action='create')
        for module in (storyboard, scriptwriter):
            runtime = object.__new__(module.Runtime)
            runtime.protocol = MagicMock()
            runtime.get = MagicMock(return_value=None)
            if module is scriptwriter:
                runtime.get.side_effect = [dict(operation={'action':'create'},session={'settings_hash':'s'}), None]
            with self.assertRaises(OperationError) as raised:
                if module is scriptwriter:
                    runtime.recover(task, original)
                else:
                    runtime.recover_response(task, original)
            failure = raised.exception.failure
            self.assertEqual(failure.code, module.__name__ + '_response_identity_mismatch')
            self.assertEqual((failure.phase, failure.side_effect_state), ('recovery','completed'))
            runtime.protocol.assert_not_called()

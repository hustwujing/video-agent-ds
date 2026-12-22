from contextlib import nullcontext
import json
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from time import monotonic

from shared import storyboard_transport as transport
from shared.errors import Cancelled, OperationError
from v6_boundary_hooks import socket_evidence


class StoryboardTransport(unittest.TestCase):
    def call(self, client, check=None, *, role='storyboard'):
        configuration = ('test-model', urlsplit('https://model.invalid/v1/chat/completions'), 'private-test-key')
        with patch.object(transport, 'HTTPSConnection', return_value=client), \
                patch.object(transport, 'interruptible', return_value=nullcontext([None])), \
                patch.object(transport, '_remaining'), patch.object(transport.ledger, 'record_identity'), \
                patch.object(transport.ledger, 'finish') as finish:
            self.finish = finish
            self.observation = {}
            return transport.complete([{'role': 'user', 'content': 'fixture'}], request_id='1' * 32,
                                      configuration=configuration, check=check, observation=self.observation, role=role)

    def response(self, status=200, reason='stop'):
        response = Mock(status=status)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.getheader.return_value = 'original-provider-request'
        body = json.dumps({'choices': [{'finish_reason': reason, 'message': {'content': '{"a2a_state":"completed"}'}}]}).encode()
        response.read1.side_effect = [body, b'']
        client = Mock()
        client.getresponse.return_value = response
        return client

    def test_socket_failure_after_submission_is_unknown_and_never_retried(self):
        client = Mock()
        client.getresponse.side_effect = TimeoutError('response timed out')
        with self.assertRaises(OperationError) as error:
            self.call(client)
        self.assertEqual(client.request.call_count, 1)
        self.assertEqual(error.exception.failure.side_effect_state, 'unknown')
        self.assertIn('原请求', error.exception.failure.message)
        self.finish.assert_called_once_with('1' * 32, 'unknown', 'storyboard_outcome_unknown')

    def test_cancellation_before_submission_releases_reserved_request(self):
        client = Mock()
        with self.assertRaises(Cancelled):
            self.call(client, check=Mock(side_effect=Cancelled()))
        client.request.assert_not_called()
        self.finish.assert_called_once_with('1' * 32, 'rejected', 'storyboard_request_failed')
        self.assertEqual(self.observation['side_effect_state'], 'none')
        self.assertFalse(self.observation['request_sent'])

    def test_cancellation_after_submission_preserves_unknown_without_resend(self):
        client = self.response()
        with self.assertRaises(Cancelled):
            self.call(client, check=Mock(side_effect=[None, None, Cancelled()]))
        self.assertEqual(client.request.call_count, 1)
        self.assertEqual(self.observation['side_effect_state'], 'unknown')
        self.assertTrue(self.observation['request_sent'])
        self.assertEqual(self.finish.call_args.args[1], 'unknown')

    def test_known_rejection_is_distinct_from_ambiguous_server_error(self):
        for status, outcome in ((429, 'rejected'), (503, 'unknown')):
            with self.subTest(status=status):
                client = self.response(status)
                with self.assertRaises(OperationError) as error:
                    self.call(client)
                self.assertIn(str(status), error.exception.failure.message)
                self.assertEqual(self.finish.call_args.args[1], outcome)
                self.assertEqual(client.request.call_count, 1)

    def test_truncated_output_is_known_completed_not_safe_to_blindly_retry(self):
        client = self.response(reason='length')
        with self.assertRaises(OperationError) as error:
            self.call(client)
        self.assertEqual(error.exception.failure.side_effect_state, 'completed')
        self.assertEqual(self.finish.call_args.args[1], 'completed')
        self.assertEqual(client.request.call_count, 1)

    def test_terminal_diagnostics_distinguish_requested_budget_and_reported_usage(self):
        for role in ('storyboard', 'script_writer'):
            for streaming, reason in ((True, 'length'), (False, 'content_filter')):
                client = self.response()
                response = client.getresponse.return_value
                key = 'delta' if streaming else 'message'
                body = json.dumps({'choices': [{'index': 0, 'finish_reason': reason,
                    key: {'content': '中', 'reasoning_content': 'PRIVATE'}}],
                    'usage': {'completion_tokens': 201, 'prompt_tokens': True,
                              'completion_tokens_details': {'reasoning_tokens': 199}}}).encode()
                if streaming:
                    response.getheader.return_value = 'text/event-stream'
                    body = b'data: ' + body + b'\n\n'
                response.read1.side_effect = [body, b'']
                with self.subTest(role=role, streaming=streaming), patch.object(transport, 'report') as emit:
                    with self.assertRaises(OperationError):
                        self.call(client, role=role)
                    self.assertEqual(client.request.call_count, 1)
                    self.assertEqual(self.finish.call_args.args[1], 'completed')
                    evidence = emit.call_args.kwargs['diagnostic']
                    self.assertEqual(evidence['finish_reason'], reason)
                    self.assertEqual(evidence['max_output_tokens'], json.loads(client.request.call_args.kwargs['body'])['max_tokens'])
                    self.assertEqual(evidence['output_tokens'], 201)
                    self.assertEqual(evidence['reasoning_tokens'], 199)
                    self.assertNotIn('prompt_tokens', evidence)
                    self.assertNotIn('PRIVATE', str(evidence))
                    if streaming:
                        self.assertEqual((evidence['stream_events'], evidence['visible_bytes']), (1, 3))

    def test_success_records_original_identity_and_only_returns_visible_content(self):
        client = self.response()
        self.assertEqual(self.call(client), '{"a2a_state":"completed"}')
        self.assertEqual(json.loads(client.request.call_args.kwargs['body'])['response_format'], {'type':'json_object'})
        self.finish.assert_called_once_with('1' * 32, 'completed', None)


class StoryboardSocketCancellation(unittest.TestCase):
    @socket_evidence
    def test_cancel_interrupts_real_blocked_response_headers_without_another_post(self):
        received = Event(); release = Event(); cancelled = Event()
        calls = []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                calls.append(self.headers['X-Client-Request-Id'])
                received.set()
                release.wait(5)
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        serving = Thread(target=server.serve_forever, daemon=True); serving.start()
        observation = {}; errors = []
        def check():
            if cancelled.is_set():
                raise Cancelled()
        def request():
            try:
                transport.complete([], request_id='2' * 32,
                    configuration=('fixture', urlsplit(f'https://127.0.0.1:{server.server_port}/model'), 'fixture-key'),
                    check=check, observation=observation)
            except Exception as error:
                errors.append(error)
        try:
            with patch.object(transport, 'HTTPSConnection', HTTPConnection), \
                    patch.object(transport.ledger, 'finish') as finish:
                worker = Thread(target=request, daemon=True); worker.start()
                self.assertTrue(received.wait(3))
                started = monotonic(); cancelled.set(); worker.join(timeout=2)
                self.assertFalse(worker.is_alive(), 'cancellation left the response wait blocked')
                self.assertLess(monotonic() - started, 2)
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], Cancelled)
                self.assertEqual(calls, ['2' * 32])
                self.assertEqual(observation['side_effect_state'], 'unknown')
                self.assertEqual(finish.call_args.args[1], 'unknown')
        finally:
            release.set(); server.shutdown(); server.server_close(); serving.join(timeout=2)


if __name__ == '__main__':
    unittest.main()

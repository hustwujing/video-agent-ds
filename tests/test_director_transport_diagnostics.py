"""Actual loopback relay diagnostics; SQL ledger and cloud boundary are controlled."""
from contextlib import ExitStack
import http.client
import json
import os
import socket
from threading import Event, Thread
import unittest
from unittest.mock import patch

from check_director_model_relay import Relay, Upstream
import model_trace


class DirectorTransportDiagnostics(unittest.TestCase):
    def exchange(self, mode):
        events, ended = [], Event()
        def record(name, **fields):
            events.append((name, fields))
            if name == 'model.http.end': ended.set()
        with ExitStack() as stack:
            if mode == 'preconnect':
                upstream = stack.enter_context(socket.socket())
                upstream.bind(('127.0.0.1', 0))  # Bound but not listening: deterministic refusal.
                port = upstream.getsockname()[1]
                calls = []
            else:
                upstream = Upstream(mode)
                thread = Thread(target=upstream.serve_forever, kwargs={'poll_interval': .01}, daemon=True)
                thread.start()
                stack.callback(thread.join, 2)
                stack.callback(upstream.server_close)
                stack.callback(upstream.shutdown)
                port, calls = upstream.server_port, upstream.calls
            stack.enter_context(patch.dict(os.environ, {
                'XIAOBAI_DSH_PROXY_TOTAL_SECONDS': '3', 'XIAOBAI_DSH_PROXY_BODY_SECONDS': '1',
                'XIAOBAI_DSH_PROXY_CONNECT_SECONDS': '1', 'XIAOBAI_DSH_PROXY_READ_SECONDS': '1',
                'XIAOBAI_DSH_PROXY_ENTRY_LIMIT': '8', 'XIAOBAI_CLUSTER_DSH_HARNESS_COUNT': '1'}))
            stack.enter_context(patch.object(model_trace.ledger, 'reserve', return_value={'request_id': 'original-request'}))
            stack.enter_context(patch.object(model_trace.ledger, 'record_identity'))
            finish = stack.enter_context(patch.object(model_trace.ledger, 'finish'))
            stack.enter_context(patch.object(model_trace.director_diagnostics, 'record_upstream', return_value=None))
            stack.enter_context(patch.object(model_trace.obs, 'capture'))
            stack.enter_context(patch.object(model_trace.obs, 'event', side_effect=record))
            relay = Relay(f'http://127.0.0.1:{port}', 'private-api-key')
            stack.callback(relay.close)
            client = http.client.HTTPConnection('127.0.0.1', relay.server.server_port, timeout=4)
            stack.callback(client.close)
            client.request('POST', '/v1/messages', json.dumps({'model': 'controlled',
                'messages': [{'role': 'user', 'content': 'private-prompt-text'}], 'max_tokens': 16}),
                {'x-api-key': relay.key, 'Content-Type': 'application/json'})
            response = client.getresponse()
            response.read()
            self.assertTrue(ended.wait(2), 'Missing terminal relay event')
            self.assertEqual(len(calls), 0 if mode == 'preconnect' else 1)
            self.assertTrue(finish.called)
            self.assertTrue(all(c.args[0] == 'original-request' for c in finish.call_args_list))
        self.assertNotIn('private-api-key', json.dumps(events))
        self.assertNotIn('private-prompt-text', json.dumps(events))
        return {name: fields for name, fields in events}

    def test_reset_preserves_unknown_and_original_sent_request_diagnostics(self):
        events = self.exchange('reset')
        for name in ('model.http.stream_error', 'model.http.end'):
            row = events[name]
            self.assertEqual(row['model_request_id'], 'original-request')
            self.assertEqual(row['error_code'], 'director_model_outcome_unknown')
            self.assertEqual(row['error_phase'], 'model_request')
            self.assertEqual(row['reason'], 'model_connection_interrupted_after_send')
            self.assertEqual(row['side_effect_state'], 'unknown')
            self.assertIs(row['request_sent'], True)
            self.assertEqual(row['response_bytes'], 0)
        self.assertEqual(events['model.http.end']['outcome'], 'unknown')

    def test_preconnect_failure_does_not_claim_remote_submission(self):
        events = self.exchange('preconnect')
        for name in ('model.http.stream_error', 'model.http.end'):
            row = events[name]
            self.assertEqual(row['error_code'], 'director_model_preconnect_failed')
            self.assertEqual(row['reason'], 'model_connection_failed_before_send')
            self.assertEqual(row['side_effect_state'], 'none')
            self.assertIs(row['request_sent'], False)

    def test_http_rejection_and_unknown_keep_distinct_original_states(self):
        for mode, state, status, reason in (
                ('reject', 'rejected', 429, 'upstream_http_rejected'),
                ('unknown_status', 'unknown', 503, 'upstream_http_result_unconfirmed')):
            with self.subTest(mode=mode):
                events = self.exchange(mode)
                self.assertNotIn('model.http.stream_error', events)
                row = events['model.http.end']
                self.assertEqual((row['outcome'], row['status'], row['reason']), (state, status, reason))
                self.assertEqual(row['error_phase'], 'model_request')
                self.assertEqual(row['side_effect_state'], 'none' if state == 'rejected' else 'unknown')
                self.assertIs(row['request_sent'], True)

    def test_completed_result_does_not_invent_error_diagnostics(self):
        events = self.exchange('normal')
        self.assertNotIn('model.http.stream_error', events)
        row = events['model.http.end']
        self.assertEqual(row['outcome'], 'completed')
        self.assertEqual(row['side_effect_state'], 'completed')
        for name in ('error_code', 'error_phase', 'reason'): self.assertIsNone(row[name])
        self.assertGreater(row['response_bytes'], 0)


if __name__ == '__main__': unittest.main()

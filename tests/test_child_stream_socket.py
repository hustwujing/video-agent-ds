"""Actual HTTP sockets for child stream deadlines; no paid model calls."""
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from threading import Event, Thread
from time import monotonic
from unittest.mock import patch
import unittest
import uuid

from scripts.real_machine_hooks import DirectToolEvidence
from v6_generation_process_evidence import failure
from urllib.parse import urlsplit

from shared import storyboard_transport as transport
from shared.errors import Cancelled, OperationError
from test_agent_stream import frame


class Socket(unittest.TestCase):
    def setUp(self):
        self.evidence=self.enterContext(DirectToolEvidence(self._testMethodName,{'execution_id':uuid.uuid4().hex}))
        self.requests, self.sent, self.finished, self.providers = [], [], [], []

    def tearDown(self):
        expected = {'test_truncated_eof_and_cancel_keep_original_unknown':2,
                    'test_known_truncation_and_bad_content_preserve_completed_fact':3}.get(self._testMethodName,1)

        def route():
            self.assertEqual([item['name'] for item in self.evidence.calls],['storyboard.complete']*expected)
            return {'matched_count':len(self.evidence.calls),'expected_count':expected}

        def duplicates():
            self.assertEqual(len(self.sent),expected)
            self.assertEqual(len(set(self.requests)),expected)
            return {'submit_count':len(self.sent),'expected_count':expected}

        def identity():
            self.assertEqual(self.sent,self.requests)
            self.assertEqual(self.finished,self.requests)
            self.assertEqual(self.providers,[(rid,'original-stream') for rid in self.requests])
            return {'matched_count':len(self.finished),'expected_count':expected}

        self.evidence.assertion('dedicated_tools_first',route)
        self.evidence.assertion('no_duplicate_side_effects',duplicates)
        self.evidence.assertion('original_identity_preserved',identity)

    @contextmanager
    def server(self, chunks, *, pause=0, cancel=False):
        release, cancelled = Event(), Event()
        calls, progress = [], []
        request_id = uuid.uuid4().hex
        self.requests.append(request_id)
        sent = self.sent
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):pass
            def do_POST(self):
                sent.append(self.headers.get('X-Client-Request-Id'))
                calls.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
                self.send_header('X-Request-Id', 'original-stream')
                self.end_headers()
                try:
                    for chunk in chunks:
                        self.wfile.write(chunk);self.wfile.flush()
                        if cancel:cancelled.set()
                        if release.wait(pause):break
                except (BrokenPipeError, ConnectionResetError):pass
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        server.daemon_threads = True
        serving = Thread(target=server.serve_forever, daemon=True)
        serving.start()
        original_value = transport.value
        def short_deadline(name):
            return .2 if name.endswith('_STEP_SECONDS') else original_value(name)
        observation = {}
        def check():
            if cancelled.is_set():raise Cancelled()
        def complete():
            return transport.complete([], request_id=request_id,
                configuration=('fixture', urlsplit(f'https://127.0.0.1:{server.server_port}/model'), 'fixture'),
                observation=observation, check=check, progress=progress.append)
        def request():
            return self.evidence.call('storyboard.complete', complete,
                lambda result:{'result_category':'response','actual_bytes':len(result.encode())},
                failure=failure,injection_point=self._testMethodName)
        try:
            with patch.object(transport, 'HTTPSConnection', HTTPConnection), \
                 patch.object(transport.ledger, 'finish') as finish, \
                 patch.object(transport.ledger, 'record_identity') as identity, \
                 patch.object(transport, 'value', side_effect=short_deadline):
                yield request, calls, progress, observation, finish, identity
                self.finished.extend(item.args[0] for item in finish.call_args_list)
                self.providers.extend(item.args for item in identity.call_args_list)
        finally:
            release.set();server.shutdown();server.server_close();serving.join(timeout=2)

    def test_real_stream_split_bytes_finishes_once_without_private_reasoning(self):
        body = frame({'reasoning_content': 'PRIVATE_STREAM_REASONING', 'content': '你好'}) + frame(reason='stop')
        with self.server([body[i:i+3] for i in range(0, len(body), 3)]) as (request, calls, progress, observation, finish, identity):
            self.assertEqual(request(), '你好')
            self.assertEqual(len(calls), 1)
            self.assertIs(calls[0]['stream'], True)
            self.assertTrue(progress)
            self.assertTrue(all(type(item) is int and item <= 6 for item in progress))
            self.assertNotIn('PRIVATE_STREAM_REASONING', str(observation))
            finish.assert_called_once_with(self.requests[0], 'completed', None)
            identity.assert_called_once_with(self.requests[0], 'original-stream')

    def test_trickle_cannot_extend_total_deadline_and_does_not_resubmit(self):
        with self.server([b': keepalive\n\n'] * 20, pause=.03) as (request, calls, _, observation, finish, _):
            started = monotonic()
            with self.assertRaises(OperationError) as caught:request()
            self.assertLess(monotonic() - started, 1)
            self.assertEqual(caught.exception.failure.side_effect_state, 'unknown')
            self.assertEqual(len(calls), 1)
            self.assertEqual(finish.call_args.args[1], 'unknown')
            self.assertEqual(observation['side_effect_state'], 'unknown')

    def test_truncated_eof_and_cancel_keep_original_unknown(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel), self.server([frame({'content': 'partial'})], pause=.05, cancel=cancel) as (request, calls, _, observation, finish, _):
                with self.assertRaises(Cancelled if cancel else OperationError):
                    request()
                self.assertEqual(len(calls), 1)
                self.assertEqual(finish.call_args.args[1], 'unknown')
                self.assertEqual(observation['side_effect_state'], 'unknown')

    def test_known_truncation_and_bad_content_preserve_completed_fact(self):
        for body in (frame({'content': 'partial'}, reason='length'), frame(reason='stop'),
                     frame({'content': []}, reason='stop')):
            with self.subTest(body=body), self.server([body]) as (request, calls, _, observation, finish, _):
                with self.assertRaises(OperationError) as caught:request()
                self.assertEqual(caught.exception.failure.code, 'storyboard_output_incomplete')
                self.assertEqual(caught.exception.failure.side_effect_state, 'completed')
                self.assertEqual(finish.call_args.args[1], 'completed')
                self.assertEqual(len(calls), 1)

    def test_disabled_stream_still_parses_the_one_actual_response(self):
        with patch.dict(os.environ, {'XIAOBAI_CHILD_MODEL_STREAM_ENABLED': '0'}), \
             self.server([frame({'content': 'ok'}, reason='stop')]) as (request, calls, *_):
            self.assertEqual(request(), 'ok')
            self.assertIs(calls[0]['stream'], False)
            self.assertEqual(len(calls), 1)


if __name__ == '__main__':unittest.main()

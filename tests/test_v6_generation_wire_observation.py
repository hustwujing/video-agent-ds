"""Direct worker, actual loopback TLS bytes and host logs. Only SQL is simulated."""
import asyncio
from contextlib import nullcontext, suppress
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from shared import direct_execution as host, direct_media_http as http, direct_snapshot
from shared.direct_batch import compile_batch
from shared.errors import OperationError
from shared.media_reconciliation import direct_reader
from shared.media_routes import RouteAccess, RouteChoice, RouteRegistry
from test_direct_media_adapters import PROMPT
from test_direct_snapshot import loaded, plan, rehash

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT/'edit-worker'), *sys.path]):
    import direct_generation as worker


class GenerationWireObservation(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        parent = ROOT / '.data' / 'tmp'
        parent.mkdir(parents=True, exist_ok=True)
        cls.root = Path(cls.enterClassContext(TemporaryDirectory(dir=parent)))
        key, cert = cls.root/'key.pem', cls.root/'cert.pem'
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-subj', '/CN=probe.invalid', '-addext', 'subjectAltName=DNS:probe.invalid',
                        '-keyout', str(key), '-out', str(cert)], timeout=10, check=True, stderr=subprocess.PIPE)
        cls.server_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.server_tls.load_cert_chain(cert, key)
        cls.client_tls = ssl.create_default_context(cafile=str(cert))

    async def asyncSetUp(self):
        self.received = []
        self.tasks = set()
        self.response = b'{"ErrCode":0,"Resp":{"video_id":123,"credits":24}}'
        self.server = await asyncio.start_server(self.serve, '127.0.0.1', 0, ssl=self.server_tls)
        self.enterContext(patch.object(http, '_HTTPS_PORT', self.server.sockets[0].getsockname()[1]))
        self.enterContext(patch.object(http, '_TLS', self.client_tls))
        self.enterContext(patch.object(http, '_address', return_value='127.0.0.1'))
        self.plan = plan('pixverse-v7')
        self.snapshot = direct_snapshot.encode([self.plan])
        batch = compile_batch([self.plan])
        self.e = batch.execution(self.plan.target, job_id='a'*32, approval_id='b'*32,
                                 order_key='order', lease='c'*32)
        route = self.e.route
        self.registry = RouteRegistry(routes=(route,), adapters=(route.adapter,), limit=1,
            access=(RouteAccess(route, 'test', True, True, True),), reconcilers=(direct_reader(route),))
        self.choice = RouteChoice(role='video', explicit=route.ref, selection_revision=batch.selection_revision)
        self.trace = str(uuid4())
        self.row = dict(pk_id=5, state='submitting', task_id=None)
        self.link = dict(submission_trace=self.trace, diagnostics=None, result_ref=None, observed_at_us=1234567)
        self.authority = Mock(return_value=(self.choice, self.e.approved.quote))
        self.enterContext(patch('shared.direct_channel.current', return_value=None))
        self.enterContext(patch.object(host, 'intent', side_effect=self.intent))
        self.enterContext(patch.object(host, 'observe', side_effect=self.observe))
        self.progress = self.enterContext(patch.object(worker, '_progress'))

    async def asyncTearDown(self):
        self.server.close()
        await self.server.wait_closed()
        if self.tasks:
            await asyncio.wait_for(asyncio.gather(*self.tasks), 4)

    async def serve(self, reader, writer):
        self.tasks.add(asyncio.current_task())
        try:
            async with asyncio.timeout(3):
                head = await reader.readuntil(b'\r\n\r\n')
                request, *lines = head.splitlines()
                headers = {k.lower(): v.strip() for k, v in (line.split(b':', 1) for line in lines if line)}
                size = int(headers.get(b'content-length', b'0'))
                self.assertLessEqual(size, 16384)
                self.received.append((request, headers, await reader.readexactly(size)))
                if self.response is None:
                    await reader.read(1)
                else:
                    writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: ' + str(len(self.response)).encode()
                                 + b'\r\n\r\n' + self.response)
                    await writer.drain()
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    def intent(self, cur, execution, *, authorize, **kwargs):
        self.assertEqual(execution.binding(), self.e.binding())
        attempt = host._resume(execution, dict(cancel_requested=None), (self.row, self.link))
        if self.row['state'] == 'submitting':
            self.assertEqual(authorize(cur, execution), self.plan.route)
            return replace(attempt, fresh=True)
        return attempt

    def observe(self, cur, execution, result, *, result_ref):
        self.assertIsNone(result_ref)
        self.link['diagnostics'] = host._diagnostics(execution, self.row, self.link, result)
        self.row['state'], self.row['task_id'] = host._merge(self.row, execution, result)
        return host._resume(execution, dict(cancel_requested=None), (self.row, self.link))

    async def step(self, *, seconds=2, snapshot=None):
        transport = http.HTTPS(self.plan.route, 'https://probe.invalid/v2', 'PRIVATE_FIXTURE', monotonic()+seconds)
        return await worker.advance_original(self.e, snapshot or self.snapshot, authority=self.authority,
            registry=self.registry, transaction=nullcontext, transport=transport, store=None, root=self.root,
            deadline=monotonic()+3, allowed_hosts=(), finalize=Mock(side_effect=AssertionError('unexpected delivery')))

    async def test_exact_wire_bytes_and_trace_then_only_original_get_after_takeover(self):
        with self.assertLogs('xiaobai.events', level='INFO') as logged:
            sent = await self.step()
            self.assertEqual(sent.attempt.accepted.provider_task_id, '123')
            self.e = replace(self.e, lease='d'*32)
            self.response = b'{"ErrCode":0,"Resp":{"id":123,"status":5}}'
            poll = await self.step()
        self.assertEqual((poll.attempt.state, poll.attempt.accepted), ('accepted', sent.attempt.accepted))
        self.authority.assert_called_once()
        post, query = self.received
        self.assertEqual(post[0], b'POST /v2/video/text/generate HTTP/1.1')
        self.assertEqual(post[1][b'ai-trace-id'], self.trace.encode())
        self.assertEqual(post[2], json.dumps(dict(model='v7', prompt=PROMPT, duration=3, quality='480p',
            aspect_ratio='16:9', generate_audio_switch=False), ensure_ascii=False).encode())
        self.assertEqual((query[0], query[2]), (b'GET /v2/video/result/123 HTTP/1.1', b''))
        self.assertNotEqual(query[1][b'ai-trace-id'], post[1][b'ai-trace-id'])
        records = [json.loads(record.getMessage()) for record in logged.records]
        observed = [r for r in records if r['event'] == 'media.direct.observed']
        self.assertEqual([(r['operation'], r['state']) for r in observed], [('submit','accepted'), ('query','accepted')])
        self.assertEqual(observed[0]['usage'], {'credits':24})
        reports = json.loads(self.link['diagnostics'])['provider_reported']
        self.assertEqual(reports['accepted'], dict(source='submit', observed_at_us=1234567,
                                                   fields={'Resp.credits': 24}))
        for row in observed:
            self.assertEqual((row['job_id'], row['request_key'], row['attempt'], row['route']),
                             (self.e.job_id, self.e.request, '5', 'pixverse-v7'))
        for private in (PROMPT, 'PRIVATE_FIXTURE', self.trace, 'probe.invalid'):
            self.assertNotIn(private, str(logged.output))

    async def test_actual_timeout_is_not_an_acceptance_or_a_retry(self):
        self.response = None
        with self.assertLogs('xiaobai.events', level='INFO') as logs:
            first = await self.step(seconds=.5)
            replay = await self.step()
        self.assertEqual(first.attempt.state, 'unknown')
        self.assertEqual(first.attempt.incident.transport_issue, 'timeout')
        self.assertEqual(replay.reconciliation, 'unsupported')
        self.assertEqual(replay.attempt.incident, first.attempt.incident)
        self.assertEqual(len(self.received), 1)
        self.authority.assert_called_once()
        self.assertNotIn('PRIVATE_FIXTURE', str(logs.output))

    async def test_untrusted_response_cannot_authorize_another_route(self):
        self.response = b'{"ErrCode":500063,"ErrMsg":"private still life prompt PRIVATE_FIXTURE"}'
        with self.assertLogs('xiaobai.events', level='INFO') as logs:
            first = await self.step()
            await self.step()
        self.assertEqual((first.attempt.state, first.attempt.accepted), ('unknown', None))
        self.assertEqual(first.attempt.incident.causes[0].code, '500063')
        self.assertFalse(first.attempt.incident.private_record()['allow_resubmit'])
        self.assertEqual(len(self.received), 1)
        for marker in (PROMPT, 'PRIVATE_FIXTURE'):
            self.assertNotIn(marker, str(logs.output))

    async def test_oversized_or_tampered_parameters_never_open_a_connection(self):
        for change in (dict(prompt='altered'), dict(prompt='x'*4097), dict(duration_sec=4)):
            altered = deepcopy(self.snapshot)
            altered['profiles'][0]['intent'].update(change)
            rehash(altered)
            with self.subTest(field=list(change)), self.assertRaises(ValueError):
                await self.step(snapshot=altered)
        foreign = direct_snapshot.encode([replace(self.plan, owner_id=uuid4().hex)])
        with self.assertRaises(ValueError):
            await self.step(snapshot=foreign)
        self.authority.assert_not_called()
        self.assertEqual(self.received, [])

    async def test_changed_quote_cannot_claim_an_invocation(self):
        self.authority.return_value = (self.choice, replace(self.e.approved.quote, quote_digest='f'*64))
        with self.assertRaises(OperationError) as caught:
            await self.step()
        self.assertEqual(caught.exception.failure.code, 'generation_reconfirmation_required')
        self.assertEqual(self.received, [])

    def test_reference_identity_bytes_and_single_target_are_bound_to_the_quote(self):
        base = plan('ark-image', edit=True)
        original = loaded(base)
        item = replace(base, reference=original)
        snapshot = direct_snapshot.encode([item])
        args = dict(expected_quote_digest=snapshot['quote_digest'], target=item.target)
        recovered = direct_snapshot.decode_one(snapshot, reference=original, **args)
        self.assertEqual(recovered.compile().quote, item.compile().quote)
        for substituted in (loaded(base), replace(original, data=b'x' * original.size)):
            with self.assertRaises(ValueError):
                direct_snapshot.decode_one(snapshot, reference=substituted, **args)
        with self.assertRaises(ValueError):
            direct_snapshot.encode([item, item])


if __name__ == '__main__':
    unittest.main()

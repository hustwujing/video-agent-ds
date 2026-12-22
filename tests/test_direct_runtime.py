"""Synthetic private files only. No SQL, provider, S3 or deployment credentials."""
import asyncio
from dataclasses import replace
import inspect
import json
import os
from pathlib import Path
import sys
import tempfile
from time import monotonic, monotonic_ns
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'edit-worker')]

import direct_generation as worker
from shared import direct_runtime as rt
from shared.direct_execution import Attempt
from shared.direct_media_http import Response
from shared.errors import OperationError
from shared.media_routes import AcceptedRequest, RouteAccess, RouteChoice, RouteRef
from test_direct_media_adapters import PROFILES, SCOPE, intents


def sample(name='ark-video', *, version='v1', active=False):
    root = {
        'ark-video': 'https://video.invalid/api/v3',
        'ark-image': 'https://image.invalid/api/v3',
        'happywan': 'https://wan.invalid/api/v1',
        'openai-image': 'https://images.invalid/v1',
        'pixverse-v7': 'https://app-api.pixverseai.cn/openapi/v2',
    }[name]
    hosts = [] if name == 'openai-image' else ['files.invalid']
    row = dict(route_id=name, version=version, upstream_id=PROFILES[name][3], active=active,
               price_version='p1', endpoint_ref=rt.endpoint_ref(root, hosts), account_scope='host')
    route = rt._route(row)
    secret = 'PRIVATE-' + name + '-' + version
    binding = dict(route_id=name, version=version, secret=secret, root=root, allowed_hosts=hosts,
                   binding=rt.binding_digest(route, secret))
    return row, binding


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        root = ROOT / '.data' / 'tmp'
        root.mkdir(parents=True, exist_ok=True)
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory(dir=root)))
        self.enterContext(patch.object(rt, 'DATA', self.data))
        self.enterContext(patch.dict(os.environ, XIAOBAI_BOS_BUCKET='isolated', XIAOBAI_BOS_ENDPOINT='http://shjd-boss.bilibili.co',
                XIAOBAI_BOS_ACCESS_KEY_ID='test', XIAOBAI_BOS_SECRET_ACCESS_KEY='test',
                XIAOBAI_BOS_REGION='test', XIAOBAI_BOS_PREFIX='fixture'))
        self.boto = self.enterContext(patch('boto3.client'))
        self.storage = self.enterContext(patch.object(rt, 'validate_storage'))
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('network forbidden')))
        self.directory = self.data / 'config'
        self.directory.mkdir(mode=0o700)
        self.catalog = self.directory / 'direct-catalog.json'
        self.worker = self.directory / 'direct-runtime.json'

    def write(self, *pairs):
        for i, file in enumerate((self.catalog, self.worker)):
            file.write_text(json.dumps(dict(version=1, routes=[p[i] for p in pairs])))
            file.chmod(0o600)

    def test_absent_configuration_and_catalog_separation(self):
        self.assertIsNone(rt.load_catalog())
        self.assertIsNone(rt.load_runtime())
        self.write(sample())
        self.worker.write_text('PRIVATE-CORRUPT')
        with patch.object(rt, '_read', wraps=rt._read) as read:
            catalog = rt.load_catalog()
        read.assert_called_once_with('direct-catalog.json')
        self.assertFalse(catalog.active_refs)
        with self.assertRaises(ValueError) as failure:
            rt.load_runtime()
        self.assertNotIn('PRIVATE', str(failure.exception))
        self.boto.assert_not_called()

    def test_unusable_private_origin_blocks_start(self):
        self.write(sample())
        self.storage.side_effect = ValueError('PRIVATE-storage-failure')
        with self.assertRaises(RuntimeError) as error:
            rt.load_runtime()
        self.storage.assert_called_once()
        self.assertNotIn('PRIVATE', str(error.exception))

    def test_separate_access_and_recovery(self):
        self.write(sample(), sample(version='v2', active=True))
        runtime = rt.load_runtime()
        current = RouteRef('ark-video', 'v2')
        old = runtime.routes[RouteRef('ark-video', 'v1')]
        self.assertEqual(runtime.active_refs, frozenset((current,)))
        choice = RouteChoice(role='video', selection_revision=1, explicit=current)
        with self.assertRaises(OperationError):
            runtime.registry.resolve(choice)
        with self.assertRaises(ValueError):
            runtime.with_access((RouteAccess(old, 'fixture', True, True, True),))
        route = runtime.routes[current]
        trusted = runtime.with_access((RouteAccess(route, 'fixture', True, True, True),))
        self.assertEqual(trusted.registry.resolve(choice), route)
        accepted = AcceptedRequest(old, 'original', provider_task_id='task')
        self.assertEqual(trusted.registry.recover(accepted), accepted)
        kwargs = trusted.resources(old, deadline=monotonic()+10)
        self.assertIs(kwargs['registry'], trusted.registry)
        self.assertTrue(kwargs['transport'].secret.endswith('v1'))
        self.assertNotIn('PRIVATE', repr([runtime, kwargs]))
        self.assertEqual(kwargs['root'].stat().st_mode & 0o777, 0o700)
        self.assertIsNone(kwargs['store'].profile)
        self.boto.assert_called_once()
        with self.assertRaises(TypeError):
            runtime.routes[current] = old
        with self.assertRaises(TimeoutError):
            runtime.resources(route, deadline=monotonic()-1)
        with self.assertRaises(ValueError):
            runtime.resources(replace(route, account_scope='other'), deadline=monotonic()+10)

    def test_gateway_is_bound_to_exact_worker_route_only(self):
        row, private = sample()
        gateway = '172.31.8.19'
        route = rt._route(row)
        signed = rt.binding_digest(route, private['secret'], gateway_ipv4=gateway)
        self.assertNotEqual(signed, private['binding'])
        private.update(gateway_ipv4=gateway, binding=signed)
        current = sample(version='v2', active=True)
        current[1]['gateway_ipv4'] = None
        self.write((row, private), current)
        runtime = rt.load_runtime()
        self.assertEqual(runtime.routes, rt.load_catalog().routes)
        for ref, original in runtime.routes.items():
            args = runtime.resources(original, deadline=monotonic()+10)
            transport = args['transport']
            expected = gateway if ref == route.ref else None
            self.assertEqual(transport.gateway_ipv4, expected)
            scope = replace(SCOPE, route_version=ref.version)
            request = rt.DirectMediaAdapter(original, scope).prepare(next(intents(ref.route_id)))
            with patch('shared.direct_media_http._exchange', return_value=Response(200, b'{}')) as send:
                asyncio.run(transport.send(original, request))
            send.assert_awaited_once()
            self.assertEqual(send.await_args.kwargs.get('gateway_ipv4'), expected)
            self.assertEqual(args['allowed_hosts'], frozenset({'files.invalid'}))
            self.assertNotIn(gateway, repr((runtime, args, original)))
        for changed in ('10.1.2.3', None):
            self.write((row, {**private, 'gateway_ipv4': changed}))
            with self.assertRaises(ValueError):
                rt.load_runtime()
        del private['gateway_ipv4']
        self.write((row, private))
        with self.assertRaises(ValueError):
            rt.load_runtime()

    def test_refuse_invalid_gateway_before_store_or_request(self):
        row, binding = sample()
        route = rt._route(row)
        for bad in ('', '172.32.0.1', '127.0.0.1', '169.254.169.254', '100.64.0.1', '8.8.8.8',
                    '::ffff:10.0.0.1', '::1', '10.1.0.1/32', '10.1.0.01', '10.1.0.1:443',
                    '10.1.0.1 ', 'gateway.invalid', [], True, 0):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    rt.binding_digest(route, binding['secret'], gateway_ipv4=bad)
                self.write((row, {**binding, 'gateway_ipv4': bad}))
                with self.assertRaises(ValueError) as failure:
                    rt.load_runtime()
                self.assertNotIn('PRIVATE', str(failure.exception))
        self.boto.assert_not_called()

    def test_adapter_and_worker_advance(self):
        self.write(*(sample(name, active=True) for name in PROFILES))
        catalog = rt.load_catalog()
        access = tuple(RouteAccess(r, 'fixture', True, True, True) for r in catalog.routes.values())
        runtime = rt.load_runtime(access=access)
        self.assertEqual(runtime.routes, catalog.routes)
        self.assertEqual(len(runtime.active_refs), 5)
        for route in runtime.routes.values():
            name = route.ref.route_id
            args = runtime.resources(route, deadline=monotonic()+15)
            self.assertTrue(inspect.iscoroutinefunction(args['transport'].send))
            self.assertEqual(bool(args['allowed_hosts']), name != 'openai-image')
            self.assertEqual(bool(runtime.registry.reconciler(route).query_task), route.adapter.role == 'video')
            for intent in intents(name):
                request = rt.DirectMediaAdapter(route, SCOPE).prepare(intent)
                with patch('shared.direct_media_http._exchange', return_value=Response(200, b'{}')) as send:
                    asyncio.run(args['transport'].send(route, request))
                send.assert_awaited_once()
                url, _, headers, deadline = send.await_args.args
                self.assertEqual(url, sample(name)[1]['root'] + request.path)
                self.assertEqual(deadline, args['deadline'])
                self.assertIn('API-KEY' if name == 'pixverse-v7' else 'Authorization', headers)
        route = runtime.routes[RouteRef('ark-video', 'v1')]
        cutoff = monotonic_ns() + 10_000_000_000
        prior = Attempt(True, 'submitting', SCOPE, None, None, False, None,
                        submission_trace=str(uuid4()), lease_until_ns=cutoff, hold_until_ns=cutoff)
        compiled = SimpleNamespace(intent=next(intents('ark-video')))
        with patch.object(worker, '_prepare', return_value=(compiled, worker.Step(prior, None))), \
                patch.object(worker, '_save', side_effect=lambda *args: args[-1]), \
                patch('shared.direct_media_http._exchange', return_value=Response(200, b'{"id":"original"}')) as send:
            plan = SimpleNamespace(compile=lambda: compiled, intent=compiled.intent, reference=None)
            result = asyncio.run(worker.advance(SimpleNamespace(route=route), plan, authority=None, finalize=None,
                                                **runtime.resources(route, deadline=monotonic()+10)))
        self.assertEqual(result.state, 'accepted')
        send.assert_awaited_once()

    def test_reject_corruption_and_configuration_drift(self):
        row, binding = sample()
        for change in [dict(account_scope='other'), dict(upstream_id='not-a-deployment'), dict(version='v2'),
                       dict(active=1), dict(active=True, price_version='unpriced'), dict(secret='PRIVATE'),
                       dict(route_id='unknown')]:
            self.write(({**row, **change}, binding))
            with self.assertRaises(ValueError):
                rt.load_runtime()
        for change in [dict(root='https://different.invalid/api/v3'), dict(secret='changed'), dict(extra=True),
                       dict(root='http://video.invalid/api/v3'), dict(root='https://video.invalid/v3'),
                       dict(allowed_hosts=[]), dict(allowed_hosts=['*.invalid']), dict(allowed_hosts=['127.0.0.1']),
                       dict(allowed_hosts=['files.invalid'] * 33)]:
            self.write((row, {**binding, **change}))
            with self.assertRaises(ValueError):
                rt.load_runtime()
        for pairs in [(sample(), sample()), (sample(active=True), sample(version='v2', active=True)),
                      (sample(),) * 33]:
            self.write(*pairs)
            with self.assertRaises(ValueError):
                rt.load_runtime()
        self.write(sample())
        self.catalog.unlink()
        with self.assertRaises(ValueError):
            rt.load_runtime()
        self.boto.assert_not_called()

    def test_private_files_and_store_required(self):
        self.write(sample())
        for malformed in [b'{"version":1,"version":1}', b'['*1200, b' '*262145, b'\xff']:
            self.worker.write_bytes(malformed)
            with self.assertRaises(ValueError):
                rt.load_runtime()
        self.write(sample())
        self.worker.chmod(0o644)
        with self.assertRaises(ValueError):
            rt.load_runtime()
        self.worker.unlink()
        self.worker.symlink_to(self.catalog)
        with self.assertRaises(ValueError):
            rt.load_runtime()
        self.worker.unlink()
        self.write(sample())
        with patch.dict(os.environ, XIAOBAI_BOS_BUCKET=''):
            with self.assertRaises(RuntimeError):
                rt.load_runtime()
        (self.data / 'direct-work').symlink_to(self.directory)
        with self.assertRaises(ValueError):
            rt.load_runtime()
        self.boto.assert_not_called()


if __name__ == '__main__':
    unittest.main()

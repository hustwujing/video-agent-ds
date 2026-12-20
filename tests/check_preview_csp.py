"""Real Nginx/Chromium policy enforcement; external media use bounded fixtures."""

import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx
import redis
from fastapi.testclient import TestClient

from api.main import app
from scripts.publish_frontend import publish
from scripts.real_machine_hooks import DirectToolEvidence
from scripts.render_ingress import render
import check_real_machine_expansion as lab
from distributed_lab import HTTPServices
from shared.settings import DATA


class PreviewCSP(lab.RealMySQL):
    def setUp(self):
        http = HTTPServices(); self.addCleanup(http.close)
        storage = patch.dict(os.environ, {'XIAOBAI_LIBRARY_SYNC_ENABLED': '0',
            'XIAOBAI_S3_BUCKET': 'owned-csp', 'XIAOBAI_S3_ENDPOINT': http.url,
            'AWS_ACCESS_KEY_ID': 'test', 'AWS_SECRET_ACCESS_KEY': 'test',
            'AWS_DEFAULT_REGION': 'us-east-1', 'AWS_EC2_METADATA_DISABLED': 'true'})
        storage.start(); self.addCleanup(storage.stop)
        (DATA / 'tmp').mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='preview-csp-redis-')
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        with socket.socket() as reserved:
            reserved.bind(('127.0.0.1', 0))
            redis_port = reserved.getsockname()[1]
        log = (folder / 'redis.log').open('w')
        self.addCleanup(log.close)
        process = subprocess.Popen(['redis-server', '--bind', '127.0.0.1', '--port', str(redis_port),
            '--save', '', '--appendonly', 'no', '--maxmemory', '64mb', '--maxmemory-policy', 'noeviction',
            '--dir', str(folder)], stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        def stop_redis():
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)
        self.addCleanup(stop_redis)
        redis_url = f'redis://127.0.0.1:{redis_port}/0'
        probe = redis.Redis.from_url(redis_url, socket_connect_timeout=.2, socket_timeout=.2)
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                self.assertIsNone(process.poll(), 'Owned Redis exited before readiness')
                try:
                    if probe.ping():
                        self.assertEqual(probe.info('server')['process_id'], process.pid)
                        break
                except redis.RedisError:
                    pass
                time.sleep(.05)
            else:
                self.fail('Owned Redis readiness timed out')
        finally:
            probe.close()
        cache_environment = patch.dict(os.environ, {'XIAOBAI_REDIS_URL': redis_url,
            'XIAOBAI_REDIS_PREFIX': 'preview-csp:' + secrets.token_hex(8) + ':',
            'XIAOBAI_REDIS_CLUSTER_MODE': '0'})
        cache_environment.start(); self.addCleanup(cache_environment.stop)

    def test_preview_policy_in_real_nginx_and_chromium(self):
        trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id': secrets.token_hex(16)}))
        launches, resources = [], []
        for boss in ('https://boss-shjd.biliapi.net', 'https://objects.example.test'):
            with self.subTest(boss=boss), tempfile.TemporaryDirectory(dir=DATA / 'tmp', prefix='preview-csp-') as temp:
                root = Path(temp)
                publish(root / 'frontend')
                with socket.socket() as reserved:
                    reserved.bind(('127.0.0.1', 0))
                    port = reserved.getsockname()[1]
                with patch.dict(os.environ, {
                    'XIAOBAI_INGRESS_CACHE_ROOT': str(root / 'cache'),
                    'XIAOBAI_INGRESS_FRONTEND_ROOT': str(root / 'frontend'),
                    'XIAOBAI_BOS_PUBLIC_ENDPOINT': boss,
                }):
                    http, server = render()
                    with TestClient(app) as client:
                        response = client.get('/')
                        self.assertEqual(response.status_code, 200)
                        api_policy = response.headers['content-security-policy']
                    self.assertFalse(app.state.priority_refresher.thread.is_alive(),
                                     'API refresher must stop before its owned Redis')
                config = root / 'nginx.conf'
                config.write_text(
                    f'user root; pid {root}/nginx.pid; error_log {root}/error.log; '
                    'events {worker_connections 128;} '
                    f'http {{include /etc/nginx/mime.types; access_log off; {http} '
                    f'server {{listen 127.0.0.1:{port}; {server} }} }}')
                subprocess.run(['nginx', '-t', '-c', str(config)], check=True,
                               capture_output=True, timeout=10)
                process = subprocess.Popen(['nginx', '-c', str(config), '-g', 'daemon off;'],
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    base = f'http://127.0.0.1:{port}/updream-video-agent-ds/'
                    with httpx.Client(timeout=2) as client:
                        for _ in range(30):
                            try:
                                response = client.get(base)
                                if response.status_code == 200:
                                    break
                            except httpx.TransportError:
                                pass
                            time.sleep(.05)
                        else:
                            self.fail('Nginx frontend did not start')
                        for name in ('', 'index.html', 'login.html', 'library.html', 'studio.js', 'interactions.js'):
                            response = client.get(base + name).raise_for_status()
                            self.assertEqual(response.headers['content-security-policy'], api_policy)
                            self.assertEqual(response.headers['cache-control'], 'no-cache')
                            self.assertEqual(response.content, (root / 'frontend' / (name or 'index.html')).read_bytes())
                            resources.append((boss, name))
                    def chromium():
                        return subprocess.run(['node', str(Path(__file__).with_suffix('.cjs'))],
                                              env={**os.environ, 'TEST_BASE': base, 'TEST_BOSS': boss},
                                              check=True, timeout=40)
                    result = trace.call('chromium.preview_csp', chromium, lambda proc: dict(
                        result_category='browser_assertions', result_count=int(proc.returncode == 0)))
                    launches.append((boss, result.returncode))
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)

        def route():
            self.assertEqual(launches, [('https://boss-shjd.biliapi.net', 0), ('https://objects.example.test', 0)])
            return {'matched_count': len(launches)}

        def unique():
            self.assertEqual(len(resources), 12)
            self.assertEqual(len(set(resources)), len(resources))
            return {'resource_count': len(resources)}

        def identity():
            for origin, _ in launches:
                self.assertEqual(sum(site == origin for site, _ in resources), 6)
            return {'matched_count': len(resources)}

        trace.assertion('dedicated_tools_first', route)
        trace.assertion('no_duplicate_side_effects', unique)
        trace.assertion('original_identity_preserved', identity)

    def test_invalid_public_origins_rejected(self):
        trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id': secrets.token_hex(16)}))
        rejected = []
        for endpoint in ('http://example.test', 'https://user@example.test',
                         'https://example.test/path', 'https://example.test?query=1',
                         'https://example.test#fragment', 'https://example.test;bad',
                         'https://example.test"', 'https://example.test\n'):
            with self.subTest(endpoint=endpoint), patch.dict(os.environ, {
                'XIAOBAI_BOS_PUBLIC_ENDPOINT': endpoint,
            }):
                def reject():
                    with self.assertRaises(ValueError):
                        render()
                    return os.environ['XIAOBAI_BOS_PUBLIC_ENDPOINT']

                actual = trace.call('ingress.render', reject, lambda value: dict(
                    result_category='invalid_origin_rejected', matched_count=int(value == endpoint)))
                rejected.append((endpoint, actual))

        def route():
            self.assertEqual(len(rejected), 8)
            return {'result_count': len(rejected)}

        def unique():
            self.assertEqual(len(set(rejected)), len(rejected))
            return {'resource_count': len(set(rejected))}

        def identity():
            for expected, actual in rejected:
                self.assertEqual(actual, expected)
            return {'matched_count': len(rejected)}

        trace.assertion('dedicated_tools_first', route)
        trace.assertion('no_duplicate_side_effects', unique)
        trace.assertion('original_identity_preserved', identity)


if __name__ == '__main__':
    unittest.main(verbosity=2)

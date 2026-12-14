"""Real Nginx/Chromium policy enforcement; external media use bounded fixtures."""

import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from api.main import app
from scripts.publish_frontend import publish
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

    def test_preview_policy_in_real_nginx_and_chromium(self):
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
                    subprocess.run(['node', str(Path(__file__).with_suffix('.cjs'))],
                                   env={**os.environ, 'TEST_BASE': base, 'TEST_BOSS': boss},
                                   check=True, timeout=40)
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=5)

    def test_invalid_public_origins_rejected(self):
        for endpoint in ('http://example.test', 'https://user@example.test',
                         'https://example.test/path', 'https://example.test?query=1',
                         'https://example.test#fragment', 'https://example.test;bad',
                         'https://example.test"', 'https://example.test\n'):
            with self.subTest(endpoint=endpoint), patch.dict(os.environ, {
                'XIAOBAI_BOS_PUBLIC_ENDPOINT': endpoint,
            }):
                with self.assertRaises(ValueError):
                    render()


if __name__ == '__main__':
    unittest.main(verbosity=2)

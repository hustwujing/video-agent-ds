"""Frontend assets stay available when API capacity is full or upstream is down."""
from contextlib import closing
from html.parser import HTMLParser
import os
from urllib.parse import urlsplit
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient
from api.main import app, request_gate
from scripts.publish_frontend import publish
from scripts.render_ingress import render


class PageAssets(HTMLParser):
    """Collect actual entry dependencies independently of the publishing list."""

    def __init__(self):
        super().__init__()
        self.paths = set()

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == 'script' and 'src' in fields:
            ref = fields['src']
        elif tag == 'link' and fields.get('rel') == 'stylesheet':
            ref = fields['href']
        else:
            return
        parsed = urlsplit(ref)
        path = parsed.path.removeprefix('./')
        assert not parsed.scheme and not parsed.netloc and not path.startswith('/') and '..' not in path.split('/')
        self.paths.add(path)


def main():
    # Probe the actual admission middleware without starting unrelated background SQL writers.
    with closing(TestClient(app)) as client, patch.object(request_gate,'inflight',1000000):
        for asset in ('','studio.css','studio.js','backend.js','auth-notice.js','login.html','login.js','vendor/markdown-it.min.js'):
            assert client.get('/'+asset).status_code==200,asset
        assert client.get('/api/conversations').status_code==503
        assert client.get('/healthz').status_code==503
    with tempfile.TemporaryDirectory(prefix='frontend-ingress-') as temp:
        root=Path(temp)
        old_mask=os.umask(0o077)
        try: publish(root/'frontend')
        finally: os.umask(old_mask)
        assert (root/'frontend/vendor').stat().st_mode & 0o777 == 0o755
        with socket.socket() as reserved:
            reserved.bind(('127.0.0.1',0)); port=reserved.getsockname()[1]
        with socket.socket() as reserved:
            reserved.bind(('127.0.0.1',0)); dead_port=reserved.getsockname()[1]
        with patch.dict(os.environ,{'XIAOBAI_INGRESS_CACHE_ROOT':str(root/'cache'),
                                    'XIAOBAI_INGRESS_FRONTEND_ROOT':str(root/'frontend')}):
            http,server=render()
        assert 'server 127.0.0.1:3458 ' in http
        http=http.replace('server 127.0.0.1:3458 ',f'server 127.0.0.1:{dead_port} ')
        config=root/'nginx.conf'
        config.write_text(f'user root;\npid {root}/nginx.pid;\nerror_log {root}/error.log;\nevents {{worker_connections 128;}}\n'
                          f'http {{include /etc/nginx/mime.types; access_log off; {http}\n server {{listen 127.0.0.1:{port}; {server}\n}}}}')
        subprocess.run(['nginx','-t','-c',str(config)],check=True,capture_output=True,timeout=10)
        process=subprocess.Popen(['nginx','-c',str(config),'-g','daemon off;'],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
        try:
            base=f'http://127.0.0.1:{port}/updream-video-agent-ds/'
            with httpx.Client(timeout=5) as client:
                for _ in range(30):
                    try:
                        if client.get(base).status_code==200: break
                    except httpx.TransportError: pass
                    time.sleep(.05)
                else: raise AssertionError('Nginx frontend did not start')
                for path,mime in (('','text/html'),('studio.css','text/css'),('studio.js','javascript'),
                                  ('backend.js','javascript'),('auth-notice.js','javascript'),('login.html','text/html'),('vendor/markdown-it.min.js','javascript')):
                    response=client.get(base+path).raise_for_status()
                    assert mime in response.headers['content-type'],(path,response.headers['content-type'])
                    assert response.headers['content-security-policy']
                dependencies = PageAssets()
                for entry in ('', 'login.html', 'library.html'):
                    dependencies.feed(client.get(base + entry).raise_for_status().text)
                dependencies.close()
                assert 'agent-settings.js' in dependencies.paths
                for path in sorted(dependencies.paths):
                    asset = client.get(base + path).raise_for_status()
                    assert asset.content == (Path(__file__).resolve().parents[1] / 'frontend' / path).read_bytes(), path
                    assert 'no-cache' in asset.headers['cache-control']
                    assert asset.headers['content-security-policy']
                unavailable=client.get(base+'api/limits')
                assert unavailable.status_code==503
                assert unavailable.json()['waiting'] is True
                assert int(unavailable.headers['Retry-After'])>0
            env={**os.environ,'TEST_BASE':base,'TEST_ENTRY_WAIT':'1'}
            subprocess.run(['node',str(Path(__file__).with_name('check_frontend_unavailable.cjs'))],env=env,check=True,timeout=30)
            subprocess.run(['node', str(Path(__file__).with_name('check_agent_settings_client.cjs'))],
                           env={**os.environ, 'TEST_BASE': base}, check=True, timeout=60)
            print('PASS: static assets bypass full API budget; real Nginx serves a styled interactive homepage with the API upstream down')
        finally:
            process.terminate()
            try: process.wait(timeout=5)
            except subprocess.TimeoutExpired: process.kill(); process.wait(timeout=5)
            process.stderr.close()


if __name__=='__main__': main()

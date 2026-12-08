"""Validate real Nginx SSE lifetime limits against a disposable local upstream."""
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import os
import socket
import subprocess
import tempfile
import threading
import time
from unittest.mock import patch

import httpx
from scripts.render_ingress import render


class Upstream(BaseHTTPRequestHandler):
    release=threading.Event()
    def log_message(self,*args): pass
    def do_GET(self):
        self.send_response(200)
        if self.path.endswith('/events'):
            self.send_header('Content-Type','text/event-stream'); self.end_headers()
            self.wfile.write(b'event: heartbeat\ndata: {}\n\n'); self.wfile.flush()
            self.release.wait(15)
        else:
            self.end_headers(); self.wfile.write(b'OK')
    def do_POST(self):
        self.send_response(200); self.end_headers(); self.wfile.write(b'OK')


def main():
    upstream=ThreadingHTTPServer(('127.0.0.1',0),Upstream)
    threading.Thread(target=upstream.serve_forever,daemon=True).start()
    process=None
    try:
        with tempfile.TemporaryDirectory(prefix='sse-ingress-') as temp:
            root=Path(temp)
            with socket.socket() as reserved:
                reserved.bind(('127.0.0.1',0)); port=reserved.getsockname()[1]
            with patch.dict(os.environ,{'XIAOBAI_INGRESS_INSTANCE_COUNT':'1','XIAOBAI_CLUSTER_SSE_CONNECTION_LIMIT':'2',
                                        'XIAOBAI_CLUSTER_SSE_CONNECT_RPS':'100','XIAOBAI_SSE_CONNECT_IP_RPS':'100',
                                        'XIAOBAI_SSE_RETRY_SECONDS':'45','XIAOBAI_BROWSER_SSE_RETRY_MS':'45000',
                                        'XIAOBAI_INGRESS_CACHE_ROOT':str(root/'cache')}):
                http,server=render()
            server=server.replace('http://127.0.0.1:3458',f'http://127.0.0.1:{upstream.server_port}')
            config=root/'nginx.conf'
            config.write_text(f'user root;\npid {root}/nginx.pid;\nerror_log {root}/error.log;\nevents {{worker_connections 128;}}\n'
                              f'http {{access_log off; {http}\n server {{listen 127.0.0.1:{port}; {server}\n}}}}')
            subprocess.run(['nginx','-t','-c',str(config)],check=True,capture_output=True)
            process=subprocess.Popen(['nginx','-c',str(config),'-g','daemon off;'],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
            base=f'http://127.0.0.1:{port}/updream-video-agent-ds/'
            with httpx.Client(timeout=3) as client, ExitStack() as streams:
                for _ in range(30):
                    try:
                        if client.get(base+'healthz').status_code==200: break
                    except httpx.TransportError: pass
                    time.sleep(.05)
                else: raise AssertionError('Test Nginx failed to start')
                one=client.stream('GET',base+'api/conversations/one/events')
                assert streams.enter_context(one).status_code==200
                assert streams.enter_context(client.stream('GET',base+'api/conversations/two/events')).status_code==200
                rejected=client.get(base+'api/conversations/three/events')
                assert rejected.status_code==503,rejected.status_code
                assert int(rejected.headers['Retry-After'])==45
                assert client.get(base+'healthz').status_code==200
                assert client.post(base+'api/conversations/one/turns/task/cancel').status_code==200
                one.__exit__(None,None,None)
                for _ in range(20):
                    candidate=client.stream('GET',base+'api/conversations/replacement/events')
                    response=candidate.__enter__()
                    if response.status_code==200:
                        candidate.__exit__(None,None,None)
                        break
                    candidate.__exit__(None,None,None)
                    time.sleep(.05)
                else: raise AssertionError('Nginx did not release the disconnected SSE slot')
            print('PASS: real Nginx rejects third SSE, preserves ordinary/cancel endpoints and releases disconnected slots')
    finally:
        if process:
            process.terminate()
            try: process.wait(timeout=5)
            except subprocess.TimeoutExpired: process.kill(); process.wait()
        Upstream.release.set(); upstream.shutdown(); upstream.server_close()


if __name__=='__main__': main()

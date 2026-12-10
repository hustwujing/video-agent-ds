"""Real Nginx subpath: stored image/video URLs stay inside the application prefix."""

import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from unittest.mock import patch

import httpx

from scripts.publish_frontend import publish
from scripts.render_ingress import render
from shared.settings import DATA


def main():
    with tempfile.TemporaryDirectory(prefix='media-subpath-',dir=DATA/'tmp') as temp:
        root=Path(temp)
        old_mask=os.umask(0o077)
        try:publish(root/'frontend')
        finally:os.umask(old_mask)
        with socket.socket() as reserved:
            reserved.bind(('127.0.0.1',0));port=reserved.getsockname()[1]
        with socket.socket() as reserved:
            reserved.bind(('127.0.0.1',0));dead_port=reserved.getsockname()[1]
        with patch.dict(os.environ,{'XIAOBAI_INGRESS_CACHE_ROOT':str(root/'cache'),
                                    'XIAOBAI_INGRESS_FRONTEND_ROOT':str(root/'frontend')}):
            http,server=render()
        server=server.replace('http://127.0.0.1:3458',f'http://127.0.0.1:{dead_port}')
        config=root/'nginx.conf'
        config.write_text(f'user root;\npid {root}/nginx.pid;\nerror_log {root}/error.log;\nevents {{worker_connections 128;}}\n'
                          f'http {{include /etc/nginx/mime.types; access_log off; {http}\n server {{listen 127.0.0.1:{port}; {server}\n}}}}')
        subprocess.run(['nginx','-t','-c',str(config)],check=True,capture_output=True)
        process=subprocess.Popen(['nginx','-c',str(config),'-g','daemon off;'],stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
        try:
            base=f'http://127.0.0.1:{port}/updream-video-agent-ds/'
            with httpx.Client(timeout=5) as client:
                for _ in range(30):
                    try:
                        if client.get(base).status_code==200:break
                    except httpx.TransportError:pass
                    time.sleep(.05)
                else:raise AssertionError('Nginx frontend did not start')
            env={**os.environ,'TEST_BASE':base}
            subprocess.run(['node',str(Path(__file__).with_name('check_media_subpath.cjs'))],env=env,check=True,timeout=30)
            print('PASS: real Nginx subpath keeps migrated image/video API requests inside the application')
        finally:
            process.terminate()
            try:process.wait(timeout=5)
            except subprocess.TimeoutExpired:process.kill();process.wait()


if __name__=='__main__':main()

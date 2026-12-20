"""Disposable, PID-verified loopback Redis for SQL/API integration suites."""
from contextlib import contextmanager, ExitStack
import os
import socket
import subprocess
import tempfile
import uuid
from unittest.mock import patch

import redis
from check_activity_refresh import wait_owned_redis, stop_owned_redis


@contextmanager
def isolated_cache(root):
    with ExitStack() as stack:
        folder = stack.enter_context(tempfile.TemporaryDirectory(dir=root))
        with socket.socket() as listener:
            listener.bind(('127.0.0.1',0))
            number = listener.getsockname()[1]
        process = subprocess.Popen(['redis-server','--bind','127.0.0.1','--port',str(number),
            '--save','','--appendonly','no','--maxmemory','64mb','--maxmemory-policy','noeviction',
            '--dir',folder],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        stack.callback(stop_owned_redis,process)
        url = f'redis://127.0.0.1:{number}/0'
        client = redis.Redis.from_url(url,socket_timeout=.5,socket_connect_timeout=.5)
        stack.callback(client.close)
        wait_owned_redis(process,client)
        with patch.dict(os.environ, XIAOBAI_REDIS_URL=url,XIAOBAI_REDIS_CLUSTER_MODE='0',
                        XIAOBAI_REDIS_PREFIX='isolated:'+uuid.uuid4().hex+':'):
            yield client
            if process.poll() is not None or client.info('server')['process_id'] != process.pid:
                raise RuntimeError('Redis identity changed before cleanup')

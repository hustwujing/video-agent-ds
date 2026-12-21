"""Real subprocesses, loopback HTTP and long connections. No production signals."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import http.client
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from scripts.roll_api_workers import children, health, rotate


APP = """
import asyncio
import os
async def app(scope, receive, send):
    await send({'type':'http.response.start','status':200,'headers':[]})
    await send({'type':'http.response.body','body':str(os.getpid()).encode(),'more_body':True})
    if scope['path']=='/live':
        await asyncio.sleep(2)
    await send({'type':'http.response.body','body':b'done'})
"""


class ApiRotation(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        Path(directory,'fixture.py').write_text(APP)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            self.port = sock.getsockname()[1]
            self.parent = subprocess.Popen(
                [sys.executable,'-m','uvicorn','fixture:app','--workers','2','--lifespan','off',
                 '--fd',str(sock.fileno()),'--no-access-log','--log-level','warning'],
                cwd=directory,pass_fds=(sock.fileno(),),start_new_session=True)
        self.addCleanup(self.stop)
        self.master = self.parent.pid
        until = time.monotonic()+12
        while time.monotonic()<until:
            try:
                self.original = rotate(self.master,self.port,2)
                return
            except (OSError,RuntimeError, http.client.HTTPException):
                time.sleep(.1)
        self.fail('isolated service did not start')

    def stop(self):
        if self.parent.poll() is None:
            self.parent.terminate()
            try:
                self.parent.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(self.master,signal.SIGKILL)
                self.parent.wait(3)

    def stream(self):
        conn = http.client.HTTPConnection('127.0.0.1',self.port,timeout=8)
        self.addCleanup(conn.close)
        conn.request('GET','/live')
        return conn.getresponse()

    def test_rotate_under_load(self):
        stream = self.stream()
        done = threading.Event()
        def requests():
            count = 0
            while not done.wait(.03):
                health(self.port)
                count += 1
            return count
        with ThreadPoolExecutor(max_workers=1) as pool:
            probe = pool.submit(requests)
            try:
                after = rotate(self.master,self.port,2,apply=True,timeout=15)
            finally:
                done.set()
        self.assertTrue(stream.read().endswith(b'done'))
        self.assertGreater(probe.result(),10)
        print('successful concurrent probes', probe.result())
        self.assertEqual(len(after),2)
        self.assertFalse(after & self.original)

    def test_timeout_never_stops_next_worker(self):
        with self.assertRaises(TimeoutError):
            rotate(self.master,self.port,2,apply=True,timeout=.01)
        self.assertIn(max(self.original),children(self.master))
        health(self.port)

    def test_refuse_unsafe_worker_counts(self):
        for count in (1,3):
            with self.assertRaises(RuntimeError):
                rotate(self.master,self.port,count,apply=True)
        self.assertEqual(rotate(self.master,self.port,2),self.original)

    def test_competing_release_stops_before_signalling(self):
        with Path(f'/proc/{self.master}/stat').open() as lock:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                rotate(self.master,self.port,2,apply=True)
        self.assertEqual(rotate(self.master,self.port,2),self.original)

    def test_unavailable_health_stops_before_signalling(self):
        with socket.socket() as unused:
            unused.bind(('127.0.0.1',0))
            with self.assertRaises(ConnectionRefusedError):
                rotate(self.master,unused.getsockname()[1],2,apply=True)
        self.assertEqual(rotate(self.master,self.port,2),self.original)

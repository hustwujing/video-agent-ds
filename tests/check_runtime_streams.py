"""Pinned native runtime shutdown must release owned pipes without relying on GC."""
from pathlib import Path
import os
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dsh-worker'))
from shared_runtime import Pool
from mcp import Bridge, Handler
from runtime_streams import install
from deepseek_harness.client import HarnessClient

SHUTDOWN_CHILD = '''import json,sys
for line in sys.stdin:
    message=json.loads(line)
    if message.get('method')=='shutdown':
        print(json.dumps({'id':message['id'],'result':{}}),flush=True)
        break
'''


class RuntimeStreams(unittest.TestCase):
    def test_actual_sdk_start_interruption_reclaims_pipe_without_a_reader(self):
        client=HarnessClient(_launch_args=(sys.executable,'-u','-c',SHUTDOWN_CHILD))
        install(client)
        try:
            with patch.object(client,'_start_stderr_thread',side_effect=RuntimeError('owned_thread_start_failure')):
                with self.assertRaisesRegex(RuntimeError,'owned_thread_start_failure'):client.start()
            process=client._proc
            client.close();client.close()
            self.assertIsNotNone(process.poll())
            self.assertFalse(client._reader_thread.is_alive())
            self.assertTrue(all(stream.closed for stream in (process.stdin,process.stdout,process.stderr)))
        finally:client.close()

    def test_reader_exception_closes_its_original_pipe_without_swallowing_error(self):
        with tempfile.TemporaryFile(mode='w+') as pipe:
            process=SimpleNamespace(stdout=pipe,stderr=None)
            def failure():raise RuntimeError('owned_reader_failure')
            client=SimpleNamespace(_proc=process,_reader_loop=failure,_stderr_loop=lambda:None,close=lambda:None)
            install(client)
            with self.assertRaisesRegex(RuntimeError,'owned_reader_failure'):client._reader_loop()
            self.assertTrue(pipe.closed)

    def test_close_does_not_close_a_pipe_owned_by_a_live_reader(self):
        entered=threading.Event();release=threading.Event()
        with tempfile.TemporaryFile(mode='w+') as pipe:
            process=SimpleNamespace(stdout=pipe,stderr=None,poll=lambda:0)
            def read():entered.set();release.wait(5)
            client=SimpleNamespace(_proc=process,_reader_loop=read,_stderr_loop=lambda:None,close=lambda:None)
            install(client)
            thread=threading.Thread(target=client._reader_loop)
            client._reader_thread=thread
            try:
                thread.start();self.assertTrue(entered.wait(2))
                client.close()
                self.assertFalse(pipe.closed)
            finally:release.set();thread.join(timeout=2)
            self.assertFalse(thread.is_alive());self.assertTrue(pipe.closed)

    def test_native_restarts_close_all_pipes_and_reader_threads(self):
        with tempfile.TemporaryDirectory(prefix='native-pipes-',dir='.data') as folder,patch.dict(os.environ,{
                'DEEPSEEK_API_KEY':'owned-no-model-call', 'DEEPSEEK_BASE_URL':'http://127.0.0.1:9',
                'XIAOBAI_DSH_MODEL':'deepseek-chat','XIAOBAI_LIBRARY_SYNC_ENABLED':'0'}):
            root=Path(folder).resolve()
            socket=str(root/'tools.sock')
            with Bridge(socket,Handler):
                before=len(os.listdir('/proc/self/fd'))
                samples=[]
                for index in range(4):
                    directory=root/str(index);directory.mkdir()
                    pool=Pool(directory,socket);proc=None
                    try:
                        harness,_=pool.ensure()
                        proc=harness.client._proc
                        reader=harness.client._reader_thread;stderr=harness.client._stderr_thread
                        pool.close()
                        self.assertIsNotNone(proc.poll())
                        self.assertFalse(reader.is_alive());self.assertFalse(stderr.is_alive())
                        self.assertTrue(all(stream.closed for stream in (proc.stdin,proc.stdout,proc.stderr)))
                        samples.append(len(os.listdir('/proc/self/fd')))
                    finally:
                        pool.close()
                        if proc is not None:
                            # Test-owned cleanup also runs on the pre-fix assertion.
                            for stream in (proc.stdin,proc.stdout,proc.stderr):stream.close()
                self.assertEqual(samples,[before]*4)
                print('native_runtime_closed_fd_samples='+str(samples))


if __name__=='__main__':unittest.main()

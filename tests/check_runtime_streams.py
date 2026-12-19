"""Pinned native runtime shutdown must release owned pipes without relying on GC."""
from pathlib import Path
import os
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from uuid import uuid4
from scripts.real_machine_hooks import DirectToolEvidence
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
    def setUp(self):
        self.evidence = self.enterContext(DirectToolEvidence(self._testMethodName,{'execution_id':uuid4().hex}))
        self.installed = []
        self.owners = []

    def attach(self, client):
        self.evidence.call('runtime_streams.install',lambda:install(client),
            lambda _:dict(result_category='installed',result_count=int(client._xiaobai_pipe_owners)))
        self.installed.append(client)

    def track(self, client):
        proc = client._proc
        self.owners.append((client,proc,proc.stdout,proc.stderr))

    def verify_close(self, expected=1):
        def route():
            self.assertEqual(len(self.installed),expected)
            for client in self.installed:
                self.assertTrue(client._xiaobai_pipe_owners)
            return dict(matched_count=len(self.installed),expected_count=expected)

        def effects():
            self.assertEqual(len({id(row[1]) for row in self.owners}),expected)
            for _,proc,out,err in self.owners:
                self.assertTrue(out.closed)
                if err is not None:
                    self.assertTrue(err.closed)
                    self.assertTrue(proc.stdin.closed)
                    self.assertIsNotNone(proc.poll())
            return dict(result_count=len(self.owners),expected_count=expected)

        def scope():
            self.assertEqual(len(self.owners),expected)
            for client,(owner,proc,out,err) in zip(self.installed,self.owners,strict=True):
                self.assertIs(client,owner)
                self.assertIs(proc.stdout,out)
                self.assertIs(proc.stderr,err)
            return dict(matched_count=len(self.owners),expected_count=expected)

        self.evidence.assertion('dedicated_tools_first',route)
        self.evidence.assertion('no_duplicate_side_effects',effects)
        self.evidence.assertion('original_identity_preserved',scope)

    def test_actual_sdk_start_interruption_reclaims_pipe_without_a_reader(self):
        client=HarnessClient(_launch_args=(sys.executable,'-u','-c',SHUTDOWN_CHILD))
        self.attach(client)
        try:
            with patch.object(client,'_start_stderr_thread',side_effect=RuntimeError('owned_thread_start_failure')):
                with self.assertRaisesRegex(RuntimeError,'owned_thread_start_failure'):client.start()
            process=client._proc
            self.track(client)
            client.close();client.close()
            self.assertIsNotNone(process.poll())
            self.assertFalse(client._reader_thread.is_alive())
            self.assertTrue(all(stream.closed for stream in (process.stdin,process.stdout,process.stderr)))
        finally:client.close()
        self.verify_close()

    def test_reader_exception_closes_its_original_pipe_without_swallowing_error(self):
        with tempfile.TemporaryFile(mode='w+') as pipe:
            process=SimpleNamespace(stdout=pipe,stderr=None)
            def failure():raise RuntimeError('owned_reader_failure')
            client=SimpleNamespace(_proc=process,_reader_loop=failure,_stderr_loop=lambda:None,close=lambda:None)
            self.attach(client)
            self.track(client)
            with self.assertRaisesRegex(RuntimeError,'owned_reader_failure'):client._reader_loop()
            self.assertTrue(pipe.closed)
            self.verify_close()

    def test_close_does_not_close_a_pipe_owned_by_a_live_reader(self):
        entered=threading.Event();release=threading.Event()
        with tempfile.TemporaryFile(mode='w+') as pipe:
            process=SimpleNamespace(stdout=pipe,stderr=None,poll=lambda:0)
            def read():entered.set();release.wait(5)
            client=SimpleNamespace(_proc=process,_reader_loop=read,_stderr_loop=lambda:None,close=lambda:None)
            self.attach(client)
            self.track(client)
            thread=threading.Thread(target=client._reader_loop)
            client._reader_thread=thread
            try:
                thread.start();self.assertTrue(entered.wait(2))
                client.close()
                self.assertFalse(pipe.closed)
            finally:release.set();thread.join(timeout=2)
            self.assertFalse(thread.is_alive());self.assertTrue(pipe.closed)
            self.verify_close()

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
                        harness,_=self.evidence.call('runtime.ensure',pool.ensure,
                            lambda pair:dict(result_category='ready',result_count=int(pair[0].client._proc.poll() is None)))
                        self.installed.append(harness.client)
                        self.track(harness.client)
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
                self.verify_close(4)
                print('native_runtime_closed_fd_samples='+str(samples))


if __name__=='__main__':unittest.main()

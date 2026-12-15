"""Actual child upload cancellation/deadline and bounded content-address replay."""
import os
import json
import sys
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from shared import interaction_media
from shared.errors import OperationError
from shared.objects import ObjectStore


class UploadBoundary(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.folder) / 'voice.wav'; self.path.write_bytes(b'voice-fixture')
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_S3_BUCKET':''}))
        self.store = ObjectStore(); self.store.local = Path(self.folder) / 'objects'

    def test_real_child_content_address_replay(self):
        refs = [interaction_media._put(self.path, self.store, deadline=time.monotonic()+10,
                    check=None, byte_limit=64) for _ in range(2)]
        self.assertEqual(refs[0], refs[1])
        self.assertEqual((self.store.local / self.store.key(refs[0])).read_bytes(), self.path.read_bytes())
        self.assertEqual(len(list(self.store.local.rglob('*' + refs[0]['sha256']))), 1)

    def test_expired_budget_and_cancel_do_not_spawn(self):
        with patch('shared.process.subprocess.Popen', side_effect=AssertionError('spawned')):
            with self.assertRaises(TimeoutError):
                interaction_media._put(self.path,self.store,deadline=time.monotonic()-1,check=None,byte_limit=64)
            with self.assertRaisesRegex(RuntimeError,'cancelled'):
                interaction_media._put(self.path,self.store,deadline=time.monotonic()+10,
                    check=lambda: (_ for _ in ()).throw(RuntimeError('cancelled')),byte_limit=64)

    def test_real_stalled_storage_deadline_and_cancellation_reap_child(self):
        entered = threading.Event(); release = threading.Event()
        class Handler(BaseHTTPRequestHandler):
            def do_PUT(self):
                entered.set(); release.wait(8)
                self.send_response(200); self.end_headers()
            def log_message(self,*args): pass
        server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        self.addCleanup(server.server_close); self.addCleanup(server.shutdown);self.addCleanup(release.set)
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_S3_BUCKET':'fixture',
            'XIAOBAI_S3_ENDPOINT':f'http://127.0.0.1:{server.server_port}',
            'AWS_ACCESS_KEY_ID':'fixture','AWS_SECRET_ACCESS_KEY':'fixture','AWS_EC2_METADATA_DISABLED':'true'}))
        store=ObjectStore(); children=[]; real_popen=subprocess.Popen
        def tracked(*args,**kwargs):
            proc=real_popen(*args,**kwargs);children.append(proc);return proc
        with patch('shared.process.subprocess.Popen', side_effect=tracked):
            started=time.monotonic()
            with self.assertRaises(OperationError) as caught:
                interaction_media._put(self.path,store,deadline=started+2,check=None,byte_limit=64)
            self.assertEqual(caught.exception.failure.side_effect_state,'unknown')
            self.assertTrue(entered.is_set(),'fault endpoint never entered')
            self.assertLess(time.monotonic()-started,4)
            entered.clear()
            def check():
                if entered.is_set():
                    limits=Path(f'/proc/{children[-1].pid}/limits').read_text()
                    self.assertRegex(limits,r'Max address space\s+536870912\s+536870912')
                    self.assertRegex(limits,r'Max file size\s+67108864\s+67108864')
                    self.assertRegex(limits,r'Max open files\s+128\s+128')
                    raise RuntimeError('cancelled during upload')
            with self.assertRaisesRegex(RuntimeError,'cancelled during upload'):
                interaction_media._put(self.path,store,deadline=time.monotonic()+6,check=check,byte_limit=64)
        self.assertEqual(len(children),2)
        self.assertTrue(all(child.poll() is not None for child in children),'upload child survived')
        # Real parent exit kills its already-started storage child, even without a finally handler.
        entered.clear()
        request={'path':str(self.path),'local':str(self.store.local),'profile':None,'prefix':'','byte_limit':64}
        launcher='''import json,os,subprocess,sys
request=json.loads(sys.argv[1]);request['parent_pid']=os.getpid()
p=subprocess.Popen([sys.executable,'-m','shared.interaction_media_upload',json.dumps(request)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,start_new_session=True)
print(p.pid,flush=True)
sys.stdin.read()
'''
        with subprocess.Popen([sys.executable,'-c',launcher,json.dumps(request)],stdin=subprocess.PIPE,stdout=subprocess.PIPE) as parent:
            pid=int(parent.stdout.readline())
            self.assertTrue(entered.wait(4),'parent-death fixture never reached storage')
            parent.kill(); parent.wait(3)
            until=time.monotonic()+3
            while time.monotonic()<until:
                status=Path(f'/proc/{pid}/stat')
                if not status.exists() or status.read_text().split()[2]=='Z':break
                time.sleep(.02)
            else:self.fail('upload survived parent death')

    def test_size_budget_is_enforced_by_real_child(self):
        with self.assertRaises(OperationError):
            interaction_media._put(self.path,self.store,deadline=time.monotonic()+10,check=None,byte_limit=1)
        self.assertFalse(self.store.local.exists())


if __name__=='__main__': unittest.main()

"""Exact upload restoration with real owned objects and killable transfers."""
import json
import os
from pathlib import Path
import sys
import tempfile
from time import monotonic
import unittest
from todos_upload_evidence import uploads
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dsh-worker'))
import plan_uploads
from shared.errors import OperationError
from shared.objects import ObjectStore
import test_v6_storyboard_storage as storage_cases


class UploadRestoration(unittest.TestCase):
    slow_server = storage_cases.StorageBoundary.slow_server

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='plan-upload-test-')))
        self.enterContext(patch.dict(os.environ,{'XIAOBAI_S3_BUCKET':'','XIAOBAI_BOS_BUCKET':''}))
        self.store = ObjectStore()
        self.store.local = self.root/'objects'
        self.source = self.root/'source'
        self.source.write_bytes(b'original-upload-bytes')
        self.ref = self.store.put(self.source)
        self.name = 'runs/uploads/original.png'
        self.uid = 'upl_12345678'
        self.index = self.root/'runs/uploads/index.json'
        self.index.parent.mkdir(parents=True)
        self.row = {'upload_id':self.uid,'local_path':str(self.root/self.name),
            'sha256':self.ref['sha256'],'size_bytes':self.ref['size'],
            'conversation_ids':['own-conversation'],'conversation_id':'own-conversation'}
        self.save([self.row])
        self.manifest = {self.name:self.ref}
        self.args = {'slots':{'A':'upload:'+self.uid}}

    def save(self, rows):
        self.index.write_text(json.dumps({'items':rows}))

    def hydrate(self, *, check=None, deadline=None):
        return plan_uploads.hydrate(self.args,self.root,self.manifest,self.store,
            check=check,deadline=deadline or monotonic()+10)

    @uploads(1,1)
    def test_real_object_restores_original_and_replaces_incorrect_local_copy(self):
        (self.root/self.name).write_bytes(b'not-the-original')
        unused = dict(self.row,upload_id='upl_87654321',local_path=str(self.root/'runs/uploads/unused.mp4'))
        self.save([self.row,unused])
        original_index = self.index.read_bytes()
        self.assertEqual(self.hydrate(),self.manifest)
        self.assertEqual((self.root/self.name).read_bytes(),self.source.read_bytes())
        self.assertFalse((self.root/'runs/uploads/unused.mp4').exists())
        self.assertEqual(self.index.read_bytes(),original_index)
        self.assertEqual(list(self.root.glob('.plan-upload-*')),[])

    @uploads(2,0)
    def test_paths_and_multi_image_input_select_only_exact_index_objects(self):
        self.args={'slots':{'A':{'upload_ids':['upload:'+self.uid,self.uid]}},
                   'ref':str(self.root/self.name)}
        self.assertEqual(plan_uploads.selected(self.args,self.root,self.manifest),self.manifest)
        self.assertEqual(plan_uploads.selected({'remove_refs':['upload:'+self.uid]},
                                              self.root,self.manifest),{})

    @uploads(6,0,rejected=6)
    def test_missing_workspace_path_digest_and_duplicate_proofs_fail_before_transfer(self):
        scenarios=[dict(self.row,local_path='/outside/original.png'),
                   dict(self.row,local_path=str(self.root/'runs/uploads/../../outside.png')),
                   dict(self.row,sha256='a'*64),dict(self.row,size_bytes=self.ref['size']+1)]
        with patch.object(plan_uploads,'transfer',side_effect=AssertionError('must reject before I/O')):
            for row in scenarios:
                with self.subTest(row=sorted(k for k in row if row[k]!=self.row[k])):
                    self.save([row])
                    with self.assertRaises(ValueError):self.hydrate()
            self.save([self.row,self.row])
            with self.assertRaises(ValueError):self.hydrate()
            self.save([self.row]);self.manifest={}
            with self.assertRaises(ValueError):self.hydrate()
        self.assertFalse((self.root/self.name).exists())

    @uploads(1,1)
    def test_authorized_workspace_copy_keeps_original_index_identity(self):
        self.row.update(conversation_id='original-conversation',conversation_ids=['original-conversation'])
        self.save([self.row])
        original_index=self.index.read_bytes()
        self.assertEqual(self.hydrate(),self.manifest)
        self.assertEqual(self.index.read_bytes(),original_index)
        self.assertEqual((self.root/self.name).read_bytes(),self.source.read_bytes())

    @uploads(3,0,rejected=3)
    def test_index_and_reference_bounds_reject_without_download(self):
        with patch.object(plan_uploads,'transfer',side_effect=AssertionError('must reject before I/O')):
            self.args={'slots':['upload:upl_'+f'{i:08x}' for i in range(65)]}
            with self.assertRaisesRegex(ValueError,'64'):self.hydrate()
            self.args={'slots':['upload:'+self.uid]}
            self.index.write_bytes(b' '*(plan_uploads.INDEX_BYTES+1))
            with self.assertRaisesRegex(ValueError,'4 MiB'):self.hydrate()
            self.save([dict(self.row,upload_id=f'upl_{i:08x}') for i in range(2049)])
            with self.assertRaisesRegex(ValueError,'数量'):self.hydrate()

    @uploads(1,1)
    def test_corrupt_object_preserves_original_local_file_and_index(self):
        target = self.root/self.name
        target.write_bytes(b'previous-local')
        original_index = self.index.read_bytes()
        (self.store.local/self.store.key(self.ref)).write_bytes(b'X'*self.ref['size'])
        with self.assertRaises(OperationError) as caught:self.hydrate()
        self.assertEqual(caught.exception.failure.code,'stored_file_corrupt')
        self.assertEqual(target.read_bytes(),b'previous-local')
        self.assertEqual(self.index.read_bytes(),original_index)
        self.assertEqual(list(self.root.glob('.plan-upload-*')),[])

    @uploads(1,1)
    def test_slow_transfer_uses_one_batch_deadline_without_retry(self):
        requested,disconnected,calls = self.slow_server()
        self.ref.update(size=100000,sha256='a'*64)
        self.row.update(size_bytes=100000,sha256='a'*64)
        self.save([self.row])
        start=monotonic()
        with self.assertRaises(OperationError) as caught:self.hydrate(deadline=start+1.5)
        self.assertEqual(caught.exception.failure.code,'plan_upload_storage_timeout')
        self.assertTrue(requested.is_set())
        self.assertTrue(disconnected.wait(1))
        self.assertEqual(len(calls),1)
        self.assertLess(monotonic()-start,4)
        self.assertFalse((self.root/self.name).exists())
        self.assertEqual(list(self.root.glob('.plan-upload-*')),[])

    @uploads(1,1)
    def test_cancelled_transfer_reaps_process_and_leaves_no_partial_input(self):
        requested,disconnected,calls = self.slow_server()
        self.ref.update(size=100000,sha256='b'*64)
        self.row.update(size_bytes=100000,sha256='b'*64)
        self.save([self.row])
        def check():
            if requested.is_set():raise RuntimeError('owned cancellation')
        with self.assertRaisesRegex(RuntimeError,'owned cancellation'):self.hydrate(check=check)
        self.assertTrue(disconnected.wait(1))
        self.assertEqual(len(calls),1)
        self.assertFalse((self.root/self.name).exists())
        self.assertEqual(list(self.root.glob('.plan-upload-*')),[])


if __name__=='__main__':unittest.main()

"""Real directory enumeration must stop before uploading any over-budget tree."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock
from shared.objects import ObjectStore, digest


class SnapshotBounds(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parents[1]/'.data/source-review/snapshot-tests'
        base.mkdir(parents=True,exist_ok=True)
        folder = tempfile.TemporaryDirectory(dir=base);self.addCleanup(folder.cleanup)
        self.root=Path(folder.name)
        self.store=object.__new__(ObjectStore)
        self.store.profile=None
        self.store.prefix=''
        self.store.put=Mock(return_value={'sha256':'a'*64,'size':1})

    def test_over_budget_files_are_rejected_before_the_first_upload(self):
        for index in range(5):(self.root/str(index)).write_bytes(b'x')
        with self.assertRaisesRegex(ValueError,'file limit'):self.store.snapshot(self.root,max_files=4)
        self.store.put.assert_not_called()

    def test_empty_directories_and_hidden_files_cannot_bypass_enumeration_bound(self):
        for index in range(25):(self.root/('folder'+str(index))).mkdir()
        with self.assertRaisesRegex(ValueError,'directory limit'):self.store.snapshot(self.root,max_files=4)
        self.store.put.assert_not_called()
        for path in self.root.iterdir():path.rmdir()
        for index in range(45):(self.root/('.hidden'+str(index))).write_bytes(b'x')
        with self.assertRaisesRegex(ValueError,'entry limit'):self.store.snapshot(self.root,max_files=4)
        self.store.put.assert_not_called()

    def test_valid_snapshot_is_sorted_bounded_and_does_not_publish_control_files(self):
        (self.root/'z').write_bytes(b'x');(self.root/'a').write_bytes(b'y')
        (self.root/'.transfer-request.json').write_bytes(b'private-control')
        progress=[]
        result=self.store.snapshot(self.root,max_files=2,progress=lambda done,total:progress.append((done,total)))
        self.assertEqual(list(result),['a','z']);self.assertEqual(progress,[(1,2),(2,2)])

    def test_symbolic_link_is_rejected_without_uploading_prior_files(self):
        (self.root/'a').write_bytes(b'x');(self.root/'z').symlink_to(self.root/'a')
        with self.assertRaisesRegex(ValueError,'Symbolic'):self.store.snapshot(self.root,max_files=2)
        self.store.put.assert_not_called()

    def test_many_unchanged_inputs_do_not_consume_single_change_budget(self):
        previous={}
        for index in range(20):
            path=self.root/str(index);path.write_bytes(b'original')
            previous[str(index)]=digest(path)
        (self.root/'new').write_bytes(b'new')
        self.store.put.side_effect=lambda path,**_:digest(path)
        result=self.store.snapshot(self.root,previous=previous,max_changes=1)
        self.assertEqual(len(result),21)
        self.assertEqual({key for key in result if result[key]!=previous.get(key)},{'new'})

    def test_changed_files_rejected_before_any_upload(self):
        for index in range(3):(self.root/str(index)).write_bytes(b'new')
        with self.assertRaisesRegex(ValueError,'change limit'):
            self.store.snapshot(self.root,max_changes=2)
        self.store.put.assert_not_called()

    def test_checkpoint_does_not_reset_original_write_budget(self):
        (self.root/'next').write_bytes(b'next')
        prior={'checkpoint-output':{'sha256':'a'*64,'size':4}}
        with self.assertRaisesRegex(ValueError,'change limit'):
            self.store.snapshot(self.root,previous=prior,change_base={},max_changes=1)
        self.store.put.assert_not_called()

    def test_portable_json_uses_published_bytes_for_change_count(self):
        import json
        from shared.objects import WORKSPACE
        path=self.root/'runs'/'_research'/'index.json';path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'path':str(self.root/'runs'/'video.mp4')}))
        captured={}
        def upload(path,**kwargs):
            captured['body']=path.read_text()
            return digest(path)
        self.store.put.side_effect=upload
        previous=self.store.snapshot(self.root,portable=True)
        self.assertIn(WORKSPACE,captured['body'])
        (self.root/'new').write_bytes(b'new')
        result=self.store.snapshot(self.root,portable=True,previous=previous,max_changes=1)
        self.assertEqual(result['runs/_research/index.json'],previous['runs/_research/index.json'])

    def test_changed_after_preflight_is_refused_before_storage_write(self):
        path=self.root/'a';path.write_bytes(b'original')
        expected=digest(path)
        path.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'changed during publication'):
            ObjectStore.put(self.store,path,expected=expected)
        self.store.put.assert_not_called()


if __name__ == '__main__':unittest.main()

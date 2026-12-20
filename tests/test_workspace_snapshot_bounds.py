"""Real directory enumeration must stop before uploading any over-budget tree."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
from scripts.real_machine_hooks import DirectToolEvidence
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

        self.evidence = self.enterContext(DirectToolEvidence(self._testMethodName,{'execution_id':self.root.name}))
        self.roots = []
        self.operations = []
        self.enterContext(patch.object(self.store,'snapshot',self.snapshot))

    def observe(self, name, root, invoke):
        self.roots.append(root)
        self.operations.append(name)
        def failure(error):
            if not isinstance(error,ValueError):
                raise error
            return {'error_code':'snapshot_rejected','error_phase':'workspace_preflight',
                    'reason':'unsafe_or_over_budget','side_effect_state':'none','data':{'result_count':0}}
        return self.evidence.call(name,invoke,
            lambda value:{'result_category':'published','result_count':len(value)},
            failure=failure,injection_point=self._testMethodName)

    def snapshot(self,root,**options):
        return self.observe('workspace.snapshot',root,lambda:ObjectStore.snapshot(self.store,root,**options))

    def tearDown(self):
        attempts, puts = {
            'test_over_budget_files_are_rejected_before_the_first_upload': (1,0),
            'test_empty_directories_and_hidden_files_cannot_bypass_enumeration_bound': (2,0),
            'test_valid_snapshot_is_sorted_bounded_and_does_not_publish_control_files': (1,2),
            'test_symbolic_link_is_rejected_without_uploading_prior_files': (1,0),
            'test_many_unchanged_inputs_do_not_consume_single_change_budget': (1,21),
            'test_changed_files_rejected_before_any_upload': (1,0),
            'test_checkpoint_does_not_reset_original_write_budget': (1,0),
            'test_portable_json_uses_published_bytes_for_change_count': (2,3),
            'test_changed_after_preflight_is_refused_before_storage_write': (1,0),
        }[self._testMethodName]

        def route():
            operation = ('workspace.put' if self._testMethodName.startswith('test_changed_after_preflight_')
                         else 'workspace.snapshot')
            self.assertEqual(self.operations,[operation]*attempts)
            return {'matched_count':len(self.operations),'expected_count':attempts}

        def duplicate():
            self.assertEqual(self.store.put.call_count,puts)
            changes = [call for call in self.store.put.call_args_list if not call.kwargs.get('previous')]
            self.assertEqual(len(changes),{21:1,3:2}.get(puts,puts))
            return {'submit_count':self.store.put.call_count,'expected_count':puts}

        def identity():
            self.assertEqual(self.roots,[self.root]*attempts)
            return {'matched_count':len(self.roots),'expected_count':attempts}

        self.evidence.assertion('dedicated_tools_first',route)
        self.evidence.assertion('no_duplicate_side_effects',duplicate)
        self.evidence.assertion('original_identity_preserved',identity)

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
        cache='home/.cache/Microsoft/DeveloperTools/.onnxruntime/deviceid'
        device=self.root/cache
        device.parent.mkdir(parents=True)
        device.write_bytes(b'old')
        captured={}
        def upload(path,**kwargs):
            captured['body']=path.read_text()
            return digest(path)
        self.store.put.side_effect=upload
        previous=self.store.snapshot(self.root,portable=True)
        self.assertIn(WORKSPACE,captured['body'])
        self.assertNotIn(cache,previous)
        previous[cache]=digest(device)
        device.write_bytes(b'new session')
        (self.root/'runs/_research/new').write_bytes(b'new')
        result=self.store.snapshot(self.root,portable=True,previous=previous,max_changes=1)
        self.assertNotIn(cache,result)
        from shared.media_workspace import merge
        merged,changes=merge(previous,previous|result,previous)
        self.assertEqual(merged[cache],previous[cache])
        self.assertEqual(set(changes),{'runs/_research/new'})
        from shared.media_workspace import Conflict
        with self.assertRaisesRegex(Conflict,'media_workspace_path_forbidden'):
            merge(previous,previous|result|{'home/.cache-other/file':digest(device)},previous)
        self.assertEqual(result['runs/_research/index.json'],previous['runs/_research/index.json'])

    def test_changed_after_preflight_is_refused_before_storage_write(self):
        path=self.root/'a';path.write_bytes(b'original')
        expected=digest(path)
        path.write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'changed during publication'):
            self.observe('workspace.put',path.parent,lambda:ObjectStore.put(self.store,path,expected=expected))
        self.store.put.assert_not_called()


if __name__ == '__main__':unittest.main()

"""Material addresses survive process turnover without granting other caches."""
import hashlib
import json
import os
from pathlib import Path
import tempfile
import sys
import unittest
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import Mock,patch

from shared import library_paths,objects
from shared.errors import Failure,OperationError


class MemoryStore(objects.ObjectStore):
    def __init__(self):
        self.blobs={}

    def put(self,path,*,previous=None):
        data=path.read_bytes();sha=hashlib.sha256(data).hexdigest();self.blobs[sha]=data
        return {'sha256':sha,'size':len(data)}

    def get(self,ref,dest):
        dest.parent.mkdir(parents=True,exist_ok=True);dest.write_bytes(self.blobs[ref['sha256']])


class MaterialPathPortability(unittest.TestCase):
    def setUp(self):
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        self.root=Path(temporary.name);self.cache=self.root/'cache';self.cache.mkdir()
        env=patch.dict(os.environ,{'XIAOBAI_LIBRARY_SYNC_ENABLED':'1','XIAOBAI_LIBRARY_CACHE_ROOT':str(self.cache),'XIAOBAI_STORAGE_REQUIRE_DATA_DISK':'0'})
        env.start();self.addCleanup(env.stop);self.store=MemoryStore()

    def material(self,pid,nonce,*,item=168,version=1,sha='a'*64,group='characters',slug='same'):
        package=self.cache/f'process-{pid}-{nonce}'/'packages'/str(item)/(str(version)+'-'+sha)
        package.mkdir(parents=True);(package/'ref.txt').write_text('immutable '+str(version))
        view=self.root/('view-'+str(pid));link=view/group/slug;link.parent.mkdir(parents=True,exist_ok=True);link.symlink_to(package)
        return view,package

    def test_snapshot_and_public_use_logical_path_not_resolved_package(self):
        view,package=self.material(111,'a'*12);workspace=self.root/'workspace';workspace.mkdir()
        state=workspace/'state.json';state.write_text(json.dumps({'path':str(package/'ref.txt')}))
        with library_paths.bound(view):
            refs=self.store.snapshot(workspace,portable=True)
            public=objects.public({'path':str(package/'ref.txt')},workspace)
        expected=objects.REPOSITORY+'/templates/characters/same/ref.txt'
        saved=json.loads(self.store.blobs[refs['state.json']['sha256']])
        self.assertEqual(saved,{'path':expected});self.assertEqual(public,saved)
        from shared import generation_scope as scope
        plan={'run_id':'portable_scope','plan_version':1,'design_image_stage':[
            {'design_id':'owned_image','prompt':'reference','ref_images':[{'local_path':expected}]}]}
        frozen=scope.freeze(scope.prepare(plan,{}),'image','design',['owned_image'])
        plan['design_image_stage'][0]['ref_images'][0]['local_path']=str(package/'ref.txt')
        with library_paths.bound(view):
            self.assertTrue(scope.matches(scope.prepare(plan,{},workspace),frozen))
        second,_=self.material(222,'b'*12)
        with library_paths.bound(second):
            self.assertTrue(scope.matches(scope.prepare(plan,{},self.root/'worker'),frozen))

    def test_snapshot_hydrates_into_another_worker_after_old_cache_disappears(self):
        first,package=self.material(111,'a'*12);second,new_package=self.material(222,'b'*12)
        workspace=self.root/'workspace';workspace.mkdir();(workspace/'state.json').write_text(json.dumps({'path':str(package/'ref.txt')}))
        with library_paths.bound(first):refs=self.store.snapshot(workspace,portable=True)
        import shutil
        shutil.rmtree(package)
        restored=self.root/'restored'
        with library_paths.bound(second):self.store.hydrate(refs,restored,portable=True)
        path=Path(json.loads((restored/'state.json').read_text())['path'])
        self.assertEqual(path.resolve(),new_package/'ref.txt');self.assertEqual(path.read_text(),'immutable 1')

    def test_persisted_old_process_address_is_rebound_by_exact_identity(self):
        view,package=self.material(222,'b'*12)
        old=self.cache/'process-111-aaaaaaaaaaaa/packages/168'/('1-'+'a'*64)/'ref.txt'
        source=self.root/'old.json';source.write_text(json.dumps({'path':str(old)}));ref=self.store.put(source)
        with library_paths.bound(view):self.store.hydrate({'state.json':ref},self.root/'restored',portable=True)
        path=Path(json.loads((self.root/'restored/state.json').read_text())['path'])
        self.assertEqual(path.resolve(),package/'ref.txt')

    def test_portable_old_cache_address_under_repository_token_is_rebound(self):
        cache=self.root/'.data/material-library';cache.mkdir(parents=True)
        with patch.dict(os.environ,{'XIAOBAI_LIBRARY_CACHE_ROOT':str(cache)}),patch.object(objects,'ROOT',self.root):
            self.cache=cache;view,package=self.material(222,'b'*12)
            old=objects.REPOSITORY+'/.data/material-library/process-111-aaaaaaaaaaaa/packages/168/1-'+'a'*64+'/ref.txt'
            with library_paths.bound(view):
                restored=objects.rewrite(old,objects.WORKSPACE,str(self.root/'workspace'),objects.REPOSITORY,str(self.root))
            self.assertEqual(Path(restored).resolve(),package/'ref.txt')

    def test_unbound_version_cannot_fall_forward_to_current_package(self):
        view,_=self.material(222,'b'*12,version=2,sha='b'*64)
        old=str(self.cache/'process-111-aaaaaaaaaaaa/packages/168'/('1-'+'a'*64)/'ref.txt')
        with library_paths.bound(view):
            with self.assertRaises(OperationError) as caught:objects.rewrite(old,objects.WORKSPACE,str(self.root/'workspace'),objects.REPOSITORY,str(self.root))
        self.assertEqual(caught.exception.failure.code,'material_reference_unbound')
        from shared import generation_scope as scope
        plan={'run_id':'portable_scope','plan_version':1,'design_image_stage':[
            {'design_id':'owned_image','prompt':'reference','ref_images':[{'local_path':old}]}]}
        with library_paths.bound(view),self.assertRaises(OperationError) as denied:
            scope.prepare(plan,{},self.root/'workspace')
        self.assertEqual(denied.exception.failure.code,'material_reference_unbound')

    def test_empty_view_does_not_preserve_an_unbound_process_address(self):
        view=self.root/'empty-view';view.mkdir()
        old=str(self.cache/'process-111-aaaaaaaaaaaa/packages/168'/('1-'+'a'*64)/'ref.txt')
        with library_paths.bound(view):
            with self.assertRaises(OperationError) as raised:objects.public({'path':old},self.root/'workspace')
        self.assertEqual(raised.exception.failure.code,'material_reference_unbound')

    def test_long_prefix_across_stream_boundaries_matches_in_memory_rewrite(self):
        view,package=self.material(222,'b'*12);source=self.root/'source.json';target=self.root/'target.json'
        old=str(self.cache/'process-111-aaaaaaaaaaaa/packages/168'/('1-'+'a'*64)/'ref.txt')
        text=json.dumps({'padding':'中'*800,'path':old,'second':str(package/'ref.txt')},ensure_ascii=False);source.write_text(text)
        with library_paths.bound(view),patch.object(objects,'CHUNK',31):
            objects.rewrite_file(source,target,objects.WORKSPACE,str(self.root/'workspace'),objects.REPOSITORY,str(self.root))
            expected=objects.rewrite(text,objects.WORKSPACE,str(self.root/'workspace'),objects.REPOSITORY,str(self.root))
        self.assertEqual(target.read_text(),expected)
        self.assertEqual(Path(json.loads(expected)['path']).resolve(),package/'ref.txt')

    def test_bare_package_directory_is_also_portable(self):
        view,package=self.material(111,'a'*12)
        with library_paths.bound(view):result=objects.public({'pack_dir':str(package)},self.root/'workspace')
        self.assertEqual(result['pack_dir'],objects.REPOSITORY+'/templates/characters/same')

    def test_studio_preview_receives_library_url_instead_of_private_cache(self):
        from api.studio import asset_paths
        view,package=self.material(111,'a'*12)
        with library_paths.bound(view):result=asset_paths(objects.public({'path':str(package/'ref.txt')},self.root/'workspace'))
        self.assertEqual(result,{'path':'library:characters/same/ref.txt'})

    def test_library_borrow_matches_kind_as_well_as_slug(self):
        view,package=self.material(111,'a'*12)
        class Cursor:
            def execute(self,*args):pass
            def fetchall(self):
                if not hasattr(self,'refs'):
                    self.refs=True;return [{'item_id':1,'item_version':1},{'item_id':2,'item_version':1}]
                return [{'item_id':1,'item_version':1,'descriptor':json.dumps({'kind':'blueprint','slug':'same'})},
                        {'item_id':2,'item_version':1,'descriptor':json.dumps({'kind':'character','slug':'same'})}]
        @contextmanager
        def transaction():yield Cursor()
        fd=os.open(package/'ref.txt',os.O_RDONLY)
        try:
            with patch('shared.db.tx',transaction),patch('shared.material_cache.lease_package',return_value=(package,fd)) as lease:
                handle,relative=library_paths.borrow_library_path('characters/same/ref.txt','cid')
                lease.assert_called_once_with(2,1);self.assertEqual(relative,Path('ref.txt'));handle.close();fd=None
        finally:
            if fd is not None:os.close(fd)

    def test_colliding_view_names_cannot_overwrite_another_package(self):
        _,first=self.material(111,'a'*12,item=1);_,second=self.material(222,'b'*12,item=2)
        target=self.root/'collision-view';target.mkdir();barrier=Barrier(2);original=Path.symlink_to
        class Cursor:
            def execute(self,sql,args):self.item=args[0]
            def fetchone(self):return {'descriptor':json.dumps({'kind':'character','slug':'same'})}
        @contextmanager
        def transaction():yield Cursor()
        def lease(item,version):
            package=first if item==1 else second
            return package,os.open(package/'ref.txt',os.O_RDONLY)
        def simultaneous(path,*args,**kwargs):
            if path.name=='same':barrier.wait(timeout=5)
            return original(path,*args,**kwargs)
        def attach(item):
            try:return library_paths.attach_item(target,item,1)
            except OperationError as error:return error.failure.code
        with patch('shared.db.tx',transaction),patch('shared.material_cache.lease_package',side_effect=lease),patch.object(Path,'symlink_to',simultaneous),ThreadPoolExecutor(max_workers=2) as pool:
            results=list(pool.map(attach,[1,2]))
        self.assertEqual(results.count('material_path_conflict'),1)
        self.assertIn((target/'characters/same').resolve(),(first,second))

    def test_sandbox_input_accepts_only_an_explicitly_bound_package(self):
        from shared import task_inputs
        view,package=self.material(111,'a'*12)
        secret=self.root/'unrelated.txt';secret.write_text('not authorized')
        (package/'escape.txt').symlink_to(secret)
        with library_paths.bound(view):
            self.assertEqual(task_inputs.material_file('characters/same/ref.txt'),package/'ref.txt')
            for path in ('characters/same/escape.txt','../unrelated.txt',str(secret)):
                with self.assertRaises(task_inputs.InputMissing):task_inputs.material_file(path)

    def test_edit_context_keeps_transfer_reference_after_symlink_resolution(self):
        from shared import task_inputs
        view,package=self.material(111,'a'*12)
        with library_paths.bound(view):
            context=objects.public({'run_id':'run_test','selected_view_local':str(package/'ref.txt')},self.root/'workspace')
            described=task_inputs.describe(context,{})
        self.assertEqual(described['inputs'],[{'ref':'material:characters/same/ref.txt','role':'selected_view_local'}])

    def test_deterministic_binding_errors_do_not_repeat_in_same_turn(self):
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dsh-worker'))
        from tools import Tools
        from shared.errors import Failure
        for code in ('material_reference_unbound','material_path_conflict'):
            tools=Tools({'id':'c'*32,'lease':'l'*32},{'id':'t'*32},self.root/'workspace')
            tools._call=Mock(side_effect=OperationError(Failure(code,'素材绑定有误','material_access')))
            with self.assertRaises(OperationError):tools.call('request_approval',{})
            with self.assertRaises(OperationError):tools.call('request_approval',{})
            tools._call.assert_called_once()

    def test_missing_runtime_packages_are_not_reported_as_user_media(self):
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'experiments'/'video-agent'))
        from core import loader
        empty=self.root/'exact-view';empty.mkdir()
        with patch.object(loader,'TEMPLATES_ROOT',empty),patch.object(loader,'EXACT_MATERIAL_VIEW',True):
            with self.assertRaises(OperationError) as caught:loader.load_adapter_policy()
            self.assertEqual(caught.exception.failure.code,'material_runtime_dependencies_unavailable')
            self.assertEqual(loader._character_roots(),[empty/'characters'])
            self.assertEqual(loader._blueprint_roots(),[empty/'blueprints'])

    def test_conversation_asset_ids_bind_to_internal_character_uploads(self):
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dsh-worker'))
        from tools import Tools
        image='a'*32;side='b'*32;mapping={image:'upl_image',side:'upl_side'}
        bound=Tools.bind_slot_assets({'hero':{'asset_id':image,'name':'用户角色'},'support':{'asset_ids':[image,side]}},mapping)
        self.assertEqual(bound['hero'],{'upload_id':'upl_image','name':'用户角色'})
        self.assertEqual(bound['support']['upload_ids'],['upl_image','upl_side'])
        with self.assertRaisesRegex(ValueError,'同时列在 asset_ids'):
            Tools.bind_slot_assets({'hero':{'asset_id':'c'*32}},mapping)

    def test_tool_retry_policy_corrects_parameters_but_never_replays_unknown_effects(self):
        sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'dsh-worker'))
        from tools import Tools
        invalid=OperationError(Failure('invalid_input','参数格式错误','input_validation'))
        tools=Tools({'id':'c'*32,'lease':'l'*32},{'id':'t'*32},self.root/'workspace')
        tools._call=Mock(side_effect=[invalid,{'ok':True}])
        with self.assertRaises(OperationError):tools.call('plan_patch',{'payload':{'wrong':True}})
        self.assertEqual(tools.call('plan_patch',{'payload':{'correct':True}}),{'ok':True})
        self.assertEqual(tools._call.call_count,2)
        same=Tools({'id':'c'*32,'lease':'l'*32},{'id':'t'*32},self.root/'workspace');same._call=Mock(side_effect=invalid)
        with self.assertRaises(OperationError):same.call('plan_patch',{'payload':{'same':True}})
        with self.assertRaises(OperationError) as repeated:same.call('plan_patch',{'payload':{'same':True}})
        self.assertEqual(repeated.exception.failure.code,'tool_same_input_rejected');same._call.assert_called_once()
        unknown=Tools({'id':'c'*32,'lease':'l'*32},{'id':'t'*32},self.root/'workspace')
        uncertain=OperationError(Failure('provider_submission_unknown','结果未知','submission',retryable=False,side_effect_state='unknown'))
        unknown._call=Mock(side_effect=uncertain)
        with self.assertRaises(OperationError):unknown.call('run_generation',{'phase':'smoke'})
        with self.assertRaises(OperationError):unknown.call('run_generation',{'phase':'repair'})
        unknown._call.assert_called_once()
        transient=Tools({'id':'c'*32,'lease':'l'*32},{'id':'t'*32},self.root/'workspace')
        busy=OperationError(Failure('catalog_busy','检索服务暂时繁忙','admission',retryable=True))
        transient._call=Mock(side_effect=[busy,{'ok':True}])
        with self.assertRaises(OperationError):transient.call('catalog_search',{'query':'角色'})
        self.assertEqual(transient.call('catalog_search',{'query':'角色'}),{'ok':True})
        self.assertEqual(transient._call.call_count,2)


if __name__=='__main__':unittest.main()

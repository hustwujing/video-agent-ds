"""Preview scope, original version and public errors; no production writes."""
import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import httpx
from fastapi import FastAPI, HTTPException
from api import studio
from api.auth import owner
from api.observability import TraceMiddleware
from shared import library_paths
from shared.errors import Failure, OperationError


class LibraryPreviewScope(unittest.TestCase):
    def test_catalog_preview_reads_only_returned_ids_in_one_query(self):
        from shared import catalog_service
        docs=[{'entity_type':'character','id':str(i),'_material_item_id':i,'_material_item_version':2} for i in range(1,101)]
        rows=[{'entity_type':'character','id':str(i)} for i in (1,2,3)]
        cursor=Mock();cursor.fetchall.return_value=[
            {'id':1,'item_key':'a'*32,'current_version':2,'has_preview':1},
            {'id':2,'item_key':'b'*32,'current_version':3,'has_preview':1},
            {'id':3,'item_key':'c'*32,'current_version':2,'has_preview':0}]
        @contextmanager
        def transaction():yield cursor
        with patch('shared.db.tx',transaction):catalog_service.add_preview_urls(rows,docs)
        cursor.execute.assert_called_once_with(catalog_service.PREVIEW_SQL,((1,2,3),3))
        self.assertEqual(rows[0]['preview_url'],'./api/library/items/'+'a'*32+'/preview')
        self.assertIsNone(rows[0]['preview_local'])
        self.assertNotIn('preview_url',rows[1]);self.assertNotIn('preview_url',rows[2])
        with patch('shared.db.tx',side_effect=AssertionError('unexpected SQL')):
            catalog_service.add_preview_urls([],docs)
            with self.assertRaises(ValueError):
                catalog_service.add_preview_urls([rows[0]]*(catalog_service.value('LIST_MAX_PAGE_SIZE')+2),docs)

    def test_director_search_does_not_add_preview_queries(self):
        from shared import catalog_service
        provider=Mock();provider.search.return_value={'results':[]}
        with patch.object(catalog_service.material_search,'candidates',return_value=[]),patch.object(catalog_service,'LocalCatalogProvider',return_value=provider),patch.object(catalog_service,'add_preview_urls') as previews:
            catalog_service.search('owned');previews.assert_not_called()
            catalog_service.search('owned',include_previews=True);previews.assert_called_once_with([],[])

    def test_unbound_conversation_never_reads_current_version_or_downloads(self):
        cursor=Mock();cursor.fetchall.return_value=[]
        @contextmanager
        def transaction():yield cursor
        with patch('shared.db.tx',transaction),patch('shared.material_cache.lease_package') as lease,patch('shared.telemetry.event') as log:
            with self.assertRaises(OperationError) as caught:
                library_paths.borrow_library_path('characters/private-name/portrait.png','a'*32)
        self.assertEqual(caught.exception.failure.code,'material_reference_unbound')
        self.assertEqual(cursor.execute.call_count,1)
        self.assertIn('conversation_material_refs',cursor.execute.call_args.args[0])
        lease.assert_not_called()
        self.assertEqual(log.call_args.kwargs['reason'],'no_bound_version')
        self.assertNotIn('private-name',str(log.call_args))

    def test_missing_catalog_item_is_distinct_from_missing_binding(self):
        cursor=Mock();cursor.fetchall.return_value=[]
        @contextmanager
        def transaction():yield cursor
        with patch('shared.db.tx',transaction),patch('shared.material_cache.lease_package') as lease:
            with self.assertRaises(OperationError) as caught:
                library_paths.borrow_library_path('characters/missing/portrait.png')
        self.assertEqual(caught.exception.failure.code,'material_not_found')
        self.assertEqual(cursor.execute.call_count,1);lease.assert_not_called()

    def test_bound_preview_uses_original_version_even_when_current_changes(self):
        cursor=Mock();cursor.fetchall.side_effect=[
            [{'item_id':17,'item_version':2}],
            [{'item_id':17,'item_version':2,'descriptor':{'kind':'character','slug':'owned'}}]]
        @contextmanager
        def transaction():yield cursor
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);fd=os.open(root,os.O_RDONLY)
            with patch('shared.db.tx',transaction),patch('shared.material_cache.lease_package',return_value=(root,fd)) as lease:
                handle,relative=library_paths.borrow_library_path('characters/owned/portrait.png','a'*32)
                try:
                    self.assertEqual(str(relative),'portrait.png');lease.assert_called_once_with(17,2)
                    self.assertEqual(cursor.execute.call_count,2)
                    self.assertTrue(all('FROM material_items ' not in call.args[0] for call in cursor.execute.call_args_list))
                finally:handle.close()
            with self.assertRaises(OSError):os.fstat(fd)

    def test_missing_file_and_path_escape_close_the_package_pin(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);outside=root/'outside.png';outside.write_bytes(b'owned')
            package=root/'package';package.mkdir();(package/'escape.png').symlink_to(outside)
            for filename in ('absent.png','escape.png'):
                fd=os.open(package,os.O_RDONLY);handle=library_paths.Pin(package,fd)
                with self.subTest(filename=filename),patch.object(studio,'borrow_library_path',return_value=(handle,Path(filename))):
                    with self.assertRaises(OperationError) as caught:
                        studio.library('characters/owned/'+filename,uid='owner')
                    self.assertEqual(caught.exception.failure.code,'material_preview_file_missing')
                    with self.assertRaises(OSError):os.fstat(fd)

    def test_dependency_failure_remains_a_dependency_failure(self):
        cursor=Mock();cursor.fetchall.return_value=[{'id':17,'current_version':2}]
        @contextmanager
        def transaction():yield cursor
        failure=OperationError(Failure('storage_read_failed','读取服务暂不可用','file_transfer'))
        with patch('shared.db.tx',transaction),patch('shared.material_cache.lease_package',side_effect=failure):
            with self.assertRaises(OperationError) as caught:
                library_paths.borrow_library_path('characters/owned/portrait.png')
        self.assertIs(caught.exception,failure)

    def test_real_http_error_contract_and_owner_check(self):
        app=FastAPI();app.include_router(studio.router);app.add_middleware(TraceMiddleware)
        app.dependency_overrides[owner]=lambda:'owned-user'
        @contextmanager
        def transaction():yield Mock()
        async def check():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://fixture') as client:
                for code,status in (('material_reference_unbound',404),('material_not_found',404),
                                    ('material_preview_file_missing',404),('material_path_conflict',409),
                                    ('storage_read_failed',503)):
                    failure=OperationError(Failure(code,'明确的素材读取原因','material_access','核对原素材'))
                    with patch.object(studio,'borrow_library_path',side_effect=failure):
                        response=await client.get('/api/studio/library',params={'path':'characters/owned/p.png'})
                    self.assertEqual(response.status_code,status)
                    payload=response.json()['error'];self.assertEqual(payload['code'],code)
                    self.assertEqual(payload['phase'],'material_access');self.assertEqual(payload['side_effect_state'],'none')
                    self.assertEqual(len(payload['reference']),32);self.assertFalse(payload['retryable'])
                with patch('shared.db.tx',transaction),patch.object(studio,'conversation',side_effect=HTTPException(404,'对话不存在')),patch.object(studio,'borrow_library_path') as borrow:
                    response=await client.get('/api/studio/library',params={'path':'characters/owned/p.png','conversation_id':'b'*32})
                    self.assertEqual(response.status_code,404);borrow.assert_not_called()
        with patch('shared.telemetry.event'):asyncio.run(check())


if __name__=='__main__':unittest.main()

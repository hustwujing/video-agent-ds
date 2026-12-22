"""Owned MySQL, synthetic packages and a private temporary object store."""
from io import BytesIO
import json
from pathlib import Path
import tempfile
from time import monotonic
from unittest.mock import patch
import zipfile

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from fastapi.testclient import TestClient

import check_real_machine_expansion as lab
from api import materials as routes
from api.auth import owner
from distributed_lab import owned_files
from scripts import build_material_examples as examples
from shared import catalog_encoder_store as encoders, db, material_cache, materials, objects


class PrivateMaterials(lab.RealMySQL):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=lab.ROOT / '.data')))
        (self.root / 'tmp').mkdir()
        self.enterContext(owned_files(self.root))
        self.enterContext(patch.object(examples, 'DATA', self.root))
        self.uid, *_ = self.conversation()
        self.folder = self.root / 'files'
        self.folder.mkdir()
        slug = 'item_' + db.ident()
        metadata = dict(schema_version='template.character/v2', pack_id=slug, canonical_name='测试角色',
                        entry_type='单角色', visual_domain='测试')
        (self.folder / 'manifest.json').write_text(json.dumps(metadata))
        (self.folder / 'cover.png').write_bytes(b'owned synthetic preview')
        self.archive = self.root / 'package.zip'
        desc = materials.package_folder(self.folder, self.archive)
        self.desc = materials.upload_files(desc, self.archive, self.folder)
        self.slug = slug

    def test_original_preview_and_example_delivery(self):
        result = materials.publish_item(self.desc, self.uid)
        ident = result['id']
        with patch.object(examples, 'EXAMPLES', (('character', self.slug, '角色示例'),)):
            examples.main()
        with db.tx() as cur:
            cur.execute('SELECT object_ref FROM material_examples WHERE kind="character"')
            ref = materials.private_ref(db.decode(cur.fetchone()['object_ref']))
            cur.execute('SELECT id,package_ref FROM material_items WHERE item_key=%s', (ident,))
            row = cur.fetchone()
            cur.execute('SELECT descriptor FROM material_item_versions WHERE item_id=%s AND item_version=1', (row['id'],))
            version = db.decode(cur.fetchone()['descriptor'])
            cur.execute('SELECT package_ref FROM material_upload_history WHERE item_key=%s LIMIT 1', (ident,))
            self.assertEqual(materials.private_ref(db.decode(cur.fetchone()['package_ref'])), version['package_ref'])
            self.assertEqual(db.decode(row['package_ref']), version['package_ref'])
        self.assertEqual(materials.private_preview(version['preview_ref']),
                         dict(objects.digest(self.folder / 'cover.png'), storage='bos', prefix='fixture/library'))
        archive = self.root / 'example.zip'
        materials.store().get(ref, archive)
        with zipfile.ZipFile(BytesIO(archive.read_bytes())) as doc:
            self.assertIn('files/填写说明.md', doc.namelist())
        app = FastAPI()
        app.include_router(routes.router)
        app.add_exception_handler(HTTPException, lambda _, exc: Response(status_code=exc.status_code))
        urls = {f'items/{ident}/download': self.archive, f'items/{ident}/preview': self.folder / 'cover.png',
                'examples/character/download': archive}
        with TestClient(app) as client:
            for path, file in urls.items():
                url = '/api/library/' + path
                app.dependency_overrides.clear()
                self.assertEqual(client.head(url).status_code, 401)
                self.assertEqual(client.get(url).status_code, 401)
                app.dependency_overrides[owner] = lambda: self.uid
                body = file.read_bytes()
                head = client.head(url)
                self.assertEqual((head.status_code, head.content, int(head.headers['content-length'])), (200, b'', len(body)))
                get = client.get(url, follow_redirects=False)
                self.assertEqual((get.status_code, get.content), (200, body))
                self.assertNotIn('location', get.headers)
                partial = client.get(url, headers={'Range': 'bytes=2-8'})
                self.assertEqual((partial.status_code, partial.content), (206, body[2:9]))
                self.assertEqual(client.get(url, headers={'Range': 'bytes=2-8,9-11'}).status_code, 416)
            with db.tx() as cur:
                cur.execute("UPDATE material_examples SET object_ref=JSON_SET(object_ref,'$.prefix','elsewhere') "
                            "WHERE kind='character'")
            with patch.object(routes, 'media_response', side_effect=AssertionError('unexpected transfer')):
                self.assertEqual(client.get('/api/library/examples/character/download').status_code, 409)

    def test_bad_old_references_cannot_publish_or_route_a_storage_call(self):
        ref = self.desc['package_ref']
        for bad in ({'storage': 'other'}, {'prefix': ''}, {'size': True}, {'size': -1}, {'sha256': 'x' * 64}):
            with self.assertRaises(materials.MaterialError):
                materials.publish_item(dict(self.desc, package_ref={**ref, **bad}), self.uid)
        with self.assertRaises(materials.MaterialError):
            materials.publish_item(dict(self.desc, preview_ref={'ref': dict(ref, storage='other'),
                                                               'media_type': 'image/png'}), self.uid)
        ident = materials.publish_item(self.desc, self.uid)['id']
        with db.tx() as cur:
            cur.execute('SELECT id FROM material_items WHERE item_key=%s', (ident,))
            item = cur.fetchone()['id']
            cur.execute("UPDATE material_item_versions SET descriptor=JSON_SET(descriptor,'$.package_ref.storage','other') "
                        "WHERE item_id=%s AND item_version=1", (item,))
            name = 'owned_' + db.ident()
            cur.execute("INSERT INTO material_search_index_builds(collection_name,schema_version,analyzer_version,"
                        "base_revision,state,encoder_ref) VALUES(%s,3,'owned',1,'ready',%s)",
                        (name, db.encode(dict(ref, prefix='alternate'))))
        with patch.object(materials, 'store', side_effect=AssertionError('alternate origin')):
            with self.assertRaises(materials.MaterialError):
                material_cache.ensure(item, 1)
        encoders.reset()
        self.addCleanup(encoders.reset)
        with patch.object(encoders, 'transfer', side_effect=AssertionError('alternate origin')):
            with self.assertRaisesRegex(RuntimeError, 'frozen encoder'):
                encoders.get(name, deadline=monotonic()+5)

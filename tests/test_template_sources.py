"""Synthetic package view and SQL results only. No library or conversation writes."""
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from shared import library_paths, materials, template_sources as sources
from shared.objects import REPOSITORY


class TemplateSources(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.view = base / 'view'
        self.enterContext(library_paths.bound(self.view))
        self.enterContext(patch.object(library_paths, 'cache_base', return_value=base))
        self.enterContext(patch.object(library_paths, 'value', return_value=1))
        self.enterContext(patch.object(sources, 'value', return_value=10000))
        self.enterContext(patch('socket.socket.connect', side_effect=AssertionError('offline')))
        self.rows = []
        for ident, group, slug, entity, kind, manifest, name in (
            (1,'characters','hero','char_hero','character',
             dict(schema_version='template.character/v2',pack_id='char_hero',views=[dict(path='views/front.png')]),
             'views/front.png'),
            (2,'blueprints','dance','bp_dance','blueprint',
             dict(schema_version='template.blueprint/v3',blueprint_id='bp_dance',
                  variants={'short':dict(shot_ids=['s'])},files={'shots':'shots.json'}),'clips/s.mp4')):
            sha = str(ident)*64
            root = base / 'process-23-aaaaaaaaaaaa' / 'packages' / str(ident) / ('7-'+sha)
            (root/name).parent.mkdir(parents=True)
            (root/name).write_bytes(kind.encode())
            (root/'.package.json').write_text(json.dumps(dict(item_id=ident,item_version=7,content_sha256=sha)))
            (root/'manifest.json').write_text(json.dumps(manifest))
            if ident == 2:
                (root/'shots.json').write_text(json.dumps(dict(shots=[dict(shot_id='s', clip_path=name)])))
            link = self.view/group/slug
            link.parent.mkdir(parents=True)
            link.symlink_to(root)
            self.rows.append(dict(item_id=ident,item_version=7,slug=slug,entity_id=entity,kind=kind,
                                  content_sha256=sha,package_ref=json.dumps(
                                      dict(sha256=sha,size=200,storage='bos',prefix=materials.library_prefix()))))
        self.actor = dict(pack_id='char_hero',catalog_ref_token='char:char_hero#default',
                          selected_view_path='views/front.png')
        self.image = dict(pack_id='char_hero',path='views/front.png',
                          local_path=REPOSITORY+'/templates/characters/hero/views/front.png')
        self.shot = dict(shot_id='s',ref_images=[self.image],source_clip_local=str(self.view/'blueprints/dance/clips/s.mp4'))
        self.state = dict(blueprint_id='bp_dance',variant_id='short',bound_characters=[self.actor],video_shots=[self.shot])

    def test_order_bytes_version_and_query(self):
        selected = sources.prepare(self.state,'s')
        self.assertEqual([(s.kind,s.item_id,s.item_version) for s in selected],[('image',1,7),('video',2,7)])
        self.assertEqual(selected[0].sha256, hashlib.sha256(b'character').hexdigest())
        cur = Mock()
        cur.fetchall.return_value = self.rows[::-1]
        with patch.object(sources.catalog_selection,'require_tokens') as require:
            verified = sources.resolve(cur, 'cid', 'turn', selected)
            require.assert_called_once_with(cur,'cid',['char:char_hero#default'])
        cur.execute.assert_called_once()
        sql, params = cur.execute.call_args.args
        self.assertEqual(params, ('turn','cid',1,2,3))
        for fragment in ('material_revocations','t.active=1','conversation_material_refs','t.conversation_id=%s'):
            self.assertIn(fragment,sql)
        self.assertEqual(verified[1].package_ref['sha256'],'2'*64)
        self.assertNotEqual(verified[1].sha256, verified[1].package_ref['sha256'])

    def test_paths_cannot_grant_selection(self):
        for obj, change in ((self.actor,dict(catalog_ref_token=None)),
                            (self.actor,dict(catalog_ref_token='char:char_hero#alternate')),
                            (self.image,dict(path='views/private.png')),
                            (self.image,dict(local_path=str(self.view/'characters/hero/manifest.json'))),
                            (self.image,dict(stage_ref='design:d')), (self.state,dict(variant_id='wrong')),
                            (self.shot,dict(source_clip_local=str(self.view/'blueprints/dance/shots.json')))):
            with self.subTest(change=change), patch.dict(obj, change), self.assertRaises(ValueError):
                sources.prepare(self.state,'s')
        path = self.view/'characters/hero/views/front.png'
        path.unlink()
        path.symlink_to(path.parent.parent/'manifest.json')
        with self.assertRaises(ValueError):
            sources.prepare(self.state,'s')

    def test_missing_duplicate_revoked_or_wrong_version(self):
        selected = sources.prepare(self.state,'s')
        cur = Mock()
        with patch.object(sources.catalog_selection,'require_tokens') as require:
            for rows in ([], self.rows[:1], self.rows*2, [dict(self.rows[0],item_version=8),self.rows[1]],
                         [self.rows[0],dict(self.rows[1],content_sha256='3'*64)]):
                cur.fetchall.return_value = rows
                with self.assertRaises(ValueError):
                    sources.resolve(cur,'cid','turn',selected)
            cur.fetchall.return_value = self.rows
            with self.assertRaises(ValueError):
                sources.resolve(cur,'cid','turn',(replace(selected[0],slug='other'),selected[1]))
            require.side_effect = ValueError('unconfirmed')
            with self.assertRaisesRegex(ValueError,'unconfirmed'):
                sources.resolve(cur,'cid','turn',selected)

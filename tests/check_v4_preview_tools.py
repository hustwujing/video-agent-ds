"""Actual SQL, CLI resolution and frozen HTTP bytes using owned media fixtures.

The HTTP auth identity and local object-store constructor are injected; this
does not claim login, live BOSS or paid-provider end-to-end coverage.
"""
import json
import shutil
import unittest
from unittest.mock import patch

import check_real_machine_expansion as lab
import check_post_audio_tools as fixture
from test_v4_image_search import png
from shared import db, library_paths


class PreviewTools(lab.RealMySQL):
    tool = fixture.PostAudioTools.tool

    def setUp(self):
        fixture.PostAudioTools.setUp(self)
        self.templates = self.folder / 'templates'
        char = self.templates / 'characters/char_test'; char.mkdir(parents=True)
        self.art = char / 'art.png'; self.art.write_bytes(png(17))
        (char / 'manifest.json').write_text(json.dumps({
            'schema_version': 'template.character/v2', 'pack_id': 'char_test', 'canonical_name': '测试角色',
            'entry_type': '单角色', 'visual_domain': '二维动漫',
            'visual_anchors': {'appearance_features':'蓝衣', 'absolute_proportions':'正常比例'},
            'views': [{'role_tag':'正面', 'path':'art.png'}]}))
        bp = self.templates / 'blueprints/bp_test'; bp.mkdir(parents=True)
        shutil.copyfile(self.media_fixture.clip, bp / 'demo.mp4')
        shutil.copyfile(self.art, bp / 'cover.png')
        (bp / 'manifest.json').write_text(json.dumps({
            'schema_version':'template.blueprint/v3','blueprint_id':'bp_test','title':'测试模板',
            'template_category':'剧情','source_video_mode':'无原片','sound_mode':'纯音乐',
            'base_visual_style':'写实','default_aspect_ratio':'16:9','slots':[],'variants':{},'files':{},
            'reference_assets': {'preview_demo': {'demo_video_path':'demo.mp4', 'cover_path':'cover.png',
                                                 'duration_sec':1.5}}}))
        self.style_art = self.templates / 'shared_assets/style.png'; self.style_art.write_bytes(png(42))
        (self.templates / 'shared_assets/styles.json').write_text(json.dumps({'styles': [
            {'style_id':'style_test','name':'测试画风','prompt_desc':'平涂', 'preview_local':'style.png'},
            {'style_id':'style_no_preview','name':'文字画风','prompt_desc':'没有预览'}]}))

    def card(self, token, modality='image', **extra):
        with library_paths.bound(self.templates):
            return self.tool(db.ident()).ask_user({'gate_type':'reference_select', 'title':'选择参考',
                'media_modality':modality, 'options':[{'id':'a','label':'参考一','ref_token':token}], **extra})

    def publish_workspace(self):
        from shared.workspace_projection import replace
        with library_paths.bound(self.templates):
            manifest = self.store.snapshot(self.media_fixture.run_root.parent.parent, portable=True)
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s', (db.encode(manifest), self.cid))
            replace(cur, self.cid, manifest)

    def verify_bytes(self, card, expected, index=0, media_type='image/png'):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from api.auth import owner
        from api.interactions import router
        app = FastAPI(); app.include_router(router)
        app.dependency_overrides[owner] = lambda: self.uid
        path = card['options'][0]['media'][index]['url'].removeprefix('./')
        with patch('api.studio.ObjectStore', return_value=self.store), TestClient(app) as client:
            result = client.get('/' + path)
            self.assertEqual(result.status_code, 200, result.text[:200] if result.status_code != 200 else '')
            self.assertEqual(result.content, expected)
            self.assertTrue(result.headers['content-type'].startswith(media_type))
            head = client.head('/' + path)
            self.assertEqual(head.status_code, 200)
            self.assertEqual(int(head.headers['content-length']), len(expected))
            self.assertEqual(client.get('/' + path, headers={'Range':'bytes=0-15'}).content, expected[:16])
            self.assertEqual(client.get('/' + path.replace('revision=1','revision=2')).status_code, 409)
            app.dependency_overrides[owner] = lambda: db.ident()
            self.assertEqual(client.get('/' + path).status_code, 404)

    def test_character_frozen_preview_survives_original_file_change(self):
        original = self.art.read_bytes(); card = self.card('char:char_test')
        self.art.write_bytes(png(99))
        self.verify_bytes(card, original)

    def test_declared_option_fields_correct_bad_input_then_deliver_real_preview(self):
        from mcp import call_tool
        from tools import BY_NAME
        contract = BY_NAME['ask_user']['properties']['options']
        self.assertEqual(contract['maxItems'], 12)
        item = contract['items']
        self.assertEqual(set(item['required']), {'id', 'label'})
        self.assertFalse(item['additionalProperties'])
        self.assertIn('ref_token', item['properties'])
        self.assertEqual(item['properties']['label']['maxLength'], 200)
        tool = self.tool('corrected-card')
        spec = {'gate_type': 'reference_select', 'title': '选择参考', 'media_modality': 'image',
                'options': [{'id': 'choice_1', 'title': '参考一', 'ref_token': 'char:char_test'}]}
        with library_paths.bound(self.templates), patch('mcp.obs.event') as logged:
            error = call_tool(tool, {'name': 'ask_user', 'arguments': spec})['__mcp_error__']
            self.assertEqual((error['code'], error['side_effect_state']), ('invalid_input', 'none'))
            self.assertIn('options[0]', error['message'])
            self.assertIn('label', error['message'])
            diagnostic = next(call.kwargs for call in logged.call_args_list
                              if call.args == ('mcp.end',) and call.kwargs.get('error_code'))
            self.assertIn('label', diagnostic['reason'])
            self.assertLessEqual(len(diagnostic['reason']), 280)
            self.assertNotIn('char:char_test', diagnostic['reason'])
            with db.tx() as cur:
                cur.execute('SELECT id FROM interaction_gates WHERE conversation_id=%s LIMIT 1', (self.cid,))
                self.assertIsNone(cur.fetchone())
            spec['options'][0]['label'] = spec['options'][0].pop('title')
            card = call_tool(tool, {'name': 'ask_user', 'arguments': spec})
        self.verify_bytes(card, self.art.read_bytes())
        with db.tx() as cur:
            cur.execute('SELECT pk_id FROM provider_attempts WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())

    def test_missing_media_token_is_correctable_without_lookup_or_card_write(self):
        from mcp import call_tool
        tool = self.tool('missing-media-token')
        spec = {'gate_type': 'reference_select', 'title': '选择参考', 'media_modality': 'image',
                'options': [{'id': 'choice_1', 'label': '参考一'}]}
        before = fixture.PostAudioTools.workspace(self)
        # A real dispatcher rejects before any CLI invocation or SQL card write.
        with library_paths.bound(self.templates):
            failure = call_tool(tool, {'name': 'ask_user', 'arguments': spec})['__mcp_error__']
            self.assertEqual(failure['code'], 'invalid_input')
            self.assertEqual(failure['side_effect_state'], 'none')
            self.assertIn('options[0].ref_token', failure['message'])
            self.assertEqual(fixture.PostAudioTools.workspace(self), before)
            with db.tx() as cur:
                cur.execute('SELECT id FROM interaction_gates WHERE conversation_id=%s LIMIT 1', (self.cid,))
                self.assertIsNone(cur.fetchone())
            spec['options'][0]['ref_token'] = 'char:char_test'
            card = call_tool(tool, {'name': 'ask_user', 'arguments': spec})
        self.verify_bytes(card, self.art.read_bytes())

    def test_inventory_keeps_frozen_previews_after_card_archival(self):
        from scripts.storage_inventory import referenced
        from shared.objects import ObjectStore
        card = self.card('char:char_test')
        with db.tx() as cur:
            cur.execute('SELECT content FROM interaction_gates WHERE gate_id=%s', (card['id'],))
            ref = db.decode(cur.fetchone()['content'])['options'][0]['media'][0]['object_ref']
        identity = ('default', ObjectStore.key(ref))
        self.assertIn(identity, referenced())
        with db.tx() as cur:
            cur.execute('UPDATE interaction_gates SET is_deleted=1 WHERE gate_id=%s', (card['id'],))
        self.assertIn(identity, referenced())

    def test_blueprint_demo_and_cover_have_real_http_bytes(self):
        card = self.card('blueprint:bp_test', 'video')
        self.verify_bytes(card, self.art.read_bytes())
        self.verify_bytes(card, self.media_fixture.clip.read_bytes(), index=1, media_type='video/mp4')

    def test_style_preview_comes_from_bound_shared_assets(self):
        self.verify_bytes(self.card('style:style_test'), self.style_art.read_bytes())

    def test_missing_style_preview_does_not_create_broken_card(self):
        with self.assertRaisesRegex(ValueError, '没有可展示'):
            self.card('style:style_no_preview')
        with db.tx() as cur:
            cur.execute('SELECT id FROM interaction_gates WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())

    def test_research_image_uses_immutable_workspace_object(self):
        self.media_fixture.execute('''
from pathlib import Path
from core import web_research as web
import shutil
web._ensure_research_dirs()
path = web.RESEARCH_CACHE_DIR / 'char_preview_123456789abc.png'
shutil.copyfile(args['image'], path)
web._register_research_image('123456789abc', {'image_id':'123456789abc','local_path':str(path),'title':'检索参考'})
print('{}')
''', image=str(self.art))
        self.publish_workspace()
        self.verify_bytes(self.card('research_img:123456789abc'), self.art.read_bytes())

    def test_current_run_frame_cannot_resolve_another_scratch_frame(self):
        self.media_fixture.execute('''
from core.orchestrator import run_dir_of
import shutil
path=run_dir_of('_scratch') / 'style_frames' / 'unselected.png'
path.parent.mkdir(parents=True, exist_ok=True)
shutil.copyfile(args['image'],path)
print('{}')
''', image=str(self.art))
        self.publish_workspace()
        from shared.errors import OperationError
        with self.assertRaises(OperationError):
            self.card('frame:unselected', run_id=self.run)
        self.verify_bytes(self.card('scratch_frame:unselected'), self.art.read_bytes())

    def test_style_cannot_escape_the_selected_shared_package(self):
        (self.templates / 'shared_assets/styles.json').write_text(json.dumps({'styles': [
            {'style_id':'style_test','name':'越界样例','preview_local':str(self.art)}]}))
        from shared.errors import OperationError
        with self.assertRaises(OperationError): self.card('style:style_test')

    def test_upload_reference_survives_metadata_only_worker_restore(self):
        result = self.media_fixture.execute('''
from core.uploads import register_upload_file
print(json.dumps(register_upload_file(args['image'], conversation_id=args['cid'])))
''', image=str(self.art), cid=self.cid)
        self.publish_workspace()
        self.verify_bytes(self.card('upload:' + result['upload_id']), self.art.read_bytes())


if __name__ == '__main__': unittest.main(verbosity=2)

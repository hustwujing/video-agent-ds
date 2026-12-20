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
from shared import db, library_paths, telemetry
from shared.errors import OperationError
from scripts.real_machine_hooks import DirectToolEvidence


class PreviewTools(lab.RealMySQL):
    tool = fixture.PostAudioTools.tool

    def setUp(self):
        self.prepare_preview()
        if self._testMethodName != 'test_inventory_keeps_frozen_previews_after_card_archival':
            self.trace = self.enterContext(DirectToolEvidence(
                self._testMethodName, {'conversation_id':self.cid, 'turn_id':self.tid}))
            self.cards = []
            self.transfers = []

    def prepare_preview(self):
        """Shared scene only. Each caller owns one evidence collector."""
        fixture.PostAudioTools.setUp(self)
        self.templates = self.folder / 'templates'
        from check_catalog_selection import CatalogSelection
        CatalogSelection.material(self,(self.cid,self.uid,self.tid,self.lease),'char_test')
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
            'base_visual_style':'写实','default_aspect_ratio':'16:9',
            'world_spec':{'default_scene_env':'测试舞台','scene_leak_guards':[]},
            'cast_policy':{'supported_cast_modes':['multi'],'default_cast_mode':'multi',
                           'required_slots_by_cast_mode':{'multi':[]},'supports_dynamic_npc_slots':False},
            'slots':[{'slot_id':'scene','layer_kind':'environment','supported_modes':['keep_original'],
                      'default_mode':'keep_original'}],'variants':{},'files':{'cover':'cover.png','preview':'demo.mp4'},
            'reference_assets': {'preview_demo': {'demo_video_path':'demo.mp4', 'cover_path':'cover.png',
                                                 'duration_sec':1.5}}}))
        self.style_art = self.templates / 'shared_assets/style.png'; self.style_art.write_bytes(png(42))
        (self.templates / 'shared_assets/styles.json').write_text(json.dumps({'styles': [
            {'style_id':'style_test','name':'测试画风','prompt_desc':'平涂', 'preview_local':'style.png'},
            {'style_id':'style_no_preview','name':'文字画风','prompt_desc':'没有预览'}]}))

    def ask(self, invoke):
        def summarize(card):
            if '__mcp_error__' in card:
                self.assertEqual(card['__mcp_error__']['code'],'invalid_input')
                return dict(result_category='rejected',result_count=0)
            self.assertEqual(card['status'],'pending')
            self.assertEqual(len(card['options']),1)
            self.cards.append((card['id'],card['revision']))
            return dict(result_category='preview_card',result_count=len(card['options']),
                        resource_count=len(card['options'][0]['media']),result_revision=card['revision'])

        def classify(error):
            if isinstance(error, OperationError):
                failure = error.failure
                return dict(error_code=failure.code,error_phase=failure.phase,
                            reason=failure.code,side_effect_state=failure.side_effect_state)
            if isinstance(error, ValueError) and '没有可展示' in str(error):
                return dict(error_code='preview_missing',error_phase='media_resolution',
                            reason='style_has_no_preview',side_effect_state='none')
            return {}

        return self.trace.call('ask_user',invoke,summarize,failure=classify,injection_point=self._testMethodName)

    def dispatched(self, invoke):
        result = self.ask(invoke)
        call = self.trace.calls[-1]
        rows = [row for row in self.trace.collector.observations
                if row['identities'].get('call_id')==call['id'] and row['event'].startswith('mcp.')]
        self.assertEqual([row['event'] for row in rows],['mcp.start','mcp.end'])
        self.assertEqual({row['operation'] for row in rows},{'ask_user'})
        error = result.get('__mcp_error__')
        self.assertEqual(rows[-1]['outcome'],'failed' if error else 'completed')
        if error:
            self.assertEqual(rows[-1]['error_code'],error['code'])
            self.assertEqual(rows[-1]['data']['result_count'],0)
        call['observation_refs'].extend(row['sha256'] for row in rows)
        return result

    def tearDown(self):
        if not hasattr(self,'trace'):
            return
        selector = self._testMethodName
        denied = selector in {'test_missing_style_preview_does_not_create_broken_card',
                              'test_style_cannot_escape_the_selected_shared_package'}
        corrected = selector in {'test_declared_option_fields_correct_bad_input_then_deliver_real_preview',
                                 'test_missing_media_token_is_correctable_without_lookup_or_card_write',
                                 'test_current_run_frame_cannot_resolve_another_scratch_frame'}
        media = 0 if denied else (2 if selector=='test_blueprint_demo_and_cover_have_real_http_bytes' else 1)

        def route():
            expected = ['ask_user'] * (1+int(corrected))
            expected += ['preview.get','preview.head','preview.range','preview.revision','preview.foreign'] * media
            self.assertEqual([row['name'] for row in self.trace.calls],expected)
            return dict(result_count=len(self.trace.calls),expected_count=len(expected))

        def unique():
            with db.tx() as cur:
                cur.execute('SELECT gate_id,turn_id,revision FROM interaction_gates WHERE conversation_id=%s LIMIT 2',
                            (self.cid,))
                gates = cur.fetchall()
                cur.execute('SELECT pk_id FROM provider_attempts WHERE conversation_id=%s LIMIT 1',(self.cid,))
                paid = cur.fetchall()
            self.assertEqual(len(gates),int(not denied))
            self.assertEqual([(g['gate_id'],g['revision']) for g in gates], self.cards)
            self.assertTrue(all(g['turn_id']==self.tid for g in gates))
            self.assertEqual(len(paid),0)
            return dict(resource_count=len(gates),submit_count=len(paid))

        def identity():
            self.assertEqual([entry[:2] for entry in self.transfers],self.cards*media)
            self.assertEqual([entry[2] for entry in self.transfers],list(range(media)))
            self.assertTrue(all(entry[3] > 0 for entry in self.transfers))
            with db.tx() as cur:
                cur.execute('SELECT conversation_id FROM turns WHERE id=%s LIMIT 1',(self.tid,))
                self.assertEqual(cur.fetchone()['conversation_id'],self.cid)
            return dict(matched_count=len(self.transfers),actual_bytes=sum(item[3] for item in self.transfers))

        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',unique)
        self.trace.assertion('original_identity_preserved',identity)

    def card(self, token, modality='image', **extra):
        return self.ask(lambda: self.create_preview_card(token, modality, **extra))

    def create_preview_card(self, token, modality='image', **extra):
        if token.startswith('research_img:'):
            from shared.research_selection import record_completion
            with db.tx() as cur:
                record_completion(cur,{'id':db.ident(),'conversation_id':self.cid,'turn_id':self.tid,
                    'kind':'image_search','payload':{'task_type':'character_art'}},{'images':[{'ref_token':token}]})
        with library_paths.bound(self.templates):
            return self.tool(db.ident()).ask_user({'gate_type':'catalog_assets' if token.startswith('char:') else 'reference_select',
                'selection_mode':'multi' if token.startswith('char:') else 'single','title':'选择参考',
                'media_modality':modality, 'options':[{'id':'a','label':'参考一','ref_token':token}], **extra})

    def publish_workspace(self):
        from shared.workspace_projection import replace
        with library_paths.bound(self.templates):
            manifest = self.store.snapshot(self.media_fixture.run_root.parent.parent, portable=True)
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET workspace=%s WHERE id=%s', (db.encode(manifest), self.cid))
            replace(cur, self.cid, manifest)

    def verify_bytes(self, card, expected, index=0, media_type='image/png'):
        self.check_preview_bytes(card, expected, index, media_type, trace=self.trace)
        self.transfers.append((card['id'],card['revision'],index,len(expected)))

    def check_preview_bytes(self, card, expected, index=0, media_type='image/png', *, trace=None):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from api.auth import owner
        from api.interactions import router
        app = FastAPI(); app.include_router(router)
        app.dependency_overrides[owner] = lambda: self.uid
        path = card['options'][0]['media'][index]['url'].removeprefix('./')
        with patch('api.studio.ObjectStore', return_value=self.store), TestClient(app) as client:
            def transfer(name, invoke):
                def summarize(reply):
                    summary = dict(result_category='preview_response',http_status=reply.status_code,
                                   actual_bytes=len(reply.content))
                    if reply.status_code in (409,404):
                        summary['failure'] = dict(error_code='preview_revision_conflict' if reply.status_code==409
                                                  else 'preview_not_found',error_phase='preview_read',
                                                  side_effect_state='none',reason='preview_request_rejected')
                    return summary
                if trace is None:
                    return invoke()
                return trace.call('preview.'+name,invoke,summarize,injection_point=self._testMethodName)

            result = transfer('get',lambda: client.get('/'+path))
            self.assertEqual(result.status_code, 200, result.text[:200] if result.status_code != 200 else '')
            self.assertEqual(result.content, expected)
            self.assertTrue(result.headers['content-type'].startswith(media_type))
            head = transfer('head',lambda: client.head('/'+path))
            self.assertEqual(head.status_code, 200)
            self.assertEqual(int(head.headers['content-length']), len(expected))
            partial = transfer('range',lambda: client.get('/'+path,headers={'Range':'bytes=0-15'}))
            self.assertEqual((partial.status_code,partial.content),(206,expected[:16]))
            stale = transfer('revision',lambda: client.get('/'+path.replace('revision=1','revision=2')))
            self.assertEqual(stale.status_code,409)
            app.dependency_overrides[owner] = lambda: db.ident()
            foreign = transfer('foreign',lambda: client.get('/'+path))
            self.assertEqual(foreign.status_code,404)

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
        spec = {'gate_type': 'catalog_assets', 'selection_mode':'multi', 'title': '选择参考', 'media_modality': 'image',
                'options': [{'id': 'choice_1', 'title': '参考一', 'ref_token': 'char:char_test'}]}
        with library_paths.bound(self.templates), patch('mcp.obs.event',wraps=telemetry.event) as logged:
            error = self.dispatched(lambda: call_tool(tool, {'name': 'ask_user', 'arguments': spec}))['__mcp_error__']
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
            card = self.dispatched(lambda: call_tool(tool, {'name': 'ask_user', 'arguments': spec}))
        self.verify_bytes(card, self.art.read_bytes())
        with db.tx() as cur:
            cur.execute('SELECT pk_id FROM provider_attempts WHERE conversation_id=%s LIMIT 1', (self.cid,))
            self.assertIsNone(cur.fetchone())

    def test_missing_media_token_is_correctable_without_lookup_or_card_write(self):
        from mcp import call_tool
        tool = self.tool('missing-media-token')
        spec = {'gate_type': 'catalog_assets', 'selection_mode':'multi', 'title': '选择参考', 'media_modality': 'image',
                'options': [{'id': 'choice_1', 'label': '参考一'}]}
        before = fixture.PostAudioTools.workspace(self)
        # A real dispatcher rejects before any CLI invocation or SQL card write.
        with library_paths.bound(self.templates):
            failure = self.dispatched(lambda: call_tool(tool, {'name': 'ask_user', 'arguments': spec}))['__mcp_error__']
            self.assertEqual(failure['code'], 'invalid_input')
            self.assertEqual(failure['side_effect_state'], 'none')
            self.assertIn('options[0].ref_token', failure['message'])
            self.assertEqual(fixture.PostAudioTools.workspace(self), before)
            with db.tx() as cur:
                cur.execute('SELECT id FROM interaction_gates WHERE conversation_id=%s LIMIT 1', (self.cid,))
                self.assertIsNone(cur.fetchone())
            spec['options'][0]['ref_token'] = 'char:char_test'
            card = self.dispatched(lambda: call_tool(tool, {'name': 'ask_user', 'arguments': spec}))
        self.verify_bytes(card, self.art.read_bytes())

    def test_inventory_keeps_frozen_previews_after_card_archival(self):
        import hashlib
        import wave
        from scripts.real_machine_hooks import DirectToolEvidence
        from scripts.storage_inventory import referenced
        from shared.objects import ObjectStore
        # Extend the existing image-retention case with a real owned WAV for V6.
        voice = self.art.parent / 'retained-voice.wav'
        with wave.open(str(voice), 'wb') as audio:
            audio.setnchannels(1); audio.setsampwidth(2); audio.setframerate(8000)
            audio.writeframes(b'\x01\x00' * 8000)
        manifest = self.art.parent / 'manifest.json'
        content = json.loads(manifest.read_text())
        content['preloaded_audio'] = [{'audio_id':'retained-voice', 'path':voice.name}]
        manifest.write_text(json.dumps(content))
        with DirectToolEvidence(self._testMethodName, {'conversation_id':self.cid, 'turn_id':self.tid}) as evidence:
            def summary(card):
                self.assertEqual(card['status'], 'pending')
                self.assertEqual([item['kind'] for item in card['options'][0]['media']], ['image','audio'])
                return {'result_category':'interaction_card', 'result_count':len(card['options']),
                        'result_revision':card['revision']}
            spec = {'gate_type':'catalog_assets', 'title':'选择角色',
                    'options':[{'id':'a', 'label':'角色', 'ref_token':'char:char_test'}]}
            with library_paths.bound(self.templates):
                card = evidence.call('ask_user', lambda: self.tool(db.ident()).ask_user(spec), summary)
            self.assertEqual((card['media_modality'], card['selection_mode']), ('image', 'multi'))
            self.assertTrue({'media_modality','selection_mode'}.isdisjoint(spec))
            with db.tx() as cur:
                cur.execute('SELECT content,conversation_id,turn_id,gate_id,revision FROM interaction_gates WHERE gate_id=%s', (card['id'],))
                row = cur.fetchone()
                refs = [item['object_ref'] for item in db.decode(row['content'])['options'][0]['media']]
                ref = refs[0]
            identity = ('default', ObjectStore.key(ref))
            retained = referenced()
            self.assertIn(identity, retained)
            self.assertIn(('default',ObjectStore.key(refs[1])), retained)
            with db.tx() as cur:
                cur.execute('UPDATE interaction_gates SET is_deleted=1 WHERE gate_id=%s', (card['id'],))
            retained = referenced()
            self.assertIn(identity, retained)
            self.assertIn(('default',ObjectStore.key(refs[1])), retained)

            def dedicated_tool():
                self.assertEqual([call['name'] for call in evidence.calls], ['ask_user'])
                self.assertEqual(len(card['options']), 1)
                return {'result_count':len(card['options']), 'resource_count':len(evidence.calls)}
            evidence.assertion('dedicated_tools_first', dedicated_tool)

            def no_duplicate():
                with db.tx() as cur:
                    # Include the archived row: active-only counts would hide duplicates.
                    cur.execute('SELECT gate_id FROM interaction_gates WHERE conversation_id=%s LIMIT 2', (self.cid,))
                    gates = cur.fetchall()
                    cur.execute('SELECT pk_id FROM provider_attempts WHERE conversation_id=%s LIMIT 1', (self.cid,))
                    providers = cur.fetchall()
                self.assertEqual([gate['gate_id'] for gate in gates], [card['id']])
                self.assertEqual(len(providers), 0)
                return {'resource_count':len(gates), 'submit_count':len(providers)}
            evidence.assertion('no_duplicate_side_effects', no_duplicate)

            def original_identity():
                self.assertEqual((row['conversation_id'],row['turn_id'],row['gate_id'],row['revision']),
                                 (self.cid,self.tid,card['id'],card['revision']))
                original = self.art.read_bytes()
                self.assertEqual(ref['sha256'], hashlib.sha256(original).hexdigest())
                self.assertEqual((self.store.local / ObjectStore.key(ref)).read_bytes(), original)
                dry_voice = voice.read_bytes()
                self.assertEqual(refs[1]['sha256'], hashlib.sha256(dry_voice).hexdigest())
                self.assertEqual((self.store.local / ObjectStore.key(refs[1])).read_bytes(), dry_voice)
                return {'matched_count':len(refs), 'result_revision':row['revision'], 'actual_bytes':len(original)+len(dry_voice)}
            evidence.assertion('original_identity_preserved', original_identity)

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

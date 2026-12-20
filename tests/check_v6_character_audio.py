"""Owned MySQL, actual resolver/upload child and authenticated HTTP voice bytes."""
import json
import unittest
import wave
from unittest.mock import patch
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi.responses import JSONResponse
from fastapi import HTTPException
import check_real_machine_expansion as lab
import check_v4_preview_tools as preview
from shared import accounts, db, interaction_media


class CharacterAudio(lab.RealMySQL):
    tool = preview.PreviewTools.tool
    card = preview.PreviewTools.create_preview_card

    def setUp(self):
        preview.PreviewTools.prepare_preview(self)
        self.voice = self.art.parent / 'voice.wav'
        with wave.open(str(self.voice), 'wb') as f:
            f.setnchannels(1); f.setsampwidth(2); f.setframerate(8000)
            f.writeframes(b'\x01\x00' * 8000)
        manifest = self.art.parent / 'manifest.json'
        content = json.loads(manifest.read_text())
        content['preloaded_audio'] = [{'audio_id':'voice', 'path':'voice.wav', 'text':'自有测试音频'}]
        manifest.write_text(json.dumps(content))

    def test_real_authorization_frozen_audio_and_revision_refresh(self):
        from api.auth import COOKIE
        from api.interactions import router
        original = self.voice.read_bytes()
        card = self.card('char:char_test', allow_refresh=True)
        self.assertEqual([x['kind'] for x in card['options'][0]['media']], ['image', 'audio'])
        self.assertNotIn('object_ref', json.dumps(card)); self.assertNotIn('sha256', json.dumps(card))
        path = '/' + card['options'][0]['media'][1]['url'].removeprefix('./')
        self.voice.write_bytes(b'changed original')
        app = FastAPI(); app.include_router(router)
        @app.exception_handler(HTTPException)
        async def error_handler(request, error):
            return JSONResponse({'error':str(error.detail)}, status_code=error.status_code, headers=error.headers)
        token = db.ident(); foreign = db.ident()
        uid2, _, _, _ = self.conversation()
        with db.tx() as cur:
            accounts.create_session(cur, self.uid, token)
            accounts.create_session(cur, uid2, foreign)
        with patch('api.studio.ObjectStore', return_value=self.store), TestClient(app) as client:
            self.assertEqual(client.get(path).status_code, 401)
            client.cookies.set(COOKIE, foreign)
            self.assertEqual(client.get(path).status_code, 404)
            client.cookies.set(COOKIE, token)
            response = client.get(path)
            self.assertEqual(response.status_code, 200, response.text[:100])
            self.assertEqual(response.content, original)
            self.assertIn('audio/', response.headers['content-type'])
            self.assertEqual(client.head(path).headers['content-length'], str(len(original)))
            self.assertEqual(client.get(path, headers={'Range':'bytes=0-15'}).content, original[:16])
            self.assertEqual(client.get(path.replace('/a/1?', '/missing/1?')).status_code, 404)
            self.assertEqual(client.get(path.replace('revision=1', 'revision=2')).status_code, 409)
            response = client.post(f'/api/conversations/{self.cid}/interactions/{card["id"]}/responses',
                json={'request_id':db.ident(), 'revision':1, 'action':'refresh'})
            self.assertEqual(response.status_code, 202, response.text)
            self.assertEqual(client.get(path).status_code, 409)
            cards = client.get(f'/api/conversations/{self.cid}/interactions').json()
            refreshed = next(c for c in cards['items'] if c['id'] == card['id'])
            self.assertEqual(refreshed['revision'], 2)
            newpath = '/' + refreshed['options'][0]['media'][1]['url'].removeprefix('./')
            self.assertEqual(client.get(newpath).content, original)
            with db.tx() as cur:
                cur.execute('UPDATE login_sessions SET expires=NOW(6)-INTERVAL 1 SECOND WHERE token_hash=%s',
                            (accounts.token_hash(token),))
            self.assertEqual(client.get(newpath).status_code, 401)

    def test_non_character_audio_rejected_before_upload(self):
        spec = {'media_modality':'image','options':[{'id':'a','ref_token':'style:style_test'}]}
        with patch('shared.interaction_media._put', side_effect=AssertionError('upload before validation')):
            with self.assertRaisesRegex(ValueError, '只有角色'):
                interaction_media.freeze({'a':{'image':'invalid','audio':'invalid'}},spec,{},self.store)

    def test_combined_image_and_voice_budget_is_bounded(self):
        with self.voice.open('wb') as stream:
            stream.truncate(interaction_media.MAX_PREVIEW_BYTES)
        with self.assertRaisesRegex(ValueError,'过大'):
            self.card('char:char_test')
        with db.tx() as cur:
            cur.execute('SELECT id FROM interaction_gates WHERE conversation_id=%s LIMIT 1',(self.cid,))
            self.assertIsNone(cur.fetchone())

    def test_voice_cannot_escape_bound_package(self):
        (self.templates / 'private.wav').write_bytes(self.voice.read_bytes())
        manifest = self.art.parent / 'manifest.json'
        content=json.loads(manifest.read_text()); content['preloaded_audio'][0]['path']='../../private.wav'
        manifest.write_text(json.dumps(content))
        # Missing/out-of-package declared file is never emitted as an audio URL.
        from shared.errors import OperationError
        try:
            card = self.card('char:char_test')
        except OperationError:
            return
        self.assertEqual([x['kind'] for x in card['options'][0]['media']], ['image'])


if __name__ == '__main__': unittest.main()

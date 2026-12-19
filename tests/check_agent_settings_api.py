"""Real isolated SQL/auth/HTTP routes and local transfer children; no cloud claim."""
import os
from pathlib import Path
import tempfile
from threading import BoundedSemaphore
import unittest
from todos_settings_evidence import settings_case
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException

from api import agent_settings as routes
from api.auth import COOKIE
from shared import accounts, agent_profile_storage as storage, db, objects
from shared.admission import Overloaded
from shared.errors import Failure
import check_agent_settings as fixtures


class AgentSettingsAPI(unittest.TestCase):
    close_database = fixtures.AgentSettings.close_database

    def setUp(self):
        fixtures.AgentSettings.setUp(self)
        base = Path(__file__).resolve().parents[1] / '.data'
        base.mkdir(exist_ok=True)
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix='agent-settings-http-', dir=base))
        self.folder = Path(directory)
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_DATA': directory,
            'XIAOBAI_S3_BUCKET': '', 'XIAOBAI_BOS_BUCKET': '',
            'XIAOBAI_AGENT_PROFILE_TRANSFER_SECONDS': '3'}))
        self.enterContext(patch.object(storage, 'DATA', self.folder))
        self.enterContext(patch.object(objects, 'DATA', self.folder))
        self.enterContext(patch.object(storage, '_slots', BoundedSemaphore(1)))
        self.token, self.other_token = db.ident(), db.ident()
        with db.tx() as cur:
            cur.executemany('INSERT INTO login_sessions(token_hash,owner_id,expires) '
                'VALUES(%s,%s,NOW(6)+INTERVAL 1 HOUR)',
                [(accounts.token_hash(token), uid) for token, uid in
                 ((self.token, self.owner), (self.other_token, self.other))])
        app = FastAPI()
        app.include_router(routes.router)
        @app.exception_handler(HTTPException)
        async def failure(request, error):
            detail = error.detail.public() if isinstance(error.detail, Failure) else error.detail
            return JSONResponse({'detail': detail}, status_code=error.status_code, headers=error.headers)
        @app.exception_handler(Overloaded)
        async def overloaded(request, error):
            return JSONResponse({'detail': error.message}, status_code=error.status, headers={'Retry-After': '5'})
        self.client = self.enterContext(TestClient(app))

    def request(self, method, path, *, token=None, **kwargs):
        token = self.token if token is None else token
        return self.client.request(method, path,
            headers={'Cookie': COOKIE + '=' + token} if token else {}, **kwargs)

    def create(self, **kwargs):
        data = dict(role='storyboard', name='对白规则', text='准确保留用户指定的台词', request_id=db.ident())
        data.update(kwargs)
        return data, self.request('POST', '/api/agent-settings/profiles', json=data)

    @settings_case(1,requests='GET401 POST200 GET200 GET404 GET404 POST422 GET401')
    def test_auth_owner_validation_and_no_object_locator_exposure(self):
        self.assertEqual(self.request('GET', '/api/agent-settings/profiles', token='').status_code, 401)
        body, created = self.create()
        self.assertEqual(created.status_code, 200, created.text)
        result = created.json()
        self.assertNotIn('body_ref', result)
        self.assertNotIn('prefix', result['prompt'])
        url = f"/api/agent-settings/profiles/{result['profile_id']}/versions/1?role=storyboard"
        loaded = self.request('GET', url)
        self.assertEqual(loaded.status_code, 200, loaded.text)
        self.assertEqual(loaded.json()['text'], body['text'])
        self.assertEqual(self.request('GET', url, token=self.other_token).status_code, 404)
        self.assertEqual(self.request('GET', f'/api/conversations/{self.other_cid}/agent-settings/storyboard').status_code, 404)
        self.assertEqual(self.request('POST', '/api/agent-settings/profiles',
            json=dict(body, body_ref={'storage': 'bos', 'prefix': 'foreign'})).status_code, 422)
        with db.tx() as cur:
            cur.execute('UPDATE login_sessions SET expires=NOW(6)-INTERVAL 1 SECOND WHERE token_hash=%s',
                (accounts.token_hash(self.token),))
        self.assertEqual(self.request('GET', '/api/agent-settings/profiles').status_code, 401)

    @settings_case(1,1,requests='GET200 GET401 GET200 GET422 PUT405 PUT200 PUT200 PUT200 PUT422 PUT404 PUT422 PUT422 PUT422 PUT200 PUT422 GET200')
    def test_builtin_selection_is_exact_owner_scoped_and_read_only(self):
        url = f'/api/conversations/{self.cid}/agent-settings/script_writer'
        listed = self.request('GET', url).json()
        items = listed.get('builtin_profiles', [])
        self.assertEqual({item['reference']['builtin'] for item in items},
                         {'default', 'anime_comedy', 'suspense_short_drama', 'narrative_explainer'})
        chosen = next(item for item in items if item['reference']['builtin'] == 'anime_comedy')
        ref = chosen['reference']
        preview = '/api/agent-settings/builtins/script_writer/anime_comedy?sha256=' + ref['sha256']
        self.assertEqual(self.request('GET', preview, token='').status_code, 401)
        read = self.request('GET', preview)
        self.assertEqual(read.status_code, 200, read.text)
        import hashlib
        self.assertEqual(hashlib.sha256(read.json()['text'].encode()).hexdigest(), ref['sha256'])
        self.assertNotIn('prefix', read.text)
        self.assertEqual(self.request('GET', preview.replace(ref['sha256'], '0' * 64)).status_code, 422)
        self.assertEqual(self.request('PUT', preview, json={'text': 'overwrite'}).status_code, 405)
        body = dict(expected_revision=0, model=None, profile=ref, request_id=db.ident())
        with patch.object(storage, 'transfer', side_effect=AssertionError('Builtin must not upload')):
            accepted = self.request('PUT', url, json=body)
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(accepted.json()['profile'], ref)
            self.assertIsNone(accepted.json().get('prompt_ref'))
            self.assertEqual(self.request('PUT', url, json=body).json(), accepted.json())
            with patch.object(routes.policy.agent_builtin_profiles, '_PROFILES', {}):
                self.assertEqual(self.request('PUT', url, json=body).json(), accepted.json())
                self.assertEqual(self.request('PUT', url,
                    json=dict(body, request_id=db.ident(), expected_revision=1)).status_code, 422)
            self.assertEqual(self.request('PUT', url, token=self.other_token, json=body).status_code, 404)
            stale = dict(body, request_id=db.ident(), expected_revision=1, profile={**ref, 'sha256':'0'*64})
            self.assertEqual(self.request('PUT', url, json=stale).status_code, 422)
            self.assertEqual(self.request('PUT', url.replace('script_writer','storyboard'),
                json=dict(body, request_id=db.ident())).status_code, 422)
            mixed = {**ref, 'profile_id': 'a'*32, 'version': 1}
            self.assertEqual(self.request('PUT', url, json=dict(body, profile=mixed)).status_code, 422)
            with patch.dict(os.environ, {'XIAOBAI_USER_PROMPT_PROFILES_ENABLED':'0'}):
                self.assertEqual(self.request('PUT', url, json=body).json(), accepted.json())
                self.assertEqual(self.request('PUT', url,
                    json=dict(body, request_id=db.ident(), expected_revision=1)).status_code, 422)
        self.assertEqual(self.request('GET', url).json()['selection']['profile'], ref)
        with db.tx() as cur:
            cur.execute('SELECT id FROM agent_prompt_profiles WHERE owner_id=%s LIMIT 1', (self.owner,))
            self.assertIsNone(cur.fetchone())

    @settings_case(1,requests='GET200 GET200 POST200 GET200 GET200')
    def test_builtin_preview_can_be_saved_as_personal_without_modifying_builtin(self):
        url = f'/api/conversations/{self.cid}/agent-settings/script_writer'
        items = self.request('GET', url).json().get('builtin_profiles', [])
        self.assertTrue(items, 'Missing source builtin entry point')
        ref = items[0]['reference']
        preview = '/api/agent-settings/builtins/script_writer/' + ref['builtin'] + '?sha256=' + ref['sha256']
        original = self.request('GET', preview).json()['text']
        body, created = self.create(role='script_writer', name='内置的个人副本', text=original+'\n保留人物动机。')
        self.assertEqual(created.status_code, 200, created.text)
        self.assertEqual(self.request('GET', preview).json()['text'], original)
        personal = created.json()
        loaded = self.request('GET', f"/api/agent-settings/profiles/{personal['profile_id']}/versions/1?role=script_writer")
        self.assertEqual(loaded.json()['text'], body['text'])

    @settings_case(1,requests='POST200 POST200 POST422 POST409 GET200 GET404')
    def test_duplicate_write_and_full_quota_never_transfer_again(self):
        body, response = self.create()
        self.assertEqual(response.status_code, 200)
        with patch.object(storage, 'transfer', side_effect=AssertionError('Unexpected object transfer')):
            self.assertEqual(self.request('POST', '/api/agent-settings/profiles', json=body).json(), response.json())
            with patch.dict(os.environ, {'XIAOBAI_AGENT_PROFILE_VERSION_LIMIT': '1'}):
                _, rejected = self.create(text='另一份正文')
                self.assertEqual(rejected.status_code, 422)
            changed = self.request('POST', '/api/agent-settings/profiles', json=dict(body, text='更改原请求内容'))
            self.assertEqual(changed.status_code, 409)
        original = self.request('GET', '/api/agent-settings/receipts/' + body['request_id'])
        self.assertEqual(original.json(), response.json())
        self.assertEqual(self.request('GET', '/api/agent-settings/receipts/' + body['request_id'],
                                     token=self.other_token).status_code, 404)

    @settings_case(1,requests='POST503 POST200 GET503')
    def test_transfer_budget_returns_retry_and_releases_after_failure(self):
        self.assertTrue(storage._slots.acquire(blocking=False))
        try:
            _, blocked = self.create()
            self.assertEqual(blocked.status_code, 503)
            self.assertEqual(blocked.headers['Retry-After'], '5')
        finally:
            storage._slots.release()
        body, created = self.create()
        self.assertEqual(created.status_code, 200)
        result = created.json()
        with db.tx() as cur:
            original = routes.settings.read_profile(cur, self.owner, 'storyboard',
                {'profile_id': result['profile_id'], 'version': 1})
        # Corrupt only this test's content-addressed local object.
        from shared.objects import ObjectStore
        store = ObjectStore.attachments()
        (store.local / store.key(original['body_ref'])).write_bytes(b'x' * original['body_ref']['size'])
        url = f"/api/agent-settings/profiles/{result['profile_id']}/versions/1?role=storyboard"
        failed = self.request('GET', url)
        self.assertEqual(failed.status_code, 503)
        self.assertNotIn(str(self.folder), failed.text)
        self.assertNotIn(original['body_ref']['sha256'], failed.text)
        self.assertTrue(storage._slots.acquire(blocking=False))
        storage._slots.release()

    @settings_case(2,1,requests='PUT403 PUT200 GET200 PUT200 PUT409 PUT200 PUT200 PUT422')
    def test_admin_policy_cas_global_prompt_and_frozen_selection(self):
        data = dict(default_model='hy4-pro', allowed_models=['hy4-flash', 'hy4-pro'],
            profile_name='全局规则', text='禁止擅改对白', expected_revision=0, request_id=db.ident())
        url = '/api/agent-settings/policies/storyboard'
        self.assertEqual(self.request('PUT', url, json=data).status_code, 403)
        with patch.dict(os.environ, {'XIAOBAI_MODEL_SETTINGS_ADMIN_IDS': self.owner}):
            accepted = self.request('PUT', url, json=data)
            self.assertEqual(accepted.status_code, 200, accepted.text)
            self.assertEqual(self.request('GET', url + '/prompt').json()['text'], data['text'])
            with patch.object(storage, 'transfer', side_effect=AssertionError('Duplicate upload')):
                self.assertEqual(self.request('PUT', url, json=data).json(), accepted.json())
                self.assertEqual(self.request('PUT', url, json=dict(data, request_id=db.ident())).status_code, 409)
        selection = dict(expected_revision=0, model='hy4-flash', request_id=db.ident())
        url = f'/api/conversations/{self.cid}/agent-settings/storyboard'
        frozen = self.request('PUT', url, json=selection)
        self.assertEqual(frozen.status_code, 200, frozen.text)
        self.assertEqual(frozen.json()['policy_revision'], 1)
        self.assertEqual(frozen.json()['model'], 'hy4-flash')
        with patch.dict(os.environ, {'XIAOBAI_CONVERSATION_MODEL_OVERRIDES_ENABLED': '0'}):
            self.assertEqual(self.request('PUT', url, json=selection).json(), frozen.json())
            self.assertEqual(self.request('PUT', url,
                json=dict(selection, expected_revision=1, request_id=db.ident())).status_code, 422)


if __name__ == '__main__':
    unittest.main()

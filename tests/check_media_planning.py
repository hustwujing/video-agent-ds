"""Disposable MySQL plus real API and director dispatcher. No provider, payment or real user."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from scripts.real_machine_hooks import DirectToolEvidence
import check_provider_deletion as fixtures
from api.auth import COOKIE
from api.main import app
from shared import accounts, db, media_planning
from shared.errors import Cancelled

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'dsh-worker'))
import mcp
import tools


class PlanningEndpoints(unittest.TestCase):
    close_database = fixtures.ProviderDeletion.close_database
    fixture = fixtures.ProviderDeletion.fixture

    def setUp(self):
        fixtures.ProviderDeletion.setUp(self)
        self.enterContext(patch.dict(os.environ, {'XIAOBAI_VIDEO_MODEL': 'sed2',
            'XIAOBAI_VIDEO_ALLOWED_MODELS': 'sed2,paiwo-v7', 'XIAOBAI_CONVERSATION_MODEL_OVERRIDES_ENABLED': '1'}))
        self.enterContext(patch('shared.live_state.cache_session'))
        job, _ = self.fixture()
        token = db.ident()
        self.cid, self.uid, self.tid = job['conversation_id'], job['owner_id'], job['turn_id']
        with db.tx() as cur:
            cur.execute('UPDATE conversations SET director_turn_id=%s,lease=%s,lease_until=NOW(6)+INTERVAL 1 HOUR '
                        'WHERE id=%s', (self.tid, job['lease'], self.cid))
            cur.execute("UPDATE turns SET status='running' WHERE id=%s", (self.tid,))
            cur.execute('INSERT INTO login_sessions(token_hash,owner_id,expires) VALUES(%s,%s,NOW(6)+INTERVAL 1 HOUR)',
                        (accounts.token_hash(token), self.uid))
            cur.execute('INSERT INTO conversation_agent_settings(conversation_id,owner_id,role,revision,model) '
                        "VALUES(%s,%s,'video',7,'paiwo-v7')", (self.cid, self.uid))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.headers = {'cookie': COOKIE + '=' + token}
        self.path = f'/api/conversations/{self.cid}/media-models/'
        self.host = tools.Tools(dict(id=self.cid, lease=job['lease']), dict(id=self.tid, source='user'),
                                ROOT, store=object())

    def test_two_transports_agree_and_leave_no_jobs(self):
        trace = self.enterContext(DirectToolEvidence(
            self._testMethodName, dict(conversation_id=self.cid, turn_id=self.tid)))
        with patch.object(mcp.obs, 'event', wraps=mcp.obs.event) as log:
            for name, fields in media_planning.FIELDS.items():
                self.assertIn(name, mcp.READ_ONLY)
                self.assertIn(name, tools.BY_NAME)
                args = dict(role='video')
                if 'requirements' in fields:
                    args['requirements'] = dict(resolution='720p', duration_sec=5)
                if 'budget' in fields:
                    args.update(budget='300', preference='economy')
                packet = trace.call(name, lambda: mcp.call_tool(
                    self.host, dict(name=name, arguments=args), request_id='query'),
                    lambda data: dict(result_category='mcp_response', response_bytes=len(data)))
                call = trace.calls[-1]
                rows = [row for row in trace.collector.observations
                        if row['identities'].get('call_id') == call['id'] and row['event'].startswith('mcp.')]
                self.assertEqual([row['event'] for row in rows], ['mcp.start', 'mcp.end'])
                self.assertEqual({row['operation'] for row in rows}, {name})
                self.assertEqual(rows[-1]['outcome'], 'completed')
                call['observation_refs'].extend(row['sha256'] for row in rows)
                result = json.loads(packet)['result']
                self.assertFalse(result['isError'], str(result)[:250])
                value = json.loads(result['content'][0]['text'])
                args.update(args.pop('requirements', {}))
                response = self.client.get(self.path + name[6:], params=args, headers=self.headers)
                self.assertEqual(response.status_code, 200, response.text[:250])
                self.assertIn('no-store', response.headers.get('Cache-Control', ''))
                self.assertEqual(response.json(), value)
                self.assertEqual(value['current_model'], 'paiwo-v7')
                self.assertEqual(value['selection_revision'], 7)
                self.assertTrue(value['preview_only'])
                if name == 'media_estimate_cost':
                    self.assertEqual(value['estimate']['estimated_credits'], '300.0000')

            def dispatch():
                calls = [c.kwargs.get('operation') for c in log.call_args_list if c.args[0] == 'mcp.start']
                self.assertEqual(calls, list(media_planning.FIELDS))
                return dict(matched_count=len(calls))

            trace.assertion('dedicated_tools_first', dispatch)

        def unchanged():
            with db.tx() as cur:
                for table in ('media_jobs', 'provider_attempts', 'conversation_agent_settings'):
                    cur.execute(f'SELECT COUNT(*) AS n FROM {table} WHERE conversation_id=%s', (self.cid,))
                    self.assertEqual(cur.fetchone()['n'], 1)
            return dict(resource_count=3)

        def selection():
            with db.tx() as cur:
                cur.execute("SELECT revision,model FROM conversation_agent_settings WHERE conversation_id=%s "
                            "AND role='video' AND owner_id=%s AND is_deleted=0", (self.cid, self.uid))
                row = cur.fetchone()
                self.assertEqual(row, dict(revision=7, model='paiwo-v7'))
            return dict(result_revision=row['revision'])

        trace.assertion('no_duplicate_side_effects', unchanged)
        trace.assertion('original_identity_preserved', selection)
        with db.tx() as cur:
            cur.execute("EXPLAIN SELECT revision,model,profile FROM conversation_agent_settings WHERE conversation_id=%s "
                        "AND role='video' AND owner_id=%s AND is_deleted=0", (self.cid, self.uid))
            self.assertEqual(cur.fetchone()['key'], 'uk_conversation_agent_role')

    def test_ownership_bounds_and_fencing(self):
        path = self.path + 'list_models?role=video'
        other, _ = self.fixture()
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(self.client.get(path.replace(self.cid, other['conversation_id']),
                                         headers=self.headers).status_code, 404)
        for tail in ('list_models?role=video&role=image', 'get_capabilities?role=video&model=unlisted',
                     'validate?role=video&enable_audio=0', 'validate?role=image&prompt=private',
                     'validate?role=image&mode=' + 'x' * 2048):
            response = self.client.get(self.path + tail, headers=self.headers)
            self.assertEqual(response.status_code, 422)
            self.assertNotIn('private', response.text)
        with patch.object(self.host, 'lease', db.ident()), self.assertRaises(db.LeaseLost):
            self.host.call('media_list_models', dict(role='image'))
        with db.tx() as cur:
            cur.execute('UPDATE turns SET cancel_requested=NOW(6) WHERE id=%s', (self.tid,))
        with self.assertRaises(Cancelled):
            self.host.call('media_list_models', dict(role='image'))


if __name__ == '__main__':
    unittest.main()

"""Owned SQL and real session API, director and Worker. Synthetic offers and local provider replies."""
import json
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

import check_direct_director as fixtures
from v6_research_hooks import OwnedRedis
from api.auth import COOKIE
from scripts.real_machine_hooks import DirectToolEvidence
from shared import accounts, agent_settings, db, direct_channel, generation_settings, telemetry
from shared.errors import OperationError
from test_direct_media_adapters import fake, URL
from test_direct_offers import multi_provider
from test_direct_outputs import generated, response


class ProviderSelection(OwnedRedis, unittest.TestCase):
    for method in ('setUp', 'close_database', 'claim', 'resources', 'step', 'inspect', 'finish',
                   'arrange', 'publish', 'tools', 'approve', 'enqueue', 'delivered', 'not_enqueued'):
        locals()[method] = getattr(fixtures.Director, method)

    def prepare(self):
        self.enterContext(patch.dict(os.environ, XIAOBAI_CONVERSATION_MODEL_OVERRIDES_ENABLED='1'))
        self.arrange('video')
        self.sale = multi_provider()
        self.routes = {a.route.ref: a.route for a in self.sale.access}
        self.enterContext(patch.object(direct_channel, 'current', side_effect=lambda: self.sale))
        token = db.ident()
        with db.tx() as cur:
            cur.execute('INSERT INTO login_sessions(token_hash,owner_id,expires) VALUES(%s,%s,NOW(6)+INTERVAL 1 HOUR)',
                        (accounts.token_hash(token), self.uid))
        self.client = TestClient(fixtures.main.app, headers={'cookie': COOKIE + '=' + token})
        self.addCleanup(self.client.close)
        self.path = f'/api/conversations/{self.cid}/agent-settings/video'

    def save(self, body, status=200):
        result = self.client.put(self.path, json=body)
        self.assertEqual(result.status_code, status)
        return result.json()

    def rejected(self, body, status, code, phase='agent_settings'):
        with telemetry.bind(error_code=code, error_phase=phase, injection_point=code, reason='controlled_setting_rejection'):
            error = self.save(body, status)['error']
        self.assertEqual((error['code'], error['phase']), (code, phase))

    def estimate(self):
        return self.tools().call('media_estimate_cost', dict(role='video', requirements=dict(
            mode='text_to_video', duration_sec=4)))

    def test_same_model_provider_switch_and_original_recovery(self):
        self.prepare()
        with DirectToolEvidence(self._testMethodName, {'conversation_id':self.cid}) as trace:
            self.exercise(trace)

    def exercise(self, trace):
        policy = self.client.get(self.path).json()['policy']
        self.assertEqual(policy['providers'], {'sed2':'ark'})
        self.assertEqual(set(policy['provider_options']['sed2']), {'ark','test-secondary'})
        self.assertEqual(self.estimate()['estimate']['per_item_credits'], '4.0000')
        self.approve()
        original = self.generate.copy()
        body = dict(model='sed2', provider='test-secondary', expected_revision=0, request_id=db.ident())
        first = trace.call('agent_settings.save_selection', lambda: self.save(body),
                           lambda row: dict(result_category='setting', result_count=row['selection_revision']))
        self.assertEqual(first['provider'], body['provider'])
        self.assertEqual(self.save(body), first)
        self.rejected(dict(body, provider='ark'), 409, 'agent_settings_request_conflict')
        self.rejected(dict(body, request_id=db.ident()), 409, 'agent_settings_revision_conflict')
        self.rejected(dict(body, request_id=db.ident(), expected_revision=1, provider='unknown'), 422, 'generation_route_unavailable', 'authorization')
        self.rejected(dict(body, request_id=db.ident(), expected_revision=1, model=None), 422, 'agent_provider_invalid')
        current = self.client.get(self.path).json()
        self.assertEqual(current['selection'], dict(revision=1, model='sed2', provider='test-secondary', profile=None))
        self.assertNotIn('ep-secondary', json.dumps(current))
        with self.assertRaises(OperationError) as error:
            self.tools().call('run_generation', original)
        self.assertEqual(error.exception.failure.code, 'generation_reconfirmation_required')
        self.not_enqueued()
        self.sale = multi_provider(alternate=False)
        self.assertEqual(self.save(body), first)
        with self.assertRaises(OperationError) as error:
            self.estimate()
        self.assertEqual(error.exception.failure.code, 'generation_model_unavailable')
        self.sale = multi_provider()

        quote = trace.call('media_estimate_cost', self.estimate,
                           lambda row: dict(result_category='estimate', result_count=row['estimate']['count']))
        self.assertEqual((quote['provider'], quote['estimate']['per_item_credits']), ('test-secondary','8.0000'))
        with db.tx() as cur:
            parent = dict(id=self.cid,owner_id=self.uid)
            self.data['generation_settings'] = generation_settings.resolve(cur, parent)
            self.assertEqual(agent_settings.writer_settings(cur, parent)['video'], dict(first, prompt_ref=None))
        self.data['plan_version'] += 1
        self.publish()
        self.approve()
        self.assertNotEqual(original['approval_id'], self.aid)
        trace.call('run_generation', lambda: self.enqueue(80_000),
                   lambda _: dict(result_category='queued', result_count=int(bool(self.jid))))
        self.transport = fake(dict(id='original'))
        trace.call('direct_dispatch.execute', self.step,
                   lambda _: dict(result_category='submitted', submit_count=self.transport.send.await_count))
        self.transport.send.assert_awaited_once()
        sent, post = self.transport.send.await_args.args
        self.assertEqual((sent.provider, json.loads(post.body)['model']), ('test-secondary','ep-secondary'))
        self.assertEqual(self.inspect(), ('running',0,20_000,80_000))

        self.sale = multi_provider(alternate=False)
        second = self.save(dict(body, request_id=db.ident(), expected_revision=1, provider='ark'))
        self.assertEqual(second['provider'], 'ark')
        self.assertNotEqual(first['settings_hash'], second['settings_hash'])
        self.assertEqual(self.tools().call('run_generation', self.generate)['job_id'], self.jid)
        self.transport = fake(dict(id='original', status='succeeded', content=dict(video_url=URL)))
        raw = generated('mp4', '864x496', frames=97)
        response(self.download, raw, 'video/mp4')
        trace.call('direct_dispatch.recover', lambda: self.delivered(80_000,raw,'video/mp4'),
                   lambda _: dict(result_category='delivered', result_count=self.transport.send.await_count))
        self.transport.send.assert_awaited_once()
        queried, get = self.transport.send.await_args.args

        def dedicated():
            self.cli.assert_not_called()
            self.assertEqual([c['name'] for c in trace.calls], [
                'agent_settings.save_selection','media_estimate_cost','run_generation',
                'direct_dispatch.execute','direct_dispatch.recover'])
            return dict(matched_count=len(trace.calls))

        def identity():
            self.assertEqual(queried, sent)
            self.assertEqual((get.method, get.path), ('GET','/contents/generations/tasks/original'))
            return dict(matched_count=self.transport.send.await_count)

        def receipts():
            self.assertEqual(post.method, 'POST')
            self.assertEqual(self.inspect(), ('completed',1,20_000,0))
            with db.tx() as cur:
                cur.execute('SELECT id FROM media_jobs WHERE conversation_id=%s LIMIT 2', (self.cid,))
                rows = list(cur.fetchall())
            self.assertEqual(rows, [dict(id=self.jid)])
            return dict(result_count=len(rows))

        trace.assertion('dedicated_tools_first', dedicated)
        trace.assertion('original_identity_preserved', identity)
        trace.assertion('no_duplicate_side_effects', receipts)


if __name__ == '__main__':
    unittest.main(verbosity=2)

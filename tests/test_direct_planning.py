"""Read-only direct planning, price scope and guarded settings. No DB or provider IO."""
from contextlib import nullcontext
import json
import os
import unittest
from unittest.mock import Mock, patch

from api.agent_settings import read_selection
from shared import agent_settings, db, direct_channel, media_catalog, media_planning, media_quote
from shared.errors import OperationError
from test_direct_offers import make_offers, offer_pair


class DirectPlanning(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {
            'XIAOBAI_VIDEO_MODEL': 'paiwo-v7', 'XIAOBAI_VIDEO_ALLOWED_MODELS': 'sed2,happywan,paiwo-v7',
            'XIAOBAI_IMAGE_MODEL': 'seedream-5.0-pro', 'XIAOBAI_IMAGE_ALLOWED_MODELS': 'seedream-5.0-pro,gpt-image-2',
            'XIAOBAI_CONVERSATION_MODEL_OVERRIDES_ENABLED': '1', 'XIAOBAI_MODEL_SETTINGS_ADMIN_IDS': ''}))
        self.enterContext(patch.object(media_quote, '_rates', side_effect=AssertionError('legacy pricing')))
        self.enterContext(patch.object(db, 'connect', side_effect=AssertionError('unexpected SQL')))
        self.uid, self.cid = 'a'*32, 'b'*32
        self.parent = {'owner_id': self.uid, 'id': self.cid}

    def read(self, offers, role='video', selected=None, allowed=None):
        defaults = {'video': ['paiwo-v7', 'sed2', 'happywan'], 'image': ['seedream-5.0-pro', 'gpt-image-2']}
        policy = dict(default_model=defaults[role][0], allowed_models=allowed or defaults[role], revision=7)
        cur = Mock()
        cur.fetchone.return_value = dict(revision=2, model=selected)
        with patch.object(direct_channel, 'current', return_value=offers), \
                patch.object(agent_settings, 'read_policy', return_value=policy):
            result = media_catalog.read(cur, self.parent, role)
        cur.execute.assert_called_once()
        return result

    def query(self, catalog, operation, **args):
        result = media_planning.query(catalog, 'media_'+operation, dict(role=catalog.role, **args))
        raw = json.dumps(result)
        for forbidden in ('updream', 'upstream_id', 'endpoint_ref', 'account_scope', 'test-sale',
                          'ep-private-example', 'evidence_id', '"case"', 'PRIVATE'):
            self.assertNotIn(forbidden, raw)
        self.assertTrue(result['preview_only'])
        return result

    def test_absent_or_disabled_offer_never_substitutes_another_model(self):
        stale = self.read(make_offers(), selected='paiwo-v7')
        listing = self.query(stale, 'list_models')
        self.assertEqual(listing['models'], ['sed2'])
        self.assertTrue(listing['selection_unavailable'])
        self.assertIsNone(listing['current_model'])
        self.assertEqual(listing['providers'], {'sed2': 'ark'})
        for op in ('recommend_models', 'get_capabilities'):
            with self.assertRaises(OperationError):
                self.query(stale, op)
        self.assertTrue(self.query(stale, 'get_capabilities', model='sed2')['requires_selection'])
        for offers in (make_offers(allowed=False), make_offers('ark-image')):
            disabled = self.read(offers)
            self.assertEqual(self.query(disabled, 'list_models')['models'], [])
            self.assertEqual(self.query(disabled, 'recommend_models')['match_count'], 0)
            with self.assertRaises(OperationError):
                self.query(disabled, 'estimate_cost', model='sed2', requirements=dict(duration_sec=4))
        limited = self.read(make_offers('ark-video', 'pixverse-v7'), allowed=['paiwo-v7'])
        self.assertEqual(self.query(limited, 'list_models')['models'], ['paiwo-v7'])
        with self.assertRaises(OperationError):
            self.query(limited, 'get_capabilities', model='sed2')

    def test_only_approved_combinations_and_no_silent_default(self):
        catalog = self.read(make_offers('ark-image', cases=['A1-T1', 'A1-E1']), 'image')
        caps = self.query(catalog, 'get_capabilities')['capabilities']
        self.assertEqual(caps['limits']['resolution']['choices'], ['2048x2048'])
        self.assertEqual(caps['status'], 'enabled')
        self.assertEqual(caps['provider'], 'ark')
        caps['samples'][0].clear()
        self.assertTrue(self.query(catalog, 'get_capabilities')['capabilities']['samples'][0])
        for spec in (dict(resolution='960x960'), dict(resolution='2K'), dict(mode='PRIVATE'),
                     dict(reference_images=True), dict(mode='edit_image', reference_images=0)):
            checked = self.query(catalog, 'estimate_cost', requirements=spec)
            self.assertFalse(checked['valid'])
            self.assertNotIn('estimate', checked)
        estimate = self.query(catalog, 'estimate_cost', requirements=dict(resolution='2048x2048'))['estimate']
        self.assertFalse(estimate['available'])
        self.assertEqual(set(estimate['required']), {'mode','reference_images'})
        self.assertEqual(self.query(catalog, 'recommend_models', budget='999')['match_count'], 0)
        result = self.query(catalog, 'estimate_cost', requirements=dict(mode='edit_image'), count=2)['estimate']
        self.assertEqual(result['source'], 'direct_offer')
        self.assertEqual(result['specification']['reference_images'], 1)
        self.assertEqual(result['estimated_credits'], '2.0000')
        self.assertEqual(result['price_version'], catalog.offer('seedream-5.0-pro').route.price_version)
        full = self.read(make_offers('ark-image'), 'image')
        bad = self.query(full, 'validate', requirements=dict(mode='edit_image', resolution='960x960'))
        self.assertFalse(bad['valid'])
        self.assertEqual(bad['issues'][0]['code'], 'unverified_combination')

    def test_economy_budget_explicit_selection_and_provider(self):
        from shared import direct_runtime, direct_offers
        query = dict(requirements=dict(mode='text_to_video', resolution='480p', enable_audio=False), preference='economy', count=2)
        full = self.read(make_offers('happywan', 'ark-video', 'pixverse-v7'))
        ambiguous = self.query(full, 'recommend_models', **query, budget='7.9999')
        self.assertEqual([m['model'] for m in ambiguous['candidates']], ['paiwo-v7'])
        self.assertEqual({m['model']: m['issue']['code'] for m in ambiguous['excluded']},
                         dict(happywan='estimate_incomplete', sed2='estimate_incomplete'))
        for model in ('sed2','happywan'):
            estimate = self.query(full, 'estimate_cost', model=model, requirements=query['requirements'])['estimate']
            self.assertFalse(estimate['available'])
            self.assertIn('duration_sec', estimate['required'])
        # Preserve the original economic ordering with one unambiguous silent sample per route.
        pairs = [offer_pair(route, cases=[case]) for route, case in
                 [('happywan','H1-T1'), ('ark-video','A2-T1'), ('pixverse-v7','PVT1')]]
        rows = {'direct-catalog.json':[x for x,_ in pairs], 'direct-offers.json':[x for _,x in pairs]}
        with patch.object(direct_runtime, '_read', side_effect=rows.__getitem__):
            offers = direct_offers.load_offers(direct_runtime.load_catalog())
        catalog = self.read(offers)
        result = self.query(catalog, 'recommend_models', **query, budget='7.9999')
        self.assertEqual(result['ranking'][0], 'estimated_credits')
        self.assertEqual([(x['model'], x['provider'], x['estimate']['estimated_credits'])
                          for x in result['candidates']],
                         [('happywan', 'dashscope', '4.0000'), ('paiwo-v7', 'pixverse', '6.0000')])
        self.assertEqual(result['excluded'][0]['issue']['code'], 'over_budget')
        fixed = self.read(offers, selected='sed2')
        self.assertEqual(self.query(fixed, 'recommend_models', **query, budget='7.9999')['match_count'], 0)
        estimate = self.query(fixed, 'estimate_cost', model='happywan', requirements=dict(mode='text_to_video', duration_sec=2))
        self.assertEqual(estimate['provider'], 'dashscope')
        self.assertEqual(estimate['estimate']['per_item_credits'], '2.0000')
        self.assertTrue(estimate['requires_selection'])
        self.assertFalse(self.query(fixed, 'validate', requirements=dict(mode='text_to_video', enable_audio=True))['valid'])
        self.assertEqual(self.query(fixed, 'validate', requirements=dict(prompt_length=4096))['unverified'],
                         ['prompt_length'])

    def test_video_reference_prices_and_input_profiles_are_limited_to_offers(self):
        for route, model, mode, kind, rate, silent in (
                ('ark-video', 'sed2', 'image_to_video', 'image', 24000, 'A2-I'),
                ('happywan', 'happywan', 'reference_to_video', 'video', 48000, 'H1-D2')):
            catalog = self.read(make_offers(route), selected=model)
            caps = self.query(catalog, 'get_capabilities')['capabilities']
            profile = caps['reference_profiles'][mode]
            self.assertEqual(profile['visual']['kind'], kind)
            self.assertEqual(profile['audio']['sample_rate_hz'], rate)
            self.assertFalse(profile['audio']['preserve_original'])
            unclear = self.query(catalog, 'estimate_cost', requirements={'enable_audio': False})['estimate']
            self.assertFalse(unclear['available'])
            self.assertIn('mode', unclear['required'])
            for sound in (False, True):
                fields = dict(mode=mode, enable_audio=sound, reference_audios=int(sound))
                estimate = self.query(catalog, 'estimate_cost', requirements=fields)['estimate']
                self.assertEqual(estimate['estimated_credits'], '4.0000' if kind == 'image' else '2.0000')
                invalid = dict(fields, reference_audios=int(not sound))
                self.assertFalse(self.query(catalog, 'validate', requirements=invalid)['valid'])
            limited = self.read(make_offers(route, cases=[silent]), selected=model)
            available = self.query(limited, 'get_capabilities')['capabilities']
            self.assertNotIn('audio', available['reference_profiles'][mode])
            self.assertFalse(self.query(limited, 'validate', requirements=fields)['valid'])

    def test_settings_preserve_admin_policy_and_unavailable_selection(self):
        offers = make_offers()
        for admin in (False, True):
            cur = Mock()
            cur.fetchone.side_effect = [self.parent, dict(revision=0, prompt_ref=None),
                                        dict(revision=2, model='paiwo-v7', profile=None)]
            with patch.object(db, 'tx', return_value=nullcontext(cur)), \
                    patch.object(direct_channel, 'current', return_value=offers), \
                    patch.dict(os.environ, XIAOBAI_MODEL_SETTINGS_ADMIN_IDS=self.uid if admin else ''):
                result = read_selection(self.cid, 'video', self.uid)
            self.assertEqual(result['selection']['model'], 'paiwo-v7')
            self.assertEqual(result['policy']['allowed_models'], ['sed2'])
            self.assertEqual(result['policy']['providers'], {'sed2': 'ark'})
            self.assertEqual('managed_models' in result['policy'], admin)
            if admin:
                self.assertEqual(result['policy']['managed_models'], ['sed2', 'happywan', 'paiwo-v7'])
            self.assertEqual(cur.execute.call_count, 3)

    def test_save_requires_sale_even_on_reset_but_replay_preserves_receipt(self):
        def submit(model, offers, prior=None):
            cur = Mock()
            cur.fetchone.side_effect = [self.parent, dict(id=self.uid), prior, dict(revision=0, prompt_ref=None), None]
            with patch.object(db, 'tx', return_value=nullcontext(cur)), \
                    patch.object(direct_channel, 'current', return_value=offers):
                try:
                    return agent_settings.save_selection(self.uid, self.cid, 'video', model=model,
                        profile=None, request_id='test_requests', expected_revision=0)
                except OperationError:
                    self.assertTrue(all(c.args[0].startswith('SELECT ') for c in cur.execute.call_args_list))
                    raise

        offers = make_offers()
        for model in ('paiwo-v7', 'happywan', None):
            with self.assertRaises(OperationError) as caught:
                submit(model, offers)
            self.assertEqual(caught.exception.failure.code, 'generation_route_unavailable')
        saved = submit('sed2', offers)
        self.assertEqual(saved['selection_revision'], 1)
        prior = dict(request_hash=db.fingerprint(['conversation', self.cid, 'video', 'sed2', None, 0]),
                     result=db.encode(saved))
        self.assertEqual(submit('sed2', make_offers(allowed=False), prior), saved)
        with self.assertRaises(OperationError):
            submit('happywan', offers, prior)

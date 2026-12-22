"""Read-only planner contracts. Offline, including estimates for existing approval data."""
import json
import unittest
from unittest.mock import patch

from shared import media_planning as planner, media_quote as quote
from shared.api_gate import Gate
from shared.errors import OperationError
from shared.media_catalog import Catalog
from shared.media_recommendation import Signals, recommend


VIDEO = Catalog('video', ('sed2', 'paiwo-v7'), 'sed2', None, 2, 0)
IMAGE = Catalog('image', ('seedream-5.0-pro', 'gpt-image-2'), 'seedream-5.0-pro', None, 1, 0)
SPEC = dict(resolution='720p', duration_sec=5)


class Planning(unittest.TestCase):
    def query(self, op, catalog=VIDEO, **args):
        return planner.query(catalog, 'media_' + op, dict(role=catalog.role, **args))

    def test_reads(self):
        for name in planner.FIELDS:
            route = '/api/conversations/abc/media-models/' + name.removeprefix('media_')
            self.assertEqual(Gate.category('GET', route), 'read')
        result = self.query('list_models')
        self.assertEqual(result['models'], list(VIDEO.models))
        self.assertTrue(result['preview_only'])
        self.assertFalse(self.query('get_capabilities')['capabilities']['candidate'])

    def test_restrict_selection(self):
        fixed = Catalog('video', VIDEO.models, 'paiwo-v7', 'sed2', 2, 1)
        spec = {'duration_sec': 3}
        result = self.query('recommend_models', requirements=spec)
        self.assertEqual(result['candidates'][0]['model'], 'paiwo-v7')
        self.assertTrue(result['candidates'][0]['requires_selection'])
        self.assertEqual(self.query('recommend_models', fixed, requirements=spec)['candidates'], [])
        self.assertEqual(self.query('recommend_models', model='sed2', requirements=spec)['candidates'], [])
        stale = Catalog('video', VIDEO.models, 'paiwo-v7', 'gone', 2, 1)
        self.assertTrue(self.query('list_models', stale)['selection_unavailable'])
        with self.assertRaises(OperationError):
            self.query('recommend_models', stale)
        with self.assertRaises(OperationError):
            self.query('get_capabilities', model='other')

    def test_budget(self):
        result = self.query('recommend_models', requirements=SPEC, preference='economy', budget='300')
        self.assertEqual(result['ranking'][0], 'estimated_credits')
        self.assertEqual([x['model'] for x in result['candidates']], ['paiwo-v7'])
        self.assertEqual(result['excluded'][0]['issue']['code'], 'over_budget')
        self.assertEqual(self.query('recommend_models', requirements=SPEC, count=2, budget='599.9999')['match_count'], 0)
        self.assertEqual(self.query('recommend_models', budget='1000')['match_count'], 0)

    def test_signal_source(self):
        for key in ('speed', 'quality'):
            result = self.query('recommend_models', preference=key)
            self.assertTrue(result['missing_comparison'])
            self.assertEqual(result['ranking'], ['current_model', 'policy_order'])
        metrics = {'sed2': Signals(latency_ms=200), 'paiwo-v7': Signals(latency_ms=100)}
        self.assertEqual(recommend(VIDEO, SPEC, signals=metrics, preference='speed')['candidates'][0]['model'], 'paiwo-v7')
        metrics['sed2'] = Signals(available=False)
        self.assertEqual(recommend(VIDEO, SPEC, signals=metrics)['match_count'], 1)

    def test_estimate_matches_approval(self):
        for size, rate in (('1K', 30), ('2K', 60)):
            item = dict(image_settings=dict(image_resolution=size), design_id='scene')
            state = dict(budget=dict(image_per_task_by_resolution={size: rate}), video_shots=[])
            total = quote.approval_items(state, [], [item], 'design')['estimated_credits']
            estimate = self.query('estimate_cost', IMAGE, requirements=dict(resolution=size), count=2)['estimate']
            self.assertEqual(estimate['estimated_credits'], f'{2 * total}.0000')
        for model, rate in (('paiwo-v7', 60), ('sed2', 75)):
            state = dict(budget=dict(rate_per_video_sec=rate), video_shots=[dict(shot_id='a', duration_sec=5)])
            total = quote.approval_items(state, [dict(shot_id='a')], [], 'video')['estimated_credits']
            estimate = self.query('estimate_cost', model=model, requirements=SPEC)['estimate']
            self.assertEqual(estimate['estimated_credits'], f'{total}.0000')

    def test_all_estimates_match_real_compiler(self):
        from test_generation_settings import settings, generation_models, loader
        from shared import generation_profiles, media_capabilities
        base = loader.load_adapter_policy()
        for role, profiles in (('video', generation_profiles.VIDEO), ('image', generation_profiles.IMAGE)):
            for model in profiles:
                frozen = settings(**{role: model})
                rates = generation_models.apply(base, frozen)['credit_estimates']
                limits = media_capabilities.capabilities(role, model)['limits']
                for size in limits['resolution']['choices']:
                    with self.subTest(model=model, resolution=size):
                        spec = dict(resolution=size)
                        if role == 'image':
                            expected = rates['image_per_task_by_resolution'].get(size, rates['image_per_task'])
                        else:
                            spec['duration_sec'] = limits['duration_sec']['min']
                            expected = rates['video_per_sec_by_resolution'][size] * spec['duration_sec']
                        estimate = quote.preview(role, model, spec)
                        self.assertEqual(estimate['per_item_credits'], f'{expected}.0000')

    def test_no_quote_for_invalid_or_incomplete_data(self):
        result = self.query('estimate_cost', requirements={'duration_sec': 5})
        self.assertEqual(result['estimate'], {'available': False, 'required': ['resolution']})
        result = self.query('estimate_cost', requirements={'mode': 'private-sample', 'duration_sec': -1})
        self.assertFalse(result['valid'])
        self.assertNotIn('estimate', result)
        self.assertNotIn('private-sample', json.dumps(result))
        with patch.object(quote, '_rates', return_value={}):
            with self.assertRaises(OperationError):
                self.query('estimate_cost', requirements=SPEC)
            self.assertEqual(self.query('recommend_models', requirements=SPEC, budget='200')['match_count'], 0)

    def test_strict_inputs(self):
        for invalid in (dict(count=True), dict(count=0), dict(count=10**9), dict(model=''),
                        dict(provider='xyz'), dict(signals={}), dict(preference='random'),
                        dict(requirements={'prompt': 'private'}), dict(requirements={'mode': 'x'*81}),
                        dict(budget='-1'), dict(budget=1), dict(budget='1.12345')):
            with self.subTest(invalid=invalid), self.assertRaises(OperationError):
                self.query('recommend_models', **invalid)
        with self.assertRaises(OperationError):
            self.query('validate')

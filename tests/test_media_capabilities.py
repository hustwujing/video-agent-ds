"""Offline contract tests for the shared read-only selection path."""

from copy import deepcopy
import json
import unittest

from shared import generation_profiles as profiles
from shared.media_capabilities import CANDIDATE_ROUTES, REQUIREMENT_FIELDS, capabilities
from shared.media_validation import validate


class MediaCapabilities(unittest.TestCase):
    def assert_json(self, value):
        self.assertEqual(json.loads(json.dumps(value, allow_nan=False)), value)

    def test_all_profiles_and_immutable_results(self):
        self.assertEqual((len(profiles.IMAGE), len(profiles.VIDEO)), (18, 15))
        for role, catalog in (('image', profiles.IMAGE), ('video', profiles.VIDEO)):
            for model in catalog:
                with self.subTest(model=model):
                    info = capabilities(role, model)
                    self.assert_json(info)
                    self.assertTrue(info['known'])
                    self.assertFalse(info['candidate'])
                    self.assertIsNone(info['route'])
                    self.assertTrue(validate(role, model, {})['valid'])
                    self.assertLessEqual(set(info['limits']), set(REQUIREMENT_FIELDS))
                    original = deepcopy(info)
                    info['limits']['aspect_ratio']['choices'].clear()
                    info['mode_limits'][info['modes'][0]].clear()
                    info['defaults'].clear()
                    self.assertEqual(capabilities(role, model), original)

    def test_wire_capabilities_are_scoped_to_the_exact_provider_route(self):
        for (role, model), route in CANDIDATE_ROUTES.items():
            info = capabilities(role, model, route=route)
            self.assertEqual(info["execution_mode"], "sync" if role == "image" else "async")
            self.assertEqual(info["progress_mode"], "stage")
            self.assertIs(info["supports_task_query"], role == "video")
            for name in ("streaming", "submission_lookup", "charge_lookup", "cancel"):
                self.assertIs(info["supports_" + name], False)
            self.assertNotIn("evidence_id", info)
            self.assertNotIn("execution_mode", capabilities(role, model))
            self.assertNotIn("execution_mode", capabilities(role, model, route="other"))

    def test_profiles_exact_duration_and_reference_boundaries(self):
        for model, spec in profiles.VIDEO.items():
            minimum, maximum = map(int, spec['duration_mode'].split('_')[-2:])
            ranges = {
                'duration_sec': (minimum, maximum),
                'reference_images': (0, spec['limits']['max_ref_images']),
                'reference_videos': (0, spec['limits']['max_ref_videos']),
                'reference_audios': (0, spec['limits']['max_ref_audios']),
            }
            if spec['max_prompt_length'] is not None:
                ranges['prompt_length'] = (1, spec['max_prompt_length'])
            for name, (low, high) in ranges.items():
                for actual in (low - 1, low, low + 1, high - 1, high, high + 1):
                    with self.subTest(model=model, name=name, actual=actual):
                        result = validate('video', model, {name: actual})
                        self.assertEqual(result['valid'], low <= actual <= high)
                        if not result['valid']:
                            issue, = result['issues']
                            self.assertEqual(issue['field'], name)
                            self.assertEqual(issue['actual'], actual)
                            self.assertEqual(issue['limit'], {'min': low, 'max': high})

    def test_video_resolution_preserves_explicit_plan_choice(self):
        for model, spec in profiles.VIDEO.items():
            for value in ('480p', '720p', '1080p'):
                effective = spec.get('resolution_map', {}).get(value, value)
                result = validate('video', model, {'resolution': value})
                self.assertEqual(result['valid'], value == effective.lower(), model)
        self.assertFalse(validate('video', 'sed2-mini', {'resolution': '1080p'})['valid'])
        self.assertFalse(validate('video', 'happywan', {'resolution': '480P'})['valid'])
        self.assertTrue(validate('video', 'happywan', {'resolution': '480p'})['valid'])

    def test_mode_overrides_and_combinations(self):
        def passes(model, mode, **fields):
            return validate('video', model, {'mode': mode, **fields})['valid']

        self.assertFalse(passes('sed2', '文生视频', reference_images=1))
        self.assertFalse(passes('sed2', '定妆图生视频', reference_images=0))
        self.assertTrue(passes('sed2', '多图配干声重拍', reference_audios=3))
        self.assertFalse(passes('vidu-q4', '原片视觉换角'))
        self.assertFalse(passes('sed2-5', '原片视觉换角', duration_sec=5))
        self.assertFalse(passes('sed2-5', '原片视觉换角', aspect_ratio='16:9'))
        self.assertTrue(passes('sed2-5', '原片视觉换角', aspect_ratio='adaptive'))
        self.assertTrue(passes('kling-v3-omni', '定妆图生视频', duration_sec=15))
        self.assertFalse(passes('kling-v3-omni', '原片视觉换角', duration_sec=11))
        self.assertTrue(passes('kling-v3-omni', '原片视觉换角', duration_sec=10))
        self.assertTrue(passes('kling-v3-omni', '定妆图生视频', reference_images=7))
        self.assertFalse(passes('kling-v3-omni', '原片视觉换角', reference_images=5))
        self.assertFalse(passes('kling-v3-omni', '原片视觉换角', reference_images=5, reference_videos=1))
        self.assertTrue(passes('kling-v3-omni', '原片视觉换角', reference_images=4, reference_videos=1))
        for model in ('wan-3.0', 'wan-3.0-enhanced'):
            self.assertFalse(passes(model, '原片视觉换角', enable_audio=False, reference_videos=2))
            self.assertFalse(passes(model, '原片视觉换角', enable_audio=False, reference_audios=1))
            self.assertTrue(passes(model, '原片视觉换角', enable_audio=True, reference_audios=1))

    def test_plan_image_fields_and_unknown_upper_limits(self):
        self.assertEqual(capabilities('image', 'gpt-image-2')['defaults'],
                         {'resolution': '2K', 'quality': 'high'})
        for model, spec in profiles.IMAGE.items():
            self.assertEqual(validate('image', model, {'quality': 'medium'})['valid'], spec['supports_quality'])
            self.assertTrue(validate('image', model, {'resolution': '4K', 'aspect_ratio': '3:4'})['valid'])
            for fields in ({'duration_sec': 2}, {'enable_audio': False}, {'reference_videos': 1},
                           {'quality': 'low'}, {'reference_audios': 1}, {'prompt_length': 0},
                           {'mode': 'text_to_image', 'reference_images': 1},
                           {'mode': 'edit_image', 'reference_images': 0}):
                self.assertFalse(validate('image', model, fields)['valid'])
            result = validate('image', model, {'reference_images': 1, 'prompt_length': 100})
            self.assertEqual(set(result['unverified']), {'reference_images', 'prompt_length'})
        self.assertIsNone(capabilities('video', 'paiwo-v7')['limits']['prompt_length']['max'])
        self.assertEqual(validate('video', 'paiwo-v7', {'prompt_length': 25})['unverified'], ['prompt_length'])

    def test_candidate_evidence_is_explicit_and_partial(self):
        self.assertEqual(len(CANDIDATE_ROUTES), 5)
        cases = set()
        for (role, model), route in CANDIDATE_ROUTES.items():
            info = capabilities(role, model, route=route)
            self.assertTrue(info['candidate'] and info['known'])
            self.assertEqual(info['status'], 'needs_review')
            self.assert_json(info)
            for sample in info['samples']:
                cases.add(sample.pop('case'))
                self.assertTrue(validate(role, model, sample, route=route)['valid'])
                for name, value in sample.items():
                    self.assertTrue(validate(role, model, {name: value}, route=route)['valid'])
            self.assertNotIn('samples', capabilities(role, model))
            self.assertNotIn('samples', capabilities(role, model, route=''))
        self.assertEqual(cases, {'G1.1', 'G1.2', 'G1.3', 'G1.4', 'G1.5',
                                 'A1-T1', 'A1-T2', 'A1-E1', 'A1-J1', 'A2-T1', 'A2-T8', 'A2-T5A', 'A2-T5', 'A2-C5', 'A2-J1', 'H1-T22', 'H1-T45', 'H1-T1', 'PVT1', 'A2-I', 'A2-IA', 'H1-D1', 'H1-D2', 'H1-D3', 'H1-D4', 'H1-G1'})

    def test_image_request_pairs_match_probe_records(self):
        # Pin request dimensions independently of the table used by the adapters.
        expected = {
            'G1.1': ('1024x1024', '1:1', 0), 'G1.2': ('1024x1024', '1:1', 1),
            'G1.3': ('1344x576', '21:9', 0), 'G1.4': ('1024x640', '8:5', 0),
            'G1.5': ('3840x2160', '16:9', 0), 'A1-T1': ('2048x2048', '1:1', 0),
            'A1-T2': ('960x960', '1:1', 0), 'A1-E1': ('2048x2048', '1:1', 1), 'A1-J1': ('2048x2048', '1:1', 1),
        }
        for model, route in (('gpt-image-2', 'openai-image'), ('seedream-5.0-pro', 'ark-image')):
            for row in capabilities('image', model, route=route)['samples']:
                size, ratio, count = expected.pop(row['case'])
                self.assertEqual((row['resolution'], row['aspect_ratio'], row['reference_images']),
                                 (size, ratio, count))
                self.assertEqual(row['mode'], 'batch_edit_image' if row['case'] == 'A1-J1' else
                                 'edit_image' if count else 'text_to_image')
                self.assertEqual(row.get('quality'), 'low' if route == 'openai-image' else None)
        self.assertFalse(expected)

    def test_candidate_limits_do_not_multiply_or_inherit_defaults(self):
        def gpt(**fields):
            return validate('image', 'gpt-image-2', fields, route='openai-image')

        self.assertTrue(gpt(resolution='3840x2160', aspect_ratio='16:9', quality='low')['valid'])
        self.assertTrue(gpt(mode='edit_image', resolution='1024x1024')['valid'])
        for fields in ({'resolution': '1024x640', 'aspect_ratio': '21:9'},
                       {'resolution': '3840x2160', 'reference_images': 1},
                       {'mode': 'edit_image', 'resolution': '1344x576'}):
            self.assertEqual(gpt(**fields)['issues'][0]['code'], 'unverified_combination')
        self.assertEqual(gpt(prompt_length=4096)['unverified'], ['prompt_length'])
        self.assertFalse(gpt(prompt_length=4097)['valid'])
        self.assertFalse(gpt(quality='high')['valid'])
        self.assertFalse(gpt(resolution='2K')['valid'])
        self.assertFalse(validate('image', 'seedream-5.0-pro', {'mode': 'edit_image', 'resolution': '960x960'},
                                  route='ark-image')['valid'])
        for model, route, seconds in (('sed2', 'ark-video', 4), ('happywan', 'happywan', 2),
                                      ('paiwo-v7', 'pixverse-v7', 3)):
            self.assertTrue(validate('video', model, {'duration_sec': seconds}, route=route)['valid'])
            for fields in ({'duration_sec': seconds - 1}, {'duration_sec': 6 if model == 'sed2' else seconds + 1},
                           {'mode': 'text_to_video', 'duration_sec': seconds, 'enable_audio': True},
                           {'mode': 'text_to_video', 'reference_images': 1},
                           {'mode': 'text_to_video', 'resolution': '720p'}):
                self.assertFalse(validate('video', model, fields, route=route)['valid'])

        self.assertTrue(validate('video', 'happywan', dict(mode='template_to_video', resolution='720p'),
                                 route='happywan')['valid'])
        self.assertFalse(validate('video', 'happywan', dict(mode='template_to_video', aspect_ratio='16:9'),
                                  route='happywan')['valid'])

    def test_invalid_inputs_do_not_escape_into_reports(self):
        secret = 'DUMMY_DO_NOT_ECHO'
        for role, model, route in ((secret, 'sed2', None), ('video', secret, None),
                                   ('video', 'sed2', secret), ('image', 'sed2', None),
                                   ('video', 'sed2', 'pixverse-v7'), ([], {}, [])):
            info = capabilities(role, model, route=route)
            self.assertFalse(info['known'])
            self.assertNotIn(secret, json.dumps(info))
            self.assertFalse(validate(role, model, {}, route=route)['valid'])
        invalid = [None, [], {secret: []}, {1: secret}, {'enable_audio': 0},
                   {'mode': []}, {'mode': secret}, {'resolution': secret}, {'duration_sec': 5.0},
                   {'duration_sec': 10**5000}, {'reference_videos': True}, {'aspect_ratio': b'16:9'},
                   {'prompt_length': float('nan')}, {'reference_images': [secret]},
                   {str(i): i for i in range(100)}]
        for entry in invalid:
            result = validate('video', 'sed2', entry)
            self.assertFalse(result['valid'])
            self.assertTrue(result['issues'])
            self.assertNotIn(secret, json.dumps(result))
            self.assert_json(result)
            for issue in result['issues']:
                self.assertEqual(set(issue), {'code', 'message', 'field', 'actual', 'limit'})


if __name__ == '__main__':
    unittest.main()

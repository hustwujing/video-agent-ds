"""Offline checks for the director's actual text choice example and token boundaries."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'dsh-worker'))
import runtime
import tools
from shared import interactions


class TextChoice(unittest.TestCase):
    def setUp(self):
        prompt = runtime.director_policy()
        example = prompt.split('纯文字澄清用 ask_user，例 ', 1)[1]
        self.spec, _ = json.JSONDecoder().raw_decode(example)
        self.host = tools.Tools.__new__(tools.Tools)
        self.host.source = 'user'
        self.host.request = {}
        self.host.originals = {}
        self.enterContext(patch.object(tools.db, 'tx', side_effect=AssertionError('unexpected SQL')))

    def test_prompt_example_matches_tool_and_omits_tokens(self):
        tools.validate('ask_user', self.spec)
        schema = tools.BY_NAME['ask_user']['properties']['options']
        self.assertEqual(schema['maxItems'], 12)
        self.assertEqual(set(schema['items']['required']), {'id', 'label'})
        token = schema['items']['properties']['ref_token']
        self.assertEqual((token['minLength'], token['maxLength']), (1, 160))
        self.assertIn('纯文字省略', token['description'])
        self.assertIn('图/视频必填', token['description'])
        self.assertIn('省略 ref_token', schema['description'])
        self.assertEqual(self.spec['gate_type'], 'clarify_choice')
        self.assertEqual(self.spec['media_modality'], 'text')
        self.assertEqual(len(self.spec['options']), 2)
        for option in self.spec['options']:
            self.assertEqual(set(option), {'id', 'label'})
        explicit = interactions.normalize(self.spec)
        self.spec.pop('media_modality')
        self.assertEqual(interactions.normalize(self.spec), explicit)
        self.assertFalse(any('ref_token' in item for item in explicit['options']))

    def test_invalid_text_token_still_rejected_before_lookup_or_write(self):
        for token in ('', '  ', None, 0, [], 'private-value' * 13):
            with self.subTest(kind=type(token).__name__):
                self.spec['options'][0]['ref_token'] = token
                with self.assertRaisesRegex(ValueError, r'options\[0\]\.ref_token.*省略') as failure:
                    self.host.ask_user(self.spec)
                self.assertNotIn('private-value', str(failure.exception))

    def test_media_requires_real_token_and_resolved_ownership(self):
        for mode in ('image', 'video'):
            with self.subTest(mode=mode):
                card = dict(self.spec, media_modality=mode, gate_type='reference_select')
                with self.assertRaisesRegex(ValueError, r'options\[0\]\.ref_token.*实际素材令牌'):
                    self.host.ask_user(card)
                card['options'] = [dict(item, ref_token='asset:unresolved') for item in card['options']]
                with self.assertRaisesRegex(ValueError, '选项素材尚未验证归属'):
                    interactions.normalize(card)
        with self.assertRaisesRegex(ValueError, r'options\[0\]\.ref_token.*实际素材令牌'):
            self.spec.pop('media_modality')
            self.host.ask_user(dict(self.spec, gate_type='catalog_assets'))

    def test_only_host_can_add_original_option(self):
        with patch.object(tools.template_original, 'enabled', return_value=True):
            spec = dict(self.spec, original_blueprint_id='demo')
            card = tools.template_original.prepare_card(spec, {'demo': object()})
            content = interactions.normalize(card)
            self.assertEqual(content['options'][-1]['ref_token'], 'original:demo')
            self.assertNotIn('ref_token', content['options'][0])
            with self.assertRaisesRegex(ValueError, '不能手写'):
                tools.template_original.prepare_card(card, {'demo': object()})


if __name__ == '__main__':
    unittest.main()

"""Offline contracts for the template policy and packaged plan compiler."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'experiments/video-agent'))
from core import loader
from templates.scripts import validate_templates


class TemplateBoundary(unittest.TestCase):
    def test_archived_material_cannot_supply_execution_or_override_routes(self):
        material = dict(preprocess_rules={'min_ref_image_side_px': 400},
                        error_handling_policy={'action': 'retry'}, canvas_sync_policy={'node': 'n'},
                        image_routes={'default_design': {'command': 'external'}},
                        video_routes={'additional_route': {}}, plan_fields={'command': 'external'})
        with patch.object(loader, '_load_runtime_json', return_value=material):
            policy = loader.load_adapter_policy()
        self.assertEqual(policy['preprocess_rules'], material['preprocess_rules'])
        self.assertNotIn('additional_route', policy['video_routes'])
        self.assertNotIn('command', json.dumps(policy))
        self.assertNotIn('error_handling_policy', policy)
        self.assertNotIn('canvas_sync_policy', policy)
        self.assertIn('sed2', policy['plan_fields']['model_reference_limits'])
        self.assertIn('plan_fields', policy['image_routes']['default_design']['primary'])

    def test_policy_rejects_embedded_execution_controls(self):
        policy = json.loads((ROOT/'templates/platform/model_adapter_policy.json').read_text())
        with patch.object(validate_templates, '_load_json', return_value=policy):
            errors = []
            validate_templates._validate_adapter_policy(errors)
            self.assertEqual(errors, [])
            for key in ('error_handling_policy', 'command', 'prompt_flag', 'model_flag', 'canvas_sync_policy'):
                with self.subTest(key=key):
                    errors = []
                    fields = policy['plan_fields']['image']
                    with patch.dict(fields, {key: 'external'}):
                        validate_templates._validate_adapter_policy(errors)
                    self.assertTrue(any('不得包含执行命令' in e for e in errors))

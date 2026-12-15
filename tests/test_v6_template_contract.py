"""Runtime rejects missing declarations; data conversion belongs to offline migration."""
import copy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import loader


class V6TemplateContract(unittest.TestCase):
    def manifest(self):
        return {
            'schema_version': 'template.blueprint/v3', 'blueprint_id': 'fixture',
            'template_category': '纯视觉替换',
            'world_spec': {'default_scene_env': '室内舞台', 'scene_leak_guards': ['旧背景'],
                           'supports_world_adapt': True, 'content_safety_directives': []},
            'cast_policy': {'supported_cast_modes': ['multi'], 'default_cast_mode': 'multi',
                            'required_slots_by_cast_mode': {'multi': []},
                            'supports_dynamic_npc_slots': False},
            'slots': [{'slot_id': 'scene', 'layer_kind': 'environment',
                       'supported_modes': ['keep_original', 'replace_scene'],
                       'default_mode': 'keep_original'}],
        }

    def read(self, manifest):
        return loader.extract_v3_adaptability(manifest, manifest['slots'], [], {})

    def test_declared_modes_and_environment_are_preserved(self):
        manifest = self.manifest()
        before = copy.deepcopy(manifest)
        result = self.read(manifest)
        self.assertEqual(result['composable_layers']['scene']['supported_modes'],
                         ['keep_original', 'replace_scene'])
        self.assertEqual(result['default_scene_env'], '室内舞台')
        self.assertEqual(manifest, before)

    def test_missing_declarations_are_not_invented(self):
        for key in ('layer_kind', 'supported_modes', 'default_mode'):
            with self.subTest(field=key):
                manifest = self.manifest()
                del manifest['slots'][0][key]
                with self.assertRaisesRegex(ValueError, key):
                    self.read(manifest)
        for key in ('world_spec', 'cast_policy'):
            with self.subTest(field=key):
                manifest = self.manifest()
                del manifest[key]
                with self.assertRaisesRegex(ValueError, key):
                    self.read(manifest)

    def test_missing_environment_is_not_synthesized(self):
        manifest = self.manifest()
        manifest['slots'] = []
        with self.assertRaisesRegex(ValueError, 'environment'):
            self.read(manifest)

    def test_previous_blueprint_formats_fail_explicitly(self):
        for version in ('template.blueprint/v1', 'template.blueprint/v2'):
            manifest = self.manifest()
            manifest['schema_version'] = version
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder)
                (path / 'manifest.json').write_text(json.dumps(manifest))
                with patch.object(loader, '_blueprint_roots', return_value=[]):
                    with self.assertRaisesRegex(ValueError, 'template.blueprint/v3'):
                        loader.load_blueprint(folder)

    def test_previous_character_format_fails_explicitly(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / 'manifest.json').write_text(json.dumps({
                'schema_version': 'template.character/v1', 'pack_id': 'fixture'}))
            with patch.object(loader, '_character_directory_index',
                              return_value={'fixture': [(path, 'ready', False)]}):
                with self.assertRaisesRegex(ValueError, 'template.character/v2'):
                    loader.load_character_pack('fixture')


if __name__ == '__main__':
    unittest.main()

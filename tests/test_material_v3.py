import unittest
from pathlib import Path

from shared import materials


SOURCE = Path('/data3/wujing02/source-adapt-stage-W3RAG4/templates')


@unittest.skipUnless(SOURCE.is_dir(), 'source V3 fixture is not present')
class MaterialV3Tests(unittest.TestCase):
    def test_source_blueprint_passes_authoritative_validation(self):
        descriptor = materials.describe(SOURCE/'blueprints'/'shaoxin_2b')
        document = materials.search_documents(descriptor)[0]
        self.assertEqual(descriptor['metadata']['schema_version'], 'template.blueprint/v3')
        self.assertIn('environment', document['layer_kinds'])
        self.assertTrue(document['supports_world_adapt'])

    def test_character_exposes_dialogue_capabilities(self):
        descriptor = materials.describe(SOURCE/'characters'/'char_dafeiyu')
        document = materials.search_documents(descriptor)[0]
        self.assertEqual(document['voice_mode'], 'preloaded_dry_audio')
        self.assertTrue(document['has_audio'])
        self.assertTrue(document['supports_native_dialogue'])


if __name__ == '__main__':
    unittest.main()

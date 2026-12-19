"""Real offline validator process with owned shared configuration; no library/SQL writes."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class TemplateCleanCheckout(unittest.TestCase):
    def setUp(self):
        base = ROOT / '.data' / 'tmp'
        base.mkdir(parents=True, exist_ok=True)
        folder = tempfile.TemporaryDirectory(dir=base, prefix='template-validation-')
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        for name in ('shared_assets', 'platform'):
            shutil.copytree(ROOT / 'templates' / name, self.root / name)

    def run_validator(self):
        return subprocess.run([sys.executable, str(ROOT / 'templates/scripts/validate_templates.py')],
            env={**os.environ, 'VIDEO_AGENT_TEMPLATES_ROOT': str(self.root)}, cwd=ROOT,
            capture_output=True, text=True, timeout=20)

    def test_clean_checkout_validates_shared_assets_without_local_index_or_media(self):
        result = self.run_validator()
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn('shared assets and adapter policy', result.stdout)
        self.assertIn('centralized material index not checked', result.stdout)
        self.assertFalse((self.root / 'catalog_index.json').exists())
        self.assertFalse((self.root / 'blueprints').exists())
        self.assertFalse((self.root / 'characters').exists())

    def test_clean_checkout_still_rejects_broken_shared_asset_contract(self):
        path = self.root / 'shared_assets/editing_presets.json'
        content = json.loads(path.read_text())
        content['presets'] = []
        path.write_text(json.dumps(content))
        result = self.run_validator()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('缺少标准契约预设 ID', result.stdout)

    def test_clean_checkout_still_rejects_broken_adapter_policy(self):
        path = self.root / 'platform/model_adapter_policy.json'
        content = json.loads(path.read_text())
        content['schema_version'] = 'invalid-policy'
        path.write_text(json.dumps(content))
        result = self.run_validator()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('model_adapter_policy.json 须为 v2', result.stdout)

    def test_existing_local_packs_are_not_mistaken_for_clean_checkout(self):
        path = self.root / 'characters' / 'invalid'
        path.mkdir(parents=True)
        (path / 'manifest.json').write_text('{"schema_version":"invalid-character"}')
        result = self.run_validator()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('centralized material index not checked', result.stdout)


if __name__ == '__main__':
    unittest.main()

"""Real offline validator process with owned shared configuration; no library/SQL writes."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from scripts.real_machine_hooks import DirectToolEvidence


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
        def snapshot():
            return {file.relative_to(self.root):hashlib.sha256(file.read_bytes()).digest()
                    for file in self.root.rglob('*') if file.is_file()}
        original = snapshot()
        command = [sys.executable, str(ROOT / 'templates/scripts/validate_templates.py')]
        env = {**os.environ, 'VIDEO_AGENT_TEMPLATES_ROOT': str(self.root)}
        valid = self._testMethodName == 'test_clean_checkout_validates_shared_assets_without_local_index_or_media'
        with DirectToolEvidence(self._testMethodName, {'execution_id':self.root.name}) as evidence:
            def summary(result):
                self.assertEqual(result.returncode, 0 if valid else 1)
                self.assertIn('VALIDATION PASSED' if valid else 'VALIDATION FAILED',result.stdout)
                info = {'result_category':'valid' if valid else 'rejected','result_count':int(valid)}
                if not valid:
                    info['failure'] = {'error_code':'invalid_template','error_phase':'offline_validation',
                                       'side_effect_state':'none','reason':'fixture_contract_rejected'}
                return info
            result = evidence.call('templates.validate', lambda:subprocess.run(command,env=env,cwd=ROOT,
                capture_output=True,text=True,timeout=20), summary, injection_point=evidence.selector)

            def route():
                self.assertEqual(result.args,command)
                self.assertEqual([row['name'] for row in evidence.calls],['templates.validate'])
                return {'matched_count':len(evidence.calls),'expected_count':1}

            def duplicates():
                self.assertEqual(result.stdout.count('VALIDATION '),1)
                self.assertFalse((self.root/'catalog_index.json').exists())
                return {'submit_count':result.stdout.count('VALIDATION '),'expected_count':1}

            def identity():
                current=snapshot()
                self.assertEqual(current,original)
                return {'matched_count':len(current),'expected_count':len(original)}

            evidence.assertion('dedicated_tools_first',route)
            evidence.assertion('no_duplicate_side_effects',duplicates)
            evidence.assertion('original_identity_preserved',identity)
            return result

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

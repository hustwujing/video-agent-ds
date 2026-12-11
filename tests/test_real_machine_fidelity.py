"""Release evidence must say whether it uses mocks and keep no-mock gates honest."""

import json
from pathlib import Path
import re
import unittest


ROOT=Path(__file__).resolve().parents[1]


class RealMachineFidelity(unittest.TestCase):
    def test_every_catalog_case_declares_fidelity(self):
        manifest=json.loads((ROOT/'tests/real_machine_cases.json').read_text())
        allowed={'end_to_end_no_mock','real_dependency','real_dependency_with_fault_injection','browser_contract','isolated_capacity'}
        self.assertEqual({case.get('fidelity') for case in manifest['cases']}-allowed,set())

    def test_end_to_end_release_gates_do_not_import_mocking(self):
        manifest=json.loads((ROOT/'tests/real_machine_cases.json').read_text())
        cases=[case for case in manifest['cases'] if case['fidelity']=='end_to_end_no_mock']
        self.assertEqual(len(cases),33)
        files={case['suite_command'] for case in cases}|{'tests/run_real_material_shoot.py'}
        forbidden=re.compile(r'from unittest\.mock|import unittest\.mock|\b(?:patch|Mock|MagicMock)\s*\(')
        for name in sorted(files):
            with self.subTest(file=name):self.assertIsNone(forbidden.search((ROOT/name).read_text()),name)


if __name__=='__main__':unittest.main()

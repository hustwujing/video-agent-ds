"""Check scenario registration independently of execution evidence."""
from pathlib import Path
import unittest


class ScenarioInventory(unittest.TestCase):
    def test_scenarios_have_oracles_and_runners(self):
        tests = Path(__file__).resolve().parent
        inventory = tests.parent / "docs" / "SCENARIO_ERROR_CONTRACTS.md"
        rows = [line for line in inventory.read_text().splitlines() if line.startswith("| S")]
        ids = []
        for row in rows:
            scenario, action, oracle, runner, status = map(str.strip, row.strip("|").split("|"))
            ids.append(scenario)
            with self.subTest(scenario=scenario):
                self.assertTrue(action)
                self.assertIn("→", oracle)
                self.assertEqual(Path(runner).name, runner)
                self.assertTrue((tests / runner).is_file(), runner)
                self.assertIn(status, {"待审", "部分", "通过"})
        self.assertGreaterEqual(len(ids), 15)
        self.assertEqual(ids, [f"S{i:02d}" for i in range(1, len(ids) + 1)])

    def test_recovery_registration_rejects_gaps(self):
        from shutil import copytree
        from tempfile import TemporaryDirectory
        from check_coding_standards import check_recovery

        tests = Path(__file__).resolve().parent
        docs = tests.parent / "docs"
        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "tests").symlink_to(tests, target_is_directory=True)
        copytree(docs, root / "docs")
        matrix = root / "docs" / "ERROR_RECOVERY_CONTRACTS.md"
        original = (docs / matrix.name).read_text()
        matrix.write_text(original)
        check_recovery(root)
        row = next(line for line in original.splitlines() if line.startswith("| R01 "))
        fields = row.split("|")
        variants = [""]
        for column, replacement in [(3, "S99999"), (5, "missing.py"), (6, "通过")]:
            changed = fields.copy()
            changed[column] = replacement
            changed[7] = "无证据"
            variants.append("|".join(changed))
        for variant in variants:
            with self.subTest(variant=variant):
                matrix.write_text(original.replace(row, variant, 1))
                with self.assertRaises(AssertionError):
                    check_recovery(root)

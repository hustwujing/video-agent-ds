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

"""Base and template units for one service type must be identical."""

from pathlib import Path
import unittest


ROOT=Path(__file__).resolve().parents[1]


class IdenticalServiceUnits(unittest.TestCase):
    def test_worker_templates_match_base_units_without_instance_identity(self):
        for role in ('dsh-worker','edit-worker','generation-worker'):
            base=(ROOT/'deploy'/f'updream-video-ds-{role}.service').read_text()
            template=(ROOT/'deploy'/f'updream-video-ds-{role}@.service').read_text()
            self.assertEqual(template,base,role)
            self.assertNotIn('XIAOBAI_SERVICE_UNIT',template)
            self.assertNotIn('%i',template)
            self.assertNotIn('%N',template)
            self.assertNotIn('RUNTIME_DIRECTORY',template)
            self.assertNotIn('--clear-local',template)
            self.assertEqual((ROOT/'deploy'/f'updream-video-ds-{role}.service').stat().st_mode & 0o777,0o644)
            self.assertEqual((ROOT/'deploy'/f'updream-video-ds-{role}@.service').stat().st_mode & 0o777,0o644)


if __name__=='__main__':unittest.main()

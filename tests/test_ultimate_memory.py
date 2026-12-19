"""Owned controller fixtures for process and cgroup measurements."""
import os
from pathlib import Path
import tempfile
import unittest

from ultimate_memory import cgroup_location, cgroup_sample, pss_bytes


class ControllerMeasurements(unittest.TestCase):
    def measure(self, membership, expected, files):
        mount = Path(self.enterContext(tempfile.TemporaryDirectory()))
        location = cgroup_location(membership, mount)
        self.assertEqual(location, (expected[0], mount / expected[1]))
        folder = location[1]
        folder.mkdir(parents=True, exist_ok=True)
        for key, value in files.items():
            (folder / ('memory.' + key)).write_text(value)
        self.assertEqual(cgroup_sample(location),
                         dict(usage_bytes=100, cache_bytes=51, anonymous_bytes=40, limit_hits=2, oom_kills=1))

    def test_v1_hybrid_uses_hierarchical_memory_values(self):
        self.measure('0::/other\n5:memory:/worker', (1,'memory/worker'), {
            'stat':'total_cache 51\ntotal_rss 40\ncache 5\nrss 4\n',
            'usage_in_bytes':'100','failcnt':'2','oom_control':'oom_kill 1\n'})

    def test_v2_unified_events_and_root_membership(self):
        self.measure('0::/', (2,''), {
            'stat':'file 51\nanon 40\n','current':'100','events':'oom 3\noom_kill 1\nmax 2\n'})

    def test_missing_metrics_unknown_or_unsafe_controller_do_not_read_as_zero(self):
        for membership in ('0::/../foreign', '1:cpu:/test', '2:memory:relative'):
            with self.assertRaises(RuntimeError):
                cgroup_location(membership)
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(FileNotFoundError):
            cgroup_sample((2, Path(folder)))
        self.assertIsNone(pss_bytes(-1))
        self.assertGreater(pss_bytes(os.getpid()), 0)


if __name__ == '__main__':
    unittest.main()

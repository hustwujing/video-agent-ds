"""Malformed progress and observation failures must not become SQL/retry floods."""
import unittest
from unittest.mock import patch

from shared import business, media
from shared.child_progress import ReferenceProgress


class ReferenceProgressBoundary(unittest.TestCase):
    def test_malformed_unknown_and_other_command_events_do_not_touch_sql(self):
        job = {'id':'original-job'}
        progress = ReferenceProgress(job, 'image-search')
        with patch.object(media, 'progress', side_effect=AssertionError('must not write SQL')):
            for raw in ('[PROGRESS] [1]', '[PROGRESS] null', '[PROGRESS] not-json',
                        '[PROGRESS] {"stage": []}', '[PROGRESS] {"stage":"completed"}'):
                business._forward_child_line(raw, 'image-search', job, progress=progress)
            ReferenceProgress(job, 'run-generation')({'stage':'reference_decompose'})
            ReferenceProgress(None, 'image-search')({'stage':'reference_search'})

    def test_failed_observation_disables_later_notifications_without_retry(self):
        progress = ReferenceProgress({'id':'original-job'}, 'reference-discover')
        with patch.object(media, 'progress', side_effect=RuntimeError('injected storage failure')) as calls:
            with self.assertRaisesRegex(RuntimeError, 'injected storage failure'):
                progress({'stage':'reference_search'})
            for _ in range(1000):
                progress({'stage':'reference_images'})
                progress({'stage':'reference_decompose'})
        self.assertEqual(calls.call_count, 1)
        self.assertFalse(progress.enabled)


if __name__ == '__main__':
    unittest.main()

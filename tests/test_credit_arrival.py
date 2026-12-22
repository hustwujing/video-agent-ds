import unittest
from copy import deepcopy

from credit_arrival import GROUPS, verify_overlap


class Coverage(unittest.TestCase):
    def test_overlap_requires_real_interval_and_complete_evidence(self):
        rows = [dict(release_ready=True, selector_outcomes={'original': True},
                     started_epoch=11., finished_epoch=13., case_ids=['original'],
                     evidence_directory='fixture') for _ in GROUPS]
        self.assertEqual(len(verify_overlap(rows, 10., 15.)), len(rows))
        for update in (dict(started_epoch=9.), dict(finished_epoch=16.), dict(started_epoch=14.),
                       dict(release_ready=False), dict(selector_outcomes={'original': None}),
                       dict(selector_outcomes={})):
            invalid = deepcopy(rows)
            invalid[0].update(update)
            with self.subTest(update=update), self.assertRaises(AssertionError):
                verify_overlap(invalid, 10., 15.)
        with self.assertRaises(AssertionError):
            verify_overlap(rows[1:], 10., 15.)

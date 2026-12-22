"""Projection of the original video timeline into the bounded analysis receipt."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'edit-worker'))
from video_analysis_job import result_body


class TimingReceipt(unittest.TestCase):
    def render(self, shots, limit=65536):
        base = {'shots_preview': [{'duration_sec': 10}]}
        row, data = result_body(base, {'observed_shots': shots}, Path.cwd(), limit)
        self.assertEqual(row, json.loads(data))
        self.assertNotIn('observed_shots', base)
        return row, data

    def test_whole_projection_or_none_with_exact_byte_boundary(self):
        shots = [{'start_sec': i, 'end_sec': i+1, 'line': 'PRIVATE'} for i in range(32)]
        row, data = self.render(shots)
        self.assertEqual(len(row['observed_shots']), 32)
        self.assertNotIn('PRIVATE', str(row))
        self.assertEqual(self.render(shots, len(data))[1], data)
        self.assertNotIn('observed_shots', self.render(shots, len(data)-1)[0])
        with self.assertRaises(ValueError):
            self.render(shots, 1)

    def test_no_implicit_timing_or_partial_projection(self):
        item = {'start_sec': 2.1, 'end_sec': 3.6}
        for shots in (None, [], [item]*33, [item, {}], [None],
                      [{**item, 'start_sec': True}], [{**item, 'end_sec': float('inf')}],
                      [{**item, 'end_sec': 1.5}]):
            with self.subTest(shots=shots):
                self.assertNotIn('observed_shots', self.render(shots)[0])
        self.assertEqual(self.render([item])[0]['observed_shots'], [item])
        answer = {'answer': '归档问答'}
        self.assertEqual(result_body(answer, None, Path.cwd(), 1024)[0], answer)

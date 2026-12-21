"""Lossless normalization across changing shot requirements, without a model call."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import video_read as review


class RubricAnswers(unittest.TestCase):
    def setUp(self):
        context = {'qc_rubric': {'must_keep': ['红色风筝', '沙滩'], 'must_replace': ['天际线']}}
        self.questions, self.meta = review._build_decision_questions(context, {}, '风向稳定')
        self.answers = {qid: .9 for qid in self.meta}
        self.answers.update(verdict='fail', visual_score=0, motion_score=3)

    def decode(self, answers):
        return review._decision_analysis(json.dumps({'answers': answers, 'usage': {'total_tokens': 52}}),
                                         self.questions, self.meta)

    def test_grouping_preserves_scores_findings_and_usage(self):
        for verdict in ('pass', 'warn', 'fail'):
            for score in range(5):
                with self.subTest(verdict=verdict, score=score):
                    flat = dict(self.answers, verdict=verdict, visual_score=score)
                    expected = self.decode(flat)
                    grouped = {'verdict': verdict}
                    for kind in ('score', 'noul'):
                        grouped[kind] = {qid: flat[qid] for qid, q in self.questions.items() if q['type'] == kind}
                    self.assertEqual(self.decode(grouped), expected)
                    self.assertEqual(expected['decision_scores']['visual_score_raw'], score)
                    self.assertEqual(expected['decision_scores']['verdict_choice'], verdict)
                    self.assertEqual(expected['decision_usage'], {'total_tokens': 52})

    def test_ambiguous_wrong_type_and_nonfinite_group_members(self):
        flat = self.answers.copy()
        del flat['keep_1']
        for group in (None, {}, ['keep_1'], {'keep_1': .8, 'unknown': .8}, {'keep_1': '0.9'},
                      {'keep_1': float('nan')}, {'keep_1': float('inf')}, {'keep_1': -.01}):
            with self.subTest(group=group), self.assertRaises(ValueError):
                self.decode(dict(flat, noul=group))
        with self.assertRaises(ValueError):
            self.decode(dict(flat, score={'keep_1': .8}))

    def test_duplicate_json_fields_are_never_overwritten(self):
        text = json.dumps({'answers': self.answers})
        for key in ('answers', 'motion_score', 'keep_1'):
            repeated = text.replace(f'"{key}":', f'"{key}": null, "{key}":', 1)
            with self.subTest(key=key), self.assertRaises(ValueError):
                review._decision_analysis(repeated, self.questions, self.meta)

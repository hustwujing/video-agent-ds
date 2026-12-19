"""Analysis follow-up is bounded fact reading, never implicit refinement or authority."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import video_analysis_protocol as protocol


class VideoAnalysisProtocol(unittest.TestCase):
    def analysis(self):
        return {'research_ref_id':'ref_original', 'title':'教室原片', 'duration_sec':8,
                'original_duration_sec':20, 'analyzed_window':[4,12],
                'shots':[{'shot_id':'shot_01','start_sec':4,'end_sec':8,'dialogue':'原句'}],
                'asr_full_transcript':'原片对白', 'private_path':'/private/input.mp4'}

    def reply(self, **changes):
        return json.dumps({'answer':'画面中有两个人。','evidence':['shot_01：老师与学生'],
                           'needs_window_refine':False,'suggested_window':None,**changes}, ensure_ascii=False)

    def test_query_uses_only_one_original_fact_snapshot_and_current_question(self):
        request = protocol.prepare_query(self.analysis(), '老师站在哪里？', model='qwen3.8-flash', profile='关注人物方位')
        self.assertEqual(request['model'], 'qwen3.8-flash')
        self.assertEqual(len(request['messages']), 3)
        self.assertIn('原片对白', request['messages'][1]['content'])
        self.assertNotIn('/private', json.dumps(request))
        self.assertNotIn('private_path', json.dumps(request))
        self.assertEqual(request['max_tokens'], 2048)

    def test_strict_visible_reply_and_optional_refinement_suggestion(self):
        output = protocol.parse_reply(self.reply(), self.analysis())
        self.assertFalse(output['needs_window_refine'])
        self.assertEqual(output['evidence'], ['shot_01：老师与学生'])
        refined = protocol.parse_reply(self.reply(needs_window_refine=True, suggested_window=[12,16]), self.analysis())
        self.assertEqual(refined['suggested_window'], [12,16])
        self.assertNotIn('user_confirmed', refined)

    def test_invalid_or_truncated_json_never_becomes_an_answer(self):
        for raw in ('answer: yes', '{"answer":', '```json\n'+self.reply()+'\n```',
                    self.reply(answer=''), self.reply(evidence='not a list'),
                    self.reply(needs_window_refine='false'), self.reply(user_confirmed=True),
                    self.reply(evidence=['x']*100), self.reply(answer='x'*70000),
                    '{"answer":"one","answer":"two","evidence":[],"needs_window_refine":false,"suggested_window":null}'):
            with self.subTest(raw=raw[:70]), self.assertRaises(ValueError):protocol.parse_reply(raw, self.analysis())

    def test_windows_must_be_finite_ordered_inside_original_duration(self):
        for window in ([2,2],[-1,3],[1,30],[True,3],[0,float('inf')],['1',3],[0,2,3]):
            with self.subTest(window=window), self.assertRaises(ValueError):
                protocol.parse_reply(self.reply(needs_window_refine=True, suggested_window=window), self.analysis())
        with self.assertRaises(ValueError):protocol.parse_reply(self.reply(suggested_window=[1,3]), self.analysis())

    def test_missing_source_fact_and_oversized_question_or_context_fail_before_request(self):
        for analysis, question in [({},'问题'), (self.analysis(),''), (self.analysis(),'问'*40000),
                                   ({**self.analysis(),'shots':[{'detail':'x'*600000}]},'问题')]:
            with self.assertRaises(ValueError):protocol.prepare_query(analysis, question, model='qwen3.8-flash')


if __name__ == '__main__':unittest.main()

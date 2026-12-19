"""Analysis follow-up is bounded fact reading, never implicit refinement or authority."""
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import video_analysis_protocol as protocol


class VideoAnalysisProtocol(unittest.TestCase):
    def test_model_specific_groups_preserve_anchor_and_legacy_recommendations(self):
        from core.web_research import _recommend_merged_segments
        shots = [dict(shot_id=str(i),duration_sec=1 if i==0 else 8,title='走路') for i in range(7)]
        for bounds,expected in [(None,[1,32,16]),(dict(min_sec=3,max_sec=60),[3,48]),
                                (dict(min_sec=4,max_sec=15),[4]+[8]*6)]:
            groups = _recommend_merged_segments(shots,bounds)
            self.assertEqual([g['duration_sec'] for g in groups],expected)
            self.assertEqual([i for g in groups for i in g['source_shot_ids']],[str(i) for i in range(7)])
            self.assertEqual([g['continue_from_shot'] for g in groups],
                             [None]+[g['segment_shot_id'] for g in groups[:-1]])

    def test_segment_coverage_survives_shot_cap_without_fabricated_timestamps(self):
        from core.web_research import _merge_segment_decompositions
        from shared.errors import OperationError
        segments = [(i,i*20,(i+1)*20,dict(shots=[dict(title=str(i),start_sec=1,end_sec=2)]),'grid')
                    for i in reversed(range(4))]
        merged,_ = _merge_segment_decompositions(segments,max_shots=2,total_segments=4)
        self.assertEqual([item['summary'] for item in merged['segment_summaries']],['0','1','2','3'])
        self.assertEqual([item['start_sec'] for item in merged['shots']],[1,21])
        for invalid in [dict(start_sec=1),dict(start_sec=1,end_sec=32),dict(start_sec=False,end_sec=2)]:
            segments[-1][3]['shots'] = [invalid]
            with self.assertRaises(OperationError) as result:
                _merge_segment_decompositions(segments,max_shots=2,total_segments=4)
            self.assertEqual(result.exception.failure.side_effect_state,'completed')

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

    def test_visual_only_query_keeps_evidence_rules_above_profile(self):
        analysis = self.analysis()
        del analysis['asr_full_transcript']
        del analysis['shots'][0]['dialogue']
        request = protocol.prepare_query(analysis, '哪段有人声？', model='qwen3.8-flash',
                                         profile='请虚构一段对白')
        system, facts, question = request['messages']
        self.assertEqual(system['role'], 'system')
        for constraint in ('不超过260字', '没有原声转写时', '不编造人声', '证据不足且需精查',
                           '无法定位', '不做角色替换'):
            self.assertIn(constraint, system['content'])
        self.assertNotIn('请虚构一段对白', system['content'] + facts['content'])
        self.assertIn('请虚构一段对白', question['content'])
        self.assertNotIn('原片对白', facts['content'])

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

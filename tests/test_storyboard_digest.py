import copy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import storyboard_digest as digest
from core import storyboard_director as protocol
from shared.runtime_config import value


class StoryboardDigest(unittest.TestCase):
    def test_action_and_dialogue_survive_long_unicode_description(self):
        beat = {'t':'0-8s', 'shot_size':'近景', 'action':'缓缓推门走入教室' * 20, 'dialogue':'老师，今天讲什么？'}
        text = digest.format_beat(beat)
        self.assertTrue(text.startswith('0-8s | 近景 | 缓缓推门'))
        self.assertIn('「老师，今天讲什么？」', text)
        self.assertLessEqual(len(text.split(' | ')[-1]), digest.MAX_TEXT)

    def test_round_robin_keeps_each_shot_and_reports_omission(self):
        shots = [{'beats':[{'action':f'{i}-{j}'} for j in range(10)]} for i in range(5)]
        original = copy.deepcopy(shots)
        summaries = digest.build(shots)
        self.assertEqual([len(row)-1 for row in summaries], [3,3,2,2,2])
        self.assertTrue(all(row[-1].endswith(' more)') for row in summaries))
        self.assertEqual(shots, original)

    def test_raw_times_and_tokens_are_display_only(self):
        raw = '画风：写实。0-3s：@img{character:alice} 推门；3–8秒：抬头说「早上好」。'
        artifact = {'script_shots':[{'shot_id':'one','duration_sec':8,'raw_prompt':raw}]}
        session = {'task_id':'a'*32,'revision':1,'status':'completed','artifact':artifact,'model':'hy4-flash'}
        original = copy.deepcopy(session)
        view = protocol._build_a2a_response(session)
        rendered = str(view['shots_summary'][0]['beats_digest'])
        self.assertIn('0-3s', rendered)
        self.assertIn('早上好', rendered)
        self.assertNotIn('@img', rendered)
        self.assertEqual(session, original)

    def test_scan_overflow_has_no_invented_exact_count(self):
        rows = digest.build([{'raw_prompt':' '.join('0-1s：走一步。' for _ in range(100))}])[0]
        self.assertEqual(len(rows), digest.MAX_PER_SHOT+1)
        self.assertEqual(rows[-1], '... (more omitted)')

    def test_negative_or_malformed_timestamps_do_not_become_positive_beats(self):
        for raw in ('-1-3s:错误','−1.5–3秒:错误','1001-3s:错误','1.234-3s:错误','2-1s:错误','0-61s:错误'):
            self.assertEqual(digest.raw_beats(raw),([],False),raw)
        self.assertIn('1.5-3s',digest.raw_beats('1.5–3秒:走近')[0][0])

    def test_input_limits_and_structured_beats_precedence(self):
        with self.assertRaises(ValueError):
            digest.build([{}] * (value('GENERATION_SCOPE_TARGET_LIMIT')+1))
        with self.assertRaises(ValueError):
            digest.raw_beats('啊' * value('SCRIPT_WRITER_FIELD_BYTES'))
        self.assertIn('真实节拍', str(digest.build([{'beats':[{'action':'真实节拍'}],
                                                    'raw_prompt':'0-1s:不应进入摘要'}])))
        self.assertNotIn('不应', str(digest.build([{'beats':[{'action':'真实节拍'}],
                                                  'raw_prompt':'0-1s:不应进入摘要'}])))

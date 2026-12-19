"""Fixed-source dialogue timing examples and Xiaobai timeline invariants."""
from copy import deepcopy
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'experiments/video-agent'))
from core import orchestrator as director, subtitle_timing as timing
from core.shot_compiler import _subtitle_turns


def cue(sid, start, end, text):
    return dict(shot_id=sid, start_ms=start, end_ms=end, text=text)


class SubtitleTiming(unittest.TestCase):
    def test_ordinary_colons_urls_ratios_and_chained_speakers(self):
        for text in ('价格：10元', 'https://example.org/a/b', '16／9', '1 / 3', '出厂日期：昨天。'):
            self.assertEqual(_subtitle_turns(text), [text])
        for sep in (' / ', '／', '\n'):
            self.assertEqual(_subtitle_turns(f'甲：Slot_Host：出发！{sep}乙：好！'), ['出发！', '好！'])

    def test_bound_input_and_expansion_before_fuzzy_matching(self):
        for raw in (' ' * 16385, '甲：啊！ / ' * 2050, 'Slot_A：' * 8 + '甲'):
            with self.assertRaises(ValueError):
                _subtitle_turns(raw)
        with self.assertRaises(ValueError):
            timing._split_and_clean_subtitle_entries([cue('s',0,500,'甲：走！ / 乙：好！')], limit=1)
        with self.assertRaises(ValueError):
            timing._build_shot_subtitle_entries('s', '你好', 0, 4000, [{}]*1025)

    def test_manual_and_generated_expansion_limits_before_saving(self):
        pair = cue('s',0,500,'甲：走！ / 乙：好！')
        timing._check_subtitle_entries([pair] * 512)
        for entries in ([pair] * 513, [dict(pair, shot_id=str(i)) for i in range(2049)],
                        [{'text':'啊' * 16385}], [None], {'text':'甲'}):
            with self.assertRaises(ValueError):
                timing._check_subtitle_entries(entries)
        accepted = [pair] * timing.MAX_SUBTITLES
        with self.assertRaises(ValueError):
            timing._extend_subtitles(accepted, [pair])
        self.assertEqual(len(accepted), timing.MAX_SUBTITLES)

    def test_split_structured_turns_and_preserve_short_windows(self):
        lines = [{'role':'甲','content':'早上好。'}, {'speaker':'乙','text':'好。'}]
        beats = [{'t':'0-2s','dialogue':'甲：早上好。'}, {'t':'2-6s','dialogue':'乙：好。'}]
        self.assertEqual(timing._build_shot_subtitle_entries('s', lines, 6250, 11750, beats),
                         [cue('s',6250,8000,'早上好。'), cue('s',8000,11750,'好。')])
        self.assertEqual(timing._split_and_clean_subtitle_entries([cue('s',10,110,'甲：走！ / 乙：好！')]),
                         [cue('s',10,60,'走！'), cue('s',60,110,'好！')])

    def test_scaled_sparse_beat_and_contiguous_silent_tail(self):
        turns = [cue('s',6250,11750,'右边！')]
        shot = {'duration_sec':12, 'shot_spec':{'beats':[{'t':'3.5-5.5s','dialogue':'右边！'}]}}
        timing._align_subtitle_turns(turns, shot, [], 6000, 6000)
        self.assertEqual(turns, [cue('s',7750,8750,'右边！')])
        turns = [cue('s',6250,8000,'对不起。'), cue('s',8000,11750,'没关系。')]
        shot = {'duration_sec':6, 'beats':[{'t':'0-2s','dialogue':'甲：对不起。'},
                {'t':'2-4s','dialogue':'乙：没关系。'},{'t':'4-6s','dialogue':''}]}
        timing._align_subtitle_turns(turns, shot, [], 6000, 6000)
        self.assertEqual(turns[1], cue('s',8000,10000,'没关系。'))

    def test_qc_must_belong_to_same_run_and_take_despite_workspace_change(self):
        sr = {'shot_id':'s','shot_state':'generate','src':'/w1/runs/r/take2/clip.mp4',
              'speed_factor':2,'out_sec':3}
        report = {'target_kind':'shot_generated','shot_id':'s','run_id':'r',
                  'video_path':'/w2/runs/r/take2/clip.mp4',
                  'audio_and_lipsync':{'asr_segments':[{'start':1,'end':2,'text':'出发'}]}}
        stale = {**report, 'video_path':'/w1/runs/r/take1/clip.mp4'}
        foreign = {**report, 'run_id':'elsewhere'}
        self.assertEqual(timing._shot_asr_cues([foreign,stale], sr, '', run_id='r'), [])
        self.assertEqual(timing._shot_asr_cues([report,stale], sr, '', run_id='r'), [cue('s',500,1000,'出发')])
        for extra in ({'source_fallback':True}, {'shot_state':'reuse_clean'}):
            self.assertEqual(timing._shot_asr_cues([report], {**sr,**extra}, '', run_id='r'), [])

    def test_ordered_split_asr_never_rewrites_script(self):
        turns = [cue('s',0,5000,'一起去看看！')]
        heard = [cue('s',1000,1300,'一起'), cue('s',1400,2200,'去看看')]
        timing._align_subtitle_turns(turns, {}, heard, 0, 5000)
        self.assertEqual(turns, [cue('s',1000,2200,'一起去看看！')])

    def test_reorder_remove_skip_restore_preserve_all_turns_gaps_and_titles(self):
        for relative in (False, True):
            for action in ('remove_shots', 'reorder_shots', 'shot_states'):
                with self.subTest(relative=relative, action=action):
                    offset = 0 if relative else 6000
                    title = cue(None,0,800,'标题')
                    state = {'video_shots':[{'shot_id':sid,'duration_sec':6,'shot_state':'reuse_clean',
                                            'source_clip_local':'video'} for sid in ('a','b')],
                             'subtitles':[cue('a',250,1750,'第一句'), cue('b',offset+1100,offset+1900,'第二句'),
                                          cue('b',offset+2800,offset+3900,'第三句'), title]}
                    payload = {'remove_shots':{'shot_id':'a'}, 'reorder_shots':{'order':['b','a']},
                               'shot_states':{'a':'skip'}}[action]
                    director._apply_patch_stage_in_memory(state, {}, action, payload)
                    def reply():
                        return [it for it in state['subtitles'] if it['shot_id'] == 'b']
                    self.assertEqual(reply(), [cue('b',1100,1900,'第二句'), cue('b',2800,3900,'第三句')])
                    self.assertIn(title, state['subtitles'])
                    if action == 'shot_states':
                        director._apply_patch_stage_in_memory(state, {}, action, {'a':'reuse_clean'})
                        self.assertEqual(reply(), [cue('b',7100,7900,'第二句'), cue('b',8800,9900,'第三句')])

    def test_duration_change_converts_relative_cues_once_and_keeps_new_absolute_ones(self):
        original = [cue('b',1100,1900,'甲'), cue('b',2700,3400,'乙')]
        fresh = cue('a',250,3750,'新')
        state = {'video_shots':[{'shot_id':sid,'duration_sec':4,'shot_state':'generate'} for sid in ('a','b')],
                 'subtitles':[fresh, *original]}
        director._sync_edited_durations(state, {'a':(0,6000),'b':(6000,12000)}, original)
        self.assertEqual(state['subtitles'], [cue('a',250,3750,'新'), cue('b',4733,5267,'甲'), cue('b',5800,6267,'乙')])

    def test_edit_regenerates_linked_lines_without_replacing_independent_hook(self):
        old = '甲：走！\n乙：好！'
        state = {'video_shots':[{'shot_id':'s','shot_state':'generate','duration_sec':6,
                                'speakers':['甲','乙'],'prompt':old}],
                 'script_doc':{'shots_outline':[{'shot_id':'s','dialogue':old}]},
                 'subtitles':[cue('s',250,2500,'走！'),cue('s',2500,5750,'好！')]}
        manual = deepcopy(state)
        manual['subtitles'] = [cue('s',200,800,'独立标题')]
        for target, expected in ((manual,['独立标题']), (state,['出发！','好的！'])):
            director._edit_script_dialogue(target, [{'shot_id':'s','dialogue':'甲：出发！\n乙：好的！'}])
            self.assertEqual([x['text'] for x in target['subtitles']], expected)


if __name__ == '__main__':
    unittest.main()

"""Assemble owned clips through the existing Media compiler and inspect both caption formats."""
import hashlib
import json
from pathlib import Path
import subprocess
import unittest

import check_post_audio_availability as fixtures
from scripts.real_machine_hooks import DirectToolEvidence


class PostSubtitleTiming(unittest.TestCase):
    def setUp(self):
        fixtures.PostAudioAvailability.setUp(self)
        self.digest = hashlib.sha256(self.fixture.clip.read_bytes()).digest()
        self.evidence = self.enterContext(DirectToolEvidence(
            self._testMethodName, {'execution_id':self.fixture.run}
        ))
        self.renders = []

    def tearDown(self):
        expected = {'test_multi_turn_explicit_and_fallback_reach_srt_ass_and_video':2,
                    'test_absolute_relative_and_explicit_full_shot_windows_override_beats':3}.get(self._testMethodName, 1)

        def routing():
            self.assertEqual([call['name'] for call in self.evidence.calls], ['post_assemble'] * expected)
            self.assertTrue(all(call['outcome'] == 'completed' for call in self.evidence.calls))
            return {'matched_count':len(self.evidence.calls), 'expected_count':expected}

        def duplicates():
            self.assertEqual(self.renders, [1] * expected)
            return {'submit_count':sum(self.renders), 'expected_count':expected}

        def identity():
            self.assertEqual(hashlib.sha256(self.fixture.clip.read_bytes()).digest(), self.digest)
            return {'matched_count':1, 'expected_count':1}

        self.evidence.assertion('dedicated_tools_first', routing)
        self.evidence.assertion('no_duplicate_side_effects', duplicates)
        self.evidence.assertion('original_identity_preserved', identity)

    def render(self, *, entries=None, dialogue='', beats=None, override=None, segments=None, planned=1.5, preset=None, stale=False):
        presets = self.root / 'templates/shared_assets/editing_presets.json'
        data = json.loads(presets.read_text())
        data['presets'][0].update(preset or {}, burn_subtitles=True)
        presets.write_text(json.dumps(data))
        def assemble():
            return self.fixture.execute('''
from core.orchestrator import load_run_state, save_run_state
from core.post_assemble import post_assemble
state = load_run_state(args['run'])
state['video_shots'] = [state['video_shots'][0], {'shot_id':'reply','shot_state':'generate',
    'generated_local_path':args['clip'],'duration_sec':args['planned'],
    'dialogue_text':args['dialogue'],'beats':args['beats']}]
state['post_assembly'].update(expect_audio=False, sfx_cues=[])
state['subtitles'] = args['entries']
state['blueprint_title'] = '城市日记 100%：雨后的第一场日落'
state['qc_reports'] = [{'target_kind':'shot_generated', 'run_id':args['run'], 'shot_id':'reply',
    'video_path': args['clip'], 'tech_checks':{'media_sha256':args['digest']}, 'audio_and_lipsync':{'asr_segments':args['segments']}}]
save_run_state(state)
before = len(state['post_outputs'])
report = post_assemble(args['run'], profile_resolution='480p', subtitles_override=args['override'])
after = load_run_state(args['run'])['post_outputs']
assert after[-1]['output_video'] == report['output_video']
print(json.dumps([report, len(after)-before]))
''', entries=entries or [], dialogue=dialogue, beats=beats or [], override=override,
                segments=segments or [], planned=planned, digest='0'*64 if stale else self.digest.hex())

        report, published = self.evidence.call('post_assemble', assemble, lambda result: {
            'result_category':'completed', 'result_count':result[0]['subtitle_count']})
        self.renders.append(published)
        self.assertEqual(report['run_id'], self.fixture.run)
        for key in ('output_video', 'srt_file', 'ass_file'):
            self.assertTrue(Path(report[key]).resolve().is_relative_to(self.fixture.run_root.resolve()))
        self.assertTrue(Path(report['output_video']).is_file())
        srt = Path(report['srt_file']).read_text()
        ass = Path(report['ass_file']).read_text()
        self.assertEqual(ass.count('Dialogue: '), report['subtitle_count'])
        self.assertEqual(srt.count(' --> '), report['subtitle_count'])
        self.assertEqual(bool(report['burned_overlays']), bool(report['subtitle_count']))
        return report, srt, ass

    def test_multi_turn_explicit_and_fallback_reach_srt_ass_and_video(self):
        for source in ('explicit', 'shot_dialogue'):
            with self.subTest(source=source):
                text = '甲：右边！ / 乙：看到了！'
                entries = [{'shot_id':'reply','text':text}] if source == 'explicit' else []
                report, srt, ass = self.render(entries=entries, dialogue=text.replace(' / ', '\n'))
                self.assertEqual(report['subtitle_source'], source)
                self.assertEqual(report['subtitle_count'], 2)
                for output in (srt, ass):
                    self.assertIn('右边！', output)
                    self.assertIn('看到了！', output)
                    self.assertNotIn('甲：', output)
                    self.assertNotIn('乙：', output)

    def test_sparse_beat_scales_to_rendered_shot_and_preserves_silent_tail(self):
        report, srt, _ = self.render(planned=3, dialogue='甲：右边！',
                                    beats=[{'t':'0.5-1.5s','dialogue':'右边！'}])
        self.assertEqual(report['subtitle_count'], 1)
        self.assertIn('00:00:01,750 --> 00:00:02,250\n右边！', srt)

    def test_matching_asr_wins_without_replacing_script(self):
        _, srt, _ = self.render(dialogue='甲：右边！', beats=[{'t':'0-1s','dialogue':'右边！'}],
                                segments=[{'start':0.7,'end':1.2,'text':'右边'}])
        self.assertIn('00:00:02,200 --> 00:00:02,700\n右边！', srt)

    def test_same_path_wrong_digest_uses_beats_without_old_voice(self):
        _, srt, _ = self.render(planned=3, dialogue='甲：右边！', stale=True,
                                beats=[{'t':'0.5-1.5s','dialogue':'右边！'}],
                                segments=[{'start':0.7,'end':1.2,'text':'右边'}])
        self.assertIn('00:00:01,750 --> 00:00:02,250\n右边！', srt)
        self.assertNotIn('00:00:02,200', srt)

    def test_absolute_relative_and_explicit_full_shot_windows_override_beats(self):
        for start, end in ((1800,2300),(300,800),(1500,3000)):
            with self.subTest(start=start):
                cue = [{'shot_id':'reply','start_ms':start,'end_ms':end,'text':'右边！'}]
                kwargs = {'override':cue} if start == 1500 else {'entries':cue}
                _, srt, _ = self.render(beats=[{'t':'0-1s','dialogue':'右边！'}], **kwargs)
                timing = ('00:00:01,500 --> 00:00:03,000' if start == 1500 else
                          '00:00:01,800 --> 00:00:02,300')
                self.assertIn(timing, srt)

    def test_chinese_banner_and_wrapped_subtitles_are_visible_in_actual_frames(self):
        report, srt, _ = self.render(dialogue='乙：今天放晴了！',
                                    preset={'wrapper_mode':'16:9_centered_in_9:16'})
        self.assertEqual((report['width'], report['height']), (540,960))
        self.assertEqual(report['burned_overlays'], ['libass','douyin_hook_banner'])
        self.assertIn('今天放晴了！', srt)
        frame = subprocess.run(['ffmpeg','-v','error','-threads','1','-ss','2','-i',report['output_video'],
                                '-frames:v','1','-threads','1','-f','rawvideo','-pix_fmt','rgb24','-'],
                               capture_output=True, check=True, timeout=15).stdout
        self.assertEqual(len(frame), 540*960*3)
        band = 540*180*3
        self.assertGreater(sum(r > 180 and g > 150 and b < 90
                               for r,g,b in zip(frame[:band:3],frame[1:band:3],frame[2:band:3])), 80)
        self.assertGreater(sum(min(r,g,b) > 170 for r,g,b in
                               zip(frame[-band::3],frame[-band+1::3],frame[-band+2::3])), 30)

    def test_cctv_timestamp_and_dialogue_share_one_output(self):
        report, srt, _ = self.render(dialogue='甲：下雨了。', preset={'visual_fx':{'cctv_timestamp':True}})
        self.assertEqual(report['burned_overlays'], ['libass','cctv_timestamp'])
        self.assertIn('下雨了。', srt)

    def test_empty_override_does_not_reintroduce_fallback_captions(self):
        report, srt, _ = self.render(override=[], dialogue='甲：不要烧录')
        self.assertEqual(report['subtitle_count'], 0)
        self.assertFalse(srt.strip())


if __name__ == '__main__':
    unittest.main()

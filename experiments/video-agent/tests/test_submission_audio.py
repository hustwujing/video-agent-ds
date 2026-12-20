import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core import orchestrator
from scripts.real_machine_hooks import DirectToolEvidence
from core.executor import _format_prompt_for_video_model, _submission_prompt


class SubmissionAudioTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        run_root = patch.object(orchestrator, "RUNS_ROOT", Path(folder.name))
        run_root.start()
        self.addCleanup(run_root.stop)
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName, {'execution_id': Path(folder.name).name}))
        self.runs = []
        self.checked = []

    def tearDown(self):
        routes = {
            'test_custom_prompt_with_structured_audio_on_create_edit_and_repair':'pwwwssw',
            'test_edit_embedded_speech_without_rewriting_the_same_text_on_screen':'pwswww',
            'test_inline_voice_direction_does_not_repeat_a_scripted_line':'pwpw',
            'test_compiled_music_only_and_on_screen_lyrics':'pw',
            'test_audio_disabled_and_reference_validation_at_submit':'pwpw',
            'test_subtitle_hook_does_not_become_dialogue':'psw',
        }
        expected = routes[self._testMethodName]
        def route():
            names = {'p':'init_run_plan','s':'patch_run_stage','w':'submission_prompt'}
            self.assertEqual([c['name'] for c in self.trace.calls], [names[k] for k in expected])
            return dict(matched_count=len(expected))
        def identity():
            self.assertEqual(set(self.runs), {r for r, _ in self.checked})
            for run, shot in self.checked:
                saved = orchestrator.load_run_state(run)
                self.assertEqual((saved['run_id'], saved['video_shots'][0]['shot_id']), (run, shot))
            return dict(matched_count=len(self.checked))
        def unique():
            files = [path.parent.name for path in orchestrator.RUNS_ROOT.glob('*/run_state.json')]
            self.assertCountEqual(files, self.runs)
            self.assertEqual(len(set(files)), expected.count('p'))
            return dict(resource_count=len(files))
        self.trace.assertion('dedicated_tools_first', route)
        self.trace.assertion('original_identity_preserved', identity)
        self.trace.assertion('no_duplicate_side_effects', unique)

    def change(self, run, stage, payload):
        state = self.trace.call('patch_run_stage', lambda: orchestrator.patch_run_stage(run, stage, payload),
                                lambda result: dict(result_category=stage, result_revision=result['plan_version']))
        self.assertEqual(state['run_id'], run)
        return state

    def plan(self, **shot):
        state = self.trace.call('init_run_plan',
            lambda: orchestrator.init_run_plan(blueprint_id='free_create',script_shots=[shot]),
            lambda result: dict(result_category='compiled', result_count=len(result['video_shots'])))
        self.runs.append(state['run_id'])
        return state

    def wire(self, state, *, missing=False):
        self.checked.append((state['run_id'], state['video_shots'][0]['shot_id']))
        def compile_request():
            if missing:
                with self.assertRaisesRegex(ValueError, '参考音频1'):
                    self.format_prompt(state)
                return None
            return self.format_prompt(state)
        return self.trace.call('submission_prompt', compile_request,
            lambda value: dict(result_category='input_rejected' if value is None else 'compiled',
                               result_count=int(bool(value))))

    def format_prompt(self, state):
        shot = state["video_shots"][0]
        route = shot["adapter_routes"]["primary"]
        return _format_prompt_for_video_model(
            _submission_prompt(shot, [], [], state, has_ref_video=False),
            route["model"], route["params"]["generate_type"],
        )

    def test_custom_prompt_with_structured_audio_on_create_edit_and_repair(self):
        state = self.plan(prompt="雨滴落在窗台。", dialogue="明天还有雨吗？", voice_direction="放轻声音，保留雨声。")
        shot = state["video_shots"][0]
        for instruction in ("雨滴落在窗台。", "明天还有雨吗？", "放轻声音，保留雨声。"):
            self.assertEqual(self.wire(state).count(instruction), 1)
        self.assertEqual(shot["prompt"], "雨滴落在窗台。")

        state = self.change(state["run_id"], "script", {"items": [
            {"shot_id": shot["shot_id"], "new_dialogue": "天晴了。", "voice_direction": "只留钢琴伴奏。"}
        ]})
        state = self.change(state["run_id"], "qc_repair", {
            "shot_id": shot["shot_id"], "issue": "对白节奏", "dialogue": "终于放晴。", "voice_direction": "轻轻唱出。"
        })
        final = self.wire(state)
        self.assertEqual(final.count("终于放晴。"), 1)
        self.assertEqual(final.count("轻轻唱出。"), 1)
        for stale in ("明天还有雨吗", "放轻声音", "天晴了", "钢琴伴奏"):
            self.assertNotIn(stale, final)

    def test_edit_embedded_speech_without_rewriting_the_same_text_on_screen(self):
        state = self.plan(
            prompt="招牌写着“开门了”，店员说：“开门了”。",
            speaker="店员", dialogue="开门了",
        )
        self.assertEqual(self.wire(state).count("开门了"), 2)
        state = self.change(state["run_id"], "qc_repair", {
            "shot_id": "shot_01", "issue": "改词", "dialogue": "请进来",
        })
        self.assertIn("招牌写着“开门了”", self.wire(state))
        self.assertIn("店员说：“请进来”", self.wire(state))
        self.assertEqual(self.wire(state).count("请进来"), 1)

    def test_inline_voice_direction_does_not_repeat_a_scripted_line(self):
        for shot in ({"prompt": "空镜过道。"}, {"visual_action": "空镜过道。"}):
            state = self.plan(
                **shot,
                dialogue_lines=[{"speaker": "路人", "text": "借过一下"}],
                voice_direction="路人以自然口语轻声说出『借过一下』",
            )
            self.assertEqual(self.wire(state).count("借过一下"), 1)

    def test_compiled_music_only_and_on_screen_lyrics(self):
        state = self.plan(visual_action="右下角逐字显示歌词。", voice_direction="只有钢琴与雨声。")
        final = self.wire(state)
        self.assertIn("右下角逐字显示歌词", final)
        self.assertIn("只有钢琴与雨声", final)
        self.assertTrue(state["video_shots"][0]["adapter_routes"]["primary"]["params"]["sound"])
        for conflict in ("无字幕", "无画面字幕", "纯清晰人声", "口型自然同步"):
            self.assertNotIn(conflict, final)

    def test_audio_disabled_and_reference_validation_at_submit(self):
        shot = dict(prompt="扫过空街。", voice_direction="参照[参考音频1]。", dialogue="雨停了。")
        muted = self.plan(**shot, enable_audio=False)
        self.assertEqual(self.wire(muted), "扫过空街。")
        self.assertIsNone(self.wire(self.plan(**shot, enable_audio=True), missing=True))

    def test_subtitle_hook_does_not_become_dialogue(self):
        state = self.plan(visual_action="全景。", voice_direction="远处有音乐。")
        state = self.change(state["run_id"], "script", {
            "items": [{"shot_id": "shot_01", "visual_action_note": "空镜。", "subtitle_hook": "一年前"}]
        })
        self.assertEqual(state["subtitles"][0]["text"], "一年前")
        self.assertNotIn("一年前", self.wire(state))


if __name__ == '__main__':
    unittest.main(verbosity=2)

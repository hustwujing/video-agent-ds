"""Exact offline material view; only compile plans. No media submissions."""
import unittest
import sys
import uuid
from pathlib import Path
from scripts.real_machine_hooks import DirectToolEvidence

root = Path(__file__).resolve().parents[1]/'experiments/video-agent'
sys.path.extend([str(root),str(root/'tests')])
from unittest.mock import patch

from core.loader import TEMPLATES_ROOT, load_blueprint, load_shared_assets
from core.orchestrator import init_run_plan
from exact_algorithm_fixture import bind_exact_algorithm_fixture


class PlanAudio(unittest.TestCase):
    def setUp(self):
        bind_exact_algorithm_fixture(self)
        self.trace = self.enterContext(DirectToolEvidence(self._testMethodName,{'execution_id':uuid.uuid4().hex}))
        self.plans = []
        self.mv = dict(blueprint_id="bp_feifan_zhi_ai", variant_id="chorus_highlight_6shot",
                       slots={"Slot_A": "char_naiwa", "Slot_B": "char_doubao"}, max_shots=2)
        self.talk = dict(blueprint_id="bp_huaqiang_maigua", variant_id="shell_rewrite_prop",
                         slots={"Slot_Buyer": "char_naiwa"})

    def compile(self, **args):
        self.assertIs(args['_persist'],False)
        plan = self.trace.call('init_run_plan',lambda:init_run_plan(**args),
            lambda state:dict(result_category='compiled',result_count=len(state['video_shots'])))
        self.plans.append(plan)
        return plan

    def tearDown(self):
        count = {'test_dialogue_in_either_segment':3,'test_silent_rewrite':2,
                 'test_explicit_preset_priority':2,'test_second_segment_signal_survives_mix':1}[self._testMethodName]
        def route():
            names = ['init_run_plan']*count
            if self._testMethodName=='test_second_segment_signal_survives_mix':
                names.append('post_assemble')
            self.assertEqual([row['name'] for row in self.trace.calls],names)
            return dict(matched_count=len(names),expected_count=len(names))
        def effects():
            self.assertEqual(len(self.plans),count)
            self.assertFalse(any(shot.get('active_task_id') or shot.get('attempts')
                                 for state in self.plans for shot in state['video_shots']))
            return dict(submit_count=0,expected_count=0)
        def identity():
            for state in self.plans:
                ids = [shot['shot_id'] for shot in state['video_shots']]
                self.assertTrue(ids)
                self.assertEqual(len(ids),len(set(ids)))
                self.assertIn(state['editing_preset_id'],load_shared_assets()['editing_presets'])
            return dict(matched_count=len(self.plans),expected_count=count)
        self.trace.assertion('dedicated_tools_first',route)
        self.trace.assertion('no_duplicate_side_effects',effects)
        self.trace.assertion('original_identity_preserved',identity)

    def test_dialogue_in_either_segment(self):
        presets = load_shared_assets()["editing_presets"]
        for segments in ([self.mv, self.talk], [self.talk, self.mv], [self.mv, dict(self.mv, enable_audio=True)]):
            with self.subTest(first=segments[0]["blueprint_id"]):
                state = self.compile(segments=segments, _persist=False)
                rule = presets[state["editing_preset_id"]]["audio_mix"]["mix_rule"]
                if rule == "inherit_template":
                    rule = state["post_assembly"]["audio_mix_rule"]
                self.assertIn(rule, {"人声压低背景音", "等音量叠加"})

    def test_explicit_preset_priority(self):
        mute = "edit_mv_beat_sync"
        segments = [self.talk, dict(self.mv, editing_preset_id=mute)]
        self.assertEqual(self.compile(segments=segments, _persist=False)["editing_preset_id"], mute)
        keep = "edit_comic_drama_landscape"
        state = self.compile(segments=segments, editing_preset_id=keep, _persist=False)
        self.assertEqual(state["editing_preset_id"], keep)

    def test_silent_rewrite(self):
        args = dict(blueprint_id=self.talk["blueprint_id"], variant_id=self.talk["variant_id"],
                    slot_args=self.talk["slots"], _persist=False)
        baseline = self.compile(**args)
        self.assertTrue(any(s["generation_mode"] == "多图配干声重拍" for s in baseline["video_shots"]))
        bp = load_blueprint(args["blueprint_id"])
        seller = next(a for a in bp["reference_assets"]["scene_and_prop_kit"] if a["asset_code"] == "AUD_NPC_SELLER")
        with patch.dict(seller, local_path=None), patch("core.orchestrator.load_blueprint", return_value=bp):
            state = self.compile(**args, enable_audio=False)
        self.assertEqual(state["post_assembly"]["audio_mix_rule"], "静音原视频声音")
        self.assertFalse(any(a.get("asset_type") == "配角干声" for a in state["missing_assets"]))
        shots = [s for s in state["video_shots"] if s["shot_state"] == "generate"]
        self.assertTrue(shots)
        for s in shots:
            self.assertNotEqual(s["generation_mode"], "多图配干声重拍")
            self.assertFalse(s["ref_audios"])
            self.assertFalse(s["shot_spec"]["audio_enabled"])
            self.assertFalse(s["shot_spec"]["dialogue_goal"])
            self.assertFalse(s["adapter_routes"]["primary"]["params"].get("sound"))
            self.assertNotIn("【台词与声音】", s["prompt"])


    def test_second_segment_signal_survives_mix(self):
        import array
        import math
        import subprocess
        from check_post_audio_expectation import PostAudioExpectation

        fixture = PostAudioExpectation()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.env["VIDEO_AGENT_TEMPLATES_ROOT"] = str(TEMPLATES_ROOT)
        plan = self.compile(segments=[self.mv, self.talk], _persist=False)
        voice = fixture.run_root / "voice.mp4"
        score = fixture.run_root / "score.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-i", str(fixture.clip), "-f", "lavfi", "-i",
                        "sine=frequency=960:duration=1.5", "-map", "0:v", "-map", "1:a", "-c:v", "copy",
                        "-c:a", "aac", str(voice), "-f", "lavfi", "-i", "sine=frequency=320:duration=3", "-map", "2:a",
                        str(score)], check=True, timeout=20, capture_output=True)
        result = self.trace.call('post_assemble',lambda:fixture.execute("""
from core.orchestrator import load_run_state, save_run_state
from core.post_assemble import post_assemble
state = load_run_state(args['run'])
state.update(editing_preset_id=args['preset'], aspect_ratio='4:3', resolution='480p',
    video_shots=[dict(shot_id='shot'+str(i), shot_state='reuse_clean', source_clip_local=path,
        duration_sec=1.5, timeline_start_ms=1500*i, timeline_end_ms=1500*(i+1))
        for i,path in enumerate([args['clip'],args['voice']])],
    post_assembly=dict(duration_align_mode='保留生成原时长', audio_mix_rule=args['rule'],
        aligned_audio_track={'local_path':args['score']}, sfx_cues=[]))
save_run_state(state)
report=post_assemble(args['run'],profile_resolution='480p')
print(json.dumps(report))
""", preset=plan["editing_preset_id"], rule=plan["post_assembly"]["audio_mix_rule"],
            voice=str(voice), score=str(score)),lambda result:dict(result_category="mixed",result_count=int(result["bgm_applied"])))
        self.assertTrue(result["bgm_applied"])
        pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", result["output_video"], "-t", "3",
                              "-ac", "1", "-ar", "8000", "-f", "s16le", "-"],
                             check=True, timeout=20, capture_output=True).stdout
        samples = array.array("h", pcm)

        def amplitude(start, hz):
            window = samples[start:start+4000]
            self.assertEqual(len(window), 4000)
            step = 2 * math.pi * hz / 8000
            return abs(sum(x * complex(math.cos(step*i), math.sin(step*i))
                           for i, x in enumerate(window))) / len(window)

        self.assertGreater(amplitude(4000, 320), 50)
        self.assertGreater(amplitude(16000, 960), max(50, amplitude(4000, 960)*10))


if __name__ == "__main__":
    unittest.main()

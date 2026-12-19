"""Offline screenplay contract tests independent of the model gateway."""
import unittest
from copy import deepcopy
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "experiments/video-agent"))

from core.script_validation import prepare_video_script, validate_script_artifact, validate_writer_brief


class ScriptValidationTests(unittest.TestCase):
    def setUp(self):
        self.brief = {
            "production_mode": "video", "duration_sec": 10, "aspect_ratio": "9:16",
            "cast_assets": [{"slot_id": "A", "name": "小安"}],
        }
        self.art = {
            "script_doc": {"title": "等一下", "concept_direction": "倒计时的误会",
                           "video_specs": {"duration_sec": 10, "aspect_ratio": "9:16"}},
            "characters_bible": [{"slot_id": "A", "name": "小安"}],
            "scenes": [{"scene_id": "s1", "est_duration_sec": 10, "action_beat": "指着计时器",
                        "present_slots": ["A"], "dialogue_lines": [
                            {"slot_id": "A", "line_id": "l1", "text": "小安：记住：还没到呢。"},
                        ]}],
        }

    def test_normalize_id_and_dialogue_without_mutating_input(self):
        self.art["scenes"][0]["est_duration_sec"] = 5
        self.art["scenes"].append(deepcopy(self.art["scenes"][0]))
        self.art["script_confirmed"] = True
        self.art["script_doc"]["shots_outline"] = ["fake"]
        art, warnings = validate_script_artifact(self.art, self.brief)
        self.assertEqual(len(warnings), 2)
        self.assertNotIn("script_confirmed", art)
        self.assertNotIn("shots_outline", art["script_doc"])
        self.assertEqual(len({s["scene_id"] for s in art["scenes"]}), 2)
        self.assertEqual(len({s["dialogue_lines"][0]["line_id"] for s in art["scenes"]}), 2)
        self.assertEqual(art["scenes"][0]["dialogue_lines"][0]["text"], "记住：还没到呢。")
        self.assertTrue(all("est_duration_sec" not in scene for scene in art["scenes"]))
        self.assertEqual(self.art["scenes"][0]["est_duration_sec"], 5)
        self.assertTrue(self.art["scenes"][0]["dialogue_lines"][0]["text"].startswith("小安"))

    def test_script_only_needs_no_duration_or_cast(self):
        art = {"script_doc": {"title": "静夜", "concept_direction": "天将破晓"},
               "scenes": [{"action_beat": "最后一盏路灯熄灭。"}]}
        normalized, _ = validate_script_artifact(art, {"production_mode": "script"})
        self.assertFalse(normalized["scenes"][0]["dialogue_lines"])
        self.assertNotIn("video_specs", normalized["script_doc"])

    def test_bad_brief_fails_before_generation(self):
        for wrong in ("10", True, -1, 0, float("nan"), float("inf")):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                validate_writer_brief({"duration_sec": wrong})
        for value in (True, False, None):
            validate_writer_brief({"needs_storyboard": value})
        for value in (0, 1, "false", [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "needs_storyboard"):
                validate_writer_brief({"needs_storyboard": value})

    def test_only_video_without_storyboard_keeps_scene_durations(self):
        for settings in ({}, {"needs_storyboard": True}, {"needs_storyboard": None},
                         {"production_mode": "script"}, {"production_mode": "script", "needs_storyboard": False}):
            brief = {**self.brief, **settings}
            for duration in (None, 0, "错误", 1, 10):
                with self.subTest(settings=settings, duration=duration):
                    scene = self.art["scenes"][0]
                    if duration is None:
                        scene.pop("est_duration_sec", None)
                    else:
                        scene["est_duration_sec"] = duration
                    normalized, _ = validate_script_artifact(self.art, brief)
                    self.assertNotIn("est_duration_sec", normalized["scenes"][0])

    def test_video_always_requires_total_and_aspect_ratio(self):
        for storyboard in (True, False):
            for key in ("duration_sec", "aspect_ratio"):
                art = deepcopy(self.art)
                del art["script_doc"]["video_specs"][key]
                with self.subTest(storyboard=storyboard, key=key), self.assertRaisesRegex(ValueError, key):
                    validate_script_artifact(art, {**self.brief, "needs_storyboard": storyboard})

    def test_dialogue_tolerance_applies_once_to_all_scenes(self):
        self.art["scenes"][0]["dialogue_lines"][0]["text"] = "一二三四五"
        self.art["scenes"].append(deepcopy(self.art["scenes"][0]))
        policy = {"cjk_chars_per_sec": 1, "breathing_buffer_sec": 0.17}
        brief = {**self.brief, "dialogue_timing_policy": policy}
        validate_script_artifact(self.art, brief)
        policy["breathing_buffer_sec"] = 0.18
        with self.assertRaisesRegex(ValueError, "台词总用时.*超过总时长"):
            validate_script_artifact(self.art, brief)

    def test_dialogue_cannot_consume_time_for_quiet_scenes(self):
        self.art["scenes"][0]["dialogue_lines"][0]["text"] = "一二三四五六七八九十"
        brief = {**self.brief, "dialogue_timing_policy": {"cjk_chars_per_sec": 1, "breathing_buffer_sec": 0}}
        validate_script_artifact(self.art, brief)
        for extra in ({}, {"sound_mode": "silent_visual"}):
            self.art["scenes"][1:] = [{"action_beat": "灯灭", "dialogue_lines": [], **extra}]
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, "无对白场景"):
                validate_script_artifact(self.art, brief)
            with self.assertRaisesRegex(ValueError, "无对白场景"):
                prepare_video_script(self.art, brief)
            prepare_video_script(self.art, {**brief, "duration_sec": 11})

    def test_video_without_storyboard_checks_each_scene_and_sum(self):
        brief = {**self.brief, "needs_storyboard": False}
        first = self.art["scenes"][0]
        first.pop("est_duration_sec")
        with self.assertRaisesRegex(ValueError, "est_duration_sec"):
            validate_script_artifact(self.art, brief)
        for wrong in (0, -1, "10", True):
            first["est_duration_sec"] = wrong
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, "正数秒"):
                validate_script_artifact(self.art, brief)
        first["est_duration_sec"] = 8
        with self.assertRaisesRegex(ValueError, "场景时长合计"):
            validate_script_artifact(self.art, brief)
        first["est_duration_sec"] = 1
        self.art["scenes"].append({"action_beat": "灯灭", "est_duration_sec": 9})
        with self.assertRaisesRegex(ValueError, "超过场景时长"):
            validate_script_artifact(self.art, brief)
        validate_script_artifact(self.art, self.brief)

    def test_locked_style_and_audio_override_model_proposals(self):
        self.art["script_doc"]["video_specs"].update(style_name="写实", tone="阴森", enable_audio=True)
        self.art["scenes"][0]["dialogue_lines"] = []
        art, _ = validate_script_artifact(self.art, {
            **self.brief, "target_style": "水彩", "tone": "轻松", "enable_audio": False,
        })
        self.assertEqual(art["script_doc"]["video_specs"], {
            "duration_sec": 10, "aspect_ratio": "9:16", "style_name": "水彩", "tone": "轻松", "enable_audio": False,
        })
        for invalid in ({"sound_mode": "silent_visual", "enable_audio": True}, {"target_style": []},
                        {"target_shot_count": 0}, {"tone": 2}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_writer_brief(invalid)

    def test_transfer_strips_old_scene_times_and_checks_total(self):
        previous, _ = validate_script_artifact(self.art, {"production_mode": "script"})
        previous["script_doc"].pop("video_specs")
        previous["scenes"][0]["est_duration_sec"] = 1
        current, _ = prepare_video_script(previous, self.brief)
        self.assertEqual(current["script_doc"]["video_specs"], {"duration_sec": 10, "aspect_ratio": "9:16"})
        self.assertNotIn("est_duration_sec", current["scenes"][0])
        with self.assertRaisesRegex(ValueError, "台词总用时"):
            prepare_video_script(previous, {**self.brief, "duration_sec": 1})
        self.assertEqual(previous["scenes"][0]["est_duration_sec"], 1)
        self.assertNotIn("video_specs", previous["script_doc"])

    def test_retime_preserves_scene_order_and_dialogue(self):
        previous, _ = validate_script_artifact(self.art, {"production_mode": "script"})
        previous["scenes"].append({"scene_id": "s2", "action_beat": "门关了", "present_slots": [], "dialogue_lines": []})
        brief = {**self.brief, "needs_storyboard": False}
        current, _ = prepare_video_script(previous, brief)
        self.assertAlmostEqual(sum(scene["est_duration_sec"] for scene in current["scenes"]), 10)
        self.assertGreater(current["scenes"][0]["est_duration_sec"], current["scenes"][1]["est_duration_sec"])
        for scene in current["scenes"]:
            scene.pop("est_duration_sec")
        self.assertEqual(current, previous)
        with self.assertRaisesRegex(ValueError, "延长时长"):
            prepare_video_script(previous, {**brief, "duration_sec": 1})

    def test_safety_and_timing_contracts(self):
        invalid = [
            ({"present_slots": ["B"]}, "未知角色"),
            ({"dialogue_lines": [{"slot_id": "B", "text": "嗯"}]}, "未知角色"),
            ({"dialogue_lines": [{"slot_id": "A", "text": "Slot_Other：嗯"}]}, "不匹配"),
            ({"dialogue_lines": [{"slot_id": "A", "text": "嗯 / Yes"}]}, "双语"),
            ({"sound_mode": "silent_visual"}, "无声"),
            ({"action_beat": "指着@img{foo}。"}, "媒体绑定"),
            ({"action_beat": "[参考音频2]"}, "媒体绑定"),
            ({"dialogue_lines": [{"slot_id": "A", "text": "字" * 85}]}, "超过"),
        ]
        for patch, expected in invalid:
            with self.subTest(patch=patch), self.assertRaisesRegex(ValueError, expected):
                art = deepcopy(self.art)
                art["scenes"][0].update(patch)
                validate_script_artifact(art, self.brief)

    def test_locked_input(self):
        for patch in (
            {"locked_dialogue": [{"slot_id": "A", "text": "记住：到了。"}]},
            {"locked_dialogue": [{"slot_id": "A", "text": "记住：还没到呢。", "delivery": "voiceover"}]},
            {"aspect_ratio": "1:1"}, {"duration_sec": 15},
            {"cast_assets": [{"slot_id": "A", "name": "小白"}]},
        ):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                validate_script_artifact(self.art, {**self.brief, **patch})

    def test_scene_can_span_shots_and_voiceover_may_be_offscreen(self):
        self.art["scenes"][0]["present_slots"] = []
        self.art["scenes"][0]["dialogue_lines"][0]["delivery"] = "voiceover"
        validate_script_artifact(self.art, {**self.brief, "max_single_segment_sec": 4})

"""Regression tests for dynamic orchestrator: verifies all 3 compiled_plans bugs are fixed."""

from __future__ import annotations

import shutil
import os
import sys
import unittest
from pathlib import Path

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core.orchestrator import init_run_plan, patch_run_stage, run_dir_of


class TestOrchestratorV2(unittest.TestCase):
    def setUp(self) -> None:
        self._created_runs: list[str] = []

    def tearDown(self) -> None:
        for rid in self._created_runs:
            shutil.rmtree(run_dir_of(rid), ignore_errors=True)

    def _init(self, **kwargs):
        st = init_run_plan(**kwargs)
        self._created_runs.append(st["run_id"])
        return st

    def test_bug1_no_character_leak_in_maigua_dafeiyu_swap(self) -> None:
        st = self._init(
            blueprint_id="bp_huaqiang_maigua",
            variant_id="original_dub_swap",
            slot_args={"Slot_Buyer": "char_dafeiyu"},
        )
        shot_01 = st["video_shots"][0]
        self.assertIn("大肥鱼", shot_01["prompt"])
        self.assertNotIn("刘华强", shot_01["prompt"], "Unreplaced referenced_character_ids must NOT leak into swap prompt")
        self.assertNotIn("pending_upload://", shot_01["prompt"])

    def test_maigua_rewrite_binds_local_seller_voice_and_scene(self) -> None:
        st = self._init(
            blueprint_id="bp_huaqiang_maigua",
            variant_id="shell_rewrite_prop",
            slot_args={"Slot_Buyer": "char_doubao"},
            topic="二手矿卡改标的 AI 算力卡",
        )
        self.assertEqual(st["design_image_stage"], [])
        shot = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        self.assertTrue(any(r.get("asset_code") == "CH_NPC_01" for r in shot["ref_images"]))
        self.assertTrue(any(r.get("asset_code") == "AUD_NPC_SELLER" for r in shot["ref_audios"]))
        self.assertFalse(any(r.get("pack_id") == "char_doubao" for r in shot["ref_images"]))
        self.assertEqual(shot["depends_on_design_ids"], [])
        self.assertTrue(any(r.get("asset_code") == "SC01" and Path(r["local_path"]).is_file() for r in shot["ref_images"]))
        self.assertFalse(st["missing_assets"])
        self.assertNotIn("pending_upload://", shot["prompt"])

    def test_bug3_short_clip_dedup_and_variant_duration_alignment(self) -> None:
        st = self._init(
            blueprint_id="bp_trouble_maker",
            variant_id="chorus_5shot",
            slot_args={"Slot_Lead_A": "char_dafeiyu"},
        )
        shot_01 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_01")
        p_route = shot_01["adapter_routes"]["primary"]
        fb1_route = shot_01["adapter_routes"]["fallback_1"]
        self.assertEqual(p_route["model"], "paiwo-v7")
        self.assertEqual(fb1_route["model"], "wan-3.0-enhanced")
        self.assertNotEqual(
            p_route["model"],
            fb1_route["model"],
            "Fallback_1 must use a distinct provider model",
        )

        shot_08 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_08")
        self.assertEqual(shot_08["duration_sec"], 4.0, "Variant timeline duration (4.0s) must override base shot 9.0s")

    def test_v1_compat_feifan_hutao_clean_proportions_and_zero_cost_reuse(self) -> None:
        st = self._init(
            blueprint_id="bp_feifan_zhi_ai",
            variant_id="full_10shot",
            slot_args={"Slot_B": "char_genshin_hutao"},
        )
        # Shot 03 (pigeons + male lead only) must be auto reuse_clean ✦0
        shot_03 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_03")
        self.assertEqual(shot_03["shot_state"], "reuse_clean")
        self.assertEqual(st["summary"]["reuse_clean_shots"], 1)

        # Prompt must have clean [参考图1] binding, zero local:// URI, zero cross-template proportion leak
        shot_07 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        self.assertIn("[参考视频1]", shot_07["prompt"])
        self.assertIn("[参考图1]", shot_07["prompt"])
        self.assertNotIn("local://", shot_07["prompt"])
        self.assertNotIn("比黑西装绅士矮", shot_07["prompt"])

        # Toggle shot_02 to skip -> budget updates dynamically
        before_est = st["budget"]["total_estimated_credits"]
        st2 = patch_run_stage(st["run_id"], "shot_states", {"updates": {"shot_02": "skip"}})
        self.assertEqual(st2["summary"]["skip_shots"], 1)
        self.assertLess(st2["budget"]["total_estimated_credits"], before_est)
        self.assertGreater(st2["budget"]["saved_zero_cost_credits"], st["budget"]["saved_zero_cost_credits"])

    def test_dynamic_multistage_backfill_2c_and_class3(self) -> None:
        st_2c = self._init(
            blueprint_id="bp_feifan_parody_beat",
            variant_id="chorus_6beat",
            slot_args={"Slot_Char_A": "char_dafeiyu", "Slot_Char_B": "char_genshin_hutao"},
            max_shots=2,
        )
        beat_01 = st_2c["video_shots"][0]
        self.assertEqual(st_2c["design_image_stage"], [])
        self.assertEqual(beat_01["depends_on_design_ids"], [])
        self.assertEqual(beat_01["adapter_routes"]["primary"]["model"], "paiwo-v7")
        self.assertTrue(beat_01["ref_images"])
        self.assertNotIn("local://", beat_01["prompt"])
        self.assertNotIn("pending_upload://", beat_01["prompt"])
        self.assertNotIn("beat_10", st_2c["script_stage"]["prompt"])

        with self.assertRaisesRegex(ValueError,"至少一个"):
            patch_run_stage(st_2c["run_id"], "script", {"items": []})

        st_2c = patch_run_stage(
            st_2c["run_id"],
            "script",
            {
                "items": [
                    {
                        "beat_id": beat_01["shot_id"],
                        "keyframe_scene_desc": "细雨中的法式石板街边，大肥鱼举伞耍帅",
                        "motion_prompt": "大肥鱼耍帅滑倒被独角兽少女顺手糊了一脸花束",
                        "subtitle_hook": "装酷翻车现场！",
                    }
                ]
            },
        )
        self.assertFalse(st_2c["summary"]["script_filled"],"one populated shot must not complete a multi-shot script")
        self.assertTrue(st_2c["subtitles"])
        self.assertEqual(st_2c["design_image_stage"], [])
        self.assertIn("细雨中的法式石板街边", st_2c["video_shots"][0]["prompt"])

        st_2c = patch_run_stage(
            st_2c["run_id"],
            "add_ref_image",
            {
                "ref_id": "scene_rain_street",
                "title": "法式雨街共享场景图",
                "prompt": "法式二维绘本风细雨石板街空镜，无人物无文字",
                "require_source_refs": False,
                "bind_to_shots": [beat_01["shot_id"]],
            },
        )
        # The author only binds an identity. Verified delivery later binds its local Take.
        kf_ref = next(r for r in st_2c["video_shots"][0]["ref_images"] if r.get("stage_ref") == "design:scene_rain_street")
        self.assertFalse(kf_ref.get("local_path"))
        self.assertIn("scene_rain_street", st_2c["video_shots"][0]["depends_on_design_ids"])
        from direct_fixtures import fixture, state, update
        sample = state()
        sample["design_image_stage"][0]["design_id"] = "scene_rain_street"
        sample["video_shots"][0]["ref_images"] = [dict(kf_ref)]
        job, assets = fixture(sample)
        completed, files = update(sample, job, assets)
        bound = completed["video_shots"][0]["ref_images"][0]
        self.assertEqual(bound["local_path"], completed["design_image_stage"][0]["local_path"])
        self.assertEqual(list(files.values()), [assets["scene_rain_street"]["object_ref"]])

        # Class 3 sets 4-direction metadata cleanly and surfaces missing local scene views without leaking pending_upload://
        st_3 = self._init(blueprint_id="bp_dafeiyu_pet_comedy", variant_id="short_2scene")
        self.assertEqual(st_3["design_image_stage"], [])
        sc1 = st_3["video_shots"][0]
        self.assertTrue(sc1.get("scene_direction"))
        self.assertNotIn("pending_upload://", sc1["prompt"])

    def test_remote_character_with_empty_persona_can_bind_and_preview(self) -> None:
        from core.catalog import LocalCatalogProvider

        catalog = LocalCatalogProvider()
        char = catalog.get("character", "char_genshin_hutao")
        self.assertEqual(char["persona_summary"], "")
        url = char["primary_view"]["preview_url"]
        self.assertTrue(url.startswith("https://"))
        st = self._init(blueprint_id="bp_huaqiang_maigua", variant_id="shell_rewrite_prop",
                        slot_args={"Slot_Buyer": "char_genshin_hutao"}, topic="重复售出的座位票")
        self.assertIn("未预置角色人设卡", st["script_stage"]["prompt"])
        detail = next(c for c in st["bound_characters"] if c["pack_id"] == "char_genshin_hutao")
        self.assertEqual(detail["selected_view_url"], url)
        shot = next(s for s in st["video_shots"] if s["shot_id"] == "shot_03")
        self.assertTrue(any(r.get("uploaded_url") == url for r in shot["ref_images"]))
        self.assertNotIn(url, shot["prompt"])
        self.assertIn("重复售出的座位票", shot["prompt"])

    def test_short_parody_waits_for_keyframe_script(self) -> None:
        scripts = Path(os.environ["VIDEO_AGENT_TEMPLATES_ROOT"]) / "scripts"
        sys.path.insert(0, str(scripts))
        try:
            from compile_template import compile_template, hydrate_plan
        finally:
            sys.path.remove(str(scripts))
        plan = compile_template(scripts.parent / "blueprints/feifan_parody_beat", "chorus_6beat",
                                {"Slot_Char_A": "char_doubao", "Slot_Char_B": "char_naiwa"},
                                "递交重复的报销单", "480p", "", "")
        designs = {d["design_id"]: "https://example.org/frame.png" for d in plan["design_image_stage"]}
        script = [{"beat_id": s["shot_id"], "motion_prompt": "把单据退回桌面"} for s in plan["video_shots"]]
        partial = hydrate_plan(plan, script, designs)
        self.assertEqual(partial["hydration_status"], "needs_script_hydration")
        for row in script:
            row["keyframe_scene_desc"] = "一方把单据递到桌边"
        complete = hydrate_plan(partial, script)
        self.assertEqual(complete["hydration_status"], "ready_for_video_generation")
        self.assertNotIn("beat_10", complete["script_stage"]["prompt"])
        closeup = next(s for s in complete["video_shots"] if s["shot_id"] == "beat_04")
        self.assertNotIn("豆包", closeup["prompt"])

    def test_tian_xia_dance_roles_and_variants(self) -> None:
        from core.catalog import LocalCatalogProvider

        bid = "bp_tian_xia_di_yi_hao"
        matches = LocalCatalogProvider().search("用奶蛙和豆包跳我俩天下第一好", entity_types=["blueprint"])
        self.assertEqual(matches["results"][0]["id"], bid)
        for variant, slots, expected_duration in [
            ("opening_7shot", {"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"}, 25.333),
            ("highlight_3shot", {"Slot_Lead_A": "char_dafeiyu"}, 11.8),
        ]:
            with self.subTest(variant=variant):
                st = self._init(blueprint_id=bid, variant_id=variant, slot_args=slots)
                self.assertFalse(st["missing_gaps"])
                self.assertAlmostEqual(sum(s["duration_sec"] for s in st["video_shots"]), expected_duration, places=3)
                hero = next(s for s in st["video_shots"] if s["is_hero_smoke_shot"])
                self.assertEqual(hero["shot_id"], "shot_03")
                self.assertEqual({r["pack_id"] for r in hero["ref_images"]}, set(slots.values()))
                self.assertIn("右侧舞者", hero["prompt"])
                self.assertTrue(Path(hero["source_clip_local"]).is_file())
                self.assertEqual(hero["ref_audios"], [])

    def test_shaoxin_reference_tracks_and_per_shot_cast(self) -> None:
        cases = [
            ("shaoxin_food_full", 23, "REF_BOSS", "SC01"),
            ("shaoxin_homework_full", 35, "REF_STUDENT", "SC02"),
            ("shaoxin_food_highlight", 3, "REF_BOSS", "SC01"),
            ("shaoxin_homework_highlight", 3, "REF_STUDENT", "SC02"),
        ]
        for variant, count, original_defender, scene in cases:
            with self.subTest(variant=variant):
                st = self._init(blueprint_id="bp_shaoxin_2b", variant_id=variant,
                                slot_args={"Slot_Challenger": "char_doubao"})
                self.assertEqual(len(st["video_shots"]), count)
                self.assertIsNone(st["post_assembly"]["aligned_audio_track"])
                self.assertEqual(st["post_assembly"]["duration_align_mode"], "保留生成原时长")
                refs = st["video_shots"][1]["ref_images"]
                self.assertTrue(any(r.get("asset_code") == original_defender and Path(r["local_path"]).is_file()
                                    for r in refs))
                self.assertFalse(any(r.get("pack_id") == "char_doubao" for r in refs))
                self.assertEqual({m["asset_code"] for m in st["missing_assets"]
                                  if m.get("asset_type") == "场景空镜底图"}, {scene})
                if variant == "shaoxin_homework_full":
                    clock = st["video_shots"][10]
                    self.assertEqual([r["asset_code"] for r in clock["ref_images"]], ["REF_CLASSROOM_CLOCK"])
                    self.assertFalse(clock.get("source_clip_local"))

    def test_free_create_mode(self) -> None:
        st = self._init(blueprint_id="free_create", topic="假如给你十个亿但蜗牛永远追杀你", max_shots=2)
        self.assertEqual(st["template_category"], "自由创作")
        self.assertEqual(len(st["video_shots"]), 2)
        # Default omni-reference / t2v without forced per-shot design images
        self.assertEqual(len(st["design_image_stage"]), 0)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for v2 policy alignment, live operation constraints & user uploaded reference assets."""

from __future__ import annotations

import json
import shutil
import sys
import unittest
from pathlib import Path

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core.catalog import LocalCatalogProvider
from core.executor import run_generation
from core.loader import TEMPLATES_ROOT
from core.media_ops import _safe_remote_asset_name, sha256_file
from core.orchestrator import authorize_run_generation
from core.orchestrator import init_run_plan, patch_run_stage, run_dir_of
from core.uploads import delete_upload, register_upload_file
from mock_upload import mock_asset_upload


class TestV2PolicyAndUploads(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(mock_asset_upload())
        self.created_runs: list[str] = []
        self.created_uploads: list[str] = []

    def tearDown(self) -> None:
        for rid in self.created_runs:
            d = run_dir_of(rid)
            if d.exists():
                shutil.rmtree(d, ignore_errors=True)
        for uid in self.created_uploads:
            delete_upload(uid)

    def test_v2_policy_orig_dub_no_conflicting_audio_and_npc_binding(self) -> None:
        # 1) original_dub_swap should NOT inject default GPU topic or force keep_original_sound=True
        rid1 = "test_v2_maigua_orig"
        self.created_runs.append(rid1)
        st1 = init_run_plan(
            blueprint_id="bp_huaqiang_maigua",
            variant_id="original_dub_swap",
            slot_args={"Slot_Buyer": "char_dafeiyu"},
            run_id=rid1,
        )
        for sh in st1["video_shots"]:
            if sh["shot_state"] == "generate":
                self.assertNotIn("算力卡", sh["prompt"])
                self.assertNotIn("刘华强", sh["prompt"])
                p_params = sh["adapter_routes"]["primary"]["params"]
                self.assertFalse(p_params.get("keep_original_sound", False))
        # shot_06 in original_dub_swap has source_trim_start_ms=0, source_trim_end_ms=5000
        s06 = next(s for s in st1["video_shots"] if s["shot_id"] == "shot_06")
        self.assertEqual(s06["duration_sec"], 6.0)
        self.assertIsNone(s06["source_trim_start_ms"])

        # 2) shell_rewrite_prop keeps concrete refs clean (no phantom placeholders or forced design_core_prop)
        rid2 = "test_v2_maigua_rewrite"
        self.created_runs.append(rid2)
        st2 = init_run_plan(
            blueprint_id="bp_huaqiang_maigua",
            variant_id="shell_rewrite_prop",
            slot_args={"Slot_Buyer": "char_dafeiyu"},
            topic="二手矿卡冒充AI算力卡",
            run_id=rid2,
        )
        s02 = next(s for s in st2["video_shots"] if s["shot_id"] == "shot_02")
        self.assertEqual(st2["design_image_stage"], [])
        self.assertEqual(s02["depends_on_design_ids"], [])
        self.assertTrue(any(r.get("pack_id") == "char_dafeiyu" for r in s02["ref_images"]))
        self.assertTrue(any(m.get("asset_code") == "CH_NPC_01" for m in s02["ref_images"]))
        self.assertTrue(any(m.get("asset_code") == "AUD_NPC_SELLER" for m in s02["ref_audios"]))
        self.assertIsNone(s02.get("qc_repair_prompt_template"))

    def test_v2_catalog_readiness_and_min_intake_questions(self) -> None:
        cat = LocalCatalogProvider()
        bp_ready = cat.get("blueprint", "bp_feifan_zhi_ai")
        maigua = cat.get("blueprint", "bp_huaqiang_maigua")
        bp_ph = cat.get("blueprint", "bp_feifan_parody_beat")
        visual_only = cat.get("character", "char_genshin_kong")
        self.assertEqual(bp_ready["asset_readiness"], "ready")
        self.assertTrue(len(bp_ready["min_intake_questions"]) >= 1)
        self.assertEqual(maigua["asset_readiness"], "ready")
        self.assertTrue(Path(maigua["preview_cover_local"]).is_file())
        self.assertEqual(bp_ph["asset_readiness"], "placeholder")
        self.assertEqual(visual_only["asset_readiness"], "ready")
        self.assertFalse(visual_only["supports_dub_reshoot"])

    def test_executor_enforces_live_constraints_node_reuse_and_image_alias(self) -> None:
        rid = "test_v2_exec_constraints"
        self.created_runs.append(rid)
        st = init_run_plan(
            blueprint_id="bp_feifan_zhi_ai",
            variant_id="chorus_highlight_6shot",
            slot_args={"Slot_B": "char_genshin_hutao"},
            run_id=rid,
        )
        # Attach 55 fake ref images + 1 fake audio on primary (happywan video_edit) to test live clamping (<=50) & node reuse
        s07 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        s07["prefer_route"] = "primary"
        s07["uploaded_clip_url"] = "https://cdn.example/clip07.mp4"
        s07["ref_images"] = [{"uploaded_url": f"https://cdn.example/img{i}.png"} for i in range(55)]
        s07["ref_audios"] = [{"uploaded_url": "https://cdn.example/aud1.wav"}]
        s07["node_id"] = "998877"
        from core.orchestrator import save_run_state
        save_run_state(st)

        captured_cmds: list[list[str]] = []
        captured_params: list[dict] = []

        def fake_runner(cmd: list[str]) -> dict:
            captured_cmds.append(cmd)
            if "--params-json" in cmd:
                pf = cmd[cmd.index("--params-json") + 1]
                captured_params.append(json.loads(Path(pf).read_text(encoding="utf-8")))
            return {
                "ok": True,
                "data": {"task_id": "t_happywan_ok", "node_id": "998877", "result_urls": []},
            }

        authorize_run_generation(rid, "repair", ["shot_07"])
        res = run_generation(rid, phase="repair", shot_ids=["shot_07"], confirmed=True, dry_run=False, runner=fake_runner)
        self.assertTrue(res["ok"])
        # Must reuse existing node_id via --node 998877 on qc_repair
        self.assertIn("--node", captured_cmds[0])
        self.assertEqual(captured_cmds[0][captured_cmds[0].index("--node") + 1], "998877")
        self.assertEqual(captured_cmds[0][captured_cmds[0].index("--model") + 1], "happywan")
        # happywan video_edit clamps ref_images to <=50, uses uppercase 720P, supports audio_urls, and omits prompt_extend!
        self.assertEqual(len(captured_params[0]["ref_images"]), 50)
        self.assertEqual(captured_params[0]["resolution"], "720P")
        self.assertEqual(st["budget"]["resolution"], "720p")
        self.assertEqual(captured_params[0]["audio_urls"], ["https://cdn.example/aud1.wav"])
        self.assertNotIn("prompt_extend", captured_params[0])

    def test_user_upload_slot_binding_and_free_create(self) -> None:
        sample_img = TEMPLATES_ROOT / "characters" / "char_naiwa" / "views" / "front.png"
        self.assertTrue(sample_img.exists())
        up = register_upload_file(sample_img, filename="my_oc_girl.png", role_tag="角色参考图", note="我的原创少女")
        self.created_uploads.append(up["upload_id"])
        self.assertEqual(up["kind"], "image")
        self.assertGreater(up["width"], 0)

        # 1) Bind uploaded image directly into template slot
        rid = "test_v2_upload_slot"
        self.created_runs.append(rid)
        st = init_run_plan(
            blueprint_id="bp_feifan_zhi_ai",
            variant_id="chorus_highlight_6shot",
            slot_args={"Slot_B": f"upload:{up['upload_id']}"},
            run_id=rid,
        )
        s07 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_07")
        self.assertTrue(any(r.get("upload_id") == up["upload_id"] for r in s07["ref_images"]))
        self.assertNotIn("pending_upload://", s07["prompt"])

        # 2) Bind uploaded image directly into free_create video_shots (no forced design_image_stage)
        rid2 = "test_v2_upload_free"
        self.created_runs.append(rid2)
        st2 = init_run_plan(
            blueprint_id="free_create",
            topic="霓虹雨夜追逐",
            custom_refs=[up["upload_id"]],
            max_shots=2,
            run_id=rid2,
        )
        self.assertEqual(st2["design_image_stage"], [])
        self.assertTrue(any(r.get("upload_id") == up["upload_id"] for r in st2["video_shots"][0]["ref_images"]))

        # 3) Class-3 scene_direction dynamic switching via patch_run_stage("script")
        rid3 = "test_v2_class3_dir"
        self.created_runs.append(rid3)
        init_run_plan(blueprint_id="bp_dafeiyu_pet_comedy", variant_id="short_2scene", run_id=rid3)
        st3 = patch_run_stage(
            rid3,
            "script",
            {
                "items": [
                    {
                        "scene_id": "scene_01",
                        "scene_direction": "朝西",
                        "timeline_script": "0-5s 大肥鱼排查铁门；5-11s 奶蛙出现",
                        "dialogue_lines": [{"speaker": "大肥鱼", "text": "门后那个真是奶蛙？"}],
                    }
                ]
            },
        )
        sc01 = st3["video_shots"][0]
        self.assertEqual(sc01["scene_direction"], "朝西")
        self.assertEqual(sc01["scene_direction_view"]["direction"], "朝西")
        self.assertEqual(sc01["speakers"], ["大肥鱼"])

    def test_long_filename_truncation_rename_dedup_and_shot_states_alias(self) -> None:
        sample_img = TEMPLATES_ROOT / "characters" / "char_doubao" / "views" / "three_view.png"
        long_name = "generated_cc14a5a3-c3df-427e-b77c-8da9fed4973a_mzk-k0-fvck_0926_133600.png_1201_134045.png"
        up1 = register_upload_file(sample_img, filename=long_name, role_tag="角色参考图")
        self.created_uploads.append(up1["upload_id"])
        # Disk name is short deterministic upl_<10hex>.png, display name capped <= 48 chars
        self.assertLessEqual(len(Path(up1["local_path"]).name), 24)
        self.assertLessEqual(len(up1["filename"]), 52)
        remote_name = _safe_remote_asset_name(Path(up1["local_path"]), sha256_file(Path(up1["local_path"])))
        self.assertLessEqual(len(remote_name), 64)

        # Re-uploading same file renamed to 艾拉莉亚.png MUST update display filename
        up2 = register_upload_file(sample_img, filename="艾拉莉亚.png", role_tag="角色参考图")
        self.assertEqual(up2["upload_id"], up1["upload_id"])
        self.assertEqual(up2["filename"], "艾拉莉亚.png")

        # Also test shot_states nested key alias in patch_run_stage
        rid = "test_v2_shot_states_alias"
        self.created_runs.append(rid)
        init_run_plan("bp_feifan_zhi_ai", "chorus_highlight_6shot", {"Slot_B": "char_genshin_hutao"}, run_id=rid)
        st = patch_run_stage(rid, "shot_states", {"shot_states": {"shot_01": "skip"}})
        s01 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_01")
        self.assertEqual(s01["shot_state"], "skip")


if __name__ == "__main__":
    unittest.main()

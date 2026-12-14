"""Tests for decoupled image-generation and video-generation confirmation gates (Trace 01a2736f)."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core import executor, orchestrator


class TestDecoupledImageAndVideoGates(unittest.TestCase):
    def setUp(self) -> None:
        self._runs: list[str] = []
        folder=tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        roots=patch.object(orchestrator,'RUNS_ROOT',Path(folder.name))
        roots.start();self.addCleanup(roots.stop)

    def tearDown(self) -> None:
        for rid in self._runs:
            shutil.rmtree(orchestrator.run_dir_of(rid), ignore_errors=True)

    def _init_trace_01a2736f_run(self) -> str:
        """Mirror Trace 01a2736f: Hu Tao + cool glowing thin blade prop design bound to all 3 shots."""
        st = orchestrator.init_run_plan(
            blueprint_id="free_create",
            topic="胡桃手持一把修长冷酷的发光薄刃长刀，暗色奇幻氛围，纯视觉展示",
            slot_args={"胡桃": "adhoc:胡桃，棕发少女，黑红服装"},
            aspect_ratio="16:9",
            resolution="720p",
            enable_audio=True,
            max_shots=3,
        )
        rid = st["run_id"]
        self._runs.append(rid)
        orchestrator.patch_run_stage(
            rid,
            "add_ref_image",
            {
                "title": "胡桃的酷炫薄刃长刀",
                "role_tag": "道具",
                "layer_role": "prop",
                "prompt": "修长冷酷的发光薄刃长刀道具设定图，深色纯背景，无人物无文字。",
                "bind_to_shots": "all",
            },
        )
        return rid

    def test_domain_separated_authorization_and_invalidation(self) -> None:
        rid = self._init_trace_01a2736f_run()

        # 1) Authorizing image generation stays in PLAN and approves ONLY design_ids (never video shots)
        img_auth = orchestrator.authorize_run_generation(rid, scope="design")
        st_after_img = orchestrator.load_run_state(rid)
        self.assertEqual(st_after_img["phase"], "PLAN")
        self.assertEqual(img_auth["scope"], "design")
        self.assertEqual(img_auth["approved_design_ids"], ["ref_img_01"])
        self.assertEqual(img_auth["approved_shot_ids"], [])
        self.assertTrue(orchestrator.is_generation_auth_valid(st_after_img, "image"))
        self.assertFalse(orchestrator.is_generation_auth_valid(st_after_img, "video"))
        self.assertFalse(orchestrator.is_generation_auth_valid(st_after_img, "batch"))

        # 2) Authorizing smoke video preserves existing image auth & sets phase=SMOKE
        vid_auth = orchestrator.authorize_run_generation(rid, scope="smoke", shot_ids=["shot_01"])
        st_after_vid = orchestrator.load_run_state(rid)
        self.assertEqual(st_after_vid["phase"], "SMOKE")
        self.assertEqual(vid_auth["scope"], "smoke")
        self.assertEqual(vid_auth["approved_shot_ids"], ["shot_01"])
        self.assertEqual(vid_auth["approved_design_ids"], ["ref_img_01"])
        self.assertTrue(orchestrator.is_generation_auth_valid(st_after_vid, "image"))
        self.assertTrue(orchestrator.is_generation_auth_valid(st_after_vid, "video"))
        self.assertFalse(orchestrator.is_generation_auth_valid(st_after_vid, "batch"))

        # 3) Adding a second ref image invalidates ONLY image auth, preserving video auth
        st_add2 = orchestrator.patch_run_stage(
            rid,
            "add_ref_image",
            {
                "title": "暗夜古亭场景",
                "role_tag": "场景空镜",
                "layer_role": "scene",
                "prompt": "暗色奇幻古亭空镜，无人物无文字。",
                "bind_to_shots": ["shot_02", "shot_03"],
            },
        )
        self.assertFalse(orchestrator.is_generation_auth_valid(st_add2, "image"))
        self.assertTrue(orchestrator.is_generation_auth_valid(st_add2, "video"))

        # 4) Re-authorizing image generation for ref_img_02 keeps phase=SMOKE and video auth intact
        orchestrator.authorize_run_generation(rid, scope="design", shot_ids=["ref_img_02"])
        st_re_img = orchestrator.load_run_state(rid)
        self.assertEqual(st_re_img["phase"], "SMOKE")
        self.assertTrue(orchestrator.is_generation_auth_valid(st_re_img, "image"))
        self.assertTrue(orchestrator.is_generation_auth_valid(st_re_img, "video"))

        # 5) Changing video resolution invalidates ONLY video auth, preserving image auth
        st_res = orchestrator.patch_run_stage(rid, "budget", {"resolution": "1080p"})
        self.assertTrue(orchestrator.is_generation_auth_valid(st_res, "image"))
        self.assertFalse(orchestrator.is_generation_auth_valid(st_res, "video"))

        # 6) Working memory & UI view expose decoupled auth, budget, source_refs, and shot deps
        wm = orchestrator.build_working_memory(rid)
        self.assertTrue(wm["authorization"]["image"]["valid"])
        self.assertFalse(wm["authorization"]["video"]["valid"])
        view = orchestrator.build_ui_view(st_res)
        self.assertIn("budget", view)
        self.assertIn("ref_img_01", view["readable_shots"][0]["depends_on_design_ids"])
        self.assertIn("ref_img_02", view["readable_shots"][1]["depends_on_design_ids"])

    def test_executor_blocks_piggyback_image_and_cross_domain_auth_trace_01a2736f(self) -> None:
        rid = self._init_trace_01a2736f_run()
        image_calls: list[list[str]] = []
        video_calls: list[list[str]] = []

        def fake_runner(cmd: list[str]) -> dict:
            if "generate" in cmd and "image" in cmd:
                image_calls.append(cmd)
                return {
                    "ok": True,
                    "data": {"task_id": f"t-img-{len(image_calls)}", "node_id": 100 + len(image_calls), "result_urls": []},
                }
            if "generate" in cmd and "video" in cmd:
                video_calls.append(cmd)
                return {
                    "ok": True,
                    "data": {"task_id": f"t-vid-{len(video_calls)}", "node_id": 200 + len(video_calls), "result_urls": []},
                }
            return {"ok": True, "data": {}}

        # A) Video-only auth CANNOT run design images and CANNOT piggyback pending design images in smoke
        orchestrator.authorize_run_generation(rid, scope="smoke", shot_ids=["shot_01"])
        with self.assertRaisesRegex(PermissionError, "IMAGE_AUTH_REQUIRED"):
            executor.run_generation(rid, phase="design", confirmed=True, dry_run=False, runner=fake_runner, auto_create_project=False)
        with self.assertRaisesRegex(PermissionError, "PENDING_DESIGN_IMAGES"):
            executor.run_generation(rid, phase="smoke", confirmed=True, dry_run=False, runner=fake_runner, auto_create_project=False)
        self.assertEqual(image_calls, [])
        self.assertEqual(video_calls, [])

        # Reset run to fresh state to replay exact two-gate sequence
        rid2 = self._init_trace_01a2736f_run()

        # B) Gate 1: authorize ONLY image generation
        orchestrator.authorize_run_generation(rid2, scope="design", shot_ids=["ref_img_01"])
        # Still cannot run video before image is done
        with self.assertRaisesRegex(PermissionError, "PENDING_DESIGN_IMAGES"):
            executor.run_generation(rid2, phase="smoke", confirmed=True, dry_run=False, runner=fake_runner, auto_create_project=False)

        # Execute image generation cleanly (0 video calls)
        res_img = executor.run_generation(rid2, phase="design", confirmed=True, dry_run=False, runner=fake_runner, auto_create_project=False)
        self.assertTrue(res_img["ok"])
        self.assertEqual(len(image_calls), 1)
        self.assertEqual(len(video_calls), 0)
        # Simulate uploaded URL on completed design so shot_01 ref_images are ready
        st_mid = orchestrator.load_run_state(rid2)
        st_mid["design_image_stage"][0]["result_url"] = "https://cdn.example/ref_img_01.png"
        for sh in st_mid["video_shots"]:
            for r in sh.get("ref_images", []):
                if r.get("stage_ref") == "design:ref_img_01":
                    r["uploaded_url"] = "https://cdn.example/ref_img_01.png"
        orchestrator.save_run_state(st_mid)

        # C) After image completes, STILL cannot run video without independent Gate 2 (VIDEO_AUTH_REQUIRED)
        with self.assertRaisesRegex(PermissionError, "VIDEO_AUTH_REQUIRED"):
            executor.run_generation(rid2, phase="smoke", confirmed=True, dry_run=False, runner=fake_runner, auto_create_project=False)
        self.assertEqual(len(video_calls), 0)

        # D) Gate 2: authorize smoke video -> smoke succeeds, batch still requires batch video gate
        orchestrator.authorize_run_generation(rid2, scope="smoke", shot_ids=["shot_01"])
        res_vid = executor.run_generation(rid2, phase="smoke", confirmed=True, dry_run=False, runner=fake_runner, auto_create_project=False)
        self.assertTrue(res_vid["ok"])
        self.assertEqual(len(image_calls), 1)
        self.assertEqual(len(video_calls), 1)

        with self.assertRaisesRegex(PermissionError, "VIDEO_BATCH_AUTH_REQUIRED"):
            executor.run_generation(rid2, phase="batch", confirmed=True, dry_run=False, runner=fake_runner, auto_create_project=False)

        # E) Mixed image+video repair in one call is strictly forbidden
        with self.assertRaisesRegex(PermissionError, "MIXED_MEDIA_GENERATION_FORBIDDEN"):
            executor.run_generation(
                rid2,
                phase="repair",
                shot_ids=["ref_img_01", "shot_01"],
                confirmed=True,
                dry_run=False,
                runner=fake_runner,
                auto_create_project=False,
            )

        # F) Partial image scope enforcement: adding ref_img_02 without approving it blocks IMAGE_SCOPE_EXCEEDED
        orchestrator.patch_run_stage(
            rid2,
            "add_ref_image",
            {"title": "第二张图", "role_tag": "道具", "prompt": "第二把刀", "bind_to_shots": ["shot_02"]},
        )
        orchestrator.authorize_run_generation(rid2, scope="design", shot_ids=["ref_img_01"])
        with self.assertRaisesRegex(PermissionError, "IMAGE_SCOPE_EXCEEDED"):
            executor.run_generation(
                rid2,
                phase="design",
                shot_ids=["ref_img_02"],
                confirmed=True,
                dry_run=False,
                runner=fake_runner,
                auto_create_project=False,
            )

    def test_confirmation_flag_cannot_replace_authorization(self) -> None:
        rid = self._init_trace_01a2736f_run()
        runner = Mock()
        with patch.object(executor, "preprocess_run_media") as prep:
            with self.assertRaisesRegex(PermissionError, "IMAGE_AUTH_REQUIRED"):
                executor.run_generation(rid, phase="design", confirmed=True, runner=runner)
            orchestrator.patch_run_stage(rid, "design_outputs", {
                "ref_img_01": {"result_url": "https://example.org/image.png"},
            })
            for phase in ("smoke", "batch", "repair"):
                with self.subTest(phase=phase), self.assertRaisesRegex(PermissionError, "VIDEO_AUTH_REQUIRED"):
                    executor.run_generation(rid, phase=phase, shot_ids=["shot_01"], confirmed=True, runner=runner)
        prep.assert_not_called()
        runner.assert_not_called()

    def test_approved_shots_apply_to_smoke_batch_and_repair(self) -> None:
        rid = self._init_trace_01a2736f_run()
        orchestrator.patch_run_stage(rid, "design_outputs", {
            "ref_img_01": {"result_url": "https://example.org/image.png"},
        })
        with self.assertRaisesRegex(ValueError, "VIDEO_SCOPE_EXCEEDED"):
            orchestrator.authorize_run_generation(rid, "smoke", ["shot_01", "shot_02"])
        orchestrator.authorize_run_generation(rid, "smoke", ["shot_01"])
        runner = Mock()
        with patch.object(executor, "preprocess_run_media") as prep:
            for phase, ids in (("smoke", ["shot_02"]), ("smoke", ["shot_01", "shot_02"]), ("repair", ["shot_02"])):
                with self.subTest(phase=phase, ids=ids), self.assertRaisesRegex(PermissionError, "VIDEO_SCOPE_EXCEEDED"):
                    executor.run_generation(rid, phase=phase, shot_ids=ids, runner=runner)
            orchestrator.patch_run_stage(rid, "qc_repair", {"shot_id": "shot_02", "issue": "模糊", "prompt": "清晰的雨景"})
            with self.assertRaisesRegex(PermissionError, "VIDEO_SCOPE_EXCEEDED"):
                executor.run_generation(rid, phase="repair", runner=runner)
            orchestrator.authorize_run_generation(rid, "batch", ["shot_02"])
            for phase in ("batch", "repair"):
                with self.assertRaisesRegex(PermissionError, "VIDEO_SCOPE_EXCEEDED"):
                    executor.run_generation(rid, phase=phase, shot_ids=["shot_03"], runner=runner)
        prep.assert_not_called()
        runner.assert_not_called()

    def test_duration_changes_in_script_and_repair_invalidate_only_video(self) -> None:
        rid = self._init_trace_01a2736f_run()
        orchestrator.authorize_run_generation(rid, "design")
        orchestrator.patch_run_stage(rid, "design_outputs", {
            "ref_img_01": {"result_url": "https://example.org/image.png"},
        })
        for stage, payload in [
            ("script", {"shots": [{"shot_id": "shot_01", "duration_sec": 12}]}),
            ("qc_repair", {"shot_id": "shot_01", "issue": "动作太慢", "duration_sec": 8}),
            ("batch", {"operations": [{"stage": "script", "payload": {
                "items": [{"shot_id": "shot_01", "duration_sec": 10}],
            }}]}),
        ]:
            with self.subTest(stage=stage):
                orchestrator.authorize_run_generation(rid, "smoke")
                before = orchestrator.load_run_state(rid)
                after = orchestrator.patch_run_stage(rid, stage, payload)
                self.assertNotEqual(before["budget"]["smoke_test_credits"], after["budget"]["smoke_test_credits"])
                self.assertTrue(orchestrator.is_generation_auth_valid(after, "image"))
                self.assertFalse(orchestrator.is_generation_auth_valid(after, "video"))
                with self.assertRaisesRegex(PermissionError, "PLAN_VERSION_STALE"):
                    executor.run_generation(rid, phase="smoke", runner=Mock())
        orchestrator.authorize_run_generation(rid, "smoke")
        unchanged = orchestrator.patch_run_stage(rid, "qc_repair", {
            "shot_id": "shot_01", "issue": "构图", "duration_sec": 10, "prompt": "全景",
        })
        self.assertTrue(orchestrator.is_generation_auth_valid(unchanged, "video"))

    def test_recheck_after_preprocessing_and_failed_design_visibility(self) -> None:
        rid = self._init_trace_01a2736f_run()
        for status in ("failed", "halted", "download_failed"):
            state = orchestrator.load_run_state(rid)
            state["design_image_stage"][0]["status"] = status
            orchestrator.save_run_state(state)
            view = orchestrator.build_ui_view(state)
            self.assertIn("design:ref_img_01", [item["id"] for item in view["artifacts"]])
            self.assertEqual(orchestrator.authorize_run_generation(rid, "design")["approved_design_ids"], ["ref_img_01"])

        def change_ratio(*args, **kwargs):
            orchestrator.patch_run_stage(rid, "budget", {"aspect_ratio": "9:16"})
            return {}

        runner = Mock()
        with patch.object(executor, "preprocess_run_media", side_effect=change_ratio):
            with self.assertRaisesRegex(PermissionError, "PLAN_VERSION_STALE"):
                executor.run_generation(rid, phase="design", runner=runner)
        runner.assert_not_called()

    def test_gui_and_prompt_decoupled_gate_contracts(self) -> None:
        # DS uses SQL-backed approvals and its own frontend, not source GUI.
        root=EXP_ROOT.parents[1]
        html = (root / "frontend" / "studio.js").read_text(encoding="utf-8")
        self.assertIn("图片生成确认", html)
        self.assertIn("视频生成确认", html)
        self.assertIn('quote.items.map',html)
        director_md = (root / "dsh-worker" / "director.md").read_text(encoding="utf-8")
        self.assertIn('request_approval',director_md)
        self.assertIn('图片与视频返修也分开请求',director_md)


if __name__ == "__main__":
    unittest.main()

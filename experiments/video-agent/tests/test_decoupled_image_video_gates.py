"""Tests for decoupled image-generation and video-generation confirmation gates (Trace 01a2736f)."""

from __future__ import annotations

import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core import orchestrator
from direct_fixtures import build, fixture, state, update
from shared import direct_story, generation_scope
from shared.direct_batch import approved_terms, compile_batch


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
        original = orchestrator.load_run_state(rid)
        # Pending designs must neither ride along with the video nor be silently dropped.
        with self.assertRaises(ValueError):
            direct_story.select(original, "repair", ["ref_img_01", "shot_01"])
        with self.assertRaises(ValueError):
            direct_story._inputs(original["video_shots"][0], "video")

        data = state()
        image = compile_batch(build(data).plans)
        video = compile_batch(build(data, "ark-video", phase="smoke").plans)
        def execution(batch):
            return batch.execution(batch.targets[0], approval_id="1"*32, job_id="2"*32,
                                   order_key="order", lease="3"*32)
        for allowed, other in ((image, video), (video, image)):
            self.assertIsNotNone(approved_terms(allowed.scope(), execution(allowed), data["run_id"]))
            self.assertIsNone(approved_terms(other.scope(), execution(allowed), data["run_id"]))
        data["video_shots"][0]["ref_images"] = [{"stage_ref": "design:d"}]
        job, assets = fixture(data)
        completed, files = update(data, job, assets)
        self.assertEqual(completed["design_image_stage"][0]["status"], "completed")
        shot = completed["video_shots"][0]
        self.assertEqual(shot["status"], "pending")
        self.assertEqual(shot["ref_images"][0]["local_path"], completed["design_image_stage"][0]["local_path"])
        self.assertEqual(len(files), 1)
        with self.assertRaises(ValueError):
            build(completed, "ark-video", phase="smoke")

        second = orchestrator.patch_run_stage(rid, "add_ref_image", {
            "title": "第二张图", "role_tag": "道具", "prompt": "第二把刀", "bind_to_shots": ["shot_02"],
        })
        prepared = generation_scope.prepare(second, {})
        frozen = generation_scope.freeze(prepared, "image", "design", ["ref_img_01"])
        self.assertFalse(generation_scope.matches(prepared, dict(frozen, shot_ids=["ref_img_02"])))

    def test_confirmation_flag_cannot_replace_authorization(self) -> None:
        rid = self._init_trace_01a2736f_run()
        data = orchestrator.load_run_state(rid)
        prepared = generation_scope.prepare(data, {})
        for domain, phase, target in (("image", "design", "ref_img_01"), ("video", "smoke", "shot_01"),
                                      ("video", "batch", "shot_01"), ("video", "repair", "shot_01")):
            with self.subTest(phase=phase):
                forged = dict(confirmed=True, phase=phase, domain=domain, shot_ids=[target])
                self.assertFalse(generation_scope.matches(prepared, forged))
                self.assertFalse(orchestrator.is_generation_auth_valid(dict(data, generation_auth=forged), domain))

    def test_approved_shots_apply_to_smoke_batch_and_repair(self) -> None:
        rid = self._init_trace_01a2736f_run()
        data = orchestrator.load_run_state(rid)
        prepared = generation_scope.prepare(data, {})
        with self.assertRaises(ValueError):
            direct_story.select(data, "smoke", ["shot_01", "shot_02"])
        for phase in ("smoke", "batch", "repair"):
            frozen = generation_scope.freeze(prepared, "video", phase, ["shot_01"])
            self.assertTrue(generation_scope.matches(prepared, frozen))
            for ids in (["shot_02"], ["shot_01", "shot_02"], ["shot_03"], ["ref_img_01"]):
                self.assertFalse(generation_scope.matches(prepared, dict(frozen, shot_ids=ids)))
        repaired = orchestrator.patch_run_stage(rid, "qc_repair", {
            "shot_id": "shot_02", "issue": "模糊", "prompt": "清晰的雨景"})
        self.assertEqual(direct_story.select(repaired, "repair", None), ("video", ("shot_02",)))
        self.assertFalse(generation_scope.matches(generation_scope.prepare(repaired, {}),
                                                  dict(frozen, shot_ids=["shot_02"])))

    def test_duration_changes_in_script_and_repair_invalidate_only_video(self) -> None:
        rid = self._init_trace_01a2736f_run()
        orchestrator.authorize_run_generation(rid, "design")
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
                frozen = generation_scope.freeze(generation_scope.prepare(before, {}), "video", "smoke", ["shot_01"])
                self.assertFalse(generation_scope.matches(generation_scope.prepare(after, {}), frozen))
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

        before = generation_scope.prepare(orchestrator.load_run_state(rid), {})
        frozen = generation_scope.freeze(before, "image", "design", ["ref_img_01"])
        after = orchestrator.patch_run_stage(rid, "budget", {"aspect_ratio": "9:16"})
        self.assertFalse(generation_scope.matches(generation_scope.prepare(after, {}), frozen))
        self.assertFalse(orchestrator.is_generation_auth_valid(after, "image"))

    def test_gui_and_prompt_decoupled_gate_contracts(self) -> None:
        # DS uses SQL-backed approvals and its own frontend, not source GUI.
        root=EXP_ROOT.parents[1]
        html = (root / "frontend" / "studio.js").read_text(encoding="utf-8")
        self.assertIn("图片生成确认", html)
        self.assertIn("视频生成确认", html)
        self.assertIn('quote.items.map',html)
        director_md = (root / "dsh-worker" / "director.md").read_text(encoding="utf-8")
        self.assertIn('request_approval',director_md)
        self.assertIn('图片和视频分开申请',director_md)
        self.assertIn('返修用 repair',director_md)


if __name__ == "__main__":
    unittest.main()

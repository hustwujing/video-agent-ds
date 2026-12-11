"""Comprehensive regression tests for all non-billing P0/P1/P2 audit fixes."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

import core.edit_script as edit_script
import core.executor as executor
import core.loader as loader
import core.media_ops as media_ops
import core.orchestrator as orchestrator
import core.post_assemble as post_assemble
import core.shot_compiler as shot_compiler
import core.template_importer as template_importer
import core.template_upgrader as template_upgrader
import core.uploads as uploads
import core.video_read as video_read
import core.web_research as web_research
from core.catalog import LocalCatalogProvider


def _make_video(path: Path, dur: float = 2.0, *, with_audio: bool = False, color: str = "0x336699") -> Path:
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24:duration={dur}",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}", "-c:a", "aac"]
    else:
        cmd += ["-an"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-shortest", str(path)]
    subprocess.run(cmd, check=True, capture_output=True, timeout=30)
    return path


def _make_static_video(path: Path, dur: float = 3.0) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=0x224466:s=320x180:r=24:d={dur}",
            "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return path


def _make_png(path: Path, color: str = "0x4488cc") -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c={color}:s=128x128:d=0.1",
            "-frames:v", "1", str(path),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    return path


def _make_wav(path: Path, dur: float = 1.5, freq: int = 440) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"sine=frequency={freq}:duration={dur}",
            "-ar", "44100", "-ac", "1", str(path),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    return path


class TestAuditFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="va_audit_fixes_"))
        self.created_runs: list[str] = []
        self.created_uploads: list[tuple[str, str | None]] = []

    def tearDown(self) -> None:
        for rid in self.created_runs:
            shutil.rmtree(orchestrator.run_dir_of(rid), ignore_errors=True)
        for uid, cid in self.created_uploads:
            try:
                uploads.delete_upload(uid, conversation_id=cid)
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # ---------------- 1. post_assemble ----------------
    def test_post_assemble_strict_resolution_draft_null_loudnorm_tpad_apad_and_muted_sfx(self) -> None:
        st = orchestrator.init_run_plan(
            blueprint_id="bp_trouble_maker",
            variant_id="full_10shot",
            slot_args={"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"},
            max_shots=1,
            resolution="480p",
        )
        rid = st["run_id"]
        self.created_runs.append(rid)

        # 1) Invalid profile_resolution must fail loudly
        with self.assertRaises(ValueError):
            post_assemble.post_assemble(rid, profile_resolution="4k", fallback_to_source_clips=True)

        # 2) edit_clean_draft_fast has loudnorm_lufs=null -> must skip loudnorm and report None; fallback must NOT promote phase
        rep_draft = post_assemble.post_assemble(
            rid,
            editing_preset_id="edit_clean_draft_fast",
            profile_resolution="480p",
            fallback_to_source_clips=True,
        )
        self.assertIsNone(rep_draft["loudnorm_lufs_applied"])
        self.assertEqual(orchestrator.load_run_state(rid)["phase"], "PLAN")

        # 3) Muted video + NO BGM + audible SFX must keep audio track (via anullsrc) rather than -an
        st_live = orchestrator.load_run_state(rid)
        sfx_wav = _make_wav(self.tmp / "pop.wav", dur=0.5, freq=880)
        clip_short = _make_video(self.tmp / "short_av.mp4", dur=1.2, with_audio=True)
        sh0 = st_live["video_shots"][0]
        sh0["generated_local_path"] = str(clip_short)
        sh0["status"] = "completed"
        sh0["duration_sec"] = 2.4
        st_live["post_assembly"]["video_sequence"][0]["target_duration_ms"] = 2400
        st_live["post_assembly"]["aligned_audio_track"] = None
        st_live["post_assembly"]["audio_mix_rule"] = "静音原视频声音"
        st_live["post_assembly"]["sfx_cues"] = [
            {"asset_id": "test_sfx", "local_path": str(sfx_wav), "at_shot_id": sh0["shot_id"], "offset_ms": 200, "volume_db": 0.0}
        ]
        orchestrator.save_run_state(st_live)

        rep_sfx = post_assemble.post_assemble(
            rid,
            editing_preset_id="edit_mv_beat_sync",
            profile_resolution="480p",
            fallback_to_source_clips=False,
        )
        out_probe = media_ops.probe_media(rep_sfx["output_video"])
        self.assertTrue(out_probe["has_audio"], "Muted video + no BGM + audible SFX must retain SFX audio track")
        self.assertGreaterEqual(out_probe["duration_sec"], 2.1)

        # 4) _ensure_swift_text_renderer handles missing swiftc cleanly
        with mock.patch.object(post_assemble.subprocess, "run", side_effect=FileNotFoundError("swiftc missing")):
            with mock.patch.object(Path, "exists", return_value=False):
                self.assertIsNone(post_assemble._ensure_swift_text_renderer())

    # ---------------- 2. video_read ----------------
    def test_video_read_freeze_multiline_readonly_safety_phonetic_and_path_guards(self) -> None:
        # 1) Multi-line freezedetect catches static video freeze cleanly and upgrades L0 blocker to fail
        frozen_mp4 = _make_static_video(self.tmp / "frozen.mp4", dur=3.0)
        tech = video_read.run_tech_audit(frozen_mp4)
        self.assertTrue(tech["freeze_segments"], f"Expected freeze_segments on static clip, got: {tech}")
        self.assertGreaterEqual(tech["freeze_segments"][0]["duration_sec"], 2.0)
        self.assertTrue(tech["blockers"])

        # Offline read_video on runless video routes qc grid under RUNS_ROOT/_scratch_qc, not self.tmp/qc
        vr_runless = video_read.read_video(source=str(frozen_mp4), run_id=None, mode="qc_audit", offline_fallback=True)
        self.assertEqual(vr_runless["verdict"], "fail")
        self.assertFalse((self.tmp / "qc").exists(), "Runless video_read must not write qc/ next to input video")
        if vr_runless.get("fallback_grid_path"):
            grid_p = Path(vr_runless["fallback_grid_path"])
            self.assertTrue(str(grid_p.resolve()).startswith(str((orchestrator.RUNS_ROOT / "_scratch_qc").resolve())))
            grid_p.unlink(missing_ok=True)

        # 2) Cross-script ASCII vs CJK phonetic similarity must be 0.0
        self.assertEqual(video_read._token_phonetic_similarity(("a", "a"), ("啊", "a")), 0.0)
        self.assertGreater(video_read._token_phonetic_similarity(("瓜", "gua"), ("挂", "gua")), 0.5)

        # 3) Xiaobai does not read workstation keychains or call Google directly.
        self.assertNotIn("generativelanguage.googleapis.com",Path(video_read.__file__).read_text())

        # 4) Arbitrary local paths outside allowed roots are blocked
        with self.assertRaises((ValueError, PermissionError)):
            video_read.read_video(source="/etc/passwd", run_id=None, mode="understand", offline_fallback=True)
        errs: list[str] = []
        imgs = video_read._prepare_audit_images([("evil", "/etc/passwd"), ("ssrf", "http://127.0.0.1/a.png")], self.tmp, errs)
        self.assertEqual(imgs, [])
        self.assertEqual(len(errs), 2)

        # 5) Invalid mode / source_kind / unknown run_id fail fast; expected_character_count does not mutate run_state.json
        with self.assertRaises(ValueError):
            video_read.read_video(source=str(frozen_mp4), mode="invalid_mode", offline_fallback=True)
        with self.assertRaises(ValueError):
            video_read.read_video(source=str(frozen_mp4), source_kind="bogus", offline_fallback=True)
        with self.assertRaises(FileNotFoundError):
            video_read.read_video(source="shot_01", run_id="nonexistent_run_xyz_999", offline_fallback=True)

        st = orchestrator.init_run_plan(
            blueprint_id="bp_trouble_maker",
            slot_args={"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"},
            max_shots=1,
        )
        rid = st["run_id"]
        self.created_runs.append(rid)
        sid = st["video_shots"][0]["shot_id"]
        video_read.read_video(
            source=sid,
            run_id=rid,
            source_kind="source",
            expected_character_count=2,
            offline_fallback=True,
        )
        st_after = orchestrator.load_run_state(rid)
        self.assertNotIn("expected_character_count", st_after["video_shots"][0])

    # ---------------- 3. executor ----------------
    def test_executor_inflight_recovery_ref_guards_and_dry_run_purity(self) -> None:
        # 1) _try_recover_inflight_task preserves active_task_id on transient task-get error
        shot_rec = {
            "shot_id": "shot_01",
            "active_task_id": "task_live_123",
            "active_task_model": "sed2-5",
            "active_task_route": "primary",
            "active_task_node_id": "n1",
        }
        res_transient = executor._try_recover_inflight_task(
            "run_recover_test",
            self.tmp,
            "video",
            shot_rec,
            "proj_1",
            lambda _cmd: {"ok": False, "error": {"code": "NETWORK_ERROR", "message": "502 bad gateway"}},
        )
        self.assertIsNotNone(res_transient)
        assert res_transient is not None
        self.assertEqual(res_transient["status"], "halted")
        self.assertTrue(res_transient.get("timeout_pending"))
        self.assertEqual(shot_rec["active_task_id"], "task_live_123")

        # Download failure on succeeded inflight task returns download_failed (never completed with local_path=None)
        with mock.patch.object(executor, "_download_url", side_effect=RuntimeError("disk full")):
            res_dl_fail = executor._try_recover_inflight_task(
                "run_recover_test",
                self.tmp,
                "video",
                dict(shot_rec),
                "proj_1",
                lambda _cmd: {"ok": True, "data": {"status": "SUCCEEDED", "result_urls": ["https://cdn.example/v.mp4"]}},
            )
        assert res_dl_fail is not None
        self.assertEqual(res_dl_fail["status"], "download_failed")

        # 2) _submission_prompt rejects inactive [参考音频1] and remaps [参考音频2] -> [参考音频1]
        shot_aud = {
            "shot_id": "shot_a",
            "prompt": "角色用 [参考音频1] 说话。",
            "ref_images": [{"owner_name": "胡桃", "uploaded_url": "https://cdn.example/a.png"}],
            "ref_audios": [
                {"owner_name": "A", "uploaded_url": "https://cdn.example/a.wav", "inactive_for_shot": True},
                {"owner_name": "B", "uploaded_url": "https://cdn.example/b.wav", "inactive_for_shot": False},
            ],
        }
        with self.assertRaises(ValueError):
            executor._submission_prompt(shot_aud, shot_aud["ref_images"], [shot_aud["ref_audios"][1]], has_ref_video=False)

        shot_aud_ok = dict(shot_aud, prompt="角色用 [参考音频2] 说话。")
        remapped = executor._submission_prompt(shot_aud_ok, shot_aud_ok["ref_images"], [shot_aud_ok["ref_audios"][1]], has_ref_video=False)
        self.assertIn("[参考音频1]", remapped)
        self.assertNotIn("[参考音频2]", remapped)

        # Dangling [参考视频1] when has_ref_video=False must fail loudly
        shot_vid = {
            "shot_id": "shot_v",
            "prompt": "参考 [参考视频1] 的动作，用 [参考图1] 角色演绎。",
            "ref_images": [{"owner_name": "胡桃", "uploaded_url": "https://cdn.example/a.png"}],
            "ref_audios": [],
        }
        with self.assertRaises(ValueError):
            executor._submission_prompt(shot_vid, shot_vid["ref_images"], [], has_ref_video=False)

        # 3) _align_design_prompt_refs remaps & rejects dangling indices
        d_item = {
            "design_id": "d1",
            "prompt": "参考 [参考图2] 画风重绘角色。",
            "ref_images": [
                {"owner_name": "A", "uploaded_url": "https://cdn.example/1.png"},
                {"owner_name": "B", "uploaded_url": "https://cdn.example/2.png"},
            ],
        }
        aligned_d = executor._align_design_prompt_refs(d_item, [d_item["ref_images"][1]])
        self.assertIn("[参考图1]", aligned_d)
        with self.assertRaises(ValueError):
            executor._align_design_prompt_refs(dict(d_item, prompt="参考 [参考图1]"), [d_item["ref_images"][1]])

        # 4) dry_run=True must NOT mutate run_state.json with fake completed status or dry-run URLs; invalid phase fails
        st = orchestrator.init_run_plan(
            blueprint_id="bp_trouble_maker",
            slot_args={"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"},
            max_shots=1,
        )
        rid = st["run_id"]
        self.created_runs.append(rid)
        with self.assertRaises(ValueError):
            executor.run_generation(rid, phase="invalid_phase", confirmed=True, dry_run=True)

        dr = executor.run_generation(rid, phase="smoke", confirmed=True, dry_run=True)
        self.assertTrue(dr["ok"])
        st_after = orchestrator.load_run_state(rid)
        self.assertNotEqual(st_after["video_shots"][0]["status"], "completed")
        self.assertFalse(any("dry-run.local" in str(r.get("uploaded_url") or "") for r in st_after["video_shots"][0]["ref_images"]))

        # 5) _resolve_op_constraints handles wan-3.0-enhanced and t2v
        policy = loader.load_adapter_policy()
        t2v_c = executor._resolve_op_constraints(policy, "sed2-5", "t2v")
        self.assertEqual(t2v_c["max_ref_images"], 0)
        wan_c = executor._resolve_op_constraints(policy, "wan-3.0-enhanced", "video_edit")
        self.assertGreater(wan_c["max_ref_images"], 0)

    # ---------------- 4. media_ops ----------------
    def test_media_ops_voiceless_speaker_local_guard_and_probe_na(self) -> None:
        # 1) Voiceless speaker marks all ref_audios inactive instead of leaking wrong voice
        st = orchestrator.init_run_plan(
            blueprint_id="bp_huaqiang_maigua",
            variant_id="shell_rewrite_prop",
            slot_args={"Slot_Buyer": "char_dafeiyu"},
            topic="测试干声隔离",
        )
        rid = st["run_id"]
        self.created_runs.append(rid)
        s02 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_02")
        s02["speakers"] = ["无干声神秘路人"]
        orchestrator.save_run_state(st)

        media_ops.preprocess_run_media(rid, shot_ids=["shot_02"], upload=False, dry_run=True)
        st2 = orchestrator.load_run_state(rid)
        s02_after = next(s for s in st2["video_shots"] if s["shot_id"] == "shot_02")
        self.assertTrue(all(a.get("inactive_for_shot") is True for a in s02_after["ref_audios"]))

        # 2) extract_run_style_frame blocks arbitrary local path
        with self.assertRaises((ValueError, PermissionError)):
            media_ops.extract_run_style_frame(run_id=rid, source="/etc/passwd")

        # 3) probe_media handles "N/A" duration safely
        fake_ffprobe = subprocess.CompletedProcess(
            args=["ffprobe"],
            returncode=0,
            stdout=json.dumps({"streams": [{"codec_type": "video", "width": 100, "height": 100}], "format": {"duration": "N/A"}}),
            stderr="",
        )
        with mock.patch.object(media_ops.subprocess, "run", return_value=fake_ffprobe):
            pm = media_ops.probe_media(self.tmp / "fake.png")
            self.assertEqual(pm["duration_sec"], 0.0)
            self.assertEqual(pm["width"], 100)

    # ---------------- 5. orchestrator & shot_compiler ----------------
    def test_orchestrator_traversal_validation_research_img_blended_and_world_adapt(self) -> None:
        # 1) run_id traversal containment
        with self.assertRaises(ValueError):
            orchestrator.run_dir_of("../evil")
        with self.assertRaises(ValueError):
            orchestrator.run_dir_of("a/b")

        # 2) research_img:<id> in plan_init.slots works without crashing and build_ui_view succeeds
        img_p = _make_png(self.tmp / "res_char.png")
        rimg_id = "rimg_audit_test_01"
        web_research._register_research_image(
            rimg_id,
            {
                "image_id": rimg_id,
                "local_path": str(img_p),
                "source_url": "https://example.com/c.png",
                "label": "测试外部角色",
                "width": 128,
                "height": 128,
            },
        )
        try:
            st_r = orchestrator.init_run_plan(
                blueprint_id="bp_trouble_maker",
                slot_args={"Slot_Lead_A": f"research_img:{rimg_id}", "Slot_Lead_B": "char_doubao"},
                max_shots=1,
            )
            self.created_runs.append(st_r["run_id"])
            view = orchestrator.build_ui_view(st_r)
            self.assertEqual(view["run_id"], st_r["run_id"])
        finally:
            # Remove test entry from research image index cleanly
            with web_research._research_images_index_lock():
                idx_p = web_research.RESEARCH_IMAGES_INDEX
                if idx_p.exists():
                    idx_d = json.loads(idx_p.read_text(encoding="utf-8"))
                    if isinstance(idx_d, dict) and rimg_id in idx_d:
                        idx_d.pop(rimg_id, None)
                        idx_p.write_text(json.dumps(idx_d, ensure_ascii=False, indent=2), encoding="utf-8")

        # 3) Strict validation on budget.resolution, replace_slot.mode, add_shots invalid anchor
        st = orchestrator.init_run_plan(
            blueprint_id="bp_trouble_maker",
            slot_args={"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"},
            max_shots=2,
        )
        rid = st["run_id"]
        self.created_runs.append(rid)
        with self.assertRaises(ValueError):
            orchestrator.patch_run_stage(rid, "budget", {"resolution": "8k"})
        with self.assertRaises(ValueError):
            orchestrator.patch_run_stage(rid, "replace_slot", {"slot_id": "Slot_Backup_Dancers", "mode": "nonexistent_mode"})
        with self.assertRaises(ValueError):
            orchestrator.patch_run_stage(rid, "add_shots", {"replace_shot_id": "shot_999", "shots": [{"title": "x"}]})

        # 4) world_adapt honors scene_prompt alone and unbinds dropped shots on second call
        s0_id = st["video_shots"][0]["shot_id"]
        s1_id = st["video_shots"][1]["shot_id"]
        st_wa1 = orchestrator.patch_run_stage(
            rid,
            "world_adapt",
            {"target_style_name": "清新绘本", "scene_prompt": "阳光洒满的干净草地", "scene_bind_to_shots": [s0_id, s1_id]},
        )
        self.assertTrue(any(d["design_id"] == "design_scene_world" for d in st_wa1["design_image_stage"]))
        self.assertIn("design_scene_world", st_wa1["video_shots"][1]["depends_on_design_ids"])
        st_wa2 = orchestrator.patch_run_stage(
            rid,
            "world_adapt",
            {"target_style_name": "清新绘本", "scene_prompt": "阳光洒满的干净草地", "scene_bind_to_shots": [s0_id]},
        )
        self.assertNotIn("design_scene_world", st_wa2["video_shots"][1]["depends_on_design_ids"])

        # 5) qc_repair supports remove_refs + enable_audio change
        st_q = orchestrator.patch_run_stage(
            rid,
            "qc_repair",
            {"shot_id": s0_id, "issue": "切换纯视觉", "remove_refs": ["design_scene_world"], "enable_audio": False},
        )
        sh_q = next(s for s in st_q["video_shots"] if s["shot_id"] == s0_id)
        self.assertNotIn("design_scene_world", sh_q.get("depends_on_design_ids") or [])

        # 6) Blended plan handles non-character slots (Slot_Prop / Slot_Scene) cleanly & honors hero_smoke_shot
        st_bl = orchestrator.init_run_plan(
            segments=[
                {"blueprint_id": "bp_huaqiang_maigua", "variant_id": "shell_rewrite_prop", "max_shots": 1, "slots": {"Slot_Buyer": "char_dafeiyu"}},
                {"blueprint_id": "bp_trouble_maker", "max_shots": 1, "slots": {"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"}},
            ],
            hero_smoke_shot="seg2_shot_01",
        )
        self.created_runs.append(st_bl["run_id"])
        self.assertEqual(st_bl["summary"]["hero_smoke_shot_id"], "seg2_shot_01")

        # 7) shot_compiler bound_anchors strips replaced slot anchors from 未替换区域保持原样
        shot_sc = {
            "shot_id": "s_comp",
            "shot_spec": {
                "motion_primitive": "走位起舞",
                "default_scene_detail": "霓虹舞台",
                "slot_bindings": {"Slot_Lead_A": [{"pack_id": "char_naiwa", "canonical_name": "奶蛙", "anchor": "原片男舞者"}]},
                "slot_anchors": {"Slot_Lead_A": "原片男舞者", "Slot_Crowd": "观众席"},
                "original_ref_video": True,
            },
            "ref_images": [{"pack_id": "char_naiwa", "owner_name": "奶蛙", "role_tag": "三视图"}],
            "ref_audios": [],
        }
        shot_compiler.recompile_shot(shot_sc, st)
        self.assertNotIn("未替换区域保持原样：原片男舞者", shot_sc["prompt"])

    # ---------------- 6. catalog & web_research ----------------
    def test_catalog_style_and_filter_plus_web_research_guards(self) -> None:
        cat = LocalCatalogProvider()
        style_doc = cat.get("style", "style_anime_cel")
        self.assertEqual(style_doc["style_id"], "style_anime_cel")

        # Character asset_readiness filter is honored
        ph_chars = cat.search("", entity_types=["character"], filters={"asset_readiness": "placeholder"}, top_k=20)
        for item in ph_chars["results"]:
            self.assertEqual(item.get("asset_readiness"), "placeholder")

        # Strict Bilibili CDN check
        self.assertTrue(web_research._is_trusted_bilibili_cdn("https://i0.hdslb.com/bfs/archive/x.jpg"))
        self.assertFalse(web_research._is_trusted_bilibili_cdn("https://127.0.0.1.hdslb.com/x.jpg"))
        self.assertFalse(web_research._is_trusted_bilibili_cdn("https://i0.hdslb.com:8443/x.jpg"))

        # Strict scope validation
        with self.assertRaises(ValueError):
            web_research.infer_search_scope("test", "unknown_scope")

        # Invalid recommended_style_id returns "" instead of silently defaulting to style_anime_cel
        norm = web_research._normalize_analysis_output(
            {"visual_style_summary": "写实", "recommended_style_id": "nonexistent_style", "shots": []},
            research_ref_id="r1",
            title="t",
            source_url="https://example.com",
            platform="web",
            media_ownership="external",
            duration_sec=5.0,
            creative_goal="",
            max_shots=2,
            asr_transcript="",
            engine_used="mock",
            style_frame=None,
            preview_image_path=None,
            user_upload_id=None,
            shared={"styles": {"style_anime_cel": {}}, "editing_presets": {}},
        )
        self.assertEqual(norm["recommended_style_id"], "")

    # ---------------- 7. edit_script, edit_kit, uploads, loader, importer, upgrader ----------------
    def test_sandbox_env_allowlist_hardlink_corrupt_output_and_edit_kit_validation(self) -> None:
        # 1) Allowlist env strips arbitrary host secrets and PYTHONPATH
        with mock.patch.dict(os.environ, {"MY_CUSTOM_HOST_SECRET": "topsecret", "PYTHONPATH": "/evil/py"}):
            env = edit_script._build_script_env(
                ctx_path=self.tmp / "ctx.json",
                out_path=self.tmp / "out.mp4",
                work_dir=self.tmp / "work",
                run_dir=None,
                render_text_bin=None,
            )
        self.assertNotIn("MY_CUSTOM_HOST_SECRET", env)
        self.assertEqual(env["PYTHONPATH"], str(edit_script.SANDBOX_KIT_DIR.resolve()))

        # 2) Corrupt image/audio outputs fail validation instead of returning ok=True
        res_bad_img = edit_script.run_edit_script(
            "import os; open(os.environ['OUTPUT_PATH'], 'w').write('not a png')",
            language="python",
            run_id=None,
            output_target="artifact",
            output_ext=".png",
        )
        try:
            self.assertFalse(res_bad_img["ok"])
            self.assertIn("校验失败", res_bad_img["error"])
        finally:
            shutil.rmtree(edit_script.SCRATCH_EDITS_ROOT / res_bad_img["script_id"], ignore_errors=True)

        # 3) Hardlink output raises PermissionError
        res_hl_id = None
        try:
            with self.assertRaises(PermissionError):
                edit_script.run_edit_script(
                    "import os, pathlib\n"
                    "w = pathlib.Path(os.environ['WORK_DIR']) / 'a.png'\n"
                    "w.write_bytes(b'1234')\n"
                    "os.link(w, os.environ['OUTPUT_PATH'])\n",
                    language="python",
                    run_id=None,
                    output_target="artifact",
                    output_ext=".png",
                )
        finally:
            # Clean any scratch dir created during hardlink test
            for d in edit_script.SCRATCH_EDITS_ROOT.glob("ed_*"):
                if (d / "scripts").exists():
                    for sf in (d / "scripts").glob("*.py"):
                        if "os.link(w, os.environ['OUTPUT_PATH'])" in sf.read_text(encoding="utf-8", errors="ignore"):
                            shutil.rmtree(d, ignore_errors=True)

        # 4) edit_kit.render_text_batch rejects invalid dimensions and escaping paths
        sys.path.insert(0, str(edit_script.SANDBOX_KIT_DIR))
        import edit_kit  # type: ignore
        with mock.patch.dict(os.environ, {"RENDER_TEXT_BIN": sys.executable, "WORK_DIR": str(self.tmp)}):
            with self.assertRaises(ValueError):
                edit_kit.render_text_batch([{"output": str(self.tmp / "t.png"), "width": 0, "height": 100, "text": "hi"}])
            with self.assertRaises(PermissionError):
                edit_kit.render_text_batch([{"output": "/tmp/escape_edit_kit_test.png", "width": 100, "height": 100, "text": "hi"}])

    def test_uploads_cross_session_isolation_and_refcount_delete(self) -> None:
        img = _make_png(self.tmp / "shared.png", color="0x557799")
        u_a = uploads.register_upload_file(img, filename="alice.png", note="Alice", conversation_id="conv_audit_A")
        u_b = uploads.register_upload_file(img, filename="bob.png", note="Bob", conversation_id="conv_audit_B")
        self.created_uploads.append((u_a["upload_id"], "conv_audit_A"))
        self.created_uploads.append((u_b["upload_id"], "conv_audit_B"))

        self.assertNotEqual(u_a["upload_id"], u_b["upload_id"])
        self.assertEqual(uploads.get_upload(u_a["upload_id"], conversation_id="conv_audit_A")["filename"], "alice.png")
        self.assertEqual(uploads.get_upload(u_b["upload_id"], conversation_id="conv_audit_B")["filename"], "bob.png")

        # Session B cannot delete Session A's upload
        self.assertFalse(uploads.delete_upload(u_a["upload_id"], conversation_id="conv_audit_B"))
        self.assertTrue(Path(u_a["local_path"]).exists())

        # Deleting Session B's record preserves disk file while Session A still references it
        self.assertTrue(uploads.delete_upload(u_b["upload_id"], conversation_id="conv_audit_B"))
        self.assertTrue(Path(u_a["local_path"]).exists())

        # Deleting Session A's record unlinks disk file cleanly
        self.assertTrue(uploads.delete_upload(u_a["upload_id"], conversation_id="conv_audit_A"))
        self.assertFalse(Path(u_a["local_path"]).exists())

    def test_loader_importer_and_upgrader_safety_and_aspect_ratio(self) -> None:
        # 1) loader containment & pack_id traversal guard
        self.assertIsNone(loader._resolve_local_file(self.tmp, "/etc/passwd"))
        self.assertIsNone(loader._resolve_local_file(self.tmp, "../../../../../../etc/passwd"))
        with self.assertRaises(ValueError):
            loader.load_character_pack("../evil")

        # 2) template_importer _find_bundle_assets_root never climbs above extract_root
        outer_assets = self.tmp / "assets"
        outer_assets.mkdir()
        inner_root = self.tmp / "extract_root"
        inner_root.mkdir()
        self.assertIsNone(template_importer._find_bundle_assets_root(inner_root, inner_root))

        # 3) template_importer rejects escaping symlinks & skips .legacy_backup
        bad_dir = self.tmp / "bad_pkg"
        bad_dir.mkdir()
        (bad_dir / "link_etc").symlink_to("/etc/hosts")
        with self.assertRaises(ValueError):
            template_importer._assert_no_escaping_symlinks(bad_dir, bad_dir)

        # 4) template_upgrader preserves 9:16 portrait ratio and rolls back on v3 validation failure
        bp_916 = self.tmp / "bp_portrait_test"
        bp_916.mkdir()
        manifest_invalid = {
            "schema_version": "template.blueprint/v2",
            "blueprint_id": "bp_portrait_test",
            "title": "竖屏测试",
            "template_category": "INVALID_CATEGORY_FOR_ROLLBACK",
            "source_video_mode": "带原片切片",
            "sound_mode": "纯音乐后期贴回",
            "default_aspect_ratio": "9:16",
            "slots": [{"slot_id": "Slot_A", "slot_type": "主角", "role_name": "主角"}],
            "variants": {"default": {"title": "默认", "shot_ids": ["s01"]}},
        }
        (bp_916 / "manifest.json").write_text(json.dumps(manifest_invalid, ensure_ascii=False), encoding="utf-8")
        (bp_916 / "shots.json").write_text(
            json.dumps({"shots": [{"shot_id": "s01", "index": 1, "duration_ms": 3000, "present_slots": ["Slot_A"]}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        rep_rb = template_upgrader.upgrade_blueprint_to_v3(bp_916, use_llm=False)
        self.assertTrue(rep_rb["rolled_back"])
        self.assertEqual(json.loads((bp_916 / "manifest.json").read_text(encoding="utf-8"))["schema_version"], "template.blueprint/v2")

        # Now make it valid v2 with 9:16 and verify 9:16 竖屏 is preserved!
        manifest_valid = dict(manifest_invalid, template_category="纯视觉替换")
        (bp_916 / "manifest.json").write_text(json.dumps(manifest_valid, ensure_ascii=False), encoding="utf-8")
        rep_ok = template_upgrader.upgrade_blueprint_to_v3(bp_916, use_llm=False)
        self.assertFalse(rep_ok["rolled_back"])
        self.assertEqual(rep_ok["v3_validation_errors"], [])
        upgraded_m = json.loads((bp_916 / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(upgraded_m["default_aspect_ratio"], "9:16 竖屏")

    # ---------------- 8. GUI / Extension / CLI / Prompts contracts ----------------
    def test_worker_extension_cli_and_prompt_contracts(self) -> None:
        cli_path = EXP_ROOT / "core" / "cli.py"
        r_style = subprocess.run(
            [sys.executable, str(cli_path), "catalog-get", "--type", "style", "--id", "style_anime_cel"],
            cwd=str(EXP_ROOT),
            capture_output=True,
            text=True,
            check=True,
        )
        parsed = json.loads(r_style.stdout)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["data"]["style_id"], "style_anime_cel")

        tools_src=(EXP_ROOT.parents[1]/'dsh-worker'/'tools.py').read_text(encoding='utf-8')
        self.assertIn('reference_discover',tools_src)
        self.assertIn('extract_style_frame',tools_src)
        self.assertIn('run_edit_script',tools_src)

        dir_md = (EXP_ROOT.parents[1] / "dsh-worker" / "director.md").read_text(encoding="utf-8")
        self.assertNotIn("库外新角色", dir_md)
        self.assertIn("character_source_refs", dir_md)


if __name__ == "__main__":
    unittest.main()

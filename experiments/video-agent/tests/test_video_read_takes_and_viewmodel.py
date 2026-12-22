"""Technical video checks, shot operations and Studio view models."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core.loader import load_all_characters  # noqa: E402
from core.orchestrator import (  # noqa: E402
    build_ui_view,
    init_run_plan,
    load_run_state,
    patch_run_stage,
    run_dir_of,
    save_run_state,
)
from core.video_read import read_video, run_tech_audit  # noqa: E402


def _make_test_mp4(dst: Path, duration: float = 2.0, with_audio: bool = True, black: bool = False, silent_audio: bool = False) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    # Use animated testsrc2 for normal motion clips so freezedetect does not flag static frames
    vsrc = f"color=c=black:s=640x360:d={duration}" if black else f"testsrc2=size=640x360:rate=24:duration={duration}"
    cmd = ["ffmpeg", "-y", "-f", "lavfi", "-i", vsrc]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast"]
    if with_audio:
        if silent_audio:
            cmd += ["-af", "volume=0"]
        cmd += ["-c:a", "aac", "-shortest"]
    else:
        cmd += ["-an"]
    cmd.append(str(dst))
    subprocess.run(cmd, check=True, capture_output=True, timeout=30)
    return dst


class VideoReadTakesAndViewModelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.created_runs: list[str] = []

    def tearDown(self) -> None:
        for rid in self.created_runs:
            rdir = run_dir_of(rid)
            if rdir.exists():
                shutil.rmtree(rdir, ignore_errors=True)

    def _pick_ready_character_id(self) -> str:
        chars = load_all_characters()
        for cid, ch in chars.items():
            if ch.get("entry_type") == "单角色" and any(v.get("local_path") and Path(v["local_path"]).exists() for v in ch.get("views", [])):
                return cid
        return "char_doubao"

    def _init_feifan(self) -> dict:
        st = init_run_plan(
            blueprint_id="bp_feifan_zhi_ai",
            variant_id="chorus_highlight_6shot",
            slot_args={"Slot_B": self._pick_ready_character_id()},
            resolution="480p",
            max_shots=3,
        )
        self.created_runs.append(st["run_id"])
        return st

    def test_video_read_l0_audit_and_offline_fallback_and_invoker_merge(self) -> None:
        st = self._init_feifan()
        rid = st["run_id"]
        sid = st["video_shots"][0]["shot_id"]
        gen_mp4 = run_dir_of(rid) / "generated" / f"{sid}_v1.mp4"
        _make_test_mp4(gen_mp4, duration=2.0, with_audio=False, black=False)

        live = load_run_state(rid)
        live["video_shots"][0]["generated_local_path"] = str(gen_mp4)
        live["video_shots"][0]["status"] = "completed"
        save_run_state(live)

        # 1. Offline fallback builds HD keyframe grid + deterministic L0 checks
        fb = read_video(source=sid, run_id=rid, mode="qc_audit", offline_fallback=True)
        self.assertEqual(fb["engine"], "fallback_keyframes")
        self.assertTrue(fb["fallback_grid_path"] and Path(fb["fallback_grid_path"]).exists())
        self.assertEqual(fb["tech_checks"]["width"], 640)
        self.assertAlmostEqual(fb["tech_checks"]["duration_sec"], 2.0, delta=0.3)

        # 2. Custom invoker simulating multimodal L1 audio-visual audit + run_state incremental merge
        def fake_invoker(_req: dict) -> dict:
            return {
                "verdict": "pass",
                "summary": "画面稳定，角色五官与设定一致，运镜流畅。",
                "overall_description": "测试短片画面正常",
                "visual_consistency": {"score": 9, "character_match": "一致", "style_match": "一致", "text_or_watermark_glitches": "无"},
                "motion_and_camera": {"score": 9, "camera_movement": "平稳", "continuity": "连贯"},
                "audio_and_lipsync": {"has_speech": False, "heard_transcript": "无", "matches_expected_dialogue": None, "lipsync_quality": "无对白"},
                "timeline_notes": [{"time_range": "0.0s-2.0s", "visual": "蓝屏测试", "audio": "无"}],
                "issues": [],
                "repair_suggestion": "",
            }

        rep = read_video(source=sid, run_id=rid, mode="qc_audit", invoker=fake_invoker)
        self.assertEqual(rep["verdict"], "pass")
        self.assertTrue(rep["passed"])

        after = load_run_state(rid)
        self.assertGreaterEqual(len(after.get("qc_reports", [])), 2)
        self.assertEqual(after["video_shots"][0]["latest_qc_report"]["verdict"], "pass")

        # 3. Tech audit flags black video + missing expected audio as blockers
        with tempfile.TemporaryDirectory() as td:
            blk = _make_test_mp4(Path(td) / "black_silent.mp4", duration=1.5, with_audio=False, black=True)
            audit = run_tech_audit(blk, target_duration_sec=1.5, expect_audio=True)
            self.assertTrue(audit["blockers"], f"Expected blockers for black+missing audio, got {audit}")

    def test_technical_audio_expectation_accepts_non_speech_and_rejects_silence(self) -> None:
        import hashlib
        import uuid
        from scripts.real_machine_hooks import DirectToolEvidence

        test_root = EXP_ROOT.parents[1] / ".data"
        test_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="audio-expectation-", dir=test_root) as td, \
                DirectToolEvidence(self._testMethodName, {'execution_id': uuid.uuid4().hex}) as evidence:
            originals = []
            audits = []

            def make(name, **options):
                path = Path(td) / name
                self.assertFalse(path.exists())
                def create():
                    clip = _make_test_mp4(path, duration=1.5, **options)
                    self.assertEqual(clip, path)
                    size = clip.stat().st_size
                    self.assertGreater(size, 0)
                    self.assertLessEqual(size, 2 * 1024 * 1024)
                    originals.append((clip, hashlib.sha256(clip.read_bytes()).hexdigest(), size))
                    return size
                evidence.call('ffmpeg_fixture_create', create,
                              lambda size: {'result_category': 'synthetic_clip_created', 'actual_bytes': size})
                return path

            def inspect(path):
                def execute():
                    self.assertIn(path, [row[0] for row in originals])
                    result = run_tech_audit(path, expect_audio=True)
                    audits.append((path, result))
                    return result
                return evidence.call('run_tech_audit', execute,
                    lambda result: {'result_category': 'technical_check_complete',
                                    'result_count': len(result['blockers'])})

            missing = make("no-audio.mp4", with_audio=False)
            audit = inspect(missing)
            self.assertIn("预期包含声音，但成片缺少音频流", audit["blockers"])
            # Audio expectations include music/effects: a non-speech tone is valid,
            # while an existing but silent stream must still fail the technical check.
            for silent in (False, True):
                with self.subTest(silent_audio=silent):
                    clip = make(f"tone-{silent}.mp4", silent_audio=silent)
                    audio = inspect(clip)
                    self.assertTrue(audio["has_audio"])
                    self.assertEqual(bool(audio["blockers"]), silent)
                    if silent:
                        self.assertIn("近似全静音", " ".join(audio["blockers"]))
                        self.assertNotIn("配音", " ".join(audio["blockers"]))

            def route():
                self.assertEqual([row['name'] for row in evidence.calls],
                                 ['ffmpeg_fixture_create', 'run_tech_audit'] * 3)
                self.assertEqual([bool(row[1]['blockers']) for row in audits], [True, False, True])
                return {'result_count': len(evidence.calls), 'matched_count': len(audits)}

            def original():
                for path, digest, size in originals:
                    self.assertEqual(path.stat().st_size, size)
                    self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), digest)
                self.assertEqual([row[0] for row in audits], [row[0] for row in originals])
                return {'matched_count': len(originals)}

            def no_duplicate():
                files = list(Path(td).iterdir())
                self.assertEqual(set(files), {row[0] for row in originals})
                self.assertEqual(len(files), 3)
                self.assertEqual(len({row[1] for row in originals}), 3)
                self.assertEqual(len(audits), len(files))
                return {'resource_count': len(files), 'result_count': len(audits)}

            evidence.assertion('dedicated_tools_first', route)
            evidence.assertion('original_identity_preserved', original)
            evidence.assertion('no_duplicate_side_effects', no_duplicate)

    def test_remove_reorder_shots_and_structured_ui_view(self) -> None:
        st = self._init_feifan()
        rid = st["run_id"]
        orig_ids = [s["shot_id"] for s in st["video_shots"]]
        self.assertEqual(len(orig_ids), 3)

        # Reorder shots
        reordered = patch_run_stage(rid, "reorder_shots", {"shot_ids": [orig_ids[2], orig_ids[0], orig_ids[1]]})
        self.assertEqual([s["shot_id"] for s in reordered["video_shots"]], [orig_ids[2], orig_ids[0], orig_ids[1]])
        self.assertEqual([s["index"] for s in reordered["video_shots"]], [1, 2, 3])

        # Remove one shot
        removed = patch_run_stage(rid, "remove_shots", {"shot_ids": [orig_ids[1]]})
        self.assertEqual([s["shot_id"] for s in removed["video_shots"]], [orig_ids[2], orig_ids[0]])

        # Verify build_ui_view produces clean readable_shots & categorized artifacts
        view = build_ui_view(removed)
        self.assertEqual(view["overview"]["total_shots"], 2)
        self.assertEqual(len(view["readable_shots"]), 2)
        self.assertTrue(all(rs["visual"] for rs in view["readable_shots"]))
        self.assertTrue(any(a["folder"] == "characters" for a in view["artifacts"]))

    def test_default_image_model_routes_to_gpt_image_2_6(self) -> None:
        from core.loader import load_adapter_policy

        pol = load_adapter_policy()
        dd = pol["image_routes"]["default_design"]
        self.assertEqual(dd["primary"]["model"], "gpt-image-2-6-sunburst")
        self.assertEqual(dd["primary"]["params"].get("image_quality"), "high")
        self.assertEqual(dd["fallback_1"]["model"], "gpt-image-2-6-flare")
        self.assertEqual(pol["image_model_frontend_aliases"].get("gpt-image-2.6"), "gpt-image-2-6-sunburst")

        st = self._init_feifan()
        rid = st["run_id"]
        patched = patch_run_stage(
            rid,
            "add_ref_image",
            {
                "ref_id": "scene_test_26",
                "title": "测试场景图",
                "prompt": "干净的二次元街景空镜，无文字无路人",
                "require_source_refs": False,
                "bind_to_shots": [st["video_shots"][0]["shot_id"]],
            },
        )
        design = next(d for d in patched["design_image_stage"] if d["design_id"] == "scene_test_26")
        self.assertEqual(design["adapter_routes"]["primary"]["model"], "gpt-image-2-6-sunburst")

    def test_conversation_first_prompt_without_forced_plan_push(self) -> None:
        director_md = (EXP_ROOT.parents[1] / "dsh-worker" / "director.md").read_text(encoding="utf-8")
        self.assertIn("对话优先原则", director_md)
        self.assertIn("先说人话讲清方案", director_md)
        self.assertIn("自由沟通", director_md)

    def test_template_video_policy_preserved_and_scene_replace_world_knowledge(self) -> None:
        import json
        from core.loader import TEMPLATES_ROOT, load_adapter_policy, load_all_blueprints

        base_pol = json.loads((TEMPLATES_ROOT / "platform" / "model_adapter_policy.json").read_text(encoding="utf-8"))
        pol = load_adapter_policy()
        for mode_cfg in pol["video_routes"].values():
            for risk_cfg in mode_cfg.values():
                self.assertEqual(risk_cfg["primary"]["model"], "paiwo-v7")
                if "short_clip_chain" in risk_cfg:
                    self.assertEqual(risk_cfg["short_clip_chain"]["primary"]["model"], "paiwo-v7")

        for bid in sorted(load_all_blueprints().keys()):
            st = init_run_plan(
                blueprint_id=bid,
                slot_args={"Slot_A": "char_naiwa", "Slot_B": "char_doubao", "Slot_Buyer": "char_naiwa", "Slot_Lead_A": "char_naiwa"},
                max_shots=2,
            )
            self.created_runs.append(st["run_id"])
            self.assertEqual(st["design_image_stage"], [], f"{bid} must not force pre-created design_image_stage")
            for sh in st["video_shots"]:
                if sh["shot_state"] == "generate":
                    self.assertEqual(sh["depends_on_design_ids"], [], f"{bid}/{sh['shot_id']}")

        # Class 2C script patch with legacy keyframe_scene_desc stays pure omni-reference ref2v on template policy model
        st_2c = init_run_plan(
            blueprint_id="bp_feifan_parody_beat",
            variant_id="chorus_6beat",
            slot_args={"Slot_Char_A": "char_naiwa", "Slot_Char_B": "char_doubao"},
            max_shots=2,
        )
        self.created_runs.append(st_2c["run_id"])
        patched = patch_run_stage(
            st_2c["run_id"],
            "script",
            {
                "items": [
                    {
                        "beat_id": st_2c["video_shots"][0]["shot_id"],
                        "keyframe_scene_desc": "法式雨街西瓜摊起幅构图",
                        "motion_prompt": "奶蛙转西瓜耍帅，豆包撇嘴走近",
                    }
                ]
            },
        )
        self.assertEqual(patched["design_image_stage"], [])
        self.assertIn("法式雨街西瓜摊起幅构图", patched["video_shots"][0]["prompt"])
        self.assertEqual(
            patched["video_shots"][0]["adapter_routes"]["primary"]["model"],
            "paiwo-v7",
        )
        self.assertEqual(patched["video_shots"][0]["adapter_routes"]["primary"]["params"]["generate_type"], "ref2v")

        # Binding a scene replacement image to a clip-driven shot keeps BOTH [参考视频1] and scene [参考图N] indexed
        st_tm = init_run_plan(
            blueprint_id="bp_trouble_maker",
            variant_id="chorus_5shot",
            slot_args={"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"},
        )
        self.created_runs.append(st_tm["run_id"])
        st_tm = patch_run_stage(
            st_tm["run_id"],
            "add_ref_image",
            {
                "ref_id": "scene_london_street",
                "title": "绘本伦敦街景空镜",
                "role_tag": "场景空镜",
                "prompt": "法式二维绘本伦敦街景空镜，无人物无文字",
                "bind_to_shots": ["shot_05"],
            },
        )
        s05 = next(s for s in st_tm["video_shots"] if s["shot_id"] == "shot_05")
        self.assertEqual(
            s05["adapter_routes"]["primary"]["model"],
            "paiwo-v7",
        )
        self.assertIn("参考视频（按提交顺序严格对应）：[参考视频1]", s05["prompt"])
        self.assertIn("绘本伦敦街景空镜", s05["prompt"])

        # Director prompt includes scene-replacement co-reference world knowledge & no forced keyframes
        director_md = (EXP_ROOT / "prompts" / "director.md").read_text(encoding="utf-8")
        self.assertNotIn("借壳换道具时先生成该道具的定妆图", director_md)
        self.assertNotIn("仅借曲重写时先生成所选版本各拍的首帧", director_md)
        self.assertIn("默认直接走全能参考", director_md)
        self.assertIn("涉及场景/画风替换时，必须把「目标场景图」与「原片切片」一起引用", director_md)
        self.assertIn("必须直接点名每个素材的具体编号及其职责", director_md)
        self.assertIn("严禁脑补添加", director_md)

    def test_shot_states_routes_qc_repair_index_and_local_upscale(self) -> None:
        from core.media_ops import MIN_REF_VIDEO_PIXELS, preprocess_run_media, probe_media

        # 2) Toggle reuse_clean shot (shot_04 in bp_trouble_maker) -> generate auto-populates adapter_routes
        st = init_run_plan(
            blueprint_id="bp_trouble_maker",
            variant_id="full_10shot",
            slot_args={"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"},
        )
        self.created_runs.append(st["run_id"])
        s04_before = next(s for s in st["video_shots"] if s["shot_id"] == "shot_04")
        self.assertEqual(s04_before["shot_state"], "reuse_clean")
        self.assertFalse(s04_before.get("adapter_routes"))

        st = patch_run_stage(st["run_id"], "shot_states", {"updates": {"shot_04": "generate"}})
        s04_after = next(s for s in st["video_shots"] if s["shot_id"] == "shot_04")
        self.assertEqual(s04_after["shot_state"], "generate")
        self.assertEqual(s04_after["generation_mode"], "原片视觉换角")
        self.assertIn("primary", s04_after.get("adapter_routes") or {})
        self.assertIn("[参考视频1]", s04_after["prompt"])

        # 3) qc_repair with explicit prompt preserves 【当前实绑参考索引】
        st = patch_run_stage(
            st["run_id"],
            "qc_repair",
            {
                "shot_id": "shot_05",
                "issue": "修正伴舞残留",
                "prompt": "保持[参考视频1]动作，替换为[参考图1]奶蛙和[参考图2]豆包。",
            },
        )
        s05 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_05")
        self.assertIn("【当前实绑参考索引】", s05["prompt"])
        self.assertIn("[参考视频1]", s05["prompt"])
        self.assertIn("[参考图1]", s05["prompt"])

        # 4) Low-res Trouble Maker clip (832x468 = 389376px < 407696px) is auto-upscaled above sed2-5 floor
        prep = preprocess_run_media(st["run_id"], shot_ids=["shot_05"], dry_run=True)
        vid_rep = next(v for v in prep["videos"] if v["shot_id"] == "shot_05")
        self.assertIn("upscaled", vid_rep["action"])
        out_info = probe_media(Path(vid_rep["dst"]))
        self.assertGreaterEqual(out_info["width"] * out_info["height"], MIN_REF_VIDEO_PIXELS)
        self.assertEqual(out_info["width"] % 2, 0)
        self.assertEqual(out_info["height"] % 2, 0)
        self.assertFalse(out_info["has_audio"])


if __name__ == "__main__":
    unittest.main()

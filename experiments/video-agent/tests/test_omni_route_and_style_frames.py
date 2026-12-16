"""Tests for omni-reference-first routing, style-frame extraction, world-anchor blending & P0 guardrails."""

from __future__ import annotations

import json
import shutil
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core.executor import run_generation
from core.loader import load_blueprint
from core.media_ops import extract_qc_sheet, extract_run_style_frame, preprocess_run_media, probe_media
from core.orchestrator import authorize_run_generation
from core.orchestrator import init_run_plan, load_run_state, patch_run_stage, run_dir_of, save_run_state
from mock_upload import mock_asset_upload


class TestOmniRouteAndStyleFrames(unittest.TestCase):
    def setUp(self) -> None:
        self._created_runs: list[str] = []
        self.enterContext(mock_asset_upload())

    def tearDown(self) -> None:
        for rid in self._created_runs:
            shutil.rmtree(run_dir_of(rid), ignore_errors=True)

    def _init(self, **kwargs):
        st = init_run_plan(**kwargs)
        self._created_runs.append(st["run_id"])
        return st

    def test_blended_world_anchor_unifies_style_char_variants_and_audio_swap(self) -> None:
        # Exercise a missing-source blend independently of which assets are installed.
        def load_with_missing_clips(blueprint_id):
            bp = load_blueprint(blueprint_id)
            if bp["blueprint_id"] == "bp_huaqiang_maigua":
                bp["asset_readiness"] = "placeholder"
                for shot in bp["shots"]:
                    shot["clean_clip_local"] = None
            return bp

        loader = patch("core.orchestrator.load_blueprint", side_effect=load_with_missing_clips)
        loader.start()
        self.addCleanup(loader.stop)
        st = self._init(
            segments=[
                {
                    "blueprint_id": "bp_huaqiang_maigua",
                    "label": "买瓜桥段",
                    "variant_id": "shell_rewrite_prop",
                    "slots": {"Slot_Buyer": "char_naiwa"},
                    "topic": "大西瓜",
                    "enable_audio": True,
                },
                {
                    "blueprint_id": "bp_feifan_zhi_ai",
                    "label": "非凡之爱主段",
                    "variant_id": "chorus_highlight_6shot",
                    "max_shots": 2,
                    "slots": {"Slot_A": "char_naiwa", "Slot_B": "char_doubao"},
                    "enable_audio": True,
                },
            ],
            resolution="480p",
        )
        # 1) No hardcoded forced design_image_stage
        self.assertEqual(st["design_image_stage"], [])
        # 2) No silent max_shots=2 truncation on segment 1 (bp_huaqiang_maigua shell_rewrite_prop has 8 shots)
        self.assertEqual(len(st["segments"][0]["shot_ids"]), 8)
        self.assertEqual(len(st["segments"][1]["shot_ids"]), 2)
        # 3) World anchor automatically selects ready bp_feifan_zhi_ai (二维绘本), NOT placeholder 写实真人
        self.assertEqual(st["world_anchor"]["blueprint_id"], "bp_feifan_zhi_ai")
        self.assertEqual(st["world_anchor"]["base_visual_style"], "二维绘本")
        self.assertTrue(st["segments"][0]["borrow_structure_only"])
        # 4) Segment 1's missing-clip shot_01 converts cleanly to omni-reference ref2v (no mid-batch block)
        seg1_s1 = next(s for s in st["video_shots"] if s["shot_id"] == "seg1_shot_01")
        self.assertEqual(seg1_s1["generation_mode"], "多图配干声重拍")
        self.assertEqual(seg1_s1["adapter_routes"]["primary"]["params"]["generate_type"], "ref2v")
        # 5) Unified character locking across BOTH segments: char_naiwa locks style_2d everywhere (never 3D in seg1 + 2D in seg2!)
        naiwa_paths = {
            r.get("path")
            for sh in st["video_shots"]
            for r in sh.get("ref_images", [])
            if r.get("pack_id") == "char_naiwa"
        }
        self.assertEqual(naiwa_paths, {"views/style_2d.png"})
        # 6) max_shots preserves chronological order (seg2_shot_01, seg2_shot_02) and enable_audio=True routes through PixVerse V7 ref2v
        seg2_ids = [s["shot_id"] for s in st["video_shots"] if s["shot_id"].startswith("seg2_")]
        self.assertEqual(seg2_ids, ["seg2_shot_01", "seg2_shot_02"])
        seg2_s2 = next(s for s in st["video_shots"] if s["shot_id"] == "seg2_shot_02")
        self.assertEqual(seg2_s2["adapter_routes"]["primary"]["model"], "paiwo-v7")
        p_params = seg2_s2["adapter_routes"]["primary"]["params"]
        self.assertEqual(p_params["generate_type"], "ref2v")
        self.assertTrue(p_params["sound"])
        self.assertFalse(p_params.get("keep_original_sound", False))
        self.assertNotIn("无需生成背景音乐与对白", seg2_s2["prompt"])
        self.assertTrue(seg2_s2["ref_audios"])

    def test_extract_style_frame_composable_ref_image_shot_refs_and_removal(self) -> None:
        st = self._init(
            segments=[
                {
                    "blueprint_id": "bp_huaqiang_maigua",
                    "label": "买瓜段",
                    "max_shots": 3,
                    "slots": {"Slot_Buyer": "char_naiwa"},
                    "enable_audio": True,
                },
                {
                    "blueprint_id": "bp_feifan_zhi_ai",
                    "label": "非凡之爱段",
                    "max_shots": 1,
                    "slots": {"Slot_A": "char_naiwa", "Slot_B": "char_doubao"},
                    "enable_audio": False,
                },
            ]
        )
        rid = st["run_id"]

        # 1) Agent actively extracts a style frame from Feifan source clip
        fr = extract_run_style_frame(
            rid,
            source="blueprint:bp_feifan_zhi_ai:shot_01",
            ratio=0.5,
            frame_id="frame_feifan_street",
            label="非凡之爱街景画风帧",
        )
        self.assertEqual(fr["ref_token"], "frame:frame_feifan_street")
        self.assertTrue(Path(fr["local_path"]).exists())
        self.assertGreater(fr["width"], 100)

        # 2) Agent adds a pure scene reference image grounded on the extracted style frame & binds to multiple shots
        st = patch_run_stage(
            rid,
            "add_ref_image",
            {
                "ref_id": "scene_melon_stall",
                "title": "绘本风街边瓜摊空镜",
                "role_tag": "场景空镜",
                "source_refs": ["frame:frame_feifan_street"],
                "prompt": "严格对齐[参考图1]的法式二维手绘水粉画风，绘制一张不含任何人物的街边西瓜摊空镜，木板桌上有大西瓜与电子秤，无招牌文字。",
                "bind_to_shots": ["seg1_shot_01", "seg1_shot_02"],
            },
        )
        self.assertEqual(len(st["design_image_stage"]), 1)
        d0 = next(d for d in st["design_image_stage"] if d["design_id"] == "scene_melon_stall")
        self.assertEqual(d0["design_id"], "scene_melon_stall")
        self.assertEqual(d0["ref_images"][0]["frame_id"], "frame_feifan_street")
        for sid in ("seg1_shot_01", "seg1_shot_02"):
            sh = next(s for s in st["video_shots"] if s["shot_id"] == sid)
            self.assertIn("scene_melon_stall", sh["depends_on_design_ids"])
            self.assertTrue(any(r.get("stage_ref") == "design:scene_melon_stall" for r in sh["ref_images"]))
            self.assertIn("【当前实绑参考索引】", sh["prompt"])

        # 3) Agent flexibly binds char_doubao into seg1_shot_02 (bypassing 1-slot blueprint limitation)
        st = patch_run_stage(
            rid,
            "shot_refs",
            {
                "shot_ids": ["seg1_shot_02"],
                "add_characters": ["char_doubao"],
                "speakers": ["奶蛙"],
            },
        )
        s02 = next(s for s in st["video_shots"] if s["shot_id"] == "seg1_shot_02")
        self.assertEqual({r.get("pack_id") for r in s02["ref_images"] if r.get("pack_id")}, {"char_naiwa", "char_doubao"})
        # Non-speaking co-star char_doubao must NOT have its dry audio bound when speakers=["奶蛙"]
        self.assertEqual({a.get("pack_id") for a in s02["ref_audios"] if a.get("pack_id")}, {"char_naiwa"})
        self.assertEqual(s02["speakers"], ["奶蛙"])

        # 4) QC sheet compares generated scene_melon_stall strictly against its own source_ref (frame_feifan_street)
        d0 = next(d for d in st["design_image_stage"] if d["design_id"] == "scene_melon_stall")
        d0["local_path"] = fr["local_path"]
        d0["status"] = "completed"
        save_run_state(st)
        qc = extract_qc_sheet(rid, shot_ids=["scene_melon_stall"])
        self.assertTrue(Path(qc["sheet_path"]).exists())
        self.assertIn("design_scene_melon_stall(refs=1+gen)", qc["rows"])

        # 5) QC repair works on design_image_stage directly with clean positive prompt rewrite AND remove_ref_image cleans up cleanly
        st = patch_run_stage(
            rid,
            "qc_repair",
            {
                "design_id": "scene_melon_stall",
                "issue": "去掉木桌角落多余纸牌文字",
                "prompt": "严格对齐[参考图1]的法式二维手绘水粉画风，绘制一张不含任何人物的街边西瓜摊空镜，木板桌上有饱满西瓜与简洁电子秤，桌面干净无纸牌无文字。",
            },
        )
        d0 = next(d for d in st["design_image_stage"] if d["design_id"] == "scene_melon_stall")
        self.assertEqual(d0["status"], "pending_repair")
        self.assertIn("桌面干净无纸牌无文字", d0["prompt"])
        self.assertNotIn("【单镜返修重点指令】", d0["prompt"])

        st = patch_run_stage(rid, "remove_ref_image", {"ref_id": "scene_melon_stall"})
        self.assertEqual(st["design_image_stage"], [])
        s02_after = next(s for s in st["video_shots"] if s["shot_id"] == "seg1_shot_02")
        self.assertEqual(s02_after["depends_on_design_ids"], [])
        self.assertFalse(any(r.get("stage_ref") == "design:scene_melon_stall" for r in s02_after["ref_images"]))

    def test_p0_guardrails_no_t2v_fallback_audio_15s_trim_and_0ref_image_block(self) -> None:
        st = self._init(
            blueprint_id="free_create",
            slot_args={"Slot_A": "char_naiwa", "Slot_B": "char_doubao"},
            topic="买瓜对话",
            enable_audio=True,
            max_shots=2,
        )
        rid = st["run_id"]

        # 1) Speaker filtering keeps ONLY 奶蛙 audio on shot_01 (avoiding 17.16s > 15s rejection);
        #    on shot_02 BOTH speak -> auto-trims both audios so total <= 14.5s!
        st = patch_run_stage(
            rid,
            "script",
            {
                "items": [
                    {
                        "shot_id": "shot_01",
                        "speaker": "奶蛙",
                        "visual_action_note": "奶蛙拍了拍桌上的大西瓜",
                        "new_dialogue": "老板你这瓜保熟吗？",
                    },
                    {
                        "shot_id": "shot_02",
                        "speakers": ["奶蛙", "豆包"],
                        "visual_action_note": "两人互相吐槽",
                        "new_dialogue": "我开水果摊的能卖你生瓜蛋子？",
                    },
                ]
            },
        )
        s01 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_01")
        self.assertIn("奶蛙拍了拍桌上的大西瓜", s01["prompt"])
        self.assertIn("老板你这瓜保熟吗？", s01["prompt"])
        self.assertEqual(s01["speakers"], ["奶蛙"])

        preprocess_run_media(rid, upload=False, dry_run=True)
        reloaded = load_run_state(rid)
        rs01 = next(s for s in reloaded["video_shots"] if s["shot_id"] == "shot_01")
        rs02 = next(s for s in reloaded["video_shots"] if s["shot_id"] == "shot_02")
        # shot_01: non-speaking char_doubao audio is excluded cleanly at script stage (only active speaker char_naiwa bound)
        self.assertEqual([a.get("pack_id") for a in rs01["ref_audios"]], ["char_naiwa"])
        self.assertFalse(rs01["ref_audios"][0].get("inactive_for_shot"))
        # shot_02: combined preprocessed audio duration <= 14.5s
        tot_dur = 0.0
        for a in rs02["ref_audios"]:
            p_a = Path(a.get("preprocessed_local") or a["local_path"])
            tot_dur += probe_media(p_a)["duration_sec"]
        self.assertLessEqual(tot_dur, 14.5)

        # 2) Fallback on 多图配干声重拍 must NEVER strip ref_images into t2v!
        for r in rs01["ref_images"]:
            r["uploaded_url"] = f"https://cdn.example/{r.get('pack_id')}.png"
        for a in rs01["ref_audios"]:
            a["uploaded_url"] = f"https://cdn.example/{a.get('pack_id')}.wav"
        save_run_state(reloaded)

        captured_params: list[dict] = []
        call_n = 0

        def fail_twice_then_ok(cmd: list[str]):
            nonlocal call_n
            if "generate" in cmd:
                call_n += 1
                pf = Path(cmd[cmd.index("--params-json") + 1])
                captured_params.append(json.loads(pf.read_text(encoding="utf-8")))
                if call_n <= 2:
                    return {"ok": False, "error": {"code": "INVALID_INPUT", "message": "mock fail to hit fallback_2"}}
                return {"ok": True, "data": {"task_id": "t-fb2-ok", "node_id": 707, "result_urls": []}}
            return {"ok": True, "data": {}}

        authorize_run_generation(rid, "smoke", ["shot_01"])
        res = run_generation(rid, phase="smoke", shot_ids=["shot_01"], confirmed=True, dry_run=False, runner=fail_twice_then_ok)
        self.assertTrue(res["ok"])
        self.assertEqual(len(captured_params), 3)
        # Primary sent ONLY 1 active speaker audio (char_naiwa), NOT char_doubao!
        after_s01 = next(s for s in load_run_state(rid)["video_shots"] if s["shot_id"] == "shot_01")
        nw_url = next(a["uploaded_url"] for a in after_s01["ref_audios"] if a.get("pack_id") == "char_naiwa")
        self.assertEqual(captured_params[0]["audio_urls"], [nw_url])
        # Fallback_2 MUST stay ref2v AND preserve ref_images!
        self.assertEqual(captured_params[2]["generate_type"], "ref2v")
        self.assertEqual(len(captured_params[2]["ref_images"]), 2)

        # 3) Reference image task requiring source_refs halts cleanly if refs fail to resolve/upload (no blind 0-ref T2I!)
        st_b = load_run_state(rid)
        st_b["design_image_stage"].append(
            {
                "design_id": "bad_unbacked_ref",
                "title": "缺参考图任务",
                "optional": False,
                "enabled": True,
                "status": "pending",
                "require_source_refs": True,
                "ref_images": [{"cloud_asset_id": "pending_upload://missing.png"}],
                "prompt": "画一张瓜摊图",
                "adapter_routes": {"primary": {"model": "cheap-banana-2", "params": {}}},
            }
        )
        save_run_state(st_b)
        authorize_run_generation(rid, "design", ["bad_unbacked_ref"])
        res_halt = run_generation(rid, phase="design", shot_ids=["bad_unbacked_ref"], confirmed=True, dry_run=False, runner=fail_twice_then_ok)
        self.assertFalse(res_halt["ok"])
        self.assertTrue(res_halt["halted"])
        self.assertEqual(res_halt["error"]["code"], "MISSING_REF_IMAGES")

    def test_batch_stays_in_batch_parallel_qc_repair_preserves_dialogue_and_budget_patch(self) -> None:
        st = self._init(
            blueprint_id="bp_huaqiang_maigua",
            variant_id="shell_rewrite_prop",
            slot_args={"Slot_Buyer": "char_naiwa"},
            max_shots=4,
            budget_cap=2000,
        )
        rid = st["run_id"]
        # Backfill dialogue on shots 02..04
        st = patch_run_stage(
            rid,
            "script",
            {
                "items": [
                    {"shot_id": "shot_02", "speaker": "奶蛙", "new_dialogue": "老板这瓜多少钱一斤？"},
                    {"shot_id": "shot_03", "speaker": "摊主", "new_dialogue": "两块钱一斤！"},
                    {"shot_id": "shot_04", "speaker": "奶蛙", "new_dialogue": "你这瓜保熟吗？"},
                ]
            },
        )
        # Parallel qc_repair across 3 threads with clean positive prompt rewrites loses ZERO updates & appends no negative boilerplate!
        by_id_pre = {s["shot_id"]: s for s in st["video_shots"]}
        repairs = [
            ("shot_02", "清除背景招牌文字", f"{by_id_pre['shot_02']['prompt']} 摊位背景保持纯净无招牌文字。"),
            ("shot_03", "修正摊主表情", f"{by_id_pre['shot_03']['prompt']} 摊主表情沉稳自然。"),
            ("shot_04", "奶蛙全身统一明黄橘黄", f"{by_id_pre['shot_04']['prompt']} 奶蛙毛色统一为明黄橘黄。"),
        ]
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = [
                pool.submit(patch_run_stage, rid, "qc_repair", {"shot_id": sid, "issue": iss, "prompt": prm})
                for sid, iss, prm in repairs
            ]
            for f in futs:
                f.result()

        after = load_run_state(rid)
        by_id = {s["shot_id"]: s for s in after["video_shots"]}
        self.assertEqual(by_id["shot_02"]["status"], "pending_repair")
        self.assertEqual(by_id["shot_03"]["status"], "pending_repair")
        self.assertEqual(by_id["shot_04"]["status"], "pending_repair")
        self.assertIn("老板这瓜多少钱一斤？", by_id["shot_02"]["prompt"])
        self.assertIn("摊位背景保持纯净无招牌文字", by_id["shot_02"]["prompt"])
        self.assertNotIn("【单镜返修重点指令】", by_id["shot_02"]["prompt"])
        self.assertIn("你这瓜保熟吗？", by_id["shot_04"]["prompt"])

        # Raising budget_cap via stage="budget" works cleanly
        after_b = patch_run_stage(rid, "budget", {"budget_cap": 6000})
        self.assertEqual(after_b["budget_cap"], 6000)

        # Completing batch keeps phase in BATCH (does NOT prematurely lock run_generation into POST!)
        def ok_runner(cmd: list[str]):
            return {"ok": True, "data": {"task_id": "t-ok", "node_id": 909, "result_urls": []}}

        authorize_run_generation(rid, "batch", ["shot_02"])
        res_b = run_generation(rid, phase="batch", shot_ids=["shot_02"], confirmed=True, dry_run=False, runner=ok_runner)
        self.assertTrue(res_b["ok"])
        self.assertEqual(res_b["run_phase_now"], "BATCH")
        self.assertEqual(load_run_state(rid)["phase"], "BATCH")

    def test_gateway_model_is_fixed_by_xiaobai_worker_configuration(self) -> None:
        repo=EXP_ROOT.parents[1]
        runtime=(repo/'dsh-worker'/'runtime.py').read_text(encoding='utf-8')
        frontend=(repo/'frontend'/'studio.js').read_text(encoding='utf-8')
        self.assertIn('model=setting("XIAOBAI_DSH_MODEL")',runtime)
        self.assertNotIn('case "pickModel"',frontend)


if __name__ == "__main__":
    unittest.main()

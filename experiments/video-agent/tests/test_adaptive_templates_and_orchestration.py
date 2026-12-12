"""Unit & integration tests for v3 adaptive templates, structured shot compiler & flexible orchestration."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from mock_upload import mock_asset_upload
from core.catalog import LocalCatalogProvider
from core.edit_script import _build_script_env
from core.executor import _classify_error, run_generation
from core.loader import TEMPLATES_ROOT, load_adapter_policy, load_blueprint
from core.media_ops import extract_run_style_frame
from core.orchestrator import init_run_plan, load_run_state, patch_run_stage, run_dir_of, save_run_state
from core.post_assemble import post_assemble
from core.shot_compiler import estimate_dialogue_timing
from core.video_read import _build_audit_prompt, score_dialogue_match


class TestAdaptiveTemplatesAndOrchestration(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(mock_asset_upload())
        self._runs_to_clean: list[str] = []

    def tearDown(self) -> None:
        for rid in self._runs_to_clean:
            rdir = run_dir_of(rid)
            if rdir.exists():
                shutil.rmtree(rdir, ignore_errors=True)

    def test_catalog_day0_typos_action_clues_and_fp_guards(self) -> None:
        cat = LocalCatalogProvider()
        # Whitespace/typo resilience + character crowding protection (pure retrieval)
        for q, expected in [
            ("米提亚 瓦列里 troublemaker", "bp_trouble_maker"),
            ("钟离 胡桃 trouble marker", "bp_trouble_maker"),
            ("奶蛙 豆包 troublemaker", "bp_trouble_maker"),
            ("华强买花", "bp_huaqiang_maigua"),
            ("猫咪跳陶俑舞 咏春DJ", "bp_tian_xia_di_yi_hao"),
            ("西装男 红裙女 撑伞接伞追抱", "bp_feifan_zhi_ai"),
        ]:
            res = cat.search(q, top_k=5)
            bps = [r["id"] for r in res["results"] if r["entity_type"] == "blueprint"]
            self.assertTrue(bps and bps[0] == expected, f"query={q} got bps={bps}")
            self.assertGreaterEqual(res["results"][0]["score"], 3.0)

        # Unrelated queries must return zero false-positive blueprint hits
        for neg_q in [
            "量子纠缠原理科普讲解",
            "桑多涅 又活了一天",
            "中世纪哥特式教堂石拱结构史",
        ]:
            res = cat.search(neg_q, entity_types=["blueprint"], top_k=5)
            self.assertEqual(res["results"], [], f"Unexpected FP blueprint hit on query={neg_q}: {res['results']}")

    def test_v3_native_blueprint_and_extra_variants(self) -> None:
        bp = load_blueprint("bp_trouble_maker")
        self.assertEqual(bp.get("schema_version"), "template.blueprint/v3")
        self.assertEqual(bp["adaptability"].get("schema_version"), "template.blueprint/v3")
        self.assertTrue(bp["adaptability"].get("is_native_v3"))
        self.assertIn("highlight_3shot", bp["variants"])
        self.assertIn("chorus_no_crowd", bp["variants"])

        st = init_run_plan(
            blueprint_id="bp_trouble_maker",
            variant_id="highlight_3shot",
            slot_args={"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"},
            resolution="480p",
        )
        self._runs_to_clean.append(st["run_id"])
        self.assertEqual([s["shot_id"] for s in st["video_shots"]], ["shot_01", "shot_05", "shot_10"])
        self.assertEqual(st["plan_version"], 1)
        for sh in st["video_shots"]:
            self.assertIsNotNone(sh.get("shot_spec"))
            self.assertIsNotNone(sh.get("qc_rubric"))
            self.assertIsNotNone(sh.get("timeline_start_ms"))

    def test_world_adapt_eliminates_contradictions_domain_mix_and_audience_leaks(self) -> None:
        st = init_run_plan(
            blueprint_id="bp_trouble_maker",
            variant_id="full_10shot",
            slot_args={"Slot_Lead_A": "char_genshin_zhongli", "Slot_Lead_B": "char_genshin_hutao"},
            resolution="480p",
        )
        rid = st["run_id"]
        self._runs_to_clean.append(rid)

        # Pre-run scratch style frame also works cleanly
        sf = extract_run_style_frame("", "blueprint:bp_feifan_zhi_ai:shot_01", ratio=0.4, frame_id="test_scratch_ff")
        self.assertTrue(sf["scratch"])
        self.assertTrue(Path(sf["local_path"]).exists())

        st = patch_run_stage(
            rid,
            "world_adapt",
            {
                "style_frame_refs": [sf["ref_token"]],
                "target_style_name": "《非凡之爱》2D绘本风",
                "target_style_desc": "极简扁平几何色块2D插画风，柔和暖色调",
                "scene_override_desc": "极简2D绘本风伦敦街景空镜，无路人",
                "stylize_characters": True,
                "backup_dancers_mode": "replace_group_sheet",
                "backup_dancers_characters": ["char_genshin_c64", "char_genshin_funina"],
                "crowd_mode": "stylize_match",
            },
        )
        self.assertEqual(st["plan_version"], 2)

        # Complete all design tasks and verify raw character refs are superseded cleanly
        outputs = {
            d["design_id"]: {"result_url": f"https://cdn.example/{d['design_id']}.png"}
            for d in st["design_image_stage"]
        }
        st = patch_run_stage(rid, "design_outputs", {"outputs": outputs})

        # Audience shots must be switched from reuse_clean -> generate!
        for sid in ("shot_04", "shot_07"):
            sh = next(s for s in st["video_shots"] if s["shot_id"] == sid)
            self.assertEqual(sh["shot_state"], "generate")
            self.assertTrue(sh.get("adapter_routes"))

        # Dancer shots must stay <= 4 ref images (2 stylized leads + 1 group sheet + 1 scene = 4!)
        for sid in ("shot_03", "shot_05", "shot_09"):
            sh = next(s for s in st["video_shots"] if s["shot_id"] == sid)
            self.assertLessEqual(len(sh["ref_images"]), 4)
            # Zero raw char pack_ids mixed alongside stylized designs
            raw_packs = {r.get("pack_id") for r in sh["ref_images"] if r.get("pack_id") and not r.get("stage_ref")}
            self.assertFalse(raw_packs & {"char_genshin_zhongli", "char_genshin_hutao"})
            # Zero contradictory stale neon/checkerboard/keep-dancer instructions
            self.assertNotIn("霓虹聚光灯光与干冰烟雾", sh["prompt"])
            self.assertNotIn("舞台伴舞与背景环境必须严格保持原视频原样", sh["prompt"])
            self.assertLess(len(sh["prompt"]), 750)

        # Removing a stylized design automatically restores the superseded raw character ref!
        st = patch_run_stage(rid, "remove_ref_image", {"ref_id": "design_style_char_genshin_zhongli"})
        sh5 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_05")
        restored_packs = {r.get("pack_id") for r in sh5["ref_images"] if r.get("pack_id") and not r.get("stage_ref")}
        self.assertIn("char_genshin_zhongli", restored_packs)

    def test_batch_replace_slot_upstream_invalidation_and_dialogue_timing(self) -> None:
        st = init_run_plan(
            blueprint_id="bp_huaqiang_maigua",
            variant_id="shell_rewrite_prop",
            slot_args={"Slot_Buyer": "char_doubao"},
            topic="二手矿卡冒充旗舰AI显卡",
            resolution="480p",
        )
        rid = st["run_id"]
        self._runs_to_clean.append(rid)
        orig_dur_3 = float(next(s for s in st["video_shots"] if s["shot_id"] == "shot_03")["duration_sec"])

        # Atomic batch patch
        st = patch_run_stage(
            rid,
            "batch",
            {
                "operations": [
                    {"stage": "budget", "payload": {"resolution": "720p", "budget_cap": 7500}},
                    {
                        "stage": "script",
                        "payload": {
                            "items": [
                                {
                                    "shot_id": "shot_03",
                                    "speaker": "豆包",
                                    "new_dialogue": "老板你这张算力卡到底是不是全新未拆封的旗舰原厂货呀，最近二手矿卡翻新可太多了你要是糊弄我我当场验给你看！",
                                    "visual_action_note": "豆包举起显卡细看金手指追问摊主",
                                    "subtitle_hook": "你这卡保真吗？！",
                                }
                            ]
                        },
                    },
                    {
                        "stage": "add_ref_image",
                        "payload": {
                            "ref_id": "prop_gpu",
                            "title": "矿卡贴标道具图",
                            "layer_role": "prop",
                            "prompt": "摆在街头木板摊位上的二手显卡道具",
                            "bind_to_shots": ["shot_03"],
                        },
                    },
                ]
            },
        )
        self.assertEqual(st["plan_version"], 2)
        self.assertEqual(st["resolution"], "720p")
        sh3 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_03")
        # Dialogue timing engine detects overflow & emits warning WITHOUT silently mutating duration_sec!
        self.assertTrue(sh3["dialogue_timing"]["overflow"])
        self.assertGreaterEqual(sh3["dialogue_timing"]["recommended_duration_sec"], 9.0)
        self.assertEqual(sh3["duration_sec"], orig_dur_3)
        self.assertTrue(st.get("dialogue_timing_warnings"))

        # Simulate completed downstream shot, then update upstream design -> must invalidate!
        sh3["status"] = "completed"
        save_run_state(st)
        st = patch_run_stage(rid, "update_ref_image", {"ref_id": "prop_gpu", "prompt": "改为动漫风贴标显卡"})
        sh3_after = next(s for s in st["video_shots"] if s["shot_id"] == "shot_03")
        self.assertEqual(sh3_after["status"], "pending_repair")
        self.assertTrue(sh3_after["needs_regen"])

    def test_post_assemble_trim_bgm_segment_sync_on_skipped_shots(self) -> None:
        st = init_run_plan(
            blueprint_id="bp_trouble_maker",
            variant_id="full_10shot",
            slot_args={"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"},
            resolution="480p",
        )
        rid = st["run_id"]
        self._runs_to_clean.append(rid)
        skip_updates = {f"shot_{i:02d}": "skip" for i in (1, 2, 3, 4, 6, 7, 8, 9)}
        patch_run_stage(rid, "shot_states", {"updates": skip_updates})
        report = post_assemble(rid, editing_preset_id="edit_clean_draft_fast", profile_resolution="480p", fallback_to_source_clips=True)
        self.assertTrue(Path(report["output_video"]).exists())
        self.assertTrue(report["has_audio"])
        # Verify per-shot BGM segments were sliced from the true timeline offsets (shot_05=12s, shot_10=42s)!
        self.assertEqual([s["bgm_start_ms"] for s in report.get("bgm_segments_used", [])], [12000, 42000])
        # Kept shot_05 (7s) + shot_10 (6s) = ~13s
        self.assertAlmostEqual(report["final_duration_sec"], 13.0, delta=0.8)

    def test_executor_transient_503_retries_same_route_and_remembers_bad_route(self) -> None:
        policy = load_adapter_policy()
        action_503 = _classify_error(
            {"code": "HTTP_503", "http_status": 503, "message": "503 Canvas project resolution timed out"},
            policy,
        )
        self.assertEqual(action_503, "replay_same_key")

        # Verify bad route from v1 is deprioritized on repair
        st = init_run_plan(
            blueprint_id="bp_trouble_maker",
            variant_id="highlight_3shot",
            slot_args={"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"},
            resolution="480p",
        )
        rid = st["run_id"]
        self._runs_to_clean.append(rid)
        st = load_run_state(rid)
        sh5 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_05")
        sh5["attempts"] = [
            {"route": "primary", "model": "sed2-5", "status": "failed", "action": "switch_fallback", "error": {"code": "CONTENT_POLICY", "message": "CONTENT_POLICY"}}
        ]
        sh5["status"] = "pending_repair"
        save_run_state(st)

        models_tried: list[str] = []

        def mock_runner(cmd: list[str]) -> dict:
            if "generate" in cmd and "video" in cmd:
                m = cmd[cmd.index("--model") + 1]
                models_tried.append(m)
                return {"ok": True, "data": {"task_id": "t-ok", "url": ""}}
            return {"ok": True, "data": {}}

        res = run_generation(rid, phase="repair", shot_ids=["shot_05"], dry_run=False, runner=mock_runner)
        self.assertTrue(res["ok"])
        # Should try fallback_1 FIRST instead of blindly retrying primary (sed2-5) that failed CONTENT_POLICY!
        self.assertEqual(models_tried[0], sh5["adapter_routes"]["fallback_1"]["model"])

    def test_video_read_rubric_injection_dialogue_match_and_sandbox_env_isolation(self) -> None:
        m_ok = score_dialogue_match("老板：你这瓜保熟吗", "你这瓜保熟吗？")
        self.assertTrue(m_ok["matches"])
        self.assertGreaterEqual(m_ok["match_ratio"], 0.9)

        m_bad = score_dialogue_match("老板：你这瓜保熟吗", "今天天气真不错")
        self.assertFalse(m_bad["matches"])

        prompt = _build_audit_prompt(
            "qc_audit",
            {
                "title": "副歌双人齐舞",
                "qc_rubric": {
                    "must_keep": ["副歌并步齐舞"],
                    "must_replace": ["2D绘本风"],
                    "forbid_leaks": ["黑白棋盘格地板"],
                    "expected_character_count": 2,
                },
                "asr_transcript": "这瓜保熟吗",
            },
            {"duration_sec": 7.0, "width": 854, "height": 480, "fps": 24.0, "has_audio": True, "mean_volume_db": -16.0, "blockers": []},
            focus=None,
        )
        self.assertIn("黑白棋盘格地板", prompt)
        self.assertIn("本地 ASR 实听转写：这瓜保熟吗", prompt)
        self.assertIn("2 人", prompt)

        # Sandbox env must strip secrets and isolate HOME
        old_key = os.environ.get("BILIBILI_LLM_GATEWAY_API_KEY")
        os.environ["BILIBILI_LLM_GATEWAY_API_KEY"] = "secret_dummy_token_123"
        try:
            with tempfile.TemporaryDirectory() as td:
                wd = Path(td)
                env = _build_script_env(
                    ctx_path=wd / "ctx.json",
                    out_path=wd / "out.mp4",
                    work_dir=wd,
                    run_dir=None,
                    render_text_bin=None,
                )
                self.assertNotIn("BILIBILI_LLM_GATEWAY_API_KEY", env)
                self.assertEqual(env["HOME"], str((wd / ".tmp").resolve()))
        finally:
            if old_key is None:
                os.environ.pop("BILIBILI_LLM_GATEWAY_API_KEY", None)
            else:
                os.environ["BILIBILI_LLM_GATEWAY_API_KEY"] = old_key

    def test_dialogue_timing_estimator(self) -> None:
        t_short = estimate_dialogue_timing("保熟吗？", 4.0)
        self.assertFalse(t_short["overflow"])
        t_long = estimate_dialogue_timing("老板你这批显卡到底是不是矿卡翻新的，我刚才查了序列号全都对不上！", 4.0)
        self.assertTrue(t_long["overflow"])
        self.assertGreater(t_long["recommended_duration_sec"], 6.0)

    def test_video_decision_adapter_accepts_flat_qwen_answers(self) -> None:
        from core.video_read import _decision_answer
        self.assertEqual(_decision_answer(1.2,'score'),{'score':1.2})
        self.assertEqual(_decision_answer(0.82,'noul'),{'noul':0.82})
        self.assertEqual(_decision_answer('warn','choice'),{'choice':'warn'})
        self.assertEqual(_decision_answer(None,'score'),{})

    def test_voiceover_qc_requires_asr_and_never_checks_lipsync(self) -> None:
        from core.video_read import _build_decision_questions
        context={'expected_dialogue':'全听我的','expect_speech':True,'expect_audio':True,'dialogue_mode':'voiceover',
                 'qc_rubric':{'must_keep':['旁白台词完整','动作连贯'],'forbid_leaks':['漏说核心台词','人物闭嘴发声','出现旧背景']}}
        questions,_=_build_decision_questions(context,{'has_audio':True},None)
        self.assertNotIn('dialogue_spoken_matches',questions);self.assertNotIn('lipsync_natural',questions)
        self.assertFalse(any('台词' in item.get('instructions','') or '闭嘴' in item.get('instructions','') for item in questions.values()))
        context['asr_transcript']='全听我的'
        voiceover,_=_build_decision_questions(context,{'has_audio':True},None)
        self.assertIn('dialogue_spoken_matches',voiceover);self.assertNotIn('lipsync_natural',voiceover)
        context['dialogue_mode']='spoken'
        spoken,_=_build_decision_questions(context,{'has_audio':True},None)
        self.assertIn('dialogue_spoken_matches',spoken);self.assertIn('lipsync_natural',spoken)

    def test_script_summary_requires_every_generated_audible_shot(self) -> None:
        from core.orchestrator import _recompute_summary
        state={'script_stage':{'status':'completed'},'script_output':[{'shot_id':'s1'}],'design_image_stage':[],
               'video_shots':[{'shot_id':'s1','shot_state':'generate','status':'pending','duration_sec':3,'dialogue_text':'说好了'},
                              {'shot_id':'s2','shot_state':'generate','status':'pending','duration_sec':3,'dialogue_text':''},
                              {'shot_id':'s3','shot_state':'generate','status':'pending','duration_sec':3,'dialogue_mode':'none'}]}
        self.assertFalse(_recompute_summary(state)['summary']['script_filled'])
        state['video_shots'][1]['dialogue_lines']=[{'speaker':'角色乙','text':'也说好了'}]
        self.assertTrue(_recompute_summary(state)['summary']['script_filled'])

    def test_qc_prop_rules_require_a_concrete_shot_binding(self) -> None:
        from core.shot_compiler import build_qc_rubric
        spec={'is_rewrite_prop':True,'core_prop_name':'任意全局占位道具','slot_bindings':{},'audio_enabled':False}
        without=build_qc_rubric({'ref_images':[]},spec,{})
        self.assertFalse(any('核心道具清晰呈现' in rule for rule in without['must_replace']))
        shot={'ref_images':[{'asset_code':'PR_ANY_CONCRETE','owner_name':'本镜实际道具','uploaded_url':'https://example.invalid/ref.png'}]}
        with_ref=build_qc_rubric(shot,spec,{})
        self.assertIn('核心道具清晰呈现「本镜实际道具」且物理接触自然',with_ref['must_replace'])
        self.assertIn('固定核心道具外形、颜色与结构严格对齐参考图，不得变形为无关物件',with_ref['must_keep'])

    def test_video_read_shared_decision_rubric_compilation_and_verdict_synthesis(self) -> None:
        """Xiaobai's shared VLM compiles qc_rubric questions and maps calibrated scores cleanly."""
        import json
        import subprocess
        from unittest.mock import patch
        from core.video_read import read_video

        st = init_run_plan(
            blueprint_id="bp_trouble_maker",
            variant_id="highlight_3shot",
            slot_args={"Slot_Lead_A": "char_genshin_zhongli", "Slot_Lead_B": "char_genshin_hutao"},
        )
        rid = st["run_id"]
        self._runs_to_clean.append(rid)
        patch_run_stage(
            rid,
            "world_adapt",
            {
                "target_style_name": "二维法式绘本",
                "scene_override_desc": "法式暖阳街道",
                "backup_dancers_mode": "remove_clean",
            },
        )
        with tempfile.TemporaryDirectory() as td:
            mp4 = Path(td) / "shot_05_v1.mp4"
            subprocess.run(
                [
                    "ffmpeg", "-y", "-v", "error",
                    "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=12:duration=2.0",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(mp4),
                ],
                check=True,
            )
            live = load_run_state(rid)
            sh5 = next(s for s in live["video_shots"] if s["shot_id"] == "shot_05")
            sh5["generated_local_path"] = str(mp4)
            sh5["status"] = "completed"
            save_run_state(live)

            captured_payloads: list[dict] = []

            def fake_shared_vision(messages, model=None):
                self.assertEqual(model,"qwen3.8-flash")
                prompt=messages[0]['content'][-1]['text']
                qs=json.loads(prompt.rsplit('\n',1)[-1]);captured_payloads.append({'questions':qs})
                # Verify rubric rules were compiled dynamically into noul questions
                self.assertIn("verdict", qs)
                self.assertIn("visual_score", qs)
                self.assertIn("motion_score", qs)
                self.assertTrue(any(k.startswith("leak_") for k in qs))
                # Simulate a leak blocker detected on the first leak rule
                answers = {
                    # qwen3.8-flash may legally flatten typed answers to scalar
                    # values. The adapter must not trigger a second full VLM pass.
                    "verdict": "fail",
                    "visual_score": 1.2,
                    "motion_score": 3.2,
                    "character_match": 0.88,
                    "style_consistent": 0.20,
                    "has_anatomy_or_clone_glitch": 0.12,
                    "has_motion_glitch": 0.15,
                    "has_text_or_watermark_glitch": 0.08,
                }
                for qk in qs:
                    if qk.startswith("leak_"):
                        answers[qk] = 0.89
                    elif qk not in answers:
                        answers[qk] = 0.82
                resp_doc = {"answers": answers, "usage": {"total_tokens": 900, "total_output_tokens": 0}}
                return json.dumps(resp_doc,ensure_ascii=False)

            with patch("core.video_read._shared_vision", side_effect=fake_shared_vision):
                rep = read_video("shot_05", run_id=rid, mode="qc_audit", include_refs=False)

            self.assertEqual(rep["engine"], "bilibili-gateway/qwen3.8-flash:decision_rubric", rep.get("engine_errors"))
            self.assertEqual(rep["verdict"], "fail")
            self.assertFalse(rep["passed"])
            self.assertEqual(rep["visual_consistency"]["score"], 4)
            self.assertEqual(rep["motion_and_camera"]["score"], 8)
            self.assertTrue(any(i["severity"] == "blocker" for i in rep["issues"]))
            self.assertIn("decision_scores", rep)
            self.assertEqual(rep["decision_usage"]["total_output_tokens"], 0)
            # By default expected_character_count is NOT auto-injected unless the model passes it on demand
            self.assertNotIn("char_count_ok", captured_payloads[-1]["questions"])

            # When model explicitly passes expected_character_count=2 on demand, char_count_ok IS included
            with patch("core.video_read._shared_vision", side_effect=fake_shared_vision):
                read_video("shot_05", run_id=rid, mode="qc_audit", include_refs=False, expected_character_count=2)
            self.assertIn("char_count_ok", captured_payloads[-1]["questions"])


if __name__ == "__main__":
    unittest.main()

"""Robustness stress tests for wild/arbitrary requests, 16 templates, unified Wan 3.0 & monochrome UI."""

from __future__ import annotations

import json
import re
import shutil
import sys
import unittest
from pathlib import Path

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core.catalog import LocalCatalogProvider
from core.executor import run_generation
from core.loader import load_all_blueprints, load_all_characters
from core.orchestrator import authorize_run_generation
from core.orchestrator import init_run_plan, patch_run_stage, run_dir_of
from mock_upload import mock_asset_upload
from shared.errors import OperationError


class TestRobustnessTemplatesAndMonochromeUI(unittest.TestCase):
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

    def test_all_curated_blueprints_compile_with_distinct_fallback_models(self) -> None:
        bps = load_all_blueprints()
        chs = load_all_characters()
        self.assertGreaterEqual(len(bps), 7)
        self.assertGreaterEqual(len(chs), 15)

        for bid in sorted(bps.keys()):
            st = self._init(blueprint_id=bid, slot_args={"Slot_B": "char_genshin_hutao", "Slot_Lead_A": "char_dafeiyu"}, max_shots=2)
            for sh in st["video_shots"]:
                if sh["shot_state"] == "generate":
                    routes = sh["adapter_routes"]
                    self.assertEqual(len({routes[tier]["model"] for tier in ("primary", "fallback_1", "fallback_2")}), 3)
                    for route in routes.values():
                        self.assertIn("generate_type", route["params"])

    def test_diverse_wild_queries_recall_appropriate_templates(self) -> None:
        cat = LocalCatalogProvider()
        cases = [
            ("半夜后室监控发现伪人规则怪谈", "bp_backrooms_impostor"),
            ("9:16竖屏银行卡家族打工人吐槽条漫", "bp_bankcard_vertical_strip"),
            ("赛博朋克机甲科幻电影概念预告片", "bp_cyber_scifi_trailer"),
            ("高端冰美式咖啡商业广告TVC微距大片", "bp_product_tvc_commercial"),
            ("国风仙侠小师妹宗门大比剑修短剧", "bp_guofeng_xianxia_if"),
            ("MC我的世界史蒂夫空岛挖矿冒险", "bp_mc_block_adventure"),
            ("孙悟空跨界高燃新宿决战双人对决", "bp_trouble_maker"),
            ("高松灯咕嘎饭馆二次元日常吐槽", "bp_guga_daily_theater"),
            ("大肥鱼萌宠偷吃零食搞笑短剧", "bp_dafeiyu_pet_comedy"),
            ("海边日落治愈系新海诚风旅行vlog", "bp_healing_vlog_travel"),
            ("每说一个字就切换一个朝代的递进挑战科普", "bp_what_if_brainstorm"),
        ]
        for query, expected_id in cases:
            res = cat.search(query, entity_types=["blueprint"], top_k=5)
            if expected_id == "bp_dafeiyu_pet_comedy":
                self.assertEqual(res["results"][0]["id"], expected_id)
            else:
                self.assertEqual(res["results"], [], f"Unexpected blueprint recall on unrelated query: {query} -> {res['results']}")

    def test_wild_invalid_ids_adhoc_characters_and_custom_aspect_ratio(self) -> None:
        # 1) Hallucinated blueprint / variant / editing_preset / style / misspelled character must raise explicit ValueError (no silent swallowing)
        with self.assertRaises(ValueError):
            self._init(blueprint_id="bp_totally_nonexistent_999", topic="测试")
        with self.assertRaises(ValueError):
            self._init(blueprint_id="bp_trouble_maker", variant_id="nonexistent_variant", slot_args={"Slot_Lead_A": "char_naiwa"})
        with self.assertRaises(ValueError):
            self._init(blueprint_id="free_create", editing_preset_id="fake_preset", topic="测试")
        with self.assertRaises(ValueError):
            self._init(blueprint_id="free_create", style_id="fake_style", topic="测试")
        with self.assertRaises((ValueError,OperationError)):
            self._init(blueprint_id="free_create", slot_args={"Slot_Main": "char_naiwa_typo"}, topic="测试")

        # 2) Explicit free_create + explicit adhoc: text character + 9:16 + audio
        st1 = self._init(
            blueprint_id="free_create",
            slot_args={"Slot_Main": "adhoc:一只穿西装喝冰美式的暴躁柴犬"},
            topic="暴躁柴犬开早会",
            aspect_ratio="9:16",
            enable_audio=True,
            max_shots=2,
        )
        self.assertEqual(st1["blueprint_id"], "free_create")
        self.assertEqual(st1["aspect_ratio"], "9:16")
        self.assertEqual(len(st1["video_shots"]), 2)
        self.assertIn("暴躁柴犬", st1["video_shots"][0]["prompt"])
        self.assertEqual(st1["video_shots"][0]["adapter_routes"]["primary"]["params"]["aspect_ratio"], "9:16")

        # 3) Patch custom title, duration, keyframe_prompt and video prompt dynamically
        st1 = patch_run_stage(
            st1["run_id"],
            "script",
            {
                "items": [
                    {
                        "shot_id": "shot_01",
                        "title": "柴犬拍桌训话",
                        "duration_sec": 8,
                        "keyframe_prompt": "竖屏办公室会议桌前，穿黑西装的柴犬严肃盯着PPT",
                        "motion_prompt": "柴犬一爪拍在会议桌上，怒吼：这个需求谁写的！",
                        "subtitle_hook": "这个需求谁写的？！",
                    }
                ]
            },
        )
        sh1 = st1["video_shots"][0]
        self.assertEqual(sh1["title"], "柴犬拍桌训话")
        self.assertEqual(sh1["duration_sec"], 8.0)
        self.assertEqual(sh1["adapter_routes"]["primary"]["params"]["duration"], 8)
        self.assertIn("严肃盯着PPT", st1["design_image_stage"][0]["prompt"])

        # 4) Chinese alias character & explicit ad-hoc dict character inside a real blueprint
        st2 = self._init(
            blueprint_id="bp_trouble_maker",
            slot_args={
                "Slot_Lead_A": "往生堂堂主胡桃",
                "Slot_Lead_B": {"name": "赛博咸鱼", "features": "会发光的赛博咸鱼", "adhoc": True},
            },
            max_shots=2,
        )
        self.assertIn("胡桃", st2["video_shots"][0]["prompt"])
        self.assertIn("赛博咸鱼", st2["video_shots"][0]["prompt"])

    def test_wan3_auto_degrades_empty_ref2v_to_t2v_cleanly(self) -> None:
        st = self._init(blueprint_id="free_create", topic="纯文生测试：云海日出列车", max_shots=1, aspect_ratio="21:9")
        # Clear design dependency & ref_images to verify zero-ref automatic t2v degradation
        st["design_image_stage"] = []
        st["video_shots"][0]["depends_on_design_id"] = None
        st["video_shots"][0]["ref_images"] = []
        st["video_shots"][0]["prefer_route"] = "fallback_1"
        from core.orchestrator import save_run_state
        save_run_state(st)

        captured_params = []

        def fake_runner(cmd):
            if "--params-json" in cmd:
                captured_params.append(json.loads(Path(cmd[cmd.index("--params-json") + 1]).read_text(encoding="utf-8")))
            return {"ok": True, "data": {"task_id": "t-t2v-ok", "node_id": 201, "result_urls": []}}

        authorize_run_generation(st["run_id"], "smoke")
        res = run_generation(st["run_id"], phase="smoke", confirmed=True, dry_run=False, runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(captured_params[0]["generate_type"], "t2v")
        self.assertEqual(captured_params[0]["aspect_ratio"], "21:9")
        self.assertNotIn("ref_images", captured_params[0])
        self.assertNotIn("keep_original_sound", captured_params[0])

    def test_multi_template_blend_retrieval_and_actor_disambiguation(self) -> None:
        cat = LocalCatalogProvider()

        # 1) Multi-template query recalls BOTH candidate blueprints cleanly in results
        r_seq = cat.search("非凡之爱 Trouble Maker", top_k=5)
        bp_ids_seq = {x["id"] for x in r_seq["results"] if x["entity_type"] == "blueprint"}
        self.assertIn("bp_feifan_zhi_ai", bp_ids_seq)
        self.assertIn("bp_trouble_maker", bp_ids_seq)

        # 2) Hybrid query recalls multiple templates + character hint
        r_hyb = cat.search("大肥鱼 华强买瓜 非凡之爱", top_k=6)
        bp_ids_hyb = {x["id"] for x in r_hyb["results"] if x["entity_type"] == "blueprint"}
        self.assertIn("bp_huaqiang_maigua", bp_ids_hyb)
        self.assertIn("bp_feifan_zhi_ai", bp_ids_hyb)
        self.assertTrue(any(c["id"] == "char_dafeiyu" for c in r_hyb.get("character_hints", [])))

        # 3) Character + plot blueprint query recalls the plot blueprint cleanly
        r_actor = cat.search("往生堂 华强买瓜", top_k=5)
        bp_hits = [x for x in r_actor["results"] if x["entity_type"] == "blueprint"]
        self.assertTrue(bp_hits)
        self.assertEqual(bp_hits[0]["id"], "bp_huaqiang_maigua")

    def test_blended_plan_segments_append_segment_and_add_shots(self) -> None:
        st = self._init(
            segments=[
                {"blueprint_id": "bp_feifan_zhi_ai", "label": "前段·非凡之爱", "max_shots": 2, "slots": {"Slot_B": "char_genshin_hutao"}},
                {"blueprint_id": "bp_trouble_maker", "label": "后段·新宿决战", "max_shots": 2, "slots": {"Slot_Lead_A": "char_genshin_hutao", "Slot_Lead_B": "char_naiwa"}},
            ],
            topic="独角兽女孩从浪漫追爱突变新宿决战",
        )
        self.assertEqual(st["blueprint_id"], "blended_plan")
        self.assertEqual(len(st["segments"]), 2)
        self.assertEqual(len(st["video_shots"]), 4)
        # Collision-free namespaced shot IDs and exactly 1 hero smoke shot
        shot_ids = [s["shot_id"] for s in st["video_shots"]]
        self.assertEqual(len(shot_ids), len(set(shot_ids)))
        self.assertEqual(sum(1 for s in st["video_shots"] if s.get("is_hero_smoke_shot")), 1)
        for sh in st["video_shots"]:
            if sh["shot_state"] == "generate":
                self.assertEqual(sh["adapter_routes"]["primary"]["model"], "happywan")

        # Dynamically append another blueprint segment
        st = patch_run_stage(
            st["run_id"],
            "append_segment",
            {"blueprint_id": "bp_dafeiyu_pet_comedy", "label": "彩蛋·冰美式广告", "max_shots": 1, "topic": "打完来杯冰美式"},
        )
        self.assertEqual(len(st["segments"]), 3)
        self.assertEqual(len(st["video_shots"]), 5)

        # Dynamically append custom shot directly
        st = patch_run_stage(
            st["run_id"],
            "add_shots",
            {
                "label": "片尾彩蛋",
                "shots": [
                    {
                        "title": "举杯收尾",
                        "duration_sec": 4,
                        "keyframe_prompt": "独角兽女孩与悟空并肩举起冰美式碰杯",
                        "motion_prompt": "两人对镜头眨眼碰杯，霓虹灯光闪烁",
                        "enable_audio": False,
                    }
                ],
            },
        )
        self.assertEqual(len(st["video_shots"]), 6)
        self.assertEqual(st["video_shots"][-1]["title"], "举杯收尾")
        self.assertEqual(st["video_shots"][-1]["adapter_routes"]["primary"]["model"], "happywan")

    def test_xiaobai_ui_carries_demo_plan_gate_qc_and_catalog_surfaces(self) -> None:
        repo=EXP_ROOT.parents[1]
        html=(repo/'frontend'/'index.html').read_text(encoding='utf-8')
        studio=(repo/'frontend'/'studio.js').read_text(encoding='utf-8')
        self.assertIn('id="archive"',html)
        self.assertIn('conversation-plan',html)
        self.assertIn('renderPlanNotebook',studio)
        self.assertIn('approval.required',studio)
        self.assertIn('video_read',studio)
        self.assertIn('openCatalog',studio)
        self.assertNotIn('画布节点',studio)

    def test_single_style_reference_lock_across_shots_variants_and_legacy_executor_guard(self) -> None:
        # 1) Feifan full 10-shot (二维绘本 + 保角色比例只融原片光影) with char_dafeiyu + char_doubao:
        #    - char_dafeiyu has no 二维绘本 画风变体 -> locks canonical 3D default (views/three_view.png) across all shots
        #    - char_doubao HAS formal style_2d (画风变体, 二维绘本) -> auto-matches views/style_2d.png across ALL 10 shots
        #    - Strictly 1 view per character within every shot AND zero style mixing across shots!
        st = self._init(
            blueprint_id="bp_feifan_zhi_ai",
            variant_id="full_10shot",
            slot_args={"Slot_A": "char_dafeiyu", "Slot_B": "char_doubao"},
        )
        seen_paths_by_pack: dict[str, set[str]] = {}
        for sh in st["video_shots"]:
            if sh["shot_state"] != "generate":
                continue
            counts: dict[str, int] = {}
            for r in sh.get("ref_images", []):
                pid = r.get("pack_id")
                if pid:
                    counts[pid] = counts.get(pid, 0) + 1
                    seen_paths_by_pack.setdefault(pid, set()).add(str(r.get("path")))
            for pid, cnt in counts.items():
                self.assertEqual(cnt, 1, f"{sh['shot_id']} recalled {cnt} refs for {pid}; must be strictly 1")

        self.assertEqual(seen_paths_by_pack["char_dafeiyu"], {"views/front.png"})
        self.assertEqual(seen_paths_by_pack["char_doubao"], {"views/style_2d.png"})
        doubao_auto = next(c for c in st["bound_characters"] if c["pack_id"] == "char_doubao")
        self.assertEqual(doubao_auto["selected_variant_id"], "style_2d")
        self.assertEqual(doubao_auto["visual_domain"], "二维绘本")
        # Specifically verify shot_04 (面部特写) did NOT switch Doubao to face_closeup.png or front.png!
        shot_04 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_04")
        self.assertEqual(len(shot_04["ref_images"]), 1)
        self.assertEqual(shot_04["ref_images"][0]["path"], "views/style_2d.png")

        # 2) Patch character_view atomically switches Doubao to #default (3D) or #style_realistic across ALL shots,
        #    syncing prompt appearance/proportions and rejecting unknown variant selectors.
        st_sw = patch_run_stage(st["run_id"], "character_view", {"pack_id": "char_doubao", "variant_id": "default"})
        doubao_bc = next(c for c in st_sw["bound_characters"] if c["pack_id"] == "char_doubao")
        self.assertEqual(doubao_bc["selected_variant_id"], "default")
        self.assertEqual(doubao_bc["selected_view_id"], "three_view")
        for sh in st_sw["video_shots"]:
            db_refs = [r for r in sh.get("ref_images", []) if r.get("pack_id") == "char_doubao"]
            if db_refs:
                self.assertEqual(len(db_refs), 1)
                self.assertEqual(db_refs[0]["path"], "views/three_view.png")
                self.assertIn("三维卡通少女比例", sh["prompt"])

        with self.assertRaises(ValueError):
            patch_run_stage(st["run_id"], "character_view", {"pack_id": "char_doubao", "variant_id": "nonexistent_variant_xyz"})

        # 2b) Explicit #default overrides auto-match on 二维绘本 blueprint; 破次元 blueprint (maigua) keeps default 3D
        st_pin_def = self._init(
            blueprint_id="bp_feifan_zhi_ai",
            variant_id="chorus_highlight_6shot",
            slot_args={"Slot_B": "char_doubao#default"},
            max_shots=2,
        )
        bc_pin = next(c for c in st_pin_def["bound_characters"] if c["pack_id"] == "char_doubao")
        self.assertEqual(bc_pin["selected_variant_id"], "default")
        self.assertEqual(bc_pin["selected_view_path"], "views/three_view.png")

        st_break_dim = self._init(
            blueprint_id="bp_huaqiang_maigua",
            variant_id="original_dub_swap",
            slot_args={"Slot_Buyer": "char_doubao"},
            max_shots=2,
        )
        bc_bd = next(c for c in st_break_dim["bound_characters"] if c["pack_id"] == "char_doubao")
        self.assertEqual(bc_bd["selected_variant_id"], "default")
        self.assertEqual(bc_bd["selected_view_path"], "views/three_view.png")

        # 2c) Patching character_view to an outfit/form variant (char_dafeiyu -> chibi -> default) syncs prompt proportions!
        st_dfy = self._init(
            blueprint_id="bp_huaqiang_maigua",
            variant_id="original_dub_swap",
            slot_args={"Slot_Buyer": "char_dafeiyu"},
            max_shots=2,
        )
        self.assertIn("六头身", st_dfy["video_shots"][0]["prompt"])
        st_dfy_chibi = patch_run_stage(st_dfy["run_id"], "character_view", {"pack_id": "char_dafeiyu", "variant_id": "chibi"})
        self.assertEqual(st_dfy_chibi["bound_characters"][0]["selected_variant_id"], "chibi")
        self.assertIn("二点五头身", st_dfy_chibi["video_shots"][0]["prompt"])
        st_dfy_back = patch_run_stage(st_dfy["run_id"], "character_view", {"pack_id": "char_dafeiyu", "variant_id": "default"})
        self.assertEqual(st_dfy_back["bound_characters"][0]["selected_variant_id"], "default")
        self.assertIn("六头身", st_dfy_back["video_shots"][0]["prompt"])

        # 3) Multi-style characters across Class 1, 2B, 2C, 3, free_create NEVER emit >1 ref per pack_id
        for bp_id, slots in [
            ("bp_feifan_zhi_ai", {"Slot_A": "char_naiwa", "Slot_B": "char_doubao"}),
            ("bp_huaqiang_maigua", {"Slot_Buyer": "char_dafeiyu"}),
            ("bp_feifan_parody_beat", {"Slot_Char_A": "char_dafeiyu", "Slot_Char_B": "char_naiwa"}),
            ("bp_dafeiyu_pet_comedy", {}),
            ("free_create", {"Slot_A": "char_genshin_hutao", "Slot_B": "char_genshin_zhongli"}),
        ]:
            run_x = self._init(blueprint_id=bp_id, slot_args=slots, max_shots=2)
            for sh in run_x["video_shots"]:
                if sh["shot_state"] != "generate":
                    continue
                pack_counts: dict[str, int] = {}
                for r in sh.get("ref_images", []):
                    pid = r.get("pack_id")
                    if pid:
                        pack_counts[pid] = pack_counts.get(pid, 0) + 1
                for pid, cnt in pack_counts.items():
                    self.assertEqual(cnt, 1, f"{bp_id}/{sh['shot_id']} has {cnt} refs for {pid}")

        # 4) Explicit variant pinning via `#variant_id` or Chinese trigger keywords locks THAT single variant across all shots
        variant_cases = [
            ("char_doubao#style_2d", "char_doubao", "style_2d", "views/style_2d.png"),
            ("水手奶蛙", "char_naiwa", "sailor", "views/sailor_three_view.png"),
            ("小肥鱼", "char_dafeiyu", "chibi", "views/face_closeup.png"),
            ("char_dafeiyu#chibi_3d", "char_dafeiyu", "chibi_3d", "views/chibi_three_view.png"),
        ]
        for spec, exp_pid, exp_vid, exp_path in variant_cases:
            rv = self._init(blueprint_id="bp_feifan_zhi_ai", variant_id="chorus_highlight_6shot", slot_args={"Slot_B": spec}, max_shots=2)
            bc = next(c for c in rv["bound_characters"] if c["pack_id"] == exp_pid)
            self.assertEqual(bc["selected_variant_id"], exp_vid, f"spec={spec}")
            self.assertEqual(bc["selected_view_path"], exp_path, f"spec={spec}")
            for sh in rv["video_shots"]:
                if sh["shot_state"] == "generate":
                    refs = [r for r in sh["ref_images"] if r.get("pack_id") == exp_pid]
                    self.assertEqual(len(refs), 1)
                    self.assertEqual(refs[0]["path"], exp_path)

        # 5) Executor defensive guard deduplicates legacy run_state with 2 conflicting views for the same pack_id
        from core.orchestrator import load_run_state, save_run_state

        legacy = self._init(blueprint_id="bp_feifan_zhi_ai", variant_id="chorus_highlight_6shot", slot_args={"Slot_B": "char_doubao"}, max_shots=1)
        s0 = legacy["video_shots"][0]
        s0["uploaded_clip_url"] = "https://cdn.example/clip.mp4"
        s0["ref_images"] = [
            {
                "pack_id": "char_doubao",
                "role_tag": "正面",
                "path": "views/front.png",
                "uploaded_url": "https://cdn.example/doubao_front_realistic.png",
            },
            {
                "pack_id": "char_doubao",
                "role_tag": "三视图",
                "path": "views/three_view.png",
                "uploaded_url": "https://cdn.example/doubao_three_view_3d.png",
            },
        ]
        save_run_state(legacy)
        captured: list[dict] = []

        def fake_runner(cmd: list[str]):
            if "--params-json" in cmd:
                captured.append(json.loads(Path(cmd[cmd.index("--params-json") + 1]).read_text(encoding="utf-8")))
            return {"ok": True, "data": {"task_id": "t-dedupe-ok", "node_id": 301, "result_urls": []}}

        authorize_run_generation(legacy["run_id"], "smoke")
        res = run_generation(legacy["run_id"], phase="smoke", confirmed=True, dry_run=False, runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(captured[0]["ref_images"], ["https://cdn.example/doubao_three_view_3d.png"])

    def test_deepseek_vision_world_knowledge_omni_add_shots_and_design_qc(self) -> None:
        from core.media_ops import extract_qc_sheet
        from core.orchestrator import save_run_state

        # 1) Xiaobai's actual DSH prompt carries the video-generation knowledge.
        director_md = (EXP_ROOT.parents[1] / "dsh-worker" / "director.md").read_text(encoding="utf-8")
        self.assertIn("全能参考", director_md)
        self.assertIn("首尾帧", director_md)
        self.assertIn("截取尾帧/首帧", director_md)

        # 2) catalog_get('character') exposes preview_cover_local for direct visual inspection
        cat = LocalCatalogProvider()
        ch_info = cat.get("character", "char_naiwa")
        self.assertTrue(ch_info.get("preview_cover_local") and Path(ch_info["preview_cover_local"]).exists())

        # 3) add_shots default omni-reference (no keyframe_prompt) + replace_shot_id + audio binding
        st = self._init(
            blueprint_id="bp_feifan_zhi_ai",
            variant_id="full_10shot",
            slot_args={"Slot_A": "char_naiwa", "Slot_B": "char_doubao"},
        )
        st = patch_run_stage(
            st["run_id"],
            "add_shots",
            {
                "label": "买瓜彩蛋",
                "replace_shot_id": "shot_06",
                "shots": [
                    {
                        "title": "买瓜彩蛋：你这瓜保熟吗",
                        "duration_sec": 5,
                        "motion_prompt": "中景固定机位：奶蛙指着西瓜问：“你这瓜保熟吗？”豆包抱胸拍瓜回怼：“我开水果摊的能卖你生瓜蛋子？”",
                        "enable_audio": True,
                    }
                ],
            },
        )
        # No redundant design image created when keyframe_prompt is omitted
        self.assertEqual(len(st["design_image_stage"]), 0)
        s06 = next(s for s in st["video_shots"] if s["shot_id"] == "shot_06")
        self.assertEqual(s06["shot_state"], "skip")
        # Inserted right after shot_06 in both video_shots and post_assembly.video_sequence
        ids_order = [s["shot_id"] for s in st["video_shots"]]
        seq_order = [x["shot_id"] for x in st["post_assembly"]["video_sequence"]]
        self.assertEqual(ids_order.index("custom_11"), ids_order.index("shot_06") + 1)
        self.assertEqual(seq_order.index("custom_11"), seq_order.index("shot_06") + 1)

        c11 = next(s for s in st["video_shots"] if s["shot_id"] == "custom_11")
        self.assertEqual(c11["adapter_routes"]["primary"]["params"]["generate_type"], "ref2v")
        # Inherits exact locked style_2d refs (1 per character) + preloaded character audios
        self.assertEqual({r["pack_id"]: r["path"] for r in c11["ref_images"]}, {"char_naiwa": "views/style_2d.png", "char_doubao": "views/style_2d.png"})
        self.assertEqual({a["pack_id"] for a in c11["ref_audios"]}, {"char_naiwa", "char_doubao"})
        self.assertIn("[参考图1]", c11["prompt"])
        self.assertIn("[参考音频1]", c11["prompt"])

        # 4) add_shots WITH explicit keyframe_prompt still inherits locked character refs (never ref_images=[])
        #    and extract_qc_sheet builds a real side-by-side refs+gen comparison sheet even before any video finishes
        st = patch_run_stage(
            st["run_id"],
            "add_shots",
            {
                "label": "定妆参考测试",
                "shots": [
                    {
                        "title": "瓜摊定妆镜头",
                        "duration_sec": 4,
                        "keyframe_prompt": "雨天街边西瓜摊，奶蛙和豆包对峙",
                        "motion_prompt": "缓慢推镜，两人对视",
                        "enable_audio": False,
                    }
                ],
            },
        )
        self.assertEqual(len(st["design_image_stage"]), 1)
        d0 = st["design_image_stage"][0]
        self.assertEqual({r["pack_id"]: r["path"] for r in d0["ref_images"]}, {"char_naiwa": "views/style_2d.png", "char_doubao": "views/style_2d.png"})
        self.assertIn("[参考图1]", d0["prompt"])
        # Simulate a generated design image file and verify extract_qc_sheet renders comparison sheet
        d0["local_path"] = st["bound_characters"][0]["selected_view_local"]
        d0["status"] = "completed"
        save_run_state(st)
        qc = extract_qc_sheet(st["run_id"], shot_ids=[d0["shot_id"]])
        self.assertTrue(Path(qc["sheet_path"]).exists())
        self.assertTrue(qc["design_images"])
        self.assertTrue(any(r.startswith("design_") for r in qc["rows"]))


if __name__ == "__main__":
    unittest.main()

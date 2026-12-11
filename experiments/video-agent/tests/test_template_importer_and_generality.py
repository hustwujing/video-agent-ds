"""Regression tests for zero-config template package importer & cross-template generality."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core.catalog import LocalCatalogProvider
from core.loader import LIBRARY_ROOT, OVERLAYS_ROOT, REPO_ROOT, TEMPLATES_ROOT, load_blueprint
from core.media_ops import probe_media
from core.orchestrator import init_run_plan, patch_run_stage
from core.post_assemble import post_assemble
from core.template_importer import import_template_package
from core.template_upgrader import validate_single_blueprint


class TestTemplateImporterAndGenerality(unittest.TestCase):
    def test_import_synthetic_v5_zip_with_external_assets_into_isolated_library(self) -> None:
        """Importer handles Chinese zip paths, v5 schema, external assets/ hydration, and raw-archive skipping."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zip_path = root / "测试模板_v5.zip"
            lib_root = root / "isolated_lib"

            manifest = {
                "schema_version": "template.blueprint/v2",
                "blueprint_id": "bp_synthetic_v5_demo",
                "title": "合成测试模板（v5多角色）",
                "aliases": ["合成测试", "v5 demo"],
                "template_category": "借壳改写",
                "source_video_mode": "带原片切片",
                "sound_mode": "用角色预装干声说新台词",
                "default_aspect_ratio": "16:9 横屏",
                "files": None,
                "reference_assets": None,
                "slots": [
                    {"slot_id": "Slot_Lead", "slot_type": "主角", "label": "主角", "default_action": "等待替换"},
                    {
                        "slot_id": "Slot_Counterpart",
                        "slot_type": "主角",
                        "label": "对手方",
                        "default_action": "等待替换",
                        "nullable_when_cast_mode": "single",
                    },
                    {
                        "slot_id": "Slot_Prop",
                        "slot_type": "核心道具",
                        "label": "蓝色净水装置",
                        "default_action": "保留原片",
                        "default_prop_kit_refs": ["PR_DEMO_DEVICE"],
                    },
                    {"slot_id": "Slot_Scene", "slot_type": "场景", "label": "自定义场景", "default_action": "AI 新生成"},
                ],
                "variants": [
                    {
                        "variant_id": "demo_short",
                        "label": "精华版",
                        "shot_ids": ["s01"],
                        "hero_smoke_shot_id": "s01",
                    }
                ],
                "retrieval": {
                    "required_slots": ["Slot_Lead", "Slot_Prop", "Slot_Scene"],
                    "required_slots_by_cast_mode": {
                        "single": ["Slot_Lead", "Slot_Prop", "Slot_Scene"],
                        "multi": ["Slot_Lead", "Slot_Counterpart", "Slot_Prop", "Slot_Scene"],
                    },
                },
            }
            shots = {
                "shots": [
                    {
                        "shot_id": "s01",
                        "index": 1,
                        "duration_ms": 5000,
                        "duration_sec": 5.0,
                        "generation_mode": "多图配干声重拍",
                        "present_slots": ["Slot_Lead", "Slot_Counterpart", "Slot_Scene"],
                        "slot_anchors": {"Slot_Lead": "主角", "Slot_Counterpart": "对手方"},
                        "action_and_continuity": "{{Slot_Lead}}向{{Slot_Counterpart}}索要设备。",
                        "source_clip_path": "assets/prepared_sources/s01.mp4",
                    }
                ]
            }
            prompts = {
                "script_rewrite": "围绕{{新道具或主题}}和{{目标台词或剧情}}改写，角色：{{角色人设卡}}，分镜：{{本镜动作与连续性要求}}",
                "shot_video_dry_reshoot": "第{{镜头序号}}/{{镜头总数}}镜：{{角色参考图}}，{{场景空镜底图}}，{{角色预装干声}}，{{目标台词或剧情}}，{{本镜动作与连续性要求}}，{{禁止替换对象清单}}，{{跨画风融合要求}}",
                "shot_qc_repair": "返修第{{镜头序号}}镜：{{目标台词或剧情}}",
            }
            timeline = {
                "mix_rule": "人声压低背景音",
                "ducking_db": -12.0,
                "variants": {
                    "demo_short": {
                        "aligned_audio_track_id": "AUD_DEMO",
                        "video_sequence": [
                            {"shot_id": "s01", "source_trim_start_ms": 5000, "source_trim_end_ms": 10000}
                        ],
                    }
                },
            }
            assets = {
                "logical_assets": [
                    {"asset_id": "PR_DEMO_DEVICE", "path": "assets/kits/device.png", "desc": "蓝色净水装置设计图"},
                    {"asset_id": "BGM_DEMO_VOICEFREE", "path": "assets/audio/demo_dialogue_free.wav", "desc": "纯背景音轨"},
                ]
            }

            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("中文包/templates/blueprints/bp_synthetic_v5_demo/manifest.json", json.dumps(manifest, ensure_ascii=False))
                zf.writestr("中文包/templates/blueprints/bp_synthetic_v5_demo/shots.json", json.dumps(shots, ensure_ascii=False))
                zf.writestr("中文包/templates/blueprints/bp_synthetic_v5_demo/prompts.json", json.dumps(prompts, ensure_ascii=False))
                zf.writestr("中文包/templates/blueprints/bp_synthetic_v5_demo/timeline.json", json.dumps(timeline, ensure_ascii=False))
                zf.writestr("中文包/templates/blueprints/bp_synthetic_v5_demo/assets.json", json.dumps(assets, ensure_ascii=False))
                zf.writestr("中文包/assets/kits/device.png", b"\x89PNG\r\n\x1a\n")
                zf.writestr("中文包/assets/audio/demo_dialogue_free.wav", b"RIFF0000WAVE")
                zf.writestr("中文包/assets/prepared_sources/s01.mp4", b"\x00\x00\x00\x18ftypmp42")
                zf.writestr("中文包/assets/canvas/huge_unreferenced_raw.bin", b"0" * 1024)
                zf.writestr("__MACOSX/._junk", b"junk")

            rep = import_template_package(zip_path, library_root=lib_root, use_llm=False)
            self.assertEqual(len(rep["imported_blueprints"]), 1)
            ib = rep["imported_blueprints"][0]
            self.assertEqual(ib["blueprint_id"], "bp_synthetic_v5_demo")
            self.assertEqual(ib["schema_version"], "template.blueprint/v3")
            self.assertEqual(ib["shots_with_local_clip"], 1)
            self.assertIn("PR_DEMO_DEVICE", ib["props_ready"])
            self.assertTrue(ib["adaptability"]["is_native_v3"])
            self.assertEqual(ib["adaptability"]["schema_version"], "template.blueprint/v3")
            self.assertEqual(ib["v3_upgrade"]["v3_validation_errors"], [])
            self.assertIn("canvas", ib["external_assets_hydrated"]["skipped_raw_archive_subdirs"])
            self.assertFalse((Path(ib["installed_dir"]) / "assets" / "canvas").exists())

    def test_zero_overlays_zero_hardcoding_and_all_blueprints_pass_strict_v3(self) -> None:
        """Root-cause invariant: 0 per-template overlays, 0 hardcoded template/slot hacks in core/, 0 v3 schema errors."""
        # 1. Zero per-template overlay files in overlays/blueprint_adaptations/
        adapt_dir = OVERLAYS_ROOT / "blueprint_adaptations"
        overlay_files = list(adapt_dir.glob("*.json")) if adapt_dir.exists() else []
        self.assertEqual(overlay_files, [], f"Manual per-template overlays must be retired: {overlay_files}")

        # 2. Static zero-hardcoding check across core runtime modules (ignoring comments)
        forbidden_tokens = [
            "bp_huaqiang_maigua",
            "bp_trouble_maker",
            "bp_feifan_zhi_ai",
            "bp_feifan_parody_beat",
            "bp_gesture_control_dance",
            "bp_seawater_filter_rewrite",
            "Slot_Backup_Dancers",
            "Slot_Crowd_VIP",
            "Slot_Opening_Prop",
            "Slot_Counterpart",
            "Slot_Controller",
            "棋盘格",
            "霓虹舞台",
            "filter_demo_1",
            '"过滤器"',
        ]
        for fname in ("loader.py", "shot_compiler.py", "orchestrator.py", "catalog.py"):
            code_lines = [
                line for line in (EXP_ROOT / "core" / fname).read_text(encoding="utf-8").splitlines()
                if not line.lstrip().startswith("#")
            ]
            code_body = "\n".join(code_lines)
            for tok in forbidden_tokens:
                self.assertNotIn(tok, code_body, f"Hardcoded token {tok!r} found in core/{fname}")

        # 3. Every official blueprint AND every imported library blueprint passes strict template.blueprint/v3 validation
        for root_dir, strict_ph in ((TEMPLATES_ROOT / "blueprints", True), (LIBRARY_ROOT / "blueprints", False)):
            if not root_dir.exists():
                continue
            for bdir in sorted(root_dir.iterdir()):
                if (bdir / "manifest.json").exists():
                    errs = validate_single_blueprint(bdir, strict_prompt_placeholders=strict_ph)
                    self.assertEqual(errs, [], f"Blueprint {bdir.name} failed strict v3 validation: {errs}")

    def test_unfamiliar_native_v3_blueprint_pure_schema_driven(self) -> None:
        """Brand-new unfamiliar slot names & foreground_overlay rules work 100% from v3 schema with ZERO keyword match."""
        with tempfile.TemporaryDirectory() as td:
            bdir = Path(td) / "cat_paw_vlog"
            (bdir / "clips").mkdir(parents=True)
            (bdir / "audio").mkdir(parents=True)
            # Minimal valid media placeholders (not invoked for ffmpeg here)
            (bdir / "clips" / "s1.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
            (bdir / "audio" / "bgm.wav").write_bytes(b"RIFF0000WAVE")

            manifest = {
                "schema_version": "template.blueprint/v3",
                "blueprint_id": "bp_cat_paw_vlog",
                "title": "橘猫掌镜街头Vlog",
                "aliases": ["猫爪Vlog"],
                "template_category": "纯视觉替换",
                "source_video_mode": "带原片切片",
                "sound_mode": "纯音乐后期贴回",
                "default_cross_style_bridge": "保角色比例只融原片光影",
                "base_visual_style": "写实真人",
                "base_visual_style_desc": "黄昏商业街暖灯实拍",
                "default_aspect_ratio": "9:16 竖屏",
                "referenced_character_ids": [],
                "safety_risk_tier": "low",
                "asset_readiness": "ready",
                "presentation_policy": {"external_framing": "联网搜索参考素材", "hide_internal_template_ids": True},
                "min_intake_questions": [{"field": "slots", "required": True, "question": "谁来当主角？"}],
                "files": {"shots": "shots.json", "prompts": "prompts.json", "timeline": "timeline.json"},
                "world_spec": {
                    "default_scene_env": "黄昏商业街暖灯与步行街地砖",
                    "scene_leak_guards": ["原片黄昏商业街招牌", "原片现代步行街地砖"],
                    "supports_world_adapt": True,
                    "content_safety_directives": ["柔和温馨日常画风，严禁危险动作"],
                },
                "cast_policy": {
                    "supported_cast_modes": ["single"],
                    "default_cast_mode": "single",
                    "required_slots_by_cast_mode": {"single": ["Slot_Vlog_Host"]},
                    "supports_dynamic_npc_slots": False,
                },
                "slots": [
                    {
                        "slot_id": "Slot_Vlog_Host",
                        "slot_type": "主角",
                        "layer_kind": "primary_cast",
                        "role_name": "镜头里的主播角色",
                        "original_anchor": "面向镜头边走边挥手的主播",
                        "default_action": "等待替换",
                        "supported_modes": ["replace_cast"],
                        "default_mode": "replace_cast",
                    },
                    {
                        "slot_id": "Slot_Cat_Paw",
                        "slot_type": "配角",
                        "layer_kind": "foreground_overlay",
                        "role_name": "掌镜橘猫肉垫与复古DV边框",
                        "original_anchor": "画面底角握住复古DV机身的毛茸茸橘猫肉垫",
                        "default_action": "保留原片",
                        "supported_modes": ["keep_original", "stylize_match"],
                        "default_mode": "keep_original",
                        "cross_style_default_mode": "stylize_match",
                        "preservation_rule": "完整保留前景橘猫肉垫握持复古DV机身的角度与轻微跟拍晃动，绝不消除",
                        "forbid_leak_rule": "前景橘猫肉垫消失或错位长在主角身上",
                    },
                    {
                        "slot_id": "Slot_Street_Band",
                        "slot_type": "配角",
                        "layer_kind": "background_cast",
                        "role_name": "后方街头乐队",
                        "original_anchor": "背景里弹吉他的街头乐队",
                        "default_action": "保留原片",
                        "supported_modes": ["keep_original", "remove_clean", "replace_group_sheet", "replace_cast"],
                        "default_mode": "keep_original",
                        "cross_style_default_mode": "remove_clean",
                        "forbid_leak_rule": "原片街头吉他手残留",
                    },
                    {
                        "slot_id": "Slot_City_Backdrop",
                        "slot_type": "场景",
                        "layer_kind": "environment",
                        "role_name": "商业街背景",
                        "original_anchor": "黄昏商业街",
                        "default_action": "保留原片",
                        "supported_modes": ["keep_original", "replace_scene", "style_transfer_scene"],
                        "default_mode": "keep_original",
                        "cross_style_default_mode": "replace_scene",
                    },
                ],
                "reference_assets": {
                    "aligned_audio_tracks": {
                        "bgm_1": {"asset_type": "完整对齐音轨", "title": "Vlog BGM", "duration_ms": 5000, "path": "audio/bgm.wav"}
                    }
                },
                "variants": {
                    "v5s": {
                        "title": "5秒精华",
                        "shot_ids": ["s1"],
                        "hero_smoke_shot_id": "s1",
                        "aligned_audio_track_id": "bgm_1",
                        "timeline_variant_key": "v5s",
                    }
                },
                "retrieval": {
                    "trigger_scenarios": ["猫爪掌镜第一人称街头Vlog"],
                    "negative_boundaries": ["严肃新闻播报不召回"],
                    "required_slots": ["Slot_Vlog_Host"],
                    "popularity_prior": 0.6,
                },
            }
            shots = {
                "schema_version": "template.shots/v3",
                "shots": [
                    {
                        "shot_id": "s1",
                        "index": 1,
                        "title": "挥手打招呼",
                        "start_ms": 0,
                        "end_ms": 5000,
                        "duration_ms": 5000,
                        "duration_sec": 5.0,
                        "generation_mode": "原片视觉换角",
                        "importance": "核心高光",
                        "present_slots": ["Slot_Vlog_Host", "Slot_Cat_Paw", "Slot_Street_Band"],
                        "slot_anchors": {
                            "Slot_Vlog_Host": "挥手微笑的主播",
                            "Slot_Cat_Paw": "底角握住DV的橘猫肉垫",
                            "Slot_Street_Band": "后方弹吉他的街头乐队",
                        },
                        "recommended_char_views": ["正面"],
                        "action_and_continuity": "{{Slot_Vlog_Host}}挥手打招呼。",
                        "motion_primitive": "{{Slot_Vlog_Host}}面向镜头轻快挥手转圈，镜头保持微晃第一人称跟拍",
                        "default_scene_detail": "黄昏商业街暖灯与步行街地砖",
                        "qc_must_keep": ["轻快挥手转圈动作", "第一人称跟拍微晃节奏"],
                        "layer_directives": {
                            "Slot_Street_Band": {
                                "keep_original": "后方街头乐队保持原样演奏",
                                "remove_clean": "彻底清空后方街头乐队，背景仅留纯净风景",
                            }
                        },
                        "clip_path": "clips/s1.mp4",
                    }
                ],
            }
            prompts = {
                "schema_version": "template.prompts/v3",
                "prompt_templates": {
                    "shot_video": {"template": "{{原片参考视频}}{{角色参考图}}{{替换角色名与外貌特征}}{{角色身形比例}}{{禁止替换对象清单}}{{跨画风融合要求}}{{本镜动作与连续性要求}}"},
                    "shot_qc_repair": {"template": "{{原片参考视频}}{{角色参考图}}{{目标台词或剧情}}"},
                },
            }
            timeline = {
                "schema_version": "template.timeline/v2",
                "default_editing_preset": "edit_mv_beat_sync",
                "recommended_editing_presets": ["edit_mv_beat_sync"],
                "skip_shot_audio_policy": "trim_bgm_segment",
                "variants": {
                    "v5s": {
                        "target_total_duration_ms": 5000,
                        "video_sequence": [{"shot_id": "s1", "target_duration_ms": 5000}],
                        "audio_mix": {"mix_rule": "静音原视频声音", "tracks": [{"track_type": "背景音乐", "aligned_audio_track_id": "bgm_1", "start_ms": 0}]},
                    }
                },
            }
            (bdir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            (bdir / "shots.json").write_text(json.dumps(shots, ensure_ascii=False, indent=2), encoding="utf-8")
            (bdir / "prompts.json").write_text(json.dumps(prompts, ensure_ascii=False, indent=2), encoding="utf-8")
            (bdir / "timeline.json").write_text(json.dumps(timeline, ensure_ascii=False, indent=2), encoding="utf-8")

            # Strict v3 validation passes with 0 errors
            self.assertEqual(validate_single_blueprint(bdir), [])

            st = init_run_plan(str(bdir), "v5s", {"Slot_Vlog_Host": "char_genshin_hutao"})
            sh0 = st["video_shots"][0]
            # Custom foreground_overlay rule & content_safety_directives emitted purely from schema!
            self.assertIn("完整保留前景橘猫肉垫握持复古DV机身的角度与轻微跟拍晃动", sh0["prompt"])
            self.assertIn("柔和温馨日常画风，严禁危险动作", sh0["prompt"])
            self.assertIn("前景橘猫肉垫消失或错位长在主角身上", sh0["qc_rubric"]["forbid_leaks"])
            self.assertIn("后方街头乐队保持原样演奏", sh0["prompt"])

            # world_adapt uses Slot_Street_Band's cross_style_default_mode='remove_clean' & custom forbid_leak_rule!
            st2 = patch_run_stage(
                st["run_id"],
                "world_adapt",
                {
                    "target_style_name": "水彩插画风",
                    "scene_override_desc": "春日樱花河堤草地",
                    "stylize_characters": True,
                },
            )
            sh1 = st2["video_shots"][0]
            self.assertIn("彻底清空后方街头乐队，背景仅留纯净风景", sh1["prompt"])
            self.assertIn("原片街头吉他手残留", sh1["qc_rubric"]["forbid_leaks"])
            self.assertIn("原片黄昏商业街招牌", sh1["qc_rubric"]["forbid_leaks"])
            self.assertIn("同步转绘为「水彩插画风」", sh1["prompt"])

            # replace_slot works on unfamiliar Slot_Street_Band and Slot_City_Backdrop by layer_kind!
            st3 = patch_run_stage(
                st["run_id"],
                "replace_slot",
                {"slot_id": "Slot_City_Backdrop", "mode": "replace_scene", "scene_desc": "星光海边灯塔"},
            )
            self.assertIn("星光海边灯塔", st3["video_shots"][0]["prompt"])

    def test_gesture_control_dance_native_v3_end_to_end(self) -> None:
        """Imported 9:16 foreground_overlay template runs as strict native template.blueprint/v3 (0 overlays)."""
        self.assertFalse((OVERLAYS_ROOT / "blueprint_adaptations" / "bp_gesture_control_dance.json").exists())
        bp = load_blueprint("bp_gesture_control_dance")
        self.assertEqual(bp["schema_version"], "template.blueprint/v3")
        self.assertTrue(bp["adaptability"]["is_native_v3"])
        self.assertEqual(bp["adaptability"]["composable_layers"]["Slot_Controller"]["kind"], "foreground_overlay")

        cat = LocalCatalogProvider()
        res = cat.search("手势控舞 胡桃", entity_types=["blueprint"], top_k=3)
        self.assertTrue(res["results"])
        self.assertEqual(res["results"][0]["id"], "bp_gesture_control_dance")
        self.assertIn("手势控舞", res["results"][0].get("matched_aliases") or [])

        st = init_run_plan("bp_gesture_control_dance", "gesture_7s", {"Slot_Dancer": "char_genshin_hutao"})
        self.assertEqual(st["aspect_ratio"], "9:16")
        self.assertEqual(st["missing_gaps"], [])
        self.assertEqual(st["video_shots"][1]["preprocess_actions"]["trim_source_ms"], [0, 2000])
        self.assertIn("前景元素", st["video_shots"][0]["prompt"])
        self.assertTrue(any("前景" in x or "手" in x for x in st["video_shots"][0]["qc_rubric"]["must_keep"]))

        st2 = patch_run_stage(
            st["run_id"],
            "world_adapt",
            {
                "target_style_name": "二维法式绘本",
                "scene_override_desc": "法式暖阳面包房门前石板广场",
                "stylize_characters": True,
            },
        )
        # Zero domain mixing: raw char_genshin_hutao is superseded by stylized design
        self.assertFalse(
            any(r.get("pack_id") == "char_genshin_hutao" and not r.get("stage_ref") for r in st2["video_shots"][0]["ref_images"])
        )
        self.assertIn("同步转绘为「二维法式绘本」", st2["video_shots"][0]["prompt"])

        pa = post_assemble(st["run_id"], fallback_to_source_clips=True, profile_resolution="480p")
        mp4 = pa.get("output_video") or pa.get("video_path") or pa.get("mp4_path")
        pm = probe_media(mp4)
        self.assertEqual((pm["width"], pm["height"]), (480, 854))
        self.assertGreaterEqual(pm["duration_sec"], 6.0)
        self.assertLessEqual(pm["duration_sec"], 8.0)

    def test_seawater_filter_v5_native_v3_single_and_multi_cast(self) -> None:
        """Imported v5 multi-role Class 2B template runs as strict native template.blueprint/v3 across single & multi modes."""
        self.assertFalse((OVERLAYS_ROOT / "blueprint_adaptations" / "bp_seawater_filter_rewrite.json").exists())
        bp = load_blueprint("bp_seawater_filter_rewrite")
        self.assertEqual(bp["schema_version"], "template.blueprint/v3")
        self.assertTrue(bp["adaptability"]["is_native_v3"])
        self.assertTrue(bp["adaptability"]["supports_dynamic_npc_slots"])
        self.assertEqual(sorted(bp["adaptability"]["cast_mode_policy"].keys()), ["multi", "single"])

        # Multi cast with text prop/scene overrides + dynamic Slot_NPC_7
        st_m = init_run_plan(
            "bp_seawater_filter_rewrite",
            "filter_highlight",
            {
                "Slot_Lead": "char_doubao",
                "Slot_Counterpart": "char_genshin_zhongli",
                "Slot_Opening_Prop": "一张限量版黄金咖啡兑换券",
                "Slot_Scene": "温暖热闹的法式海滨咖啡馆大厅",
                "Slot_NPC_1": "char_genshin_hutao",
                "Slot_NPC_7": "char_dafeiyu",
            },
            topic="豆包拒绝黄金咖啡券只要海水过滤器",
        )
        self.assertEqual(st_m["cast_mode"], "multi")
        self.assertEqual(st_m["missing_gaps"], [])
        self.assertEqual(len(st_m["video_shots"]), 8)
        self.assertTrue(all(not bc["pack_id"].startswith("adhoc_") for bc in st_m["bound_characters"]))

        hero = next(s for s in st_m["video_shots"] if s["shot_id"] == "filter_exec_005")
        self.assertIsNone(hero["source_clip_local"])
        self.assertIsNone(hero["preprocess_actions"]["trim_source_ms"])
        # Hero shot does not list Slot_Filter in present_slots -> must NOT blindly force-bind fixed prop
        self.assertFalse(any(r.get("asset_code") == "PR_FILTER_BLUE_CLEAN_DESIGN" for r in hero["ref_images"]))

        # Voice-free dialogue background preferred automatically
        aud_lp = str((st_m["post_assembly"].get("aligned_audio_track") or {}).get("local_path") or "").lower()
        self.assertIn("dialogue_free", aud_lp)

        # Script fill with generic prop_refs binds PR_FILTER_BLUE_CLEAN_DESIGN cleanly & emits overflow warning without silent duration mutation
        orig_dur_0 = float(st_m["video_shots"][0]["duration_sec"])
        st_m2 = patch_run_stage(
            st_m["run_id"],
            "script",
            {
                "items": [
                    {
                        "shot_id": "filter_exec_001",
                        "speaker": "豆包",
                        "new_dialogue": "老板这黄金咖啡券我真不要，你就算再送我十张VIP终身免费券，我今天也只要那台蓝白配色的海水过滤器，赶紧拿出来！",
                        "visual_action_note": "豆包站在海滨咖啡馆柜台前摆手拒绝咖啡券。",
                        "prop_refs": ["PR_FILTER_BLUE_CLEAN_DESIGN"],
                    }
                ]
            },
        )
        self.assertTrue(any(r.get("asset_code") == "PR_FILTER_BLUE_CLEAN_DESIGN" for r in st_m2["video_shots"][0]["ref_images"]))
        self.assertIn("PR_FILTER_BLUE_CLEAN_DESIGN", st_m2["video_shots"][0]["prompt"])
        self.assertEqual(st_m2["video_shots"][0]["duration_sec"], orig_dur_0)
        self.assertTrue(st_m2["video_shots"][0]["dialogue_timing"]["overflow"])
        self.assertTrue(st_m2.get("dialogue_timing_warnings"))

        # Single cast mode on full 21-shot variant
        st_s = init_run_plan(
            "bp_seawater_filter_rewrite",
            "filter_full",
            {"Slot_Lead": "char_doubao"},
            topic="豆包独自拆箱海水过滤器",
        )
        self.assertEqual(st_s["cast_mode"], "single")
        self.assertEqual(st_s["missing_gaps"], [])
        self.assertEqual(len(st_s["video_shots"]), 21)
        self.assertTrue(all(any(r.get("pack_id") == "char_doubao" for r in sh["ref_images"]) for sh in st_s["video_shots"]))
        self.assertTrue(any("单人模式" in x for x in st_s["video_shots"][0]["qc_rubric"]["forbid_leaks"]))


if __name__ == "__main__":
    unittest.main()

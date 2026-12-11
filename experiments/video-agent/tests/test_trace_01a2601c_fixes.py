"""Regression tests for engineering & workflow fixes derived from trace 01a2601c."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

EXP_ROOT = Path(__file__).resolve().parent.parent
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core import media_ops, orchestrator, post_assemble, shot_compiler, video_read, web_research


def _make_sample_png(path: Path, color: str = "blue") -> Path:
    r = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=320x240:d=1",
            "-frames:v",
            "1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0 and path.is_file(), r.stderr
    return path


class Trace01a2601cFixesTest(unittest.TestCase):
    def test_extract_visual_search_keyword_preserves_disambiguators(self) -> None:
        # 1) Parenthetical disambiguator matching query must NOT be stripped back to bare ambiguous alias
        kw = web_research._extract_visual_search_keyword("哈基米 猫耳少女 拟人 Gemini娘", "哈基米（Gemini娘猫耳拟人）")
        self.assertIn("哈基米", kw)
        self.assertIn("Gemini娘猫耳拟人", kw)
        self.assertNotEqual(kw, "哈基米")

        # 2) Specific variant qualifier in query must NOT be discarded when canonical_title is bare
        kw2 = web_research._extract_visual_search_keyword("初音未来 赛博机甲版", "初音未来")
        self.assertIn("初音未来", kw2)
        self.assertIn("赛博机甲版", kw2)

        # 3) Filler suffixes still strip cleanly
        kw3 = web_research._extract_visual_search_keyword("神之八秒 原片", "神之八秒")
        self.assertEqual(kw3, "神之八秒")

        # 4) Bare canonical title still works identically when query is a substring
        kw4 = web_research._extract_visual_search_keyword("克劳德", "克劳德·斯特莱夫")
        self.assertEqual(kw4, "克劳德·斯特莱夫")

    def test_character_visual_refs_and_orchestrator_avoid_generic_placeholder_name(self) -> None:
        with tempfile.TemporaryDirectory(prefix="va_char_name_") as td:
            png_path = _make_sample_png(Path(td) / "claude.png", "orange")
            png_bytes = png_path.read_bytes()

            def fake_fetch(url: str, headers=None, timeout=12, max_bytes=2 * 1024 * 1024):
                return 200, {"content-type": "image/png"}, png_bytes, url

            with mock.patch.object(web_research, "search_bilibili_articles", return_value=[]), mock.patch.object(
                web_research, "search_bing_images", return_value=[]
            ), mock.patch.object(web_research, "search_360_images", return_value=[]):
                imgs = web_research._collect_character_visual_references(
                    visual_keyword="Claude娘",
                    character_name="Claude娘",
                    bili_details=[],
                    image_url_hints=["https://example.com/claude-portrait.png"],
                    sources=[],
                    fetch_fn=fake_fetch,
                    max_images=4,
                )
            self.assertEqual(len(imgs), 1)
            self.assertEqual(imgs[0]["title"], "Claude娘")
            self.assertEqual(imgs[0].get("character_name"), "Claude娘")
            self.assertNotEqual(imgs[0]["title"], "网页角色参考图")

            # Also ensure _make_research_image_character never leaks generic placeholder titles
            fake_rec_with_char = {
                "image_id": "abc123def456",
                "title": "网页角色参考图",
                "character_name": "Claude娘",
                "local_path": str(png_path),
            }
            with mock.patch.object(web_research, "resolve_research_image", return_value=fake_rec_with_char):
                ch = orchestrator._make_research_image_character("research_img:abc123def456")
            self.assertEqual(ch["canonical_name"], "Claude娘")

            fake_rec_only_generic = {
                "image_id": "fedcba987654",
                "title": "网页角色参考图",
                "local_path": str(png_path),
            }
            with mock.patch.object(web_research, "resolve_research_image", return_value=fake_rec_only_generic):
                ch2 = orchestrator._make_research_image_character("research_img:fedcba987654")
            self.assertNotEqual(ch2["canonical_name"], "网页角色参考图")
            self.assertTrue(ch2["canonical_name"].startswith("外部角色_"))

    def test_finalize_preview_sheet_builds_indexed_contact_sheet(self) -> None:
        with tempfile.TemporaryDirectory(prefix="va_sheet_test_") as td:
            tdir = Path(td)
            previews = []
            for idx, (cid, col) in enumerate(
                [("111111111111", "red"), ("222222222222", "purple"), ("333333333333", "green"), ("444444444444", "orange")],
                start=1,
            ):
                p = _make_sample_png(tdir / f"img_{idx}.png", col)
                previews.append(
                    {
                        "image_id": cid,
                        "ref_token": f"research_img:{cid}",
                        "title": f"图{idx}",
                        "local_path": str(p),
                    }
                )
            res = web_research._finalize_preview_sheet(
                {
                    "status": "character_needs_confirmation",
                    "canonical_title": "哈基米",
                    "preview_images": previews,
                    "character_reference_brief": {"preview_images": previews},
                }
            )
            self.assertEqual([p["index"] for p in res["preview_images"]], [1, 2, 3, 4])
            sheet = res.get("preview_sheet_path")
            self.assertTrue(sheet and Path(sheet).is_file())
            self.assertGreater(Path(sheet).stat().st_size, 2048)

    def test_shot_compiler_filters_contradictory_scene_leak_guards(self) -> None:
        # Case 1: Stylize seaside terrace while keeping terrace/boat/sea AND cat-ear character
        shot = {
            "shot_id": "filter_exec_005",
            "title": "对峙拒绝",
            "ref_images": [
                {"stage_ref": "design:design_scene_world", "role_tag": "场景空镜", "layer_role": "scene", "owner_name": "半写实厚涂场景空镜", "local_path": "/tmp/a.png"},
                {"stage_ref": "design:design_style_char_a", "role_tag": "角色转绘", "layer_role": "lead", "owner_name": "半写实厚涂哈基米定妆图", "local_path": "/tmp/b.png"},
            ],
            "ref_audios": [],
            "shot_spec": {
                "scene_mode": "replace_scene",
                "style_mode": "cross_style_full",
                "target_style_name": "半写实厚涂插画风",
                "target_style_desc": "半写实厚涂插画风",
                "scene_override_desc": "把原片真人广告质感的上层露台/下层铁皮屋海上分层空间转为半写实厚涂风，保留上层白色露台、黄金快艇、下层铁皮木屋、木架、开阔海面蓝天夕阳暖光。",
                "scene_leak_guards": [
                    "不得残留原片上层白色露台、下层铁皮木屋、木架支撑和破屋栏杆等分层海上贫民窟结构。",
                    "不得残留黄金快艇、码头隔海喊话机位和面向镜头夸张宣布启动的原片船艇元素。",
                    "不得残留原片开阔海面、蓝天或夕阳暖橙逆光作为默认背景，除非用户场景明确包含海景。",
                    "不得残留原片 LCK 风格黑色资格卡/门票、猫耳发饰或示范人物装扮等前景穿帮。",
                ],
                "motion_primitive": "仰头提议后被当场拒绝。",
                "slot_bindings": {},
            },
        }
        state = {
            "world_adaptation": {
                "scene_mode": "replace_scene",
                "style_mode": "cross_style_full",
                "target_style_name": "半写实厚涂插画风",
                "scene_override_desc": shot["shot_spec"]["scene_override_desc"],
            },
            "design_image_stage": [
                {
                    "design_id": "design_scene_world",
                    "layer_role": "scene",
                    "prompt": "半写实厚涂海上分层露台：上层白色露台配栏杆与金色快艇，下层铁皮木屋与木架支撑，开阔海面与蓝天，夕阳暖橙逆光。",
                },
                {
                    "design_id": "design_style_char_a",
                    "layer_role": "lead",
                    "prompt": "半写实厚涂少女：紫蓝长发、白色蓬松猫耳与猫尾。",
                },
            ],
            "bound_characters": [{"pack_id": "research_catgirl", "canonical_name": "哈基米", "appearance_features": "紫发白色猫耳少女"}],
        }
        shot_compiler.recompile_shot(shot, state)
        prompt = shot["prompt"]
        rubric_leaks = " ".join(shot["qc_rubric"]["forbid_leaks"])
        self.assertNotIn("严禁残留不得残留", prompt)
        self.assertNotIn("上层白色露台", rubric_leaks)
        self.assertNotIn("开阔海面", rubric_leaks)
        self.assertNotIn("黄金快艇", rubric_leaks)
        self.assertNotIn("猫耳发饰", rubric_leaks)
        self.assertIn("LCK 风格黑色资格卡/门票", rubric_leaks)

        # Case 2: Classic cross-style replacement (neon stage -> pastel street) keeps ALL guards
        tm_shot = {
            "shot_id": "shot_01",
            "ref_images": [],
            "ref_audios": [],
            "shot_spec": {
                "scene_mode": "replace_scene",
                "style_mode": "cross_style_full",
                "target_style_name": "极简绘本2D",
                "scene_override_desc": "将原片暗夜霓虹舞台替换为《非凡之爱》明亮极简扁平2D插画街景",
                "scene_leak_guards": ["原片霓虹灯牌", "舞台左侧音箱", "原片伴舞"],
                "motion_primitive": "双人热舞",
                "slot_bindings": {},
            },
        }
        tm_state = {
            "world_adaptation": {
                "scene_mode": "replace_scene",
                "style_mode": "cross_style_full",
                "scene_override_desc": tm_shot["shot_spec"]["scene_override_desc"],
            },
            "design_image_stage": [
                {"design_id": "design_scene_world", "layer_role": "scene", "prompt": "极简扁平2D插画街景，柔和粉蓝天空，整洁街道，无人物无文字"}
            ],
            "bound_characters": [],
        }
        kept = shot_compiler._filter_active_scene_leak_guards(
            tm_shot["shot_spec"]["scene_leak_guards"], tm_shot, tm_shot["shot_spec"], tm_state
        )
        self.assertEqual(kept, ["原片霓虹灯牌", "舞台左侧音箱", "原片伴舞"])

    def test_xiaobai_context_bounds_and_workflow_contracts(self) -> None:
        repo=EXP_ROOT.parents[1]
        tools=(repo/'dsh-worker'/'tools.py').read_text(encoding='utf-8')
        director=(repo/'dsh-worker'/'director.md').read_text(encoding='utf-8')
        frontend=(repo/'frontend'/'studio.js').read_text(encoding='utf-8')
        # Xiaobai never injects raw image bytes into director history: read_file
        # returns bounded recognized text and an explicitly bounded image batch.
        self.assertIn("VISION_REVIEW_BATCH_LIMIT",tools)
        self.assertIn("image_batch",tools)
        self.assertIn("第",tools)
        self.assertIn("images_completed",tools)
        self.assertIn("row.message",frontend)
        # Demo workflow gates are server-side rather than Extension-only.
        self.assertIn("require_filled_script",tools)
        self.assertIn("'phase':'post'",tools)
        self.assertIn("多来源角色跨画风混排时，主动建议统一画风",director)
        self.assertIn("has_script_stage=true",director)
        self.assertIn("自动 TTS 合成",director)
        self.assertIn("绝不因缺干声就放弃给她写对话或把她封口",director)

    def test_shot_compiler_voiceless_costar_not_muted_and_mixed_speakers(self) -> None:
        def _make_shot(speakers: list[str] | None, dialogue_text: str = "") -> dict:
            sh = {
                "shot_id": "filter_exec_005",
                "title": "仰头提出住处分配，突然收起笑容拒绝",
                "dialogue_text": dialogue_text,
                "speakers": speakers,
                "ref_images": [
                    {"stage_ref": "design:design_scene_world", "role_tag": "场景空镜", "layer_role": "scene", "owner_name": "场景空镜", "local_path": "/tmp/s.png"},
                    {"stage_ref": "design:design_style_char_dafeiyu", "role_tag": "角色转绘", "layer_role": "lead", "owner_name": "大肥鱼定妆图", "replaces_pack_id": "char_dafeiyu", "local_path": "/tmp/a.png"},
                    {"stage_ref": "design:design_style_research_claude", "role_tag": "角色转绘", "layer_role": "lead", "owner_name": "Claude娘定妆图", "replaces_pack_id": "research_claude", "local_path": "/tmp/b.png"},
                ],
                "ref_audios": [
                    {"pack_id": "char_dafeiyu", "canonical_name": "大肥鱼", "uploaded_url": "https://example.com/dafeiyu.wav", "desc": "大肥鱼干声"},
                ],
                "shot_spec": {
                    "audio_enabled": True,
                    "dialogue_goal": "大肥鱼仰头提出住处分配，Claude娘突然收起笑容拒绝。",
                    "motion_and_camera": "大肥鱼仰头提条件，Claude娘翻脸拒绝。",
                    "slot_bindings": {
                        "Slot_Lead": [{"pack_id": "char_dafeiyu", "name": "大肥鱼", "features": "蓝发女仆"}],
                        "Slot_Counterpart": [{"pack_id": "research_claude", "name": "Claude娘", "features": "橙发文学少女"}],
                    },
                },
            }
            shot_compiler.recompile_shot(sh, {})
            return sh

        # 1) Undeclared speakers: MUST NOT mute voiceless co-star Claude娘 just because 大肥鱼 has dry audio!
        sh_undeclared = _make_shot(speakers=None)
        self.assertNotIn("同框未开口角色（Claude娘）", sh_undeclared["prompt"])
        self.assertIn("严禁将画面或运镜说明当台词朗读", sh_undeclared["prompt"])

        # 2) Mixed voiced + voiceless speakers: BOTH 大肥鱼 ([参考音频1]) and Claude娘 (native voice) must speak!
        sh_both = _make_shot(
            speakers=["大肥鱼", "Claude娘"],
            dialogue_text="大肥鱼：那打捞上来的过滤器，咱们是不是得先分分住处呀？\nClaude娘：想都别想，不行！",
        )
        self.assertIn("大肥鱼使用[参考音频1]音色", sh_both["prompt"])
        self.assertIn("原生配音说话人（Claude娘）", sh_both["prompt"])
        self.assertNotIn("同框未开口角色", sh_both["prompt"])

        # 3) Explicitly single speaker: Claude娘 IS marked as silent listener
        sh_solo = _make_shot(speakers=["大肥鱼"], dialogue_text="凭什么只有你能打捞？")
        self.assertIn("同框未开口角色（Claude娘）", sh_solo["prompt"])

    def test_unbound_npc_meta_anchors_long_topic_and_shot_level_guard_filtering(self) -> None:
        created_runs: list[str] = []
        try:
            with tempfile.TemporaryDirectory(prefix="va_trace01_run_") as td:
                p_claude = _make_sample_png(Path(td) / "claude.png", "orange")
                p_hachimi = _make_sample_png(Path(td) / "hachimi.png", "purple")
                p_hachimi_v2 = _make_sample_png(Path(td) / "hachimi_v2.png", "blue")
                web_research._register_research_image("t01claude001", {"local_path": str(p_claude), "title": "网页角色参考图", "character_name": "Claude娘"})
                web_research._register_research_image("t01hachim001", {"local_path": str(p_hachimi), "title": "哈基米", "character_name": "哈基米"})
                web_research._register_research_image("t01hachim002", {"local_path": str(p_hachimi_v2), "title": "哈基米猫耳少女", "character_name": "哈基米"})

                long_topic = (
                    "大肥鱼、Claude娘、哈基米三个AI拟人角色组队打捞海水过滤器，套用“疯狂水世界！启动！”的荒诞门槛梗："
                    "三人就“谁有资格打捞”层层抬杠，最终由大肥鱼打捞出海水过滤器，全员撞破墙壁、骑上奇形载具，齐声高喊“疯狂水世界！启动！”收尾。"
                    "哈基米为真实橘猫表情包形象。保留各自画风走跨次元鬼畜混搭。"
                )
                st = orchestrator.init_run_plan(
                    blueprint_id="bp_seawater_filter_rewrite",
                    variant_id="filter_highlight",
                    slot_args={
                        "Slot_Lead": "char_dafeiyu",
                        "Slot_Counterpart": "research_img:t01claude001",
                        "Slot_NPC_1": "research_img:t01hachim001",
                    },
                    topic=long_topic,
                    enable_audio=True,
                )
                created_runs.append(st["run_id"])

                # 1) Hook title strips internal template prefix & missing_assets doesn't advertise fake TTS
                self.assertFalse(st["hook_title"].startswith("第二类："))
                self.assertNotIn("模板", st["hook_title"])
                for ma in st.get("missing_assets", []):
                    self.assertNotIn("TTS 合成", ma.get("message", ""))
                    if ma.get("type") == "missing_character_audio":
                        self.assertIn("原生自然配音开口", ma.get("message", ""))

                # 2) No unbound NPC meta-instructions or 180-char topic dumped into prompts or rubrics
                for sh in st["video_shots"]:
                    self.assertNotIn("仅按本次独立角色图", sh["prompt"])
                    self.assertNotIn("不默认沿用示范人物", sh["prompt"])
                    self.assertNotIn("哈基米为真实橘猫表情包形象", sh["prompt"])
                    mk_joined = " ".join((sh.get("qc_rubric") or {}).get("must_keep") or [])
                    self.assertNotIn("仅按本次独立角色图", mk_joined)
                    self.assertNotIn("哈基米为真实橘猫表情包形象", mk_joined)
                s16 = next(s for s in st["video_shots"] if s["shot_id"] == "filter_exec_016")
                self.assertNotIn("四人身份对应四个槽位", " ".join(s16["qc_rubric"]["must_keep"]))
                self.assertIn("已绑定角色", " ".join(s16["qc_rubric"]["must_keep"]))

                # 3) world_adapt syncs bound_characters source_view/name + topic, and drops contradictory shot-level leak guards
                st2 = orchestrator.patch_run_stage(
                    st["run_id"],
                    "world_adapt",
                    {
                        "target_style_name": "半写实厚涂插画风",
                        "target_style_desc": "半写实厚涂数字插画风格，正常头身比",
                        "stylize_characters": True,
                        "keep_original_scene": False,
                        "scene_override_desc": "海上分层露台转为半写实厚涂，保留上层白色露台、黄金快艇、下层铁皮木屋与夕阳海面",
                        "character_source_refs": {"research_t01hachim001": ["research_img:t01hachim002"]},
                        "character_names": {"research_t01claude001": "Claude娘"},
                        "topic": "三位厚涂少女打捞海水过滤器",
                    },
                )
                bc_h = next(b for b in st2["bound_characters"] if b["pack_id"] == "research_t01hachim001")
                self.assertEqual(bc_h["selected_view_local"], str(p_hachimi_v2))
                self.assertEqual(st2["topic"], "三位厚涂少女打捞海水过滤器")
                self.assertEqual(st2["script_stage"]["topic"], "三位厚涂少女打捞海水过滤器")

                # Shot 001 (pouring wine/garbage) & Shot 006 (golden boat announcement) must NOT forbid their own core action!
                s01 = next(s for s in st2["video_shots"] if s["shot_id"] == "filter_exec_001")
                s06 = next(s for s in st2["video_shots"] if s["shot_id"] == "filter_exec_006")
                self.assertNotIn("倾倒红酒和垃圾", " ".join(s01["qc_rubric"]["forbid_leaks"]))
                self.assertNotIn("面向镜头夸张宣布启动", " ".join(s06["qc_rubric"]["forbid_leaks"]))

                # 4) qc_repair supports speakers + dialogue_lines and syncs expected_dialogue & subtitles
                st3 = orchestrator.patch_run_stage(
                    st["run_id"],
                    "qc_repair",
                    {
                        "shot_id": "filter_exec_005",
                        "issue": "补充Claude娘翻脸拒绝台词",
                        "prompt": "半写实厚涂，大肥鱼仰头提分住处，Claude娘收笑冷脸说不行。",
                        "dialogue_lines": [
                            {"speaker": "大肥鱼", "text": "那打捞上来的过滤器，咱们是不是得先分分住处呀？"},
                            {"speaker": "Claude娘", "text": "想都别想，不行！"},
                        ],
                    },
                )
                s05 = next(s for s in st3["video_shots"] if s["shot_id"] == "filter_exec_005")
                self.assertEqual(s05["speakers"], ["大肥鱼", "Claude娘"])
                self.assertIn("想都别想，不行！", s05["dialogue_text"])
                self.assertIn("想都别想，不行！", s05["qc_rubric"]["expected_dialogue"])
                self.assertTrue(any(sub.get("shot_id") == "filter_exec_005" and "想都别想" in sub.get("text", "") for sub in st3["subtitles"]))

                # 5) extract_qc_sheet: scene empty shot gets refs=0+gen (not 3 chars), and video-only query skips global designs
                scene_d = next(d for d in st3["design_image_stage"] if d["design_id"] == "design_scene_world")
                scene_d["local_path"] = str(p_claude)
                scene_d["status"] = "completed"
                vid_p = Path(td) / "shot001.mp4"
                subprocess.run(
                    ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=navy:s=320x180:d=2", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-t", "2", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(vid_p)],
                    check=True,
                )
                s01_live = next(s for s in st3["video_shots"] if s["shot_id"] == "filter_exec_001")
                s01_live["generated_local_path"] = str(vid_p)
                s01_live["status"] = "completed"
                orchestrator.save_run_state(st3)

                qc_scene = media_ops.extract_qc_sheet(st["run_id"], shot_ids=["design_scene_world"])
                self.assertIn("design_design_scene_world(refs=0+gen)", qc_scene["rows"])
                qc_vid = media_ops.extract_qc_sheet(st["run_id"], shot_ids=["filter_exec_001"])
                self.assertEqual(qc_vid["rows"], ["filter_exec_001_gen"])
                self.assertEqual(qc_vid["design_images"], [])
        finally:
            import shutil
            for rid in created_runs:
                rdir = orchestrator.run_dir_of(rid)
                if rdir.exists():
                    shutil.rmtree(rdir, ignore_errors=True)

    def test_post_assemble_anti_clipping_and_asr_subtitle_fallback(self) -> None:
        import shutil
        created_runs: list[str] = []
        try:
            with tempfile.TemporaryDirectory(prefix="va_post_clip_") as td:
                tdir = Path(td)
                # Build two loud clips (near 0dB sine + transient burst) + loud BGM to stress loudnorm clipping
                c1 = tdir / "c1.mp4"
                c2 = tdir / "c2.mp4"
                bgm = tdir / "bgm.wav"
                for clip_p, freq in ((c1, 440), (c2, 660)):
                    subprocess.run(
                        [
                            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                            "-f", "lavfi", "-i", "color=c=teal:s=640x360:d=2:r=24",
                            "-f", "lavfi", "-i", f"sine=frequency={freq}:sample_rate=48000:duration=2",
                            "-af", "volume=-1dB",
                            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
                            str(clip_p),
                        ],
                        check=True,
                    )
                subprocess.run(
                    [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=6",
                        "-af", "volume=-2dB",
                        str(bgm),
                    ],
                    check=True,
                )

                st = orchestrator.init_run_plan(
                    blueprint_id="free_create",
                    slot_args={"Slot_Lead": "char_dafeiyu"},
                    topic="爆音与字幕兜底测试",
                    script_shots=[
                        {"title": "开场", "duration_sec": 2, "motion_prompt": "开场动作", "enable_audio": True},
                        {"title": "收尾", "duration_sec": 2, "motion_prompt": "收尾动作", "enable_audio": True},
                    ],
                )
                rid = st["run_id"]
                created_runs.append(rid)
                st["subtitles"] = []
                st["post_assembly"]["aligned_audio_track"] = {"local_path": str(bgm), "title": "test_bgm"}
                for idx, (sh, cp) in enumerate(zip(st["video_shots"], (c1, c2)), start=1):
                    sh["generated_local_path"] = str(cp)
                    sh["status"] = "completed"
                    sh["dialogue_text"] = ""
                st["qc_reports"] = [
                    {
                        "target_kind": "shot_generated",
                        "shot_id": st["video_shots"][0]["shot_id"],
                        "video_path": str(c1),
                        "audio_and_lipsync": {"asr_segments": [{"start": 0.1, "end": 1.6, "text": "喂！上面的！"}]},
                    },
                    {
                        "target_kind": "shot_generated",
                        "shot_id": st["video_shots"][1]["shot_id"],
                        "video_path": str(c2),
                        "audio_and_lipsync": {
                            "asr_segments": [
                                {"start": 0.0, "end": 0.4, "text": "."},
                                {"start": 0.4, "end": 1.8, "text": "疯狂水世界启动！"},
                            ]
                        },
                    },
                ]
                orchestrator.save_run_state(st)

                rep = post_assemble.post_assemble(
                    rid,
                    editing_preset_id="edit_kichiku_punch",
                    hook_title="疯狂水世界！启动！",
                    profile_resolution="480p",
                )
                tech = video_read.run_tech_audit(Path(rep["output_video"]))
                self.assertFalse(tech["is_clipped_audio"], f"Output still clipped: max={tech['max_volume_db']}dB")
                self.assertLessEqual(float(tech["max_volume_db"]), -0.5)
                self.assertEqual(rep["subtitle_source"], "asr_fallback")
                self.assertEqual(rep["subtitle_count"], 2)
                srt_txt = Path(rep["srt_file"]).read_text(encoding="utf-8")
                self.assertIn("喂！上面的！", srt_txt)
                self.assertIn("疯狂水世界启动！", srt_txt)
                self.assertNotIn("\n.\n", srt_txt)
                self.assertTrue(any("hook_title" in w for w in rep.get("warnings", [])))
        finally:
            for rid in created_runs:
                rdir = orchestrator.run_dir_of(rid)
                if rdir.exists():
                    shutil.rmtree(rdir, ignore_errors=True)

    def test_video_read_punctuation_asr_and_stage_direction_readout(self) -> None:
        self.assertEqual(video_read._meaningful_asr_text("."), "")
        self.assertEqual(video_read._meaningful_asr_text("  ...?! "), "")
        self.assertEqual(video_read._meaningful_asr_text("疯狂水世界启动"), "疯狂水世界启动")

        msg_jargon = video_read._detect_stage_direction_readout(
            "四人跳入海面黄色澡盆用手划水镜头升到航拍",
            "众人跳入海面黄色澡盆，用手划水并升至航拍",
            "",
        )
        self.assertIsNotNone(msg_jargon)
        self.assertIn("镜头升到航拍", msg_jargon or "")

        msg_normal = video_read._detect_stage_direction_readout(
            "疯狂水世界启动",
            "众人跳入海面黄色澡盆，用手划水并升至航拍",
            "",
        )
        self.assertIsNone(msg_normal)


if __name__ == "__main__":
    unittest.main()

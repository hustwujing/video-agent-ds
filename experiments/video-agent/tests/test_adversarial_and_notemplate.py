"""Comprehensive regression tests for Exp-8..11:
- No-template creation, routing, web research & uploads
- Flexible single-template & multi-template orchestration
- Host-agnostic core billing gates, working memory & fault tolerance
- Video QC/Whisper scoring, Post-assembly 1080p/>16 subs/overlay merge,
  macOS OS-level edit_script sandbox, and Template Importer security/rollback.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core import (
    catalog,
    edit_script,
    executor,
    loader,
    media_ops,
    orchestrator,
    post_assemble,
    shot_compiler,
    template_importer,
    uploads,
    video_read,
    web_research,
)


def _make_tiny_png(path: Path, salt: bytes = b"") -> Path:
    import struct
    import zlib

    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x33\x66\xcc" * 4 for _ in range(4))
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png + salt)
    return path


def _make_tiny_mp4(path: Path, dur: float = 1.0, w: int = 320, h: int = 180) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=blue:s={w}x{h}:d={dur}:r=24",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur}",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


class TestNoTemplateAndRouting(unittest.TestCase):
    def setUp(self) -> None:
        self.cat = catalog.LocalCatalogProvider()
        self.tmp = Path(tempfile.mkdtemp(prefix="test_adv_notpl_"))
        self.runs: list[str] = []
        self.uploads: list[str] = []

    def tearDown(self) -> None:
        for rid in self.runs:
            shutil.rmtree(orchestrator.run_dir_of(rid), ignore_errors=True)
        for uid in self.uploads:
            try:
                uploads.delete_upload(uid)
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_day0_pure_retrieval_metadata_exposure_and_precision(self) -> None:
        # Pure retrieval recalls matching blueprint and exposes full metadata (sound_mode, negative_boundaries, duration)
        r_melon = self.cat.search("华强买瓜", top_k=5)
        bps_melon = [x for x in r_melon["results"] if x["entity_type"] == "blueprint"]
        self.assertEqual(bps_melon[0]["id"], "bp_huaqiang_maigua")
        self.assertTrue(bps_melon[0].get("total_duration_sec"))

        # Pure retrieval exposes negative_boundaries transparently to LLM instead of Python keyword NLU
        r_ecom = self.cat.search("海水过滤器", entity_types=["blueprint"], top_k=5)
        self.assertEqual(r_ecom["results"][0]["id"], "bp_seawater_filter_rewrite")
        nb_txt = " ".join(r_ecom["results"][0].get("negative_boundaries") or [])
        self.assertTrue(any(k in nb_txt for k in ("净水器", "评测", "推荐", "商品")), f"Missing negative_boundaries exposure: {nb_txt}")

        # Pure retrieval recalls Trouble Maker with sound_mode='纯音乐后期贴回' and exposes its negative_boundaries
        r_tm = self.cat.search("Trouble Maker", entity_types=["blueprint"], top_k=5)
        self.assertEqual(r_tm["results"][0]["id"], "bp_trouble_maker")
        self.assertEqual(r_tm["results"][0].get("sound_mode"), "纯音乐后期贴回")
        self.assertTrue(r_tm["results"][0].get("negative_boundaries"))

        # Single-char CJK boundary: '魈 琴' recalls both cleanly while '空镜' does NOT false-hit '空'
        r_sc = self.cat.search("魈 琴", entity_types=["character"], top_k=6)
        sc_names = {x["title"] for x in r_sc["results"]}
        self.assertIn("魈", sc_names)
        self.assertIn("琴", sc_names)
        r_empty_scene = self.cat.search("雨夜空镜街景", entity_types=["character"], top_k=5)
        self.assertNotIn("空", {x["title"] for x in r_empty_scene["results"]})

        # Unrelated query yields empty blueprint results
        r_unrel = self.cat.search("中世纪欧洲石拱教堂建筑力学纪录片", entity_types=["blueprint"], top_k=5)
        self.assertEqual(r_unrel["results"], [])

    def test_free_create_structured_script_shots_and_ip_safety(self) -> None:
        st = orchestrator.init_run_plan(
            blueprint_id="free_create",
            topic="原神原创剧情短片",
            slot_args={"Slot_Lead_A": "char_genshin_hutao", "Slot_Lead_B": "char_genshin_zhongli"},
            script_shots=[
                {"title": "往生堂开场", "duration_sec": 5.0, "visual_action": "胡桃推开往生堂木门挥手打招呼", "dialogue": "客官今日第二碑半价哦！"},
                {"title": "茶馆品茗", "duration_sec": 6.0, "visual_action": "钟离淡定端起青瓷茶杯轻抿一口", "dialogue": "以普遍理性而论，这茶火候正好。"},
            ],
        )
        self.runs.append(st["run_id"])
        self.assertEqual(st.get("plan_version"), 1)
        self.assertIn(st.get("effective_safety_risk_tier"), ("high_copyright_ip", "high_tactical_ip"))
        self.assertEqual(len(st["video_shots"]), 2)
        self.assertIn("往生堂木门", st["video_shots"][0]["prompt"])
        self.assertIn("第二碑半价", st["video_shots"][0]["prompt"])
        self.assertEqual(len(st.get("subtitles") or []), 2)

    def test_web_research_cleaning_acronyms_and_ssrf(self) -> None:
        self.assertEqual(web_research.normalize_search_query("  神之八秒   原片  "), "神之八秒 原片")
        self.assertEqual(web_research.infer_search_scope("神之八秒", "bilibili"), "bilibili")
        self.assertEqual(web_research.infer_search_scope("任意角色", "character"), "character")
        self.assertEqual(web_research.infer_search_scope("任意内容", "auto"), "web")
        s_apt = web_research._candidate_relevance_score("A.P.T.", "A.P.T.", ["APT"], {"title": "ROSÉ & Bruno Mars APT 舞蹈翻跳", "description": ""}, set())
        s_kda_good = web_research._candidate_relevance_score("K/DA", "K/DA", ["KDA"], {"title": "LOL K/DA POP/STARS 舞台混剪", "description": ""}, set())
        s_kda_bad = web_research._candidate_relevance_score("K/DA", "K/DA", ["KDA"], {"title": "dance today vlog routine", "description": ""}, set())
        self.assertGreater(s_apt, 5.0)
        self.assertGreater(s_kda_good, 5.0)
        self.assertEqual(s_kda_bad, 0.0)
        self.assertEqual(web_research._URL_RE.findall("参考 https://zh.moegirl.org.cn/胡桃(原神) 造型"), ["https://zh.moegirl.org.cn/胡桃(原神)"])
        with self.assertRaises(ValueError):
            web_research.validate_public_http_url("http://100.100.100.200/latest/meta-data/")
        with self.assertRaises(PermissionError):
            uploads.resolve_user_character_spec("file:/etc/hosts")

    def test_missing_character_lookup_returns_empty_and_research_discovers_preview(self) -> None:
        # 1) Pure character lookup for uncataloged external personas returns [] (zero irrelevant pollution)
        r_ch = self.cat.search("星海歌姬琉璃 轨道领航员", entity_types=["character"], top_k=5)
        self.assertEqual(r_ch["results"], [])

        # 2) Mixed query returns only genuinely matched catalog entities (e.g. bp_huaqiang_maigua + char_dafeiyu)
        r_mix = self.cat.search("星海歌姬琉璃 大肥鱼 华强买瓜", top_k=5)
        hit_ids = {x["id"] for x in r_mix["results"]}
        self.assertIn("bp_huaqiang_maigua", hit_ids)
        self.assertIn("char_dafeiyu", hit_ids)

        # 3) discover_reference(scope="character") returns character_needs_confirmation + preview_images with ref_token
        png_bytes = _make_tiny_png(self.tmp / "preview_src.png", salt=b"A" * 600).read_bytes()

        def _fake_resp(_body):
            return {
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {
                                        "canonical_title": "Claude娘",
                                        "aliases": ["克劳德娘", "Claude-chan"],
                                        "original_audio": "",
                                        "summary": "社区常见拟人形象多以暖陶土橙配色与知性学院/文雅长发少女为主，无官方唯一立绘。",
                                        "is_ambiguous": True,
                                        "has_official_design": False,
                                        "appearance_anchors": ["暖陶土橙/米白色主色调", "长发知性眼镜或发饰", "星芒/花瓣风格Logo徽章"],
                                        "disambiguation_options": [
                                            {"title": "暖橙学院风少女版", "distinguishing_feature": "暖橙长发+米白针织衫+星芒胸针"},
                                            {"title": "极简黑白职业御姐版", "distinguishing_feature": "偏分短发+米色风衣+知性眼镜"},
                                        ],
                                        "visual_or_lore_facts": ["社区多版本二次元拟人"],
                                        "bvid_hints": [],
                                        "image_url_hints": ["https://example.com/claude_chan.png"],
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    }
                ]
            }

        def _fake_http(url, hdrs, timeout, max_bytes):
            return 200, {"content-type": "image/png"}, png_bytes, url

        orig_val = web_research.validate_public_http_url
        web_research.validate_public_http_url = lambda u: u
        try:
            disc = web_research.discover_reference(
                query="claude娘 外貌形象设定",
                scope="character",
                responses_invoker=_fake_resp,
                http_fetcher=_fake_http,
            )
        finally:
            web_research.validate_public_http_url = orig_val
        self.assertEqual(disc["status"], "character_needs_confirmation")
        self.assertTrue(disc["requires_user_confirmation"])
        self.assertTrue(disc.get("character_reference_brief", {}).get("appearance_anchors"))
        self.assertEqual(len(disc.get("preview_images") or []), 1)
        self.assertTrue(Path(disc["preview_images"][0]["local_path"]).exists())

    def test_uploads_concurrency_isolation_and_jfif(self) -> None:
        files = [_make_tiny_png(self.tmp / f"c_{i}.jfif", salt=f"s{i}".encode()) for i in range(6)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            recs = list(pool.map(lambda p: uploads.register_upload_file(p, filename=p.name, conversation_id="conv_iso_A"), files))
        self.uploads.extend(r["upload_id"] for r in recs)
        self.assertTrue(all(r["kind"] == "image" for r in recs))
        listed_a = {u["upload_id"] for u in uploads.list_uploads(conversation_id="conv_iso_A")}
        listed_b = {u["upload_id"] for u in uploads.list_uploads(conversation_id="conv_iso_B")}
        for r in recs:
            self.assertIn(r["upload_id"], listed_a)
            self.assertNotIn(r["upload_id"], listed_b)


class TestFlexibleOrchestrationAndGates(unittest.TestCase):
    def setUp(self) -> None:
        self.runs: list[str] = []

    def tearDown(self) -> None:
        for rid in self.runs:
            shutil.rmtree(orchestrator.run_dir_of(rid), ignore_errors=True)

    def test_foreground_overlay_replace_and_partial_script_preserve_subtitles(self) -> None:
        st_g = orchestrator.init_run_plan(
            blueprint_id="bp_gesture_control_dance",
            topic="换控制手测试",
            slot_args={"Slot_Dancer": "char_genshin_hutao"},
        )
        self.runs.append(st_g["run_id"])
        st_g2 = orchestrator.patch_run_stage(
            st_g["run_id"],
            "replace_slot",
            {"slot_id": "Slot_Controller", "mode": "replace_cast", "characters": ["char_genshin_zhongli"]},
        )
        p0 = st_g2["video_shots"][0]["prompt"]
        self.assertIn("钟离", p0)
        self.assertNotIn("禁止删除、遮挡或替换为其他造型", p0)

        st_m = orchestrator.init_run_plan(
            blueprint_id="bp_huaqiang_maigua",
            topic="买二手显卡",
            slot_args={"Slot_Buyer": "char_doubao"},
        )
        self.runs.append(st_m["run_id"])
        # First populate full-film subtitles across 3 shots, then partially edit shot_03 ONLY -> must preserve other shots' subtitles!
        st_m_full = orchestrator.patch_run_stage(
            st_m["run_id"],
            "script",
            {
                "shots": [
                    {"shot_id": "shot_01", "new_dialogue": "老板这摊子卖显卡吗？"},
                    {"shot_id": "shot_02", "new_dialogue": "全是全新未拆封的！"},
                    {"shot_id": "shot_03", "new_dialogue": "你这显卡保真吗？"},
                ]
            },
        )
        n_before = len(st_m_full.get("subtitles") or [])
        self.assertEqual(n_before, 3)
        st_m2 = orchestrator.patch_run_stage(
            st_m["run_id"],
            "script",
            {
                "shots": [
                    {
                        "shot_id": "shot_03",
                        "new_dialogue": "老板，你这显卡金手指都磨亮了，还敢跟我说是女生一手自用？",
                        "duration_sec": 11.0,
                    }
                ]
            },
        )
        self.assertEqual(len(st_m2.get("subtitles") or []), n_before)
        vseq_s3 = next(x for x in st_m2["post_assembly"]["video_sequence"] if x["shot_id"] == "shot_03")
        self.assertEqual(int(vseq_s3["target_duration_ms"]), 11000)

    def test_core_billing_gate_auth_invalidation_and_working_memory(self) -> None:
        st = orchestrator.init_run_plan(
            blueprint_id="bp_trouble_maker",
            variant_id="highlight_3shot",
            topic="授权门禁测试",
            slot_args={"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"},
        )
        self.runs.append(st["run_id"])
        rid = st["run_id"]
        auth = orchestrator.authorize_run_generation(rid, scope="smoke", shot_ids=["shot_01"])
        self.assertEqual(auth["approved_plan_version"], 1)
        st2 = orchestrator.patch_run_stage(rid, "budget", {"resolution": "1080p"})
        self.assertGreater(st2["plan_version"], 1)
        self.assertTrue(st2["generation_auth"].get("stale"))

        wm = orchestrator.build_working_memory(rid)
        self.assertEqual(wm["run_id"], rid)
        self.assertEqual(wm["plan_version"], st2["plan_version"])

        # Confirmed=True with STALE generation_auth must also be blocked!
        with self.assertRaises(PermissionError):
            executor.run_generation(rid, phase="smoke", dry_run=False, confirmed=True, runner=lambda *a, **k: {"ok": True, "data": {}})

        # Re-authorizing must clear stale & align billing_scope_version; meta/repair patches must NOT cause PLAN_VERSION_STALE deadlock!
        auth2 = orchestrator.authorize_run_generation(rid, scope="smoke", shot_ids=["shot_01"])
        self.assertFalse(auth2["stale"])
        self.assertEqual(auth2["approved_plan_version"], st2["plan_version"])
        self.assertEqual(auth2["approved_scope_version"], st2["billing_scope_version"])

        # Pure meta stages (phase, updream_project) must NOT bump plan_version or invalidate auth
        st_phase = orchestrator.patch_run_stage(rid, "phase", {"phase": "SMOKE"})
        self.assertEqual(st_phase["plan_version"], st2["plan_version"])
        self.assertTrue(orchestrator.is_generation_auth_valid(st_phase))

        st_proj = orchestrator.patch_run_stage(rid, "updream_project", {"updream_project_id": "123456"})
        self.assertEqual(st_proj["plan_version"], st2["plan_version"])
        self.assertTrue(orchestrator.is_generation_auth_valid(st_proj))

        # Repair / non-cost-mutating stages (qc_repair, editing_preset) bump plan_version for history,
        # but MUST preserve billing_scope_version & valid authorization so post-smoke repair works seamlessly!
        base_prompt = st_proj["video_shots"][0]["prompt"]
        st_rep = orchestrator.patch_run_stage(
            rid,
            "qc_repair",
            {
                "shot_id": "shot_01",
                "issue": "首镜面部细节略模糊，强化面部细节与动作流畅度",
                "prompt": f"{base_prompt} 主体面部五官清晰锐利，动作连贯流畅。",
            },
        )
        self.assertGreater(st_rep["plan_version"], st2["plan_version"])
        self.assertEqual(st_rep["billing_scope_version"], st2["billing_scope_version"])
        self.assertFalse(st_rep["generation_auth"]["stale"])
        self.assertTrue(orchestrator.is_generation_auth_valid(st_rep))
        wm_valid = orchestrator.build_working_memory(rid)
        self.assertTrue(wm_valid["authorization"]["valid"])

        # Executor must NOT raise PLAN_VERSION_STALE after meta/repair patches (phase="design" with 0 pending designs returns immediately)
        with mock.patch.object(media_ops, "upload_asset_cached", return_value={
            "url": "https://example.invalid/test.png", "asset_id": "test-asset", "cache_hit": False,
        }):
            res_design = executor.run_generation(
                rid,
                phase="design",
                dry_run=False,
                confirmed=True,
                project_id="123456",
                auto_create_project=False,
                runner=lambda *a, **k: {"ok": True, "data": {}},
            )
        self.assertTrue(res_design.get("ok"))

        # Xiaobai moves the Demo's script gate into the server-side approval path.
        tools_src=(EXP_ROOT.parents[1]/'dsh-worker'/'tools.py').read_text(encoding='utf-8')
        self.assertIn('require_filled_script',tools_src)

    def test_error_classification_504px_and_cn_policy(self) -> None:
        pol = loader.load_adapter_policy()
        self.assertEqual(
            executor._classify_error({"code": "INVALID_INPUT", "message": "输入高度 504px 不支持"}, pol),
            "switch_fallback",
        )
        self.assertEqual(
            executor._classify_error({"code": "UPSTREAM_ERROR", "message": "触发版权限制拦截"}, pol),
            "switch_fallback",
        )


class TestQcPostSandboxAndImporter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="test_adv_qc_"))
        self.runs: list[str] = []

    def tearDown(self) -> None:
        for rid in self.runs:
            shutil.rmtree(orchestrator.run_dir_of(rid), ignore_errors=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_whisper_dialogue_scoring_edge_cases(self) -> None:
        s_gib = video_read.score_dialogue_match("准", "准备好了吗大家都来看看今天天气真不错呀哈哈哈哈")
        self.assertLess(s_gib["match_ratio"], 0.25)
        s_ml = video_read.score_dialogue_match("胡桃：这波不烧心！\n钟离：识相点！", "这波不烧心识相点")
        self.assertEqual(s_ml["match_ratio"], 1.0)
        s_homo = video_read.score_dialogue_match("那维莱特识相点交出过滤器", "那威莱特识笑点交出费滤器")
        self.assertTrue(s_homo["matches"])
        self.assertGreaterEqual(s_homo["match_ratio"], 0.80)
        s_true_homo = video_read.score_dialogue_match("那维莱特识相点交出海水过滤器", "那威来特时向点交出海睡过律器")
        self.assertTrue(s_true_homo["matches"])
        self.assertGreaterEqual(s_true_homo["match_ratio"], 0.88)
        s_rev = video_read.score_dialogue_match("老板你这瓜保熟吗", "吗熟保瓜这你板老")
        self.assertFalse(s_rev["matches"])
        self.assertLess(s_rev["match_ratio"], 0.35)

    def test_post_assemble_1080p_ass_escape_and_over16_subs(self) -> None:
        shared = loader.load_shared_assets()
        dy = shared["editing_presets"]["edit_douyin_hook_frame"]
        self.assertEqual(dy["audio_mix"]["mix_rule"], "inherit_template")
        self.assertEqual(dy["audio_mix"]["loudnorm_lufs"], -14.0)

        st = orchestrator.init_run_plan(
            blueprint_id="free_create",
            topic="1080p长字幕测试",
            slot_args={"Slot_Lead_A": "char_doubao"},
            resolution="1080p",
            script_shots=[{"title": "镜头1", "duration_sec": 2.0, "visual_action": "测试画面"}],
        )
        self.runs.append(st["run_id"])
        clip = _make_tiny_mp4(self.tmp / "clip1.mp4", dur=2.0)
        st_live = orchestrator.load_run_state(st["run_id"])
        st_live["video_shots"][0]["generated_local_path"] = str(clip)
        st_live["video_shots"][0]["status"] = "completed"
        orchestrator.save_run_state(st_live)

        subs_20 = [
            {"start_ms": i * 90, "end_ms": i * 90 + 80, "text": f"台词{{{i+1}}}"}
            for i in range(20)
        ]
        rep = post_assemble.post_assemble(
            st["run_id"],
            editing_preset_id="edit_comic_drama_landscape",
            subtitles_override=subs_20,
            profile_resolution="1080p",
        )
        self.assertEqual((rep["width"], rep["height"]), (1920, 1080))
        ass_txt = Path(rep["ass_file"]).read_text(encoding="utf-8")
        self.assertIn(r"\{20\}", ass_txt)
        # Linux production uses libass; hosts without libass use the batched PNG
        # fallback. Both paths must retain all 20 ASS events without truncation.
        self.assertTrue({"libass", "png_subtitles(20)"} & set(rep["burned_overlays"]))
        self.assertEqual(sum(1 for line in ass_txt.splitlines() if line.startswith("Dialogue:")), 20)

    def test_edit_script_os_sandbox_and_reuse_clean_archive(self) -> None:
        st = orchestrator.init_run_plan(
            blueprint_id="bp_trouble_maker",
            variant_id="full_10shot",
            topic="沙箱和reuse_clean测试",
            slot_args={"Slot_Lead_A": "char_naiwa", "Slot_Lead_B": "char_doubao"},
        )
        self.runs.append(st["run_id"])
        rid = st["run_id"]
        # 1) Verify OS sandbox blocks ~/.updream and updream binary
        probe_res = edit_script.run_edit_script(
            run_id=rid,
            code=(
                "import os, pwd, shutil, json\n"
                "home = pwd.getpwuid(os.getuid()).pw_dir\n"
                "print('RES:' + json.dumps({'cli_exists': os.path.exists(os.path.join(home, '.updream', 'cli.json')), 'bin': shutil.which('updream')}))\n"
            ),
            title="sandbox_check",
            output_target="artifact",
            timeout_sec=15,
        )
        out_all = (probe_res.get("stdout_tail") or "") + (probe_res.get("stderr_tail") or "")
        self.assertIn('"cli_exists": false', out_all)
        self.assertIn('"bin": null', out_all)

        # 2) Verify shot_take on reuse_clean shot archives v1 original source & initializes adapter_routes
        reuse_shot = next(s for s in st["video_shots"] if s["shot_state"] == "reuse_clean")
        res_tk = edit_script.run_edit_script(
            run_id=rid,
            code=(
                "import edit_kit\n"
                "out = edit_kit.output_path()\n"
                "edit_kit.run_ffmpeg(['-f', 'lavfi', '-i', 'color=c=red:s=320x180:d=1', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(out)])\n"
            ),
            title="重剪观众镜头",
            output_target="shot_take",
            target_shot_id=reuse_shot["shot_id"],
            timeout_sec=30,
        )
        self.assertTrue(res_tk["ok"])
        st_after = orchestrator.load_run_state(rid)
        sh_after = next(s for s in st_after["video_shots"] if s["shot_id"] == reuse_shot["shot_id"])
        self.assertEqual(len(sh_after["takes"]), 2)
        self.assertTrue(sh_after["takes"][0].get("is_original_source"))
        self.assertTrue(bool((sh_after.get("adapter_routes") or {}).get("primary")))

    def test_template_importer_cn_paths_and_traversal_block(self) -> None:
        bp_dir = self.tmp / "cn_bp"
        bp_dir.mkdir(parents=True, exist_ok=True)
        (bp_dir / "manifest.json").write_text(
            json.dumps({"cover": "assets/角色/胡桃三视图.png"}, ensure_ascii=False),
            encoding="utf-8",
        )
        refs = template_importer._collect_referenced_asset_paths(bp_dir)
        self.assertIn("assets/角色/胡桃三视图.png", refs)

        src_assets = self.tmp / "bundle_assets"
        dst_assets = self.tmp / "dest_assets"
        src_assets.mkdir(parents=True, exist_ok=True)
        dst_assets.mkdir(parents=True, exist_ok=True)
        with self.assertRaises(ValueError):
            template_importer._copy_referenced_assets(src_assets, dst_assets, {"assets/../../etc/passwd"})


if __name__ == "__main__":
    unittest.main()

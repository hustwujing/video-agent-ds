"""Offline unit tests for two-stage context-isolated external reference discovery & target video analysis."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core.orchestrator import init_run_plan, run_dir_of  # noqa: E402
from core.uploads import delete_upload, register_upload_file  # noqa: E402
from core.web_research import (  # noqa: E402
    RESEARCH_CACHE_DIR,
    RESEARCH_DIR,
    _sanitize_text,
    analyze_confirmed_reference,
    discover_reference,
    infer_search_scope,
    normalize_bilibili_url,
    normalize_search_query,
    validate_public_http_url,
)


def _make_tiny_mp4(path: Path, dur_sec: float = 3.0) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"color=c=0x224466:s=320x180:d={dur_sec}",
            "-f", "lavfi", "-i", f"anullsrc=r=44100:cl=mono:d={dur_sec}",
            "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
            str(path),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return path


def _make_tiny_jpg(path: Path) -> Path:
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=0x5588aa:s=320x180:d=0.1",
            "-frames:v", "1", str(path),
        ],
        check=True,
        capture_output=True,
        timeout=20,
    )
    return path


class TestWebResearchAndUrlParse(unittest.TestCase):
    def setUp(self) -> None:
        # Tests bind owned real packages; deleted repository demos are not runtime fixtures.
        from core import loader
        data_root = EXP_ROOT.parents[1] / '.data/tmp'; data_root.mkdir(parents=True, exist_ok=True)
        folder = self.enterContext(tempfile.TemporaryDirectory(dir=data_root, prefix='research-catalog-'))
        templates = Path(folder) / 'templates'; templates.mkdir()
        shutil.copytree(EXP_ROOT.parents[1] / 'templates/shared_assets', templates / 'shared_assets')
        shutil.copytree(EXP_ROOT.parents[1] / 'templates/platform', templates / 'platform')
        character = templates / 'characters/char_doubao'; character.mkdir(parents=True)
        _make_tiny_jpg(character / 'art.jpg')
        self.preview_bytes = (character / 'art.jpg').read_bytes()
        (character / 'manifest.json').write_text(json.dumps({
            'schema_version':'template.character/v2', 'pack_id':'char_doubao', 'canonical_name':'豆包',
            'entry_type':'单角色', 'visual_domain':'二维动漫', 'asset_readiness':'ready',
            'visual_anchors':{'appearance_features':'测试蓝衣角色','absolute_proportions':'正常比例'},
            'views':[{'role_tag':'正面','path':'art.jpg'}]}))
        blueprint = templates / 'blueprints/bp_feifan_zhi_ai'; blueprint.mkdir(parents=True)
        (blueprint / 'manifest.json').write_text(json.dumps({
            'schema_version':'template.blueprint/v3', 'blueprint_id':'bp_feifan_zhi_ai', 'title':'非凡之爱',
            'aliases':['非凡之爱','No Ordinary Love'], 'template_category':'剧情', 'source_video_mode':'无原片',
            'sound_mode':'纯音乐', 'base_visual_style':'二维动漫', 'default_aspect_ratio':'16:9',
            'slots':[], 'variants':{}, 'files':{}, 'asset_readiness':'ready'}))
        self.enterContext(patch.multiple(loader, TEMPLATES_ROOT=templates, EXACT_MATERIAL_VIEW=True))
        loader._character_directory_index.cache_clear()
        self.addCleanup(loader._character_directory_index.cache_clear)
        self._cleanup_refs: list[str] = []
        self._cleanup_runs: list[str] = []
        self._cleanup_uploads: list[str] = []
        self._cleanup_bvs: list[str] = []

    def tearDown(self) -> None:
        for rid in self._cleanup_refs:
            for suf in (".json", ".analysis.json"):
                p = RESEARCH_DIR / f"{rid}{suf}"
                if p.exists():
                    p.unlink(missing_ok=True)
            sf = run_dir_of("_scratch") / "style_frames" / f"ref_{rid}.png"
            if sf.exists():
                sf.unlink(missing_ok=True)
        for bv in self._cleanup_bvs:
            cdir = RESEARCH_CACHE_DIR / bv
            if cdir.exists():
                shutil.rmtree(cdir, ignore_errors=True)
        for run_id in self._cleanup_runs:
            rdir = run_dir_of(run_id)
            if rdir.exists():
                shutil.rmtree(rdir, ignore_errors=True)
        for uid in self._cleanup_uploads:
            delete_upload(uid)

    def test_query_normalization_scope_and_sanitization(self) -> None:
        self.assertEqual(normalize_search_query("  两个小孩飞踢   原片  "), "两个小孩飞踢 原片")
        self.assertEqual(normalize_search_query("神之八秒 卡莎"), "神之八秒 卡莎")

        self.assertEqual(infer_search_scope("任意内容", "bilibili"), "bilibili")
        self.assertEqual(infer_search_scope("任意内容", "moegirl"), "moegirl")
        self.assertEqual(infer_search_scope("任意内容", "character"), "character")
        self.assertEqual(infer_search_scope("任意内容", "auto"), "web")
        self.assertEqual(infer_search_scope("任意内容", "web"), "web")

        self.assertEqual(
            normalize_bilibili_url("https://www.bilibili.com/tr/video/BV1sZJR6DEfC/?spm=123#1"),
            "https://www.bilibili.com/video/BV1sZJR6DEfC/",
        )
        cleaned = _sanitize_text("### 🎬 使用AI换脸技术套用绿幕抠像模板和GIF生成器参加AI渲染大赛")
        self.assertNotIn("AI换脸", cleaned)
        self.assertNotIn("绿幕", cleaned)
        self.assertNotIn("GIF生成器", cleaned)
        self.assertNotIn("🎬", cleaned)

    def test_ssrf_guard_blocks_private_and_non_http(self) -> None:
        for bad in (
            "http://127.0.0.1:3456/api/uploads",
            "http://localhost/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/internal",
            "file:///etc/passwd",
            "ftp://example.com/a.mp4",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject unsafe URL: {bad}"):
                validate_public_http_url(bad)

    def test_stage1_scoped_bilibili_search_filters_noise_and_enriches_bv(self) -> None:
        captured_payload: dict[str, Any] = {}
        self._cleanup_refs.append("ref_bv_BV1sZJR6DEfC")

        def mock_responses(body: dict[str, Any]) -> dict[str, Any]:
            captured_payload.update(body)
            return {
                "output": [
                    {
                        "type": "web_search_call",
                        "action": {
                            "type": "search",
                            "queries": ["site:bilibili.com 神之八秒 卡莎 二创"],
                            "sources": [
                                {
                                    "url": "https://www.bilibili.com/tr/video/BV1sZJR6DEfC/?spm=1#1",
                                    "title": "K/DA 卡莎神之八秒 CUT",
                                    "site_name": "B站",
                                    "snippet": "卡莎 8 秒舞蹈高光",
                                },
                                {
                                    "url": "https://vswp.app/es/trend/fake-face-swap#1",
                                    "title": "AI换脸模板",
                                    "site_name": "vswp",
                                    "snippet": "face swap",
                                },
                            ],
                        },
                    },
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {
                                        "canonical_title": "K/DA 卡莎神之八秒",
                                        "aliases": ["神之八秒", "FIRESTARTER 卡莎"],
                                        "original_audio": "K/DA - FIRESTARTER",
                                        "summary": "源自K/DA歌曲FIRESTARTER的8秒Voguing舞蹈高光片段，常用于AI换脸技术二创。",
                                        "is_ambiguous": False,
                                        "disambiguation_options": [],
                                        "visual_or_lore_facts": ["约8秒强节拍Voguing舞段"],
                                        "bvid_hints": ["BV1sZJR6DEfC"],
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    },
                ]
            }

        def mock_http(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            if "view/detail?bvid=BV1sZJR6DEfC" in url:
                payload = {
                    "code": 0,
                    "data": {
                        "View": {
                            "bvid": "BV1sZJR6DEfC",
                            "cid": 123456,
                            "title": "【英雄联盟】K/DA《FIRESTARTER》卡莎神之八秒 CUT",
                            "duration": 13,
                            "owner": {"name": "测试UP主"},
                            "tname": "舞蹈",
                            "desc": "原曲 K/DA FIRESTARTER",
                            "pic": "//i1.hdslb.com/bfs/archive/test.jpg",
                            "stat": {"view": 880000, "like": 52000},
                            "pages": [{"cid": 123456, "part": "P1"}],
                        },
                        "Tags": [{"tag_name": "神之八秒"}, {"tag_name": "KDA"}, {"tag_name": "卡莎"}],
                    },
                }
                return 200, {"content-type": "application/json"}, json.dumps(payload).encode("utf-8"), url
            raise AssertionError(f"Unexpected HTTP call in Stage 1: {url}")

        res = discover_reference(
            query="KDA神之八秒 原片",
            scope="bilibili",
            responses_invoker=mock_responses,
            http_fetcher=mock_http,
        )

        # Verify gateway protocol constraints
        self.assertEqual(captured_payload["model"], "deepseek-v4.1-flash")
        self.assertEqual(captured_payload["tools"], [{"type": "deepseek_web_search"}])
        self.assertNotIn("text", captured_payload)  # Must never combine text.format with deepseek_web_search
        self.assertIn("site:bilibili.com", captured_payload["instructions"])
        self.assertEqual(res["clean_query"], "KDA神之八秒 原片")

        # Verify output hygiene, BV enrichment & confirmation gate
        self.assertEqual(res["status"], "candidates_need_confirmation")
        self.assertTrue(res["requires_user_confirmation"])
        self.assertNotIn("AI换脸", res["summary"])
        self.assertEqual(len(res["video_candidates"]), 1)
        cand = res["video_candidates"][0]
        self.assertEqual(cand["ref_id"], "ref_bv_BV1sZJR6DEfC")
        self.assertEqual(cand["duration_sec"], 13)
        self.assertEqual(cand["url"], "https://www.bilibili.com/video/BV1sZJR6DEfC/")
        # Low quality domain must be scrubbed from citations
        self.assertTrue(all("vswp.app" not in s["url"] for s in res["sources"]))
        # Compact card budget check (protects weak director context)
        self.assertLess(len(json.dumps(res, ensure_ascii=False)), 2200)

    def test_stage1_relinks_vague_query_back_to_local_blueprint(self) -> None:
        def mock_responses(body: dict[str, Any]) -> dict[str, Any]:
            return {
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {
                                        "canonical_title": "非凡之爱",
                                        "aliases": ["No Ordinary Love"],
                                        "original_audio": "Sade - No Ordinary Love",
                                        "summary": "伦敦雨天绅士与红裙女士的复古2D求爱动画短片。",
                                        "is_ambiguous": False,
                                        "bvid_hints": [],
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    }
                ]
            }

        res = discover_reference(
            query="最近很火的什么之爱动画换角",
            responses_invoker=mock_responses,
            http_fetcher=lambda *a: (_ for _ in ()).throw(AssertionError("No HTTP expected")),
        )
        self.assertEqual(res["status"], "matched_local_blueprint")
        self.assertIsNotNone(res["matched_local_blueprint"])
        self.assertEqual(res["matched_local_blueprint"]["blueprint_id"], "bp_feifan_zhi_ai")
        self.assertFalse(res["requires_user_confirmation"])

    def test_stage1_url_routing_bilibili_douyin_xhs_and_direct_media(self) -> None:
        self._cleanup_refs.append("ref_bv_BV1TDJX6mEoX")
        # 1. Xiaohongshu graceful degradation (zero network calls)
        xhs = discover_reference(
            url="https://www.xiaohongshu.com/explore/6ae9d2790000000003014bd5",
            http_fetcher=lambda *a: (_ for _ in ()).throw(AssertionError("XHS should not fetch")),
            responses_invoker=lambda *a: (_ for _ in ()).throw(AssertionError("XHS should not call search")),
        )
        self.assertEqual(xhs["status"], "unsupported_platform")
        self.assertEqual(xhs["platform"], "xiaohongshu")

        # 2. Bilibili short URL (b23.tv) resolves redirect & fetches metadata ONLY (no videoshot/playurl!)
        def mock_bili_http(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            if "b23.tv" in url:
                return 200, {}, b"", "https://www.bilibili.com/video/BV1TDJX6mEoX/"
            if "view/detail?bvid=BV1TDJX6mEoX" in url:
                payload = {
                    "code": 0,
                    "data": {
                        "View": {
                            "bvid": "BV1TDJX6mEoX",
                            "cid": 999,
                            "title": "全员断不了情根",
                            "duration": 96,
                            "owner": {"name": "鬼畜UP"},
                            "tname": "鬼畜",
                            "desc": "BGM：彪哥断不了情根",
                            "pic": "https://i1.hdslb.com/test.jpg",
                            "stat": {"view": 500000, "like": 30000},
                            "pages": [{"cid": 999}],
                        },
                        "Tags": [{"tag_name": "玉芬啊玉芬"}, {"tag_name": "断不了情根"}],
                    },
                }
                return 200, {"content-type": "application/json"}, json.dumps(payload).encode("utf-8"), url
            if url == 'https://i1.hdslb.com/test.jpg':
                return 200, {'content-type':'image/jpeg'}, self.preview_bytes, url
            raise AssertionError(f"Stage 1 must NOT fetch media stream/videoshot: {url}")

        bili = discover_reference(url="https://b23.tv/abc123", http_fetcher=mock_bili_http)
        self.assertEqual(bili["status"], "candidates_need_confirmation")
        self.assertTrue(bili["requires_user_confirmation"])
        self.assertEqual(bili["video_candidates"][0]["ref_id"], "ref_bv_BV1TDJX6mEoX")

        # 3. Douyin URL metadata parse + automatic local blueprint relink
        def mock_dy_responses(body: dict[str, Any]) -> dict[str, Any]:
            return {
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {
                                        "title": "第4集 | 豆奶：非凡之爱",
                                        "tags": ["非凡之爱", "只对你有感觉"],
                                        "music_hint": "No Ordinary Love",
                                        "summary": "豆奶版本的非凡之爱二创视频。",
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    }
                ]
            }

        dy = discover_reference(
            url="https://www.douyin.com/video/7706142450502389046",
            http_fetcher=lambda *a: (503, {}, b"", a[0]),
            responses_invoker=mock_dy_responses,
        )
        self._cleanup_refs.append(dy["video_candidates"][0]["ref_id"])
        self.assertEqual(dy["status"], "matched_local_blueprint")
        self.assertEqual(dy["matched_local_blueprint"]["blueprint_id"], "bp_feifan_zhi_ai")
        self.assertFalse(dy["video_candidates"][0]["can_analyze_video"])

        # 4. Direct media URL download -> registers in uploads store
        with tempfile.TemporaryDirectory() as td:
            jpg = _make_tiny_jpg(Path(td) / "ref.jpg")
            jpg_bytes = jpg.read_bytes()

            def mock_img_http(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
                return 200, {"content-type": "image/jpeg"}, jpg_bytes, url

            media_res = discover_reference(
                url="https://example.com/assets/hero_ref.jpg",
                http_fetcher=mock_img_http,
            )
            self.assertEqual(media_res["status"], "media_uploaded")
            self.assertEqual(media_res["kind"], "image")
            self._cleanup_uploads.append(media_res["upload_id"])

    def test_stage2_hard_gate_and_free_create_shot_spec_compilation(self) -> None:
        self._cleanup_refs.append("ref_bv_BV1TEST00001")
        self._cleanup_bvs.append("BV1TEST00001")

        # Seed Stage 1 candidate record via discover_reference
        def mock_stage1_http(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            payload = {
                "code": 0,
                "data": {
                    "View": {
                        "bvid": "BV1TEST00001",
                        "cid": 555666,
                        "title": "测试卡点热舞参考",
                        "duration": 10,
                        "owner": {"name": "测试者"},
                        "tname": "舞蹈",
                        "desc": "测试原片",
                        "pic": "https://i1.hdslb.com/test.jpg",
                        "stat": {"view": 1000, "like": 100},
                        "pages": [{"cid": 555666}],
                    },
                    "Tags": [{"tag_name": "测试热舞"}],
                },
            }
            return 200, {"content-type": "application/json"}, json.dumps(payload).encode("utf-8"), url

        disc = discover_reference(
            url="https://www.bilibili.com/video/BV1TEST00001/",
            http_fetcher=mock_stage1_http,
        )
        ref_id = disc["video_candidates"][0]["ref_id"]

        # HARD GATE: must refuse when user_confirmed=False
        with self.assertRaises(PermissionError) as ctx:
            analyze_confirmed_reference(ref_id=ref_id, user_confirmed=False)
        self.assertIn("CONFIRMATION_REQUIRED", str(ctx.exception))

        # Confirmed Stage 2: mock videoshot + preview MP4 + VLM structured decomposition
        with tempfile.TemporaryDirectory() as td:
            mp4_bytes = _make_tiny_mp4(Path(td) / "prev.mp4", dur_sec=3.0).read_bytes()
            jpg_bytes = _make_tiny_jpg(Path(td) / "sprite.jpg").read_bytes()

            def mock_stage2_http(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
                if "x/player/videoshot" in url:
                    return 200, {}, json.dumps({"code": 0, "data": {"image": ["//bimp.hdslb.com/s.jpg"], "img_x_len": 10, "img_y_len": 10, "index": [0, 3]}}).encode(), url
                if "bimp.hdslb.com" in url:
                    return 200, {"content-type": "image/jpeg"}, jpg_bytes, url
                if "x/player/playurl" in url:
                    return 200, {}, json.dumps({"code": 0, "data": {"durl": [{"url": "https://upos.bilivideo.com/prev.mp4", "size": len(mp4_bytes)}]}}).encode(), url
                if "upos.bilivideo.com" in url:
                    return 200, {"content-type": "video/mp4"}, mp4_bytes, url
                raise AssertionError(f"Unexpected Stage 2 HTTP: {url}")

            def mock_vlm(video_path: Path | None, sprite_path: Path | None, prompt: str, meta: dict[str, Any]):
                self.assertIsNotNone(video_path)
                self.assertIsNotNone(sprite_path)
                return (
                    {
                        "visual_style_summary": "霓虹赛博舞台高对比光影",
                        "recommended_style_id": "style_cyberpunk_neon",
                        "recommended_editing_preset_id": "edit_mv_beat_sync",
                        "aspect_ratio": "16:9",
                        "audio_profile": "music_beat_sync",
                        "motion_dependency": "high_exact_choreography",
                        "detected_cast_slots": [
                            {"slot_id": "Slot_Lead_A", "role_name": "领舞主角", "original_anchor": "中央穿黑夹克的舞者"}
                        ],
                        "scene_env": "暗蓝霓虹光柱舞台",
                        "scene_leak_guards": ["原片霓虹灯牌", "舞台左侧音箱", "原片伴舞"],
                        "recommended_scene_design_prompt": "暗蓝与洋红霓虹光柱空舞台，无人物无文字",
                        "shots": [
                            {
                                "shot_id": "shot_01",
                                "title": "重拍亮相定格",
                                "start_sec": 0.0,
                                "end_sec": 4.0,
                                "duration_sec": 4.0,
                                "camera_movement": "中景快速推近",
                                "motion_primitive": "主角正对镜头抬手甩头亮相，随后干脆定格",
                                "default_scene_detail": "暗蓝霓虹舞台逆光",
                                "dialogue_suggestion": "",
                                "qc_must_keep": ["抬手亮相节奏", "主角外观锁定"],
                            },
                            {
                                "shot_id": "shot_02",
                                "title": "副歌侧步卡点",
                                "start_sec": 4.0,
                                "end_sec": 8.0,
                                "duration_sec": 4.0,
                                "camera_movement": "平稳横移跟拍",
                                "motion_primitive": "主角向右侧滑步转身并双手打开卡点",
                                "default_scene_detail": "暗蓝霓虹舞台全景",
                                "dialogue_suggestion": "",
                                "qc_must_keep": ["侧滑步动作清晰", "无多余路人"],
                            },
                        ],
                    },
                    "mock/vlm:video",
                )

            analyzed = analyze_confirmed_reference(
                ref_id=ref_id,
                user_confirmed=True,
                creative_goal="把舞者换成豆包来跳",
                max_shots=4,
                http_fetcher=mock_stage2_http,
                vlm_analyzer=mock_vlm,
                asr_runner=lambda _p: {"ok": False, "text": ""},
            )

            self.assertEqual(analyzed["status"], "analyzed_ready")
            self.assertEqual(analyzed["media_ownership"], "external_reference_only")
            self.assertEqual(analyzed["motion_dependency"], "high_exact_choreography")
            self.assertEqual(len(analyzed["shots_preview"]), 2)
            # Must honestly warn about high choreography without local clip
            self.assertTrue(any("1:1" in m for m in analyzed["missing_hard_assets"]))
            self.assertIsNotNone(analyzed["style_frame_ref"])

            # Now feed research_ref_id into free_create plan_init -> MUST compile structured shot_spec & qc_rubric!
            plan = init_run_plan(
                blueprint_id="free_create",
                research_ref_id=analyzed["research_ref_id"],
                slot_args={"Slot_Lead_A": "char_doubao"},
            )
            self._cleanup_runs.append(plan["run_id"])
            self.assertEqual(plan["blueprint_id"], "free_create")
            self.assertEqual(plan["source_video_mode"], "外部参考结构化重拍")
            self.assertEqual(len(plan["video_shots"]), 2)
            self.assertEqual(plan["editing_preset_id"], "edit_mv_beat_sync")
            self.assertTrue(len(plan["style_frames"]) >= 1)
            for sh in plan["video_shots"]:
                # External Bilibili preview stream must NEVER leak into generation source_clip_local!
                self.assertIsNone(sh["source_clip_local"])
                self.assertIsInstance(sh.get("shot_spec"), dict)
                self.assertIsInstance(sh.get("qc_rubric"), dict)
                self.assertIn("[参考图1]", sh["prompt"])
                self.assertIn("【动作与运镜】", sh["prompt"])
                self.assertIn("严禁残留", sh["prompt"])

    def test_stage2_user_uploaded_video_binds_source_clip_in_free_create(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mp4 = _make_tiny_mp4(Path(td) / "user_clip.mp4", dur_sec=4.0)
            up = register_upload_file(mp4, filename="my_dance.mp4", role_tag="参考视频")
            self._cleanup_uploads.append(up["upload_id"])
            self._cleanup_refs.append(f"ref_upl_{up['upload_id']}")

            def mock_vlm(_vp, _sp, _prompt, _meta):
                return (
                    {
                        "visual_style_summary": "清爽日光室内实拍",
                        "recommended_style_id": "style_cinematic_film",
                        "recommended_editing_preset_id": "edit_clean_cut",
                        "aspect_ratio": "16:9",
                        "audio_profile": "music_beat_sync",
                        "motion_dependency": "high_exact_choreography",
                        "detected_cast_slots": [{"slot_id": "Slot_Lead_A", "role_name": "舞者", "original_anchor": "画面中央舞者"}],
                        "scene_env": "木地板练舞室",
                        "scene_leak_guards": ["练舞室镜子反光"],
                        "shots": [
                            {
                                "shot_id": "shot_01",
                                "title": "原地转身摆臂",
                                "start_sec": 0.0,
                                "end_sec": 4.0,
                                "duration_sec": 4.0,
                                "camera_movement": "固定全身机位",
                                "motion_primitive": "主角原地转身并双臂交替摆动",
                                "default_scene_detail": "木地板练舞室",
                                "qc_must_keep": ["转身流畅", "主角不畸变"],
                            }
                        ],
                    },
                    "mock/vlm:video",
                )

            analyzed = analyze_confirmed_reference(
                ref_id=f"upload:{up['upload_id']}",
                user_confirmed=True,
                vlm_analyzer=mock_vlm,
                asr_runner=lambda _p: {"ok": False, "text": ""},
            )
            self.assertEqual(analyzed["media_ownership"], "user_uploaded")
            self.assertEqual(analyzed["missing_hard_assets"], [])

            plan = init_run_plan(
                blueprint_id="free_create",
                research_ref_id=analyzed["research_ref_id"],
                slot_args={"Slot_Lead_A": "char_doubao"},
            )
            self._cleanup_runs.append(plan["run_id"])
            sh0 = plan["video_shots"][0]
            self.assertEqual(sh0["source_clip_local"], up["local_path"])
            self.assertEqual(sh0["generation_mode"], "原片视觉换角")
            self.assertIn("[参考视频1]", sh0["prompt"])
            self.assertIn("[参考图1]", sh0["prompt"])

    def test_cli_reference_analyze_blocks_without_user_confirmed_flag(self) -> None:
        cli_py = EXP_ROOT / "core" / "cli.py"
        r = subprocess.run(
            [sys.executable, str(cli_py), "reference-analyze", "--ref-id", "ref_bv_BV1TEST00001"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertNotEqual(r.returncode, 0)
        parsed = json.loads(r.stdout)
        self.assertFalse(parsed["ok"])
        self.assertIn("CONFIRMATION_REQUIRED", parsed["error"]["message"])

    def test_normalize_search_query_never_corrupts_titles_or_props(self) -> None:
        # Pure query normalization preserves caller-supplied titles/props verbatim without regex mutilation
        for q in (
            "让子弹飞名场面",
            "请回答1988经典名场面",
            "叫人起来别上网",
            "华强买瓜 AI算力卡",
            "两个小孩飞踢 原片",
            "神之八秒 KDA卡莎",
            "巴西顺拐舞",
            "大东北是我的家乡",
        ):
            self.assertEqual(normalize_search_query(f"  {q}  "), q)

    def test_ssrf_guard_blocks_octal_hex_int_and_ipv6_mapped(self) -> None:
        for bad in (
            "http://0177.0.0.1/",
            "http://0177.0000.0000.0001/secret",
            "http://0x7f.0.0.1/admin",
            "http://2130706433/admin",
            "http://0x7f000001/admin",
            "http://[::1]:3456/",
            "http://[::ffff:127.0.0.1]/",
        ):
            with self.assertRaises(ValueError, msg=f"Should reject obfuscated SSRF URL: {bad}"):
                validate_public_http_url(bad)

    def test_direct_media_rejects_html_and_corrupt_files_without_dangling_uploads(self) -> None:
        from core.uploads import list_uploads

        before_ids = {u["upload_id"] for u in list_uploads()}

        # Case A: HTTP 200 HTML error page disguised as .mp4
        def mock_html_mp4(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            return 200, {"content-type": "text/html; charset=utf-8"}, b"<!DOCTYPE html><html><body>404</body></html>", url

        res_html = discover_reference(url="https://example.com/fake_video.mp4", http_fetcher=mock_html_mp4)
        self.assertEqual(res_html["status"], "invalid_media")
        self.assertNotIn("upload_id", res_html)

        # Case B: Octet-stream garbage disguised as .mp4 (ffprobe cannot decode -> auto deleted)
        def mock_garbage_mp4(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            return 200, {"content-type": "video/mp4"}, b"NOT_A_REAL_MP4_STREAM_PAYLOAD_0000" * 16, url

        res_bad = discover_reference(url="https://example.com/corrupt.mp4", http_fetcher=mock_garbage_mp4)
        self.assertEqual(res_bad["status"], "invalid_media")
        self.assertNotIn("upload_id", res_bad)

        after_ids = {u["upload_id"] for u in list_uploads()}
        self.assertEqual(before_ids, after_ids, "Invalid media URL must not leave dangling upload entries")

    def test_bilibili_multipart_p_and_not_found_graceful(self) -> None:
        self._cleanup_refs.append("ref_bv_BV1MULTI0001_p2")

        def mock_bili(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            if "bvid=BV1MULTI0001" in url:
                payload = {
                    "code": 0,
                    "data": {
                        "View": {
                            "bvid": "BV1MULTI0001",
                            "cid": 111,
                            "title": "经典舞蹈合集",
                            "duration": 180,
                            "owner": {"name": "合集UP"},
                            "tname": "舞蹈",
                            "desc": "多P合集",
                            "pic": "https://i1.hdslb.com/p.jpg",
                            "stat": {"view": 20000, "like": 1000},
                            "pages": [
                                {"cid": 111, "duration": 60, "part": "第一首"},
                                {"cid": 222, "duration": 14, "part": "第二首神之八秒"},
                            ],
                        },
                        "Tags": [{"tag_name": "舞蹈合集"}],
                    },
                }
                return 200, {"content-type": "application/json"}, json.dumps(payload).encode("utf-8"), url
            if "bvid=BV1000000000" in url:
                return 200, {"content-type": "application/json"}, json.dumps({"code": -400, "message": "请求错误"}).encode("utf-8"), url
            if url == 'https://i1.hdslb.com/p.jpg':
                return 200, {'content-type':'image/jpeg'}, self.preview_bytes, url
            raise AssertionError(f"Unexpected URL: {url}")

        res_p2 = discover_reference(url="https://www.bilibili.com/video/BV1MULTI0001/?p=2", http_fetcher=mock_bili)
        self.assertEqual(res_p2["status"], "candidates_need_confirmation")
        cand = res_p2["video_candidates"][0]
        self.assertEqual(cand["ref_id"], "ref_bv_BV1MULTI0001_p2")
        self.assertEqual(cand["page_num"], 2)
        self.assertEqual(cand["duration_sec"], 14)
        self.assertIn("第二首神之八秒", cand["title"])
        self.assertIn("?p=2", cand["url"])

        res_nf = discover_reference(url="https://www.bilibili.com/video/BV1000000000/", http_fetcher=mock_bili)
        self.assertEqual(res_nf["status"], "not_found")
        self.assertEqual(res_nf["video_candidates"], [])
        self.assertFalse(res_nf["requires_user_confirmation"])

    def test_candidate_relevance_filtering_ranking_and_token_budget(self) -> None:
        self._cleanup_refs.extend(["ref_bv_BV1RELEVANT1", "ref_bv_BV1NOISEDRAMA"])
        captured_payloads: list[dict[str, Any]] = []

        def mock_responses(body: dict[str, Any]) -> dict[str, Any]:
            captured_payloads.append(body)
            return {
                "output": [
                    {
                        "type": "web_search_call",
                        "action": {
                            "type": "search",
                            "queries": ["site:bilibili.com 神之八秒"],
                            "sources": [
                                {"url": "https://www.bilibili.com/video/BV1NOISEDRAMA/", "title": "因长得善良被换角！制片人"},
                                {"url": "https://www.bilibili.com/video/BV1RELEVANT1/", "title": "K/DA 卡莎神之八秒 CUT"},
                            ],
                        },
                    },
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {
                                        "canonical_title": "K/DA 卡莎神之八秒",
                                        "aliases": ["神之八秒"],
                                        "original_audio": "K/DA - FIRESTARTER",
                                        "summary": "K/DA 歌曲 FIRESTARTER 中的 8 秒高光舞段。",
                                        "is_ambiguous": False,
                                        "bvid_hints": ["BV1RELEVANT1"],
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    },
                ]
            }

        def mock_http(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            if "BV1NOISEDRAMA" in url:
                data = {
                    "View": {
                        "bvid": "BV1NOISEDRAMA",
                        "cid": 1,
                        "title": "因长得善良被换角！制片人现场发火",
                        "duration": 127,
                        "owner": {"name": "娱乐号"},
                        "desc": "影视剧幕后花絮",
                        "stat": {"view": 5_000_000, "like": 200_000},
                        "pages": [{"cid": 1}],
                    },
                    "Tags": [{"tag_name": "娱乐"}, {"tag_name": "制片人"}],
                }
            else:
                data = {
                    "View": {
                        "bvid": "BV1RELEVANT1",
                        "cid": 2,
                        "title": "【英雄联盟】K/DA 卡莎神之八秒原版 CUT",
                        "duration": 13,
                        "owner": {"name": "舞蹈UP"},
                        "desc": "卡莎 8 秒舞蹈名场面",
                        "stat": {"view": 80_000, "like": 4_000},
                        "pages": [{"cid": 2}],
                    },
                    "Tags": [{"tag_name": "神之八秒"}, {"tag_name": "卡莎"}],
                }
            return 200, {"content-type": "application/json"}, json.dumps({"code": 0, "data": data}).encode("utf-8"), url

        res = discover_reference(
            query="帮我拍个神之八秒换角视频",
            scope="auto",
            responses_invoker=mock_responses,
            http_fetcher=mock_http,
        )
        self.assertGreaterEqual(captured_payloads[0]["max_output_tokens"], 2500)
        self.assertEqual(len(res["video_candidates"]), 1)
        self.assertEqual(res["video_candidates"][0]["bvid"], "BV1RELEVANT1")
        # Ensure internal jargon is scrubbed from user/director guidance
        self.assertNotIn("库外", res["next_action_rule"])
        self.assertNotIn("本地模板库", res["next_action_rule"])

    def test_auto_scope_falls_back_once_to_web_when_bilibili_misses(self) -> None:
        calls: list[dict[str, Any]] = []

        def mock_responses(body: dict[str, Any]) -> dict[str, Any]:
            calls.append(body)
            if len(calls) == 1:
                # Initial site:bilibili.com search misses overseas TikTok meme
                return {
                    "output": [
                        {
                            "type": "message",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": json.dumps(
                                        {
                                            "canonical_title": "",
                                            "summary": "未发现高度吻合的站内视频。",
                                            "bvid_hints": [],
                                        },
                                        ensure_ascii=False,
                                    ),
                                }
                            ],
                        }
                    ]
                }
            # Fallback web search succeeds
            return {
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {
                                        "canonical_title": "Bing Bing Bing 两个小孩飞踢",
                                        "aliases": ["Two Kids Flying Kick", "Bing Bing Bing"],
                                        "original_audio": "Crazy Frog - Axel F",
                                        "summary": "海外爆火短视频梗，两个小孩互相假装飞踢卡点转场。",
                                        "visual_or_lore_facts": ["双人正面助跑飞踢动作", "配合洗脑电音节拍卡点"],
                                        "bvid_hints": [],
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    }
                ]
            }

        def empty_image_search(url, *args):
            if 'cn.bing.com/images/async' in url:
                return 200, {}, b'<html></html>', url
            if 'image.so.com/j?' in url:
                return 200, {}, b'{"list":[]}', url
            raise AssertionError(f'Unexpected fallback image URL: {url}')

        res = discover_reference(
            query="两个小孩飞踢 流行视频",
            scope="bilibili",
            responses_invoker=mock_responses,
            http_fetcher=empty_image_search,
        )
        self.assertEqual(len(calls), 2, "Should fall back exactly once from bilibili to web")
        self.assertIn("site:bilibili.com", calls[0]["instructions"])
        self.assertNotIn("site:bilibili.com", calls[1]["instructions"])
        self.assertEqual(res["scope_used"], "web")
        self.assertIn("Bing Bing Bing", res["canonical_title"])

    def test_stage2_multishot_single_upload_slices_physical_clips(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mp4 = _make_tiny_mp4(Path(td) / "long_dance.mp4", dur_sec=12.0)
            up = register_upload_file(mp4, filename="long_dance.mp4", role_tag="参考视频")
            self._cleanup_uploads.append(up["upload_id"])
            self._cleanup_refs.append(f"ref_upl_{up['upload_id']}")

            def mock_vlm(_vp, _sp, _prompt, _meta):
                return (
                    {
                        "visual_style_summary": "明亮街舞排练室",
                        "recommended_style_id": "style_cinematic_film",
                        "recommended_editing_preset_id": "edit_mv_beat_sync",
                        "aspect_ratio": "16:9",
                        "audio_profile": "music_beat_sync",
                        "motion_dependency": "high_exact_choreography",
                        "detected_cast_slots": [{"slot_id": "Slot_Lead_A", "role_name": "主角", "original_anchor": "中央舞者"}],
                        "scene_env": "排练室",
                        "scene_leak_guards": ["镜子反光"],
                        "shots": [
                            {"shot_id": "shot_01", "title": "前奏起势", "start_sec": 0.0, "end_sec": 4.0, "duration_sec": 4.0, "motion_primitive": "抬手亮相"},
                            {"shot_id": "shot_02", "title": "副歌转身", "start_sec": 4.0, "end_sec": 8.0, "duration_sec": 4.0, "motion_primitive": "滑步转身"},
                            {"shot_id": "shot_03", "title": "收尾定格", "start_sec": 8.0, "end_sec": 12.0, "duration_sec": 4.0, "motion_primitive": "定格比心"},
                        ],
                    },
                    "mock/vlm:grid",
                )

            analyzed = analyze_confirmed_reference(
                ref_id=f"upload:{up['upload_id']}",
                user_confirmed=True,
                vlm_analyzer=mock_vlm,
                asr_runner=lambda _p: {"ok": False, "text": ""},
            )
            plan = init_run_plan(
                blueprint_id="free_create",
                research_ref_id=analyzed["research_ref_id"],
                slot_args={"Slot_Lead_A": "char_doubao"},
            )
            self._cleanup_runs.append(plan["run_id"])
            self.assertEqual(len(plan["video_shots"]), 3)

            seen_paths: set[str] = set()
            expected_segs = [[0.0, 4.0], [4.0, 8.0], [8.0, 12.0]]
            for sh, exp_seg in zip(plan["video_shots"], expected_segs):
                clip_p = Path(sh["source_clip_local"])
                self.assertTrue(clip_p.exists(), f"Sliced clip missing: {clip_p}")
                self.assertNotEqual(str(clip_p), up["local_path"], "Multi-shot plan must NOT bind raw untrimmed 12s clip")
                seen_paths.add(str(clip_p))
                self.assertEqual(sh["source_clip_asset_id"], f"slice://{up['upload_id']}/{sh['shot_id']}")
                self.assertEqual(sh["source_segment_sec"], exp_seg)
                # Verify real ffprobe duration is ~4.0s (not 12s)
                pr = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(clip_p)],
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=10,
                )
                sliced_dur = float(pr.stdout.strip())
                self.assertGreater(sliced_dur, 3.2)
                self.assertLess(sliced_dur, 4.8)
            self.assertEqual(len(seen_paths), 3)

    def test_xiaobai_unique_tool_registration_and_jargon_free(self) -> None:
        tools=(EXP_ROOT.parents[1]/'dsh-worker'/'tools.py').read_text(encoding='utf-8')
        director=(EXP_ROOT.parents[1]/'dsh-worker'/'director.md').read_text(encoding='utf-8')
        self.assertEqual(tools.count('schema("reference_discover"'),1)
        self.assertEqual(tools.count('schema("reference_analyze"'),1)
        self.assertIn("严禁向用户说出",director)


if __name__ == "__main__":
    unittest.main()

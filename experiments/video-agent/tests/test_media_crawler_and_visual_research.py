"""Offline unit tests for server-side pure-HTTP media crawling & visual reference discovery/analysis.

Covers:
1. Bilibili WBI signing, native video/article search, bare BV extraction in search queries,
   Stage 1 cover download across all scopes, Opus/Article crawling, and Stage 2 DASH + time-slice analysis.
2. Douyin server-side crawling (X-Gorgon + device rotation + iesdouyin share fallback), cover + gallery
   image download, and Stage 2 video stream download (with 403 URL refresh) + VLM decomposition.
3. Xiaohongshu server-side crawling (`window.__INITIAL_STATE__` video note & multi-image gallery note),
   cover/gallery download, Stage 2 video & gallery contact-sheet analysis, and `needs_share_link` degradation.
4. Server-side character reference image crawling (Bilibili Opus/Article art + Bing CN Images with `turl`
   fallback + webpage `og:image`), image dimension parser, and end-to-end `research_img:<id>` -> img2img closure.
5. Webpage URL crawling extracting both text AND clean reference images (`preview_images`).
"""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from typing import Any
from unittest import mock

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core import media_crawler, orchestrator, web_research  # noqa: E402


def _make_png_bytes(width: int = 320, height: int = 320, rgb: tuple[int, int, int] = (230, 120, 60), salt: bytes = b"") -> bytes:
    def _chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    row = b"\x00" + bytes(rgb) * width
    raw = row * height
    png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw, level=1)) + _chunk(b"IEND", b"")
    return png + salt


def _make_tiny_jpg_bytes(width: int = 320, height: int = 180, color: str = "0x336699") -> bytes:
    with tempfile.TemporaryDirectory(prefix="crawler_jpg_") as td:
        out = Path(td) / "img.jpg"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", f"color=c={color}:s={width}x{height}:d=0.1",
                "-frames:v", "1", str(out),
            ],
            check=True,
            capture_output=True,
            timeout=20,
        )
        return out.read_bytes()


def _make_tiny_mp4_bytes(dur_sec: float = 3.0, color: str = "0x225577") -> bytes:
    with tempfile.TemporaryDirectory(prefix="crawler_mp4_") as td:
        out = Path(td) / "clip.mp4"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", f"color=c={color}:s=320x180:d={dur_sec}",
                "-f", "lavfi", "-i", f"anullsrc=r=44100:cl=mono:d={dur_sec}",
                "-shortest", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                str(out),
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        return out.read_bytes()


def _make_dash_av_bytes(dur_sec: float = 3.0) -> tuple[bytes, bytes]:
    with tempfile.TemporaryDirectory(prefix="crawler_dash_") as td:
        vp = Path(td) / "v.mp4"
        ap = Path(td) / "a.m4a"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", f"color=c=0x446688:s=320x180:d={dur_sec}",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-an", str(vp),
            ],
            check=True,
            capture_output=True,
            timeout=25,
        )
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", f"sine=frequency=440:duration={dur_sec}",
                "-c:a", "aac", "-vn", str(ap),
            ],
            check=True,
            capture_output=True,
            timeout=25,
        )
        return vp.read_bytes(), ap.read_bytes()


class TestMediaCrawlerAndVisualResearch(unittest.TestCase):
    def setUp(self) -> None:
        self._cleanup_refs: list[str] = []
        self._cleanup_cache_dirs: list[str] = []
        self._cleanup_files: list[Path] = []
        self._cleanup_runs: list[str] = []

    def tearDown(self) -> None:
        for rid in self._cleanup_refs:
            for suf in (".json", ".analysis.json"):
                p = web_research.RESEARCH_DIR / f"{rid}{suf}"
                if p.exists():
                    p.unlink(missing_ok=True)
            sf = orchestrator.run_dir_of("_scratch") / "style_frames" / f"ref_{rid}.png"
            if sf.exists():
                sf.unlink(missing_ok=True)
        for cname in self._cleanup_cache_dirs:
            cdir = web_research.RESEARCH_CACHE_DIR / cname
            if cdir.exists():
                shutil.rmtree(cdir, ignore_errors=True)
        for fp in self._cleanup_files:
            if fp.exists():
                fp.unlink(missing_ok=True)
        for run_id in self._cleanup_runs:
            rdir = orchestrator.run_dir_of(run_id)
            if rdir.exists():
                shutil.rmtree(rdir, ignore_errors=True)

    def _track_previews(self, previews: list[dict[str, Any]]) -> None:
        for p in previews or []:
            lp = p.get("local_path")
            if lp:
                self._cleanup_files.append(Path(lp))

    def test_image_dimension_parser_and_wbi_signing(self) -> None:
        png = _make_png_bytes(width=512, height=768)
        self.assertEqual(media_crawler.detect_image_ext(png), ".png")
        self.assertEqual(media_crawler.parse_image_dimensions(png), (512, 768))

        jpg = _make_tiny_jpg_bytes(width=320, height=180)
        self.assertEqual(media_crawler.detect_image_ext(jpg), ".jpg")
        self.assertEqual(media_crawler.parse_image_dimensions(jpg), (320, 180))

        # Deterministic WBI signature contract
        ik = "7cd084941338484aae1ad9425b84077c"
        sk = "4932caff0ff746eab6f01bf08b70ac45"
        qs = media_crawler.sign_bilibili_wbi({"search_type": "video", "keyword": "test"}, ik, sk, wts=1700000000)
        self.assertIn("w_rid=", qs)
        self.assertIn("wts=1700000000", qs)
        self.assertIn("search_type=video", qs)

    def test_stage1_bilibili_native_search_and_cover_download_in_video_mode(self) -> None:
        self._cleanup_refs.append("ref_bv_BV1wECvzFEhB")
        cover_jpg = _make_tiny_jpg_bytes(320, 180, "0xdd8833")

        def mock_resp(_body: dict[str, Any]) -> dict[str, Any]:
            return {
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {
                                        "canonical_title": "根本没有这样的宝可梦",
                                        "aliases": ["虚假宝可梦"],
                                        "original_audio": "",
                                        "summary": "吐槽虚构宝可梦的热门二创梗。",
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

        def mock_http(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            if "finger/spi" in url:
                return 200, {}, json.dumps({"code": 0, "data": {"b_3": "TESTBUVID3"}}).encode(), url
            if "web-interface/nav" in url:
                return 200, {}, json.dumps({
                    "code": 0,
                    "data": {"wbi_img": {
                        "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                        "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                    }},
                }).encode(), url
            if "wbi/search/type" in url and "search_type=video" in url:
                return 200, {}, json.dumps({
                    "code": 0,
                    "data": {"result": [{
                        "bvid": "BV1wECvzFEhB",
                        "title": "<em>根本没有这样的宝可梦</em>！",
                        "duration": "6:37",
                        "author": "整活UP",
                        "typename": "动画",
                        "description": "根本没有这样的宝可梦梗原片",
                        "tag": "宝可梦,整活",
                        "pic": "//i0.hdslb.com/bfs/archive/poke_cover_test.jpg",
                        "play": 950000,
                        "like": 66000,
                    }]},
                }).encode(), url
            if "view/detail?bvid=BV1wECvzFEhB" in url:
                return 200, {}, json.dumps({
                    "code": 0,
                    "data": {
                        "View": {
                            "bvid": "BV1wECvzFEhB",
                            "cid": 888999,
                            "title": "根本没有这样的宝可梦！",
                            "duration": 397,
                            "owner": {"name": "整活UP"},
                            "tname": "动画",
                            "desc": "根本没有这样的宝可梦梗原片",
                            "pic": "https://i0.hdslb.com/bfs/archive/poke_cover_test.jpg",
                            "stat": {"view": 950000, "like": 66000},
                            "pages": [{"cid": 888999, "duration": 397, "part": "P1"}],
                        },
                        "Tags": [{"tag_name": "根本没有这样的宝可梦"}, {"tag_name": "宝可梦"}],
                    },
                }).encode(), url
            if "poke_cover_test.jpg" in url:
                return 200, {"content-type": "image/jpeg"}, cover_jpg, url
            return 404, {}, b"", url

        res = web_research.discover_reference(
            query="根本没有这样的宝可梦",
            scope="bilibili",
            responses_invoker=mock_resp,
            http_fetcher=mock_http,
        )
        self._track_previews(res.get("preview_images") or [])
        self.assertEqual(res["status"], "candidates_need_confirmation")
        self.assertEqual(len(res["video_candidates"]), 1)
        cand = res["video_candidates"][0]
        self.assertEqual(cand["bvid"], "BV1wECvzFEhB")
        self.assertEqual(cand["duration_sec"], 397)
        self.assertTrue(cand.get("cover_ref_token", "").startswith("research_img:"))
        self.assertEqual(len(res["preview_images"]), 1)
        self.assertTrue(Path(res["preview_images"][0]["local_path"]).exists())

    def test_stage1_character_search_crawls_bilibili_opus_art_and_bing_images_for_img2img(self) -> None:
        opus_png = _make_png_bytes(512, 512, (240, 140, 70), salt=b"OPUS_ART" * 100)
        bing_png = _make_png_bytes(480, 640, (250, 180, 120), salt=b"BING_TURL" * 100)

        def mock_resp(_body: dict[str, Any]) -> dict[str, Any]:
            return {
                "output": [
                    {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "text": json.dumps(
                                    {
                                        "canonical_title": "橙发书卷少女",
                                        "aliases": ["书卷拟人娘"],
                                        "summary": "无官方唯一立绘，主流社区拟人形象为暖橙发色与花瓣头饰。",
                                        "is_ambiguous": True,
                                        "has_official_design": False,
                                        "appearance_anchors": ["暖橙长发", "花瓣头饰", "手持书本"],
                                        "disambiguation_options": [
                                            {"title": "学院大小姐版", "distinguishing_feature": "暖橙长发配花瓣发饰"},
                                            {"title": "女仆版", "distinguishing_feature": "黑白围裙配橙色发带"},
                                        ],
                                        "bvid_hints": [],
                                        "image_url_hints": [],
                                    },
                                    ensure_ascii=False,
                                ),
                            }
                        ],
                    }
                ]
            }

        bing_html = (
            '<a class="iusc" m="{&quot;murl&quot;:&quot;https://blocked-host.example/art.png&quot;,'
            '&quot;turl&quot;:&quot;https://ts1.mm.bing.net/th?id=OIP.test123&quot;,'
            '&quot;purl&quot;:&quot;https://zhihu.example/q/1&quot;,'
            '&quot;t&quot;:&quot;橙发书卷少女立绘参考&quot;}"></a>'
        )

        def mock_http(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            if "finger/spi" in url:
                return 200, {}, json.dumps({"code": 0, "data": {"b_3": "TESTBUVID3"}}).encode(), url
            if "web-interface/nav" in url:
                return 200, {}, json.dumps({
                    "code": 0,
                    "data": {"wbi_img": {
                        "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                        "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                    }},
                }).encode(), url
            if "search_type=article" in url:
                return 200, {}, json.dumps({
                    "code": 0,
                    "data": {"result": [{
                        "id": 53767151,
                        "title": "橙发书卷少女 原画立绘",
                        "desc": "角色原画集",
                        "image_urls": ["//i1.hdslb.com/bfs/new_dyn/clean_char_sheet_01.png"],
                    }]},
                }).encode(), url
            if "search_type=video" in url:
                return 200, {}, json.dumps({"code": 0, "data": {"result": []}}).encode(), url
            if "cn.bing.com/images/async" in url:
                return 200, {"content-type": "text/html"}, bing_html.encode("utf-8"), url
            if "clean_char_sheet_01.png" in url:
                return 200, {"content-type": "image/png"}, opus_png, url
            if "blocked-host.example" in url:
                return 403, {}, b"", url
            if "ts1.mm.bing.net" in url:
                return 200, {"content-type": "image/png"}, bing_png, url
            return 404, {}, b"", url

        with mock.patch.object(web_research, "validate_public_http_url", side_effect=lambda u: u):
            res = web_research.discover_reference(
                query="橙发书卷少女 外貌形象设定",
                scope="character",
                responses_invoker=mock_resp,
                http_fetcher=mock_http,
            )
        self._track_previews(res.get("preview_images") or [])
        self.assertEqual(res["status"], "character_needs_confirmation")
        previews = res.get("preview_images") or []
        self.assertGreaterEqual(len(previews), 2, f"Expected both Bili art and Bing fallback art: {previews}")
        self.assertEqual(previews[0]["source_kind"], "bilibili_opus_art")
        self.assertEqual(previews[0]["width"], 512)
        self.assertEqual(previews[1]["source_kind"], "web_image")
        self.assertTrue(previews[0]["ref_token"].startswith("research_img:"))

        # Verify end-to-end img2img binding into plan_init + add_ref_image!
        plan = orchestrator.init_run_plan(
            blueprint_id="free_create",
            topic="书卷少女测试短片",
            slot_args={"Slot_A": {"research_img": previews[0]["ref_token"], "name": "橙发书卷少女"}},
            max_shots=1,
        )
        self._cleanup_runs.append(plan["run_id"])
        self.assertEqual(len(plan["bound_characters"]), 1)
        self.assertTrue(plan["bound_characters"][0]["has_local_media"])
        self.assertEqual(plan["bound_characters"][0]["canonical_name"], "橙发书卷少女")

    def test_douyin_crawl_cover_and_stage2_video_analysis(self) -> None:
        self._cleanup_refs.append("ref_dy_7706142450502389046")
        self._cleanup_cache_dirs.append("douyin_7706142450502389046")
        cover_jpg = _make_tiny_jpg_bytes(320, 568, "0xaa5533")
        mp4_bytes = _make_tiny_mp4_bytes(3.0, "0x224488")

        aweme_payload = {
            "aweme_detail": {
                "aweme_id": "7706142450502389046",
                "desc": "街头热舞名场面 #舞蹈 #二创",
                "author": {"uid": "1001", "nickname": "舞者小王"},
                "statistics": {"play_count": 120000, "digg_count": 8800},
                "text_extra": [{"type": 1, "hashtag_name": "街头热舞"}, {"type": 1, "hashtag_name": "二创"}],
                "music": {"title": "Beat Drop", "author": "DJ Test"},
                "video": {
                    "duration": 15000,
                    "origin_cover": {"url_list": ["https://p9.douyinpic.com/cover_dy_test.jpg"]},
                    "play_addr_h264": {"url_list": ["https://v9.douyinvod.com/dy_stream_test.mp4"]},
                },
            }
        }
        router_html = (
            '<script>window._ROUTER_DATA = {"loaderData":{"video_(id)/page":'
            + json.dumps({"videoInfoRes": {"item_list": [aweme_payload["aweme_detail"]]}})
            + "}};</script>"
        )

        # Test direct crawl via X-Gorgon post_fetcher
        def mock_post(url: str, form: dict[str, str], headers: dict[str, str], timeout: int):
            self.assertIn("xgorgon", url)
            return 200, json.dumps({"X-Gorgon": "0404test", "X-Khronos": "1790000000"}).encode()

        def mock_dy_http(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            if "aweme.snssdk.com" in url:
                self.assertEqual(headers.get("X-Gorgon"), "0404test")
                return 200, {"content-type": "application/json"}, json.dumps(aweme_payload).encode(), url
            if "iesdouyin.com/share/video" in url:
                return 200, {"content-type": "text/html"}, router_html.encode("utf-8"), url
            if "cover_dy_test.jpg" in url:
                return 200, {"content-type": "image/jpeg"}, cover_jpg, url
            if "dy_stream_test.mp4" in url:
                return 200, {"content-type": "video/mp4"}, mp4_bytes, url
            return 404, {}, b"", url

        # 1) Verify direct X-Gorgon protocol
        crawled = media_crawler.crawl_douyin_url(
            "https://www.douyin.com/video/7706142450502389046",
            http_fetcher=mock_dy_http,
            post_fetcher=mock_post,
            url_validator=lambda u: u,
        )
        self.assertIsNotNone(crawled)
        self.assertEqual(crawled["aweme_id"], "7706142450502389046")
        self.assertEqual(crawled["duration_sec"], 15)
        self.assertIn("douyinvod.com", crawled["video_url"])

        # 2) Verify full Stage 1 discover_reference + Stage 2 analyze_confirmed_reference
        with mock.patch.object(web_research, "validate_public_http_url", side_effect=lambda u: u):
            disc = web_research.discover_reference(
                url="https://www.douyin.com/video/7706142450502389046",
                http_fetcher=mock_dy_http,
            )
            self._track_previews(disc.get("preview_images") or [])
            self.assertEqual(disc["platform"], "douyin")
            self.assertEqual(disc["status"], "candidates_need_confirmation")
            self.assertTrue(disc["video_candidates"][0]["can_analyze_video"])
            self.assertTrue(disc["video_candidates"][0].get("cover_ref_token", "").startswith("research_img:"))
            self.assertEqual(len(disc["preview_images"]), 1)

            def mock_vlm(vp: Path | None, sp: Path | None, prompt: str, meta: dict[str, Any]):
                self.assertIsNotNone(vp)
                self.assertTrue(vp.exists())
                return (
                    {
                        "visual_style_summary": "都市街景竖屏快剪",
                        "recommended_style_id": "style_cinematic_film",
                        "recommended_editing_preset_id": "edit_mv_beat_sync",
                        "aspect_ratio": "9:16",
                        "audio_profile": "music_beat_sync",
                        "motion_dependency": "medium_pose_and_blocking",
                        "detected_cast_slots": [{"slot_id": "Slot_Lead_A", "role_name": "舞者", "original_anchor": "中央舞者"}],
                        "scene_env": "夜色街头广场",
                        "scene_leak_guards": ["霓虹招牌"],
                        "shots": [
                            {"shot_id": "shot_01", "title": "开场定格", "duration_sec": 4.0, "motion_primitive": "抬手转身亮相"},
                            {"shot_id": "shot_02", "title": "滑步卡点", "duration_sec": 4.0, "motion_primitive": "向左侧滑步挥手"},
                        ],
                    },
                    "mock/vlm:video",
                )

            analyzed = web_research.analyze_confirmed_reference(
                ref_id=disc["video_candidates"][0]["ref_id"],
                user_confirmed=True,
                http_fetcher=mock_dy_http,
                vlm_analyzer=mock_vlm,
                asr_runner=lambda _p: {"ok": False, "text": ""},
            )
            self.assertEqual(analyzed["status"], "analyzed_ready")
            self.assertEqual(analyzed["platform"], "douyin")
            self.assertEqual(analyzed["aspect_ratio"], "9:16")
            self.assertIsNotNone(analyzed["style_frame_ref"])
            self.assertEqual(len(analyzed["shots_preview"]), 2)

    def test_xiaohongshu_video_and_gallery_crawl_plus_stage2_analysis(self) -> None:
        self._cleanup_refs.extend(["ref_xhs_note_vid_1", "ref_xhs_note_gal_2"])
        self._cleanup_cache_dirs.extend(["xhs_note_vid_1", "xhs_note_gal_2"])
        img1 = _make_tiny_jpg_bytes(320, 420, "0xcc4455")
        img2 = _make_tiny_jpg_bytes(320, 420, "0x4488cc")
        mp4_bytes = _make_tiny_mp4_bytes(3.0, "0x552266")

        xhs_vid_state = {
            "note": {
                "noteDetailMap": {
                    "note_vid_1": {
                        "note": {
                            "title": "手绘变装卡点教程",
                            "desc": "三步变装卡点技巧分享",
                            "type": "video",
                            "user": {"userId": "u1", "nickname": "画师阿喵"},
                            "interactInfo": {"likedCount": "1.2万", "collectedCount": "3400", "commentCount": "90"},
                            "tagList": [{"name": "手绘变装"}, {"name": "卡点"}],
                            "imageList": [{"urlDefault": "https://sns-webpic-qc.xhscdn.com/xhs_vid_cov.jpg"}],
                            "video": {
                                "media": {
                                    "video": {"duration": 12000},
                                    "stream": {
                                        "h264": [{"videoBitrate": 800000, "masterUrl": "https://sns-video-bd.xhscdn.com/xhs_clip.mp4"}]
                                    },
                                }
                            },
                        }
                    }
                }
            }
        }
        xhs_gal_state = {
            "note": {
                "noteDetailMap": {
                    "note_gal_2": {
                        "note": {
                            "title": "赛博少女角色三视图设定",
                            "desc": "正面背面侧面配色参考",
                            "type": "normal",
                            "user": {"userId": "u2", "nickname": "概念师"},
                            "interactInfo": {"likedCount": "880", "collectedCount": "400"},
                            "tagList": [{"name": "角色设定"}],
                            "imageList": [
                                {"urlDefault": "https://sns-webpic-qc.xhscdn.com/xhs_gal_1.jpg"},
                                {"urlDefault": "https://sns-webpic-qc.xhscdn.com/xhs_gal_2.jpg"},
                            ],
                        }
                    }
                }
            }
        }

        def mock_xhs_http(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            if "xhslink.com/vid1" in url:
                return 200, {}, b"", "https://www.xiaohongshu.com/explore/note_vid_1?xsec_token=abc"
            if "explore/note_vid_1" in url:
                html = f"<script>window.__INITIAL_STATE__ = {json.dumps(xhs_vid_state)};</script>"
                return 200, {"content-type": "text/html"}, html.encode("utf-8"), url
            if "explore/note_gal_2" in url:
                html = f"<script>window.__INITIAL_STATE__ = {json.dumps(xhs_gal_state)};</script>"
                return 200, {"content-type": "text/html"}, html.encode("utf-8"), url
            if "xhs_vid_cov.jpg" in url or "xhs_gal_1.jpg" in url:
                return 200, {"content-type": "image/jpeg"}, img1, url
            if "xhs_gal_2.jpg" in url:
                return 200, {"content-type": "image/jpeg"}, img2, url
            if "xhs_clip.mp4" in url:
                return 200, {"content-type": "video/mp4"}, mp4_bytes, url
            return 404, {}, b"", "https://www.xiaohongshu.com/404?source=sec"

        with mock.patch.object(web_research, "validate_public_http_url", side_effect=lambda u: u):
            # 1) XHS video note via xhslink.com short URL
            disc_v = web_research.discover_reference(url="https://xhslink.com/vid1", http_fetcher=mock_xhs_http)
            self._track_previews(disc_v.get("preview_images") or [])
            self.assertEqual(disc_v["platform"], "xiaohongshu")
            self.assertEqual(disc_v["status"], "candidates_need_confirmation")
            self.assertTrue(disc_v["video_candidates"][0]["can_analyze_video"])
            self.assertEqual(len(disc_v["preview_images"]), 1)

            def mock_vlm_vid(vp: Path | None, sp: Path | None, prompt: str, meta: dict[str, Any]):
                self.assertIsNotNone(vp)
                return (
                    {
                        "visual_style_summary": "手绘二次元变装",
                        "recommended_style_id": "style_anime_cel",
                        "recommended_editing_preset_id": "edit_mv_beat_sync",
                        "aspect_ratio": "9:16",
                        "shots": [{"shot_id": "shot_01", "title": "变装前", "duration_sec": 4.0, "motion_primitive": "抬手遮镜"}],
                    },
                    "mock/vlm:video",
                )

            ana_v = web_research.analyze_confirmed_reference(
                ref_id=disc_v["video_candidates"][0]["ref_id"],
                user_confirmed=True,
                http_fetcher=mock_xhs_http,
                vlm_analyzer=mock_vlm_vid,
                asr_runner=lambda _p: {"ok": False, "text": ""},
            )
            self.assertEqual(ana_v["status"], "analyzed_ready")
            self.assertEqual(ana_v["platform"], "xiaohongshu")

            # 2) XHS multi-image gallery note -> downloads both images & analyzes gallery contact sheet!
            disc_g = web_research.discover_reference(
                url="https://www.xiaohongshu.com/explore/note_gal_2?xsec_token=xyz",
                http_fetcher=mock_xhs_http,
            )
            self._track_previews(disc_g.get("preview_images") or [])
            self.assertEqual(len(disc_g["preview_images"]), 2)
            self.assertTrue(disc_g["video_candidates"][0]["can_analyze_video"])

            def mock_vlm_gal(vp: Path | None, sp: Path | None, prompt: str, meta: dict[str, Any]):
                self.assertIsNone(vp)
                self.assertIsNotNone(sp)
                self.assertTrue(sp.exists())
                return (
                    {
                        "visual_style_summary": "赛博机能风角色设定图",
                        "recommended_style_id": "style_cyberpunk_neon",
                        "recommended_editing_preset_id": "edit_clean_cut",
                        "aspect_ratio": "3:4",
                        "shots": [{"shot_id": "shot_01", "title": "设定亮相", "duration_sec": 4.0, "motion_primitive": "慢推全身定格"}],
                    },
                    "mock/vlm:grid",
                )

            ana_g = web_research.analyze_confirmed_reference(
                ref_id=disc_g["video_candidates"][0]["ref_id"],
                user_confirmed=True,
                http_fetcher=mock_xhs_http,
                vlm_analyzer=mock_vlm_gal,
            )
            self.assertEqual(ana_g["status"], "analyzed_ready")
            self.assertTrue(Path(ana_g["preview_image_path"]).exists())

    def test_bilibili_opus_url_and_dash_fallback_stage2(self) -> None:
        self._cleanup_refs.extend(["ref_opus_1267050669881163782", "ref_bv_BV1DASH00001"])
        self._cleanup_cache_dirs.append("BV1DASH00001")
        art1 = _make_png_bytes(512, 512, (235, 110, 50), salt=b"ART1" * 100)
        art2 = _make_png_bytes(512, 512, (90, 150, 235), salt=b"ART2" * 100)
        dash_v, dash_a = _make_dash_av_bytes(3.0)

        opus_json = {
            "code": 0,
            "data": {
                "item": {
                    "id_str": "1267050669881163782",
                    "basic": {"title": "角色立绘合集 - 哔哩哔哩"},
                    "modules": [
                        {"module_author": {"name": "画师大大"}},
                        {
                            "module_content": {
                                "paragraphs": [
                                    {"text": {"nodes": [{"word": {"words": "分享最新角色设定原画"}}]}},
                                    {
                                        "pic": {
                                            "pics": [
                                                {"url": "http://i0.hdslb.com/bfs/new_dyn/opus_art_1.png", "width": 1024, "height": 1024},
                                                {"url": "http://i0.hdslb.com/bfs/new_dyn/opus_art_2.png", "width": 1024, "height": 1024},
                                            ]
                                        }
                                    },
                                ]
                            }
                        },
                    ],
                }
            },
        }

        def mock_bili_http(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            if "finger/spi" in url:
                return 200, {}, json.dumps({"code": 0, "data": {"b_3": "B3TEST"}}).encode(), url
            if "opus/detail" in url:
                return 200, {"content-type": "application/json"}, json.dumps(opus_json).encode(), url
            if "opus_art_1.png" in url:
                return 200, {"content-type": "image/png"}, art1, url
            if "opus_art_2.png" in url:
                return 200, {"content-type": "image/png"}, art2, url
            if "view/detail?bvid=BV1DASH00001" in url:
                return 200, {}, json.dumps({
                    "code": 0,
                    "data": {
                        "View": {
                            "bvid": "BV1DASH00001",
                            "cid": 777888,
                            "title": "四分钟长视频测试",
                            "duration": 255,
                            "owner": {"name": "UP主"},
                            "desc": "长视频DASH拉流测试",
                            "pic": "https://i0.hdslb.com/bfs/archive/opus_art_1.png",
                            "stat": {"view": 50000, "like": 2000},
                            "pages": [{"cid": 777888, "duration": 255}],
                        },
                        "Tags": [{"tag_name": "测试"}],
                    },
                }).encode(), url
            if "x/player/videoshot" in url:
                return 200, {}, json.dumps({"code": 0, "data": {"image": []}}).encode(), url
            if "fnval=4048" in url:
                return 200, {}, json.dumps({
                    "code": 0,
                    "data": {
                        "dash": {
                            "video": [{"id": 16, "codecid": 7, "height": 360, "bandwidth": 60000, "baseUrl": "https://upos.bilivideo.com/dash_v.m4s"}],
                            "audio": [{"id": 30216, "bandwidth": 32000, "baseUrl": "https://upos.bilivideo.com/dash_a.m4s"}],
                        }
                    },
                }).encode(), url
            if "dash_v.m4s" in url:
                return 200, {"content-type": "video/mp4"}, dash_v, url
            if "dash_a.m4s" in url:
                return 200, {"content-type": "audio/mp4"}, dash_a, url
            return 404, {}, b"", url

        with mock.patch.object(web_research, "validate_public_http_url", side_effect=lambda u: u):
            # 1) Bilibili Opus URL -> extracts text + 2 HD PNG images!
            op_res = web_research.discover_reference(
                url="https://www.bilibili.com/opus/1267050669881163782",
                http_fetcher=mock_bili_http,
            )
            self._track_previews(op_res.get("preview_images") or [])
            self.assertEqual(op_res["platform"], "bilibili_opus")
            self.assertEqual(op_res["status"], "knowledge_ready")
            self.assertEqual(len(op_res["preview_images"]), 2)
            self.assertIn("角色立绘合集", op_res["canonical_title"])

            # 2) Long Bilibili video (255s > 210s) -> Stage 2 DASH muxing + ASR + style_frame!
            b_disc = web_research.discover_reference(
                url="https://www.bilibili.com/video/BV1DASH00001/",
                http_fetcher=mock_bili_http,
            )
            self._track_previews(b_disc.get("preview_images") or [])

            def mock_vlm(vp: Path | None, sp: Path | None, prompt: str, meta: dict[str, Any]):
                self.assertIsNotNone(vp, "Long Bilibili video must download DASH preview stream instead of failing >210s")
                self.assertTrue(vp.exists())
                return (
                    {
                        "visual_style_summary": "电影感中景写实",
                        "recommended_style_id": "style_cinematic_film",
                        "recommended_editing_preset_id": "edit_clean_cut",
                        "aspect_ratio": "16:9",
                        "shots": [{"shot_id": "shot_01", "title": "开场镜头", "duration_sec": 4.0, "motion_primitive": "缓推开场"}],
                    },
                    "mock/vlm:dash",
                )

            b_ana = web_research.analyze_confirmed_reference(
                ref_id=b_disc["video_candidates"][0]["ref_id"],
                user_confirmed=True,
                start_sec=0.0,
                end_sec=3.0,
                http_fetcher=mock_bili_http,
                vlm_analyzer=mock_vlm,
                asr_runner=lambda _p: {"ok": True, "text": "大家好欢迎来到第一堂课"},
            )
            self.assertEqual(b_ana["status"], "analyzed_ready")
            self.assertIn("大家好", b_ana.get("asr_transcript") or "")
            self.assertIsNotNone(b_ana["style_frame_ref"])
            self.assertEqual(b_ana.get("analyzed_window"), [0.0, 3.0])

    def test_webpage_url_extracts_text_and_og_image_reference(self) -> None:
        og_png = _make_png_bytes(400, 400, (100, 180, 220), salt=b"OG_IMG" * 100)
        page_html = (
            "<html><head><title>某动漫角色百科词条</title>"
            '<meta property="og:image" content="https://wiki.example.org/img/hero_portrait.png">'
            "</head><body><p>"
            + "该角色拥有银色长发与蓝色瞳孔，身穿海军风格制服，性格冷静沉着，擅长剑术与战术指挥，在社区二创中极具人气。" * 2
            + "</p></body></html>"
        )

        def mock_web_http(url: str, headers: dict[str, str], timeout: int, max_bytes: int):
            if "hero_portrait.png" in url:
                return 200, {"content-type": "image/png"}, og_png, url
            return 200, {"content-type": "text/html; charset=utf-8"}, page_html.encode("utf-8"), url

        with mock.patch.object(web_research, "validate_public_http_url", side_effect=lambda u: u):
            res = web_research.discover_reference(
                url="https://zh.moegirl.org.cn/TestCharacter",
                http_fetcher=mock_web_http,
            )
        self._track_previews(res.get("preview_images") or [])
        self.assertEqual(res["status"], "knowledge_ready")
        self.assertEqual(len(res.get("preview_images") or []), 1)
        self.assertEqual(res["preview_images"][0]["source_kind"], "wiki_image")
        self.assertTrue(res["preview_images"][0]["ref_token"].startswith("research_img:"))


if __name__ == "__main__":
    unittest.main()

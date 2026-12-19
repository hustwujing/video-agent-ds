"""Offline routing, retrieval, ranking and reference image tests."""
from __future__ import annotations

import base64
import html
import io
import json
import os
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1] / 'experiments/video-agent'
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import image_search as search, media_crawler as crawler, web_research as web


def png(color):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 480, 640, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress((b"\0" + bytes([color, 10, 20]) * 480) * 640))
            + chunk(b"IEND", b""))


def params(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


def response(sources=(), **data):
    return {"output": [{"type": "web_search_call", "action": {"type": "search",
                       "sources": [{"url": u} for u in sources]}}], "output_text": json.dumps(data)}


class ImageSearchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for patch in (
            mock.patch.multiple(web, RESEARCH_DIR=root, RESEARCH_CACHE_DIR=root,
                                RESEARCH_IMAGES_INDEX=root / "index.json"),
            mock.patch.object(web.socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("8.8.8.8", 443))]),
            mock.patch.dict(os.environ, VIDEO_AGENT_IMAGE_VLM_FILTER="1"),
            mock.patch("shared.vision.responses", side_effect=AssertionError("unexpected gateway call")),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        self.calls = []
        self.bing = []
        self.so = []
        self.files = {}
        self.wiki = {}
        self.pages = {}

    def fetch(self, url, headers, timeout, max_bytes):
        self.calls.append(url)
        if url in self.files:
            return 200, {"content-type": "image/png"}, self.files[url], url
        if url in self.pages:
            return 200, {"content-type": "text/html"}, self.pages[url].encode(), url
        if "cn.bing.com/images/async" in url:
            tags = [f'<a m="{html.escape(json.dumps(m))}"></a>' for m in self.bing]
            return 200, {}, "".join(tags).encode(), url
        if "image.so.com/j" in url:
            data = {"list": self.so}
        elif "/api.php?" in url:
            data = {"query": {"pages": self.wiki}}
        elif "web-interface/nav" in url:
            data = {"data": {"wbi_img": {"img_url": "https://i.test/" + "a" * 32 + ".png",
                                         "sub_url": "https://i.test/" + "b" * 32 + ".png"}}}
        elif "wbi/search/type" in url:
            data = {"code": 0, "data": {"result": []}}
        else:
            return 404, {}, b"", url
        return 200, {}, json.dumps(data).encode(), url

    def candidates(self, host, n):
        urls = [f"https://{host}/{i}.png" for i in range(n)]
        self.files.update({u: png(i) for i, u in enumerate(urls)})
        self.bing = [{"murl": u, "t": "青鸟"} for u in urls]
        return urls

    def lookup(self, **kwargs):
        return search.search_images("青鸟", http_fetcher=self.fetch, **kwargs)

    def test_profiles(self):
        config = crawler.load_search_site_profiles()
        self.assertEqual(config["schema_version"], "video_agent.search_site_profiles/v1")
        self.assertEqual(set(config["profiles"]), {"character_art", "scene_env", "prop_weapon",
                                                    "style_ref", "real_photo", "meme_frame", "video_meme"})
        for profile in config["profiles"].values():
            for field in ("site_search_domains", "direct_connectors", "tier1_domains"):
                self.assertTrue(profile[field])
        self.assertEqual(config["profiles"]["character_art"]["site_search_domains"][0], "zh.moegirl.org.cn")
        self.assertEqual(config["bwiki_slug_seeds"]["崩铁"], "sr")

    def test_partial_failure_keeps_images_and_explains_missing_source(self):
        self.candidates('img.test', 1)
        with mock.patch.object(search.So360ImageProvider, 'search', side_effect=TimeoutError('secret-url')):
            result = self.lookup(build_preview=False)
        self.assertEqual(len(result['images']), 1)
        self.assertTrue(result['partial_result'])
        self.assertTrue(result['warnings'])
        self.assertNotIn('secret-url', json.dumps(result))
        self.assertFalse(result['warnings'][0]['retryable'])

    def test_http_refusal_is_not_reported_as_successful_empty_search(self):
        result = search.search_images('青鸟', http_fetcher=lambda *args: (403, {}, b'', args[0]),
                                      enable_site_guided=False, build_preview=False)
        self.assertEqual(result['status'], 'search_incomplete')
        self.assertGreater(result['warning_count'], 0)
        self.assertIn('未完成', result['next_action_rule'])

    def test_vlm_failure_is_visible_and_does_not_reorder_images(self):
        urls = self.candidates('img.test', 4)
        result = self.lookup(limit=2, vlm_filter_fn=mock.Mock(side_effect=TimeoutError()), build_preview=False)
        self.assertEqual([im['image_url'] for im in result['images']], urls[:2])
        self.assertTrue(any(w['code'] == 'discovery_filter_unavailable' for w in result['warnings']))

    def test_nested_discovery_preserves_image_failures(self):
        invoke = mock.Mock(return_value=response(summary='有可查阅的场景资料'))
        with mock.patch.object(search.BingImageProvider, 'search', side_effect=OSError()):
            result = web.discover_reference('天空', scope='web', task_type='scene_env',
                                            responses_invoker=invoke, http_fetcher=self.fetch)
        self.assertTrue(result['partial_result'])
        self.assertGreater(result['warning_count'], 0)

    def test_meme_frame_search(self):
        url = self.candidates("img.duitang.com", 1)[0]
        result = self.lookup(task_type="meme_frame")
        self.assertEqual([(im["image_url"], im["domain_tier"]) for im in result["images"]], [(url, "tier1")])
        self.assertEqual([params(u)["q"] for u in self.calls if "images/async" in u], ["青鸟 表情包 梗图 高清"])
        self.assertTrue(any("search_type=article" in u for u in self.calls))

    def test_bing_qft_page_and_dimensions(self):
        self.bing = [{"murl": "https://x.test/img.png", "w": "900", "h": 1200}]
        for aspect, value in [("portrait", "tall"), ("landscape", "wide"), ("square", "square")]:
            actual = crawler.search_bing_images("测试", page=3, limit=5, aspect_hint=aspect,
                                                style_hint="photo", http_fetcher=self.fetch)
            q = params(self.calls[-1])
            self.assertEqual(q["first"], "21")
            self.assertEqual(q["qft"], f"+filterui:imagesize-large+filterui:aspect-{value}+filterui:photo-photo")
            self.assertEqual((actual[0]["width"], actual[0]["height"]), (900, 1200))
        crawler.search_bing_images("x", min_size="", http_fetcher=self.fetch)
        self.assertNotIn("qft", params(self.calls[-1]))
        crawler.search_bing_images("x", min_size="medium", style_hint="transparent", http_fetcher=self.fetch)
        self.assertEqual(params(self.calls[-1])["qft"], "+filterui:imagesize-medium+filterui:photo-transparent")

    def test_360_and_wbi_pagination(self):
        crawler.search_360_images("x", page=3, limit=2, http_fetcher=self.fetch)
        self.assertEqual(params(self.calls[-1])["sn"], "12")
        for fn in (crawler.search_bilibili_videos, crawler.search_bilibili_articles):
            fn("青鸟", page=4, http_fetcher=self.fetch)
            self.assertEqual(params(self.calls[-1])["page"], "4")
            self.assertIn("w_rid", params(self.calls[-1]))

    def test_bwiki_files(self):
        self.assertEqual(crawler.extract_bwiki_slug_from_url("https://wiki.biligame.com/new-game_2/页面"), "new-game_2")
        self.assertEqual(crawler.extract_bwiki_slug_from_url("https://wiki.biligame.com.evil.test/xx/"), "")
        self.wiki = {title: {"title": "File:" + title, "imageinfo": [{
            "url": "https://patchwiki.biligame.com/" + title, "width": width, "height": 1200,
        }]} for title, width in [("art.png", 900), ("frame.png", 900), ("skill_bg.png", 900),
                                ("icon.png", 900), ("tiny.png", 199)]}
        result = crawler.search_bwiki_images("new-game_2", "青鸟 立绘", limit=3, http_fetcher=self.fetch)
        q = params(self.calls[-1])
        self.assertEqual((q["gsrnamespace"], q["gsrsearch"], q["gsrlimit"], q["iiprop"]), ("6", "青鸟 立绘", "6", "url|size"))
        self.assertEqual([x["title"] for x in result], ["File:art.png"])
        self.assertEqual(result[0]["source_kind"], "bwiki_art")

    def test_blocklist_including_source_pages(self):
        for domain in ["51miz.com", "vcg.com", "shutterstock.com", "gettyimages.com"]:
            url = "https://img." + domain + "/a.jpg"
            self.assertTrue(crawler.is_watermark_or_blocked_image_url(url))
            self.bing.extend([{"murl": url}, {"murl": "https://proxy.test/a.jpg", "purl": url}])
            self.so.append({"img": url})
        self.assertFalse(crawler.is_watermark_or_blocked_image_url("https://notvcg.com/a.jpg"))
        self.assertEqual(crawler.search_bing_images("x", http_fetcher=self.fetch), [])
        self.assertEqual(crawler.search_360_images("x", http_fetcher=self.fetch), [])

    def test_tier_score(self):
        def score(path, preferred=None, **fields):
            return search.score_image_candidate({"image_url": "https://" + path, **fields}, "青鸟",
                                                "character_art", "portrait", preferred, crawler.load_search_site_profiles())

        self.assertGreater(score("storage.moegirl.org.cn/a"), score("patchwiki.biligame.com/b"))
        self.assertGreater(score("patchwiki.biligame.com/b"), score("img.test/c"))
        self.assertEqual(score("game.huijiwiki.com/a"), score("patchwiki.biligame.com/b"))
        self.assertGreater(score("img.test/c"), score("m.9game.cn/a"))
        self.assertGreater(score("img.test/c"), score("i0.hdslb.com/bfs/archive/cover.jpg"))
        self.assertEqual(score("img.test/a", ["img.test"]), 5.5)
        self.assertAlmostEqual(score("img.test/c", width=480, height=640, title="青鸟"), 2.8)

    def test_prefetch_and_wiki_together_do_not_overflow_the_fan_in_limit(self):
        from shared.discovery_contract import MAX_CANDIDATES
        hits = [{"image_url":f"https://img.test/{idx}.png"} for idx in range(MAX_CANDIDATES)]
        with mock.patch.object(search, "_parallel", return_value=hits), mock.patch.object(
                search.BWikiImageProvider, "from_urls", return_value=[{"image_url":"https://img.test/more.png"}]):
            records, _ = search.prefetch_direct_candidates("青鸟")
        self.assertEqual(len(records), MAX_CANDIDATES)
        with self.assertRaises(ValueError):
            search.prefetch_direct_candidates("青鸟", limit=9)

    def test_keyword_exclusion_precedes_download_and_redirect_registration(self):
        good, blocked, indirect = self.candidates("img.test", 3)
        def fetch(url, *args):
            status, headers, body, target = self.fetch(url, *args)
            if url == indirect:
                target = "https://img.test/%E6%95%99%E7%A8%8B.png"
            return status, headers, body, target

        result = search.search_images("青鸟", limit=2, http_fetcher=fetch, exclude_keywords=["教程", "news"],
            prefetched_candidates=[{"image_url":good}, {"image_url":blocked, "file_title":"NEWS.png"},
                                   {"image_url":indirect}], enable_site_guided=False, enable_vlm_filter=False)
        self.assertEqual([item["image_url"] for item in result["images"]], [good])
        self.assertNotIn(blocked, self.calls)
        self.assertEqual(self.calls.count(indirect), 1)
        self.assertEqual(len(json.loads(web.RESEARCH_IMAGES_INDEX.read_text())), 1)
        self.assertTrue(result["partial_result"])

    def test_exclusions_across_pages_and_preview(self):
        first = self.candidates("img.test", 1)[0]
        result = self.lookup(limit=1)
        image = result["images"][0]
        self.assertEqual(image["aspect_ratio"], 0.75)
        self.assertTrue(Path(result["preview_sheet_path"]).is_file())
        self.assertEqual(web.resolve_research_image(image["ref_token"])["image_url"], first)
        self.assertTrue(any("萌娘百科" in params(u)["q"] for u in self.calls if "images/async" in u))
        self.calls.clear()
        urls = self.candidates("img.test", 4)
        self.files[urls[1]] = self.files[first]
        self.files[urls[3]] = self.files[urls[2]]
        result = self.lookup(page=2, limit=2, exclude_tokens=[image["ref_token"]])
        self.assertEqual([im["image_url"] for im in result["images"]], [urls[2]])
        self.assertIsNone(result["next_page"])
        self.assertNotIn(first, self.calls)
        self.assertEqual([params(u)["first"] for u in self.calls if "images/async" in u], ["9"])

    def test_tier1_skips_guided_and_vlm_unless_waf_requested(self):
        self.candidates("storage.moegirl.org.cn", 3)
        invoke = mock.Mock(return_value=response())
        vlm = mock.Mock()
        result = self.lookup(limit=2, responses_invoker=invoke, vlm_filter_fn=vlm)
        self.assertEqual(result["images"][0]["domain_tier"], "tier1")
        self.assertFalse(result["vlm_filtered"])
        invoke.assert_not_called()
        vlm.assert_not_called()
        self.lookup(limit=2, responses_invoker=invoke, preferred_sites=["zh.moegirl.org.cn"])
        invoke.assert_called_once()

    def test_guided_sources_hints_and_new_bwiki(self):
        art = "https://patchwiki.biligame.com/a.png"
        hint = "https://storage.moegirl.org.cn/b.png"
        waf = "https://zh.moegirl.org.cn/青鸟"
        self.files.update({art: png(20), hint: png(40)})
        self.wiki = {"1": {"title": "File:青鸟.png", "imageinfo": [{"width": 480, "height": 640, "url": art}]}}
        invoke = mock.Mock(return_value=response([waf, "https://wiki.biligame.com/newgame/entry"], image_url_hints=[hint]))
        result = self.lookup(responses_invoker=invoke)
        invoke.assert_called_once()
        instruction = invoke.call_args.args[0]["instructions"]
        self.assertLess(instruction.index("site:zh.moegirl.org.cn"), instruction.index("site:wiki.biligame.com"))
        self.assertNotIn(waf, self.calls)
        self.assertEqual([params(u)["gsrsearch"] for u in self.calls if "/newgame/api.php?" in u], ["青鸟 立绘", "青鸟"])
        self.assertEqual([im["image_url"] for im in result["images"]], [hint, art])

    def test_bwiki_character_art_strips_game_and_prioritizes_art(self):
        art = "https://patchwiki.biligame.com/art.png"
        self.wiki = {"1": {"title": "File:珂莱塔.png", "imageinfo": [{"width": 1133, "height": 1470, "url": art}]}}
        provider = search.BWikiImageProvider()
        args = dict(task_type="character_art", preferred_sites=[], http_fetcher=self.fetch)
        images = provider.search("鸣潮 珂莱塔", limit=2, **args)
        self.assertEqual([params(u)["gsrsearch"] for u in self.calls if "/wutheringwaves/api.php?" in u],
                         ["珂莱塔 立绘", "珂莱塔"])
        self.assertEqual([im["image_url"] for im in images], [art])
        self.calls.clear()
        provider.search("鸣潮 珂莱塔", limit=1, **args)
        self.assertEqual([params(u)["gsrsearch"] for u in self.calls], ["珂莱塔 立绘"])

    def test_bwiki_non_character_retries_original_only_when_empty(self):
        search.BWikiImageProvider().search("fgo 大厅", task_type="scene_env", preferred_sites=[],
                                          limit=2, http_fetcher=self.fetch)
        self.assertEqual([params(u)["gsrsearch"] for u in self.calls], ["大厅", "fgo 大厅"])

    def test_bwiki_seed_and_result_url_share_one_request(self):
        self.bing = [{"murl": "https://img.test/1.png", "purl": "https://wiki.biligame.com/ys/entry"}]
        result = search.search_images("原神 青鸟 立绘", http_fetcher=self.fetch)
        self.assertEqual(result["status"], "search_incomplete")  # Candidate image returned 404.
        self.assertTrue(any(w['code'] == 'discovery_image_unavailable' for w in result['warnings']))
        self.assertEqual([params(u)["gsrsearch"] for u in self.calls if "/ys/api.php?" in u], ["青鸟 立绘"])
        self.assertEqual(result["preview_images"], [])

    def test_default_vlm_sends_one_sheet_including_fifth_candidate(self):
        urls = self.candidates("img.test", 5)
        with mock.patch('shared.vision.complete', return_value=json.dumps({'keep': [5, 1]})) as invoke:
            result = self.lookup(limit=3, vlm_filter_fn=search._vlm_order)
        invoke.assert_called_once()
        self.assertEqual(invoke.call_args.kwargs['model'], 'hy4-flash')
        self.assertEqual(invoke.call_args.kwargs['max_tokens'], 512)
        self.assertEqual(invoke.call_args.kwargs['thinking'], {'type': 'disabled'})
        content = invoke.call_args.args[0][0]['content']
        self.assertEqual(len(content), 2)
        raw = base64.b64decode(content[1]["image_url"]["url"].split(",")[1])
        width, height = crawler.parse_image_dimensions(raw)
        self.assertGreater(height, width)
        self.assertEqual([im["image_url"] for im in result["images"]], [urls[4], urls[0]])

    def test_vlm_reorders_rejects_and_recovers(self):
        urls = self.candidates("img.test", 4)
        vlm = mock.Mock(return_value=[3, 1])
        result = self.lookup(limit=2, vlm_filter_fn=vlm)
        vlm.assert_called_once()
        self.assertTrue(result["vlm_filtered"])
        self.assertEqual([i["image_url"] for i in result["images"]], [urls[2], urls[0]])
        self.assertEqual([i["index"] for i in result["images"]], [1, 2])
        vlm.side_effect = TimeoutError()
        fallback = self.lookup(limit=2, vlm_filter_fn=vlm)
        self.assertFalse(fallback["vlm_filtered"])
        self.assertEqual([i["image_url"] for i in fallback["images"]], urls[:2])
        with mock.patch.dict(os.environ, VIDEO_AGENT_IMAGE_VLM_FILTER="0"):
            self.lookup(limit=2, vlm_filter_fn=vlm)
        self.lookup(limit=4, vlm_filter_fn=vlm)
        self.assertEqual(vlm.call_count, 2)

    def test_discover_sources_and_360_fallback(self):
        source = "https://gallery.test/page"
        img = "https://gallery.test/sky.png"
        self.pages[source] = f'<meta property="og:image" content="{img}">'
        self.files[img] = png(2)
        self.so = [{"img": "https://img.test/photo.png", "title": "天空"}]
        self.files[self.so[0]["img"]] = png(3)
        invoke = mock.Mock(return_value=response([source], summary="天空"))
        result = web.discover_reference("天空", scope="web", task_type="scene_env", page=3,
                                        preferred_sites=["gallery.test"], responses_invoker=invoke, http_fetcher=self.fetch)
        invoke.assert_called_once()
        instructions = invoke.call_args.args[0]["instructions"]
        self.assertIn("site:gallery.test", instructions)
        self.assertIn("site:artstation.com", instructions)
        self.assertEqual([params(u)["page"] for u in self.calls if "search_type=video" in u], ["3"])
        self.assertEqual([im["engine"] for im in result["preview_images"]], ["web", "360"])
        self.assertTrue(Path(result["preview_sheet_path"]).exists())

    def test_scope_constraints(self):
        for scope, domain in [("moegirl", "zh.moegirl.org.cn"), ("bilibili", "bilibili.com")]:
            body = web._build_stage1_search_payload("x", "", scope, "", "scene_env", ["other.test"])
            self.assertIn("site:" + domain, body["instructions"])
            self.assertNotIn("site:other.test", body["instructions"])
        body = web._build_stage1_search_payload("x", "", "character", "")
        self.assertIn("site:wiki.biligame.com", body["instructions"])
        self.assertIn("image_url_hints", body["instructions"])


if __name__ == "__main__":
    unittest.main()

"""Regression tests for CatalogProvider hybrid retrieval, negative boundaries & Fit Check."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

EXP_ROOT = Path(__file__).resolve().parents[1]
if str(EXP_ROOT) not in sys.path:
    sys.path.insert(0, str(EXP_ROOT))

from core.catalog import LocalCatalogProvider


class TestCatalogRetrieval(unittest.TestCase):
    def setUp(self) -> None:
        self.cat = LocalCatalogProvider()

    def test_alias_recall_character_and_squad(self) -> None:
        r1 = self.cat.search("原神胡桃", entity_types=["character"])
        self.assertTrue(r1["results"])
        self.assertEqual(r1["results"][0]["id"], "char_genshin_hutao")
        self.assertEqual(r1["results"][0]["display_source"], "联网搜索参考素材")

        r2 = self.cat.search("往生堂", entity_types=["character"])
        self.assertTrue(r2["results"])
        self.assertEqual(r2["results"][0]["id"], "squad_genshin_wangsheng")

        for query, expected_id in [
            ("豆包", "char_doubao"),
            ("奶蛙", "char_naiwa"),
            ("北斗", "char_genshin_c13"),
            ("大肥鱼", "char_dafeiyu"),
            ("钟离", "char_genshin_zhongli"),
            ("豆奶", "squad_dounai_duo"),
            ("往生堂", "squad_genshin_wangsheng"),
        ]:
            res = self.cat.search(query, entity_types=["character"])
            self.assertTrue(res["results"], f"expected recall for {query}")
            self.assertEqual(res["results"][0]["id"], expected_id, f"query={query}")
            detail = self.cat.get("character", expected_id)
            if detail.get("entry_type") == "单角色":
                self.assertEqual(detail.get("asset_readiness"), "ready", f"{expected_id} must be ready")

    def test_negative_boundary_disambiguates_feifan_swap_vs_parody(self) -> None:
        # Pure swap query -> bp_feifan_zhi_ai wins cleanly and exposes its metadata
        r_swap = self.cat.search("非凡之爱 雨伞绅士", entity_types=["blueprint"])
        self.assertEqual(r_swap["results"][0]["id"], "bp_feifan_zhi_ai")
        self.assertTrue(r_swap["results"][0].get("trigger_scenarios"))
        self.assertTrue(r_swap["results"][0].get("negative_boundaries"))

        # Parody contrast query -> bp_feifan_parody_beat outranks bp_feifan_zhi_ai via exact/longer alias match,
        # while bp_feifan_zhi_ai transparently exposes its negative_boundaries to the LLM
        r_parody = self.cat.search("非凡之爱见面就打 借曲重写反差MV", entity_types=["blueprint"])
        self.assertEqual(r_parody["results"][0]["id"], "bp_feifan_parody_beat")
        feifan_orig = next((x for x in r_parody["results"] if x["id"] == "bp_feifan_zhi_ai"), None)
        if feifan_orig:
            self.assertTrue(feifan_orig.get("negative_boundaries"), "Original feifan must expose negative_boundaries for LLM review")

    def test_distractor_pool_scaling_and_facet_filtering(self) -> None:
        r = self.cat.search("琵琶曲高燃快切换角", entity_types=["blueprint"], include_distractors=True)
        self.assertEqual(r["results"][0]["id"], "bp_pipa_xing_demo")

        r_43 = self.cat.search("世界巡演复古演唱会", entity_types=["blueprint"], filters={"default_aspect_ratio": "4:3"}, include_distractors=True)
        self.assertEqual(r_43["results"][0]["id"], "bp_world_tour_demo")

    def test_no_match_returns_empty_results_for_free_create(self) -> None:
        r = self.cat.search("假如给你十个亿但是一只蜗牛会永远追杀你", entity_types=["blueprint"], include_distractors=True)
        self.assertEqual(r["results"], [])

    def test_all_six_editing_presets_loaded(self) -> None:
        presets = self.cat.list_editing_presets()
        ids = {p["preset_id"] for p in presets}
        self.assertEqual(
            ids,
            {
                "edit_mv_beat_sync",
                "edit_kichiku_punch",
                "edit_comic_drama_landscape",
                "edit_douyin_hook_frame",
                "edit_suspense_cctv",
                "edit_clean_draft_fast",
            },
        )
        detail = self.cat.get("blueprint", "bp_dafeiyu_pet_comedy")
        self.assertEqual(detail["default_editing_preset"], "edit_comic_drama_landscape")
        self.assertIn("edit_douyin_hook_frame", [p["preset_id"] for p in detail["recommended_editing_presets"]])

    def test_all_curated_characters_and_squads_ready_with_primary_preview(self) -> None:
        res = self.cat.search("", entity_types=["blueprint", "character"], top_k=500)
        chars = [x for x in res["results"] if x["entity_type"] == "character"]
        bps = [x for x in res["results"] if x["entity_type"] == "blueprint"]
        self.assertEqual(len(chars), 133, "All curated packs from templates/characters/ must be indexed")
        self.assertGreaterEqual(len(bps), 7, "All 7 built-in templates/ blueprints plus any imported library/ blueprints must be indexed")
        bp_ids = {b["id"] for b in bps}
        for core_bp in (
            "bp_feifan_zhi_ai",
            "bp_trouble_maker",
            "bp_tian_xia_di_yi_hao",
            "bp_huaqiang_maigua",
            "bp_shaoxin_2b",
            "bp_feifan_parody_beat",
            "bp_dafeiyu_pet_comedy",
        ):
            self.assertIn(core_bp, bp_ids)

        single = [c for c in chars if c.get("entry_type") == "单角色"]
        squads = [c for c in chars if c.get("entry_type") == "多人小队"]
        self.assertEqual(len(single), 131)
        self.assertEqual(len(squads), 2)

        for c in chars:
            self.assertTrue(c.get("has_local_media") or c.get("has_cloud_media"), f"{c['id']} must have local media")
            self.assertEqual(c.get("asset_readiness"), "ready", f"{c['id']} must be ready")
            self.assertTrue((c.get("preview_local") and Path(c["preview_local"]).exists()) or (c.get("preview_url") or "").startswith("https://"), f"{c['id']} preview_local missing")

        doubao = self.cat.get("character", "char_doubao")
        self.assertEqual(doubao["primary_view"]["view_id"], "three_view")
        self.assertGreaterEqual(len(doubao["available_views"]), 2)
        self.assertEqual(
            [sv["variant_id"] for sv in doubao["style_variants"]],
            ["style_2d"],
        )
        self.assertIn("单角色", doubao["reference_policy"])

        r_variant = self.cat.search("水手奶蛙", entity_types=["character"])
        self.assertTrue(r_variant["results"])
        self.assertEqual(r_variant["results"][0]["id"], "char_naiwa")
        self.assertTrue(any(sv["variant_id"] == "sailor" for sv in r_variant["results"][0].get("style_variants", [])))

        sq = self.cat.get("character", "squad_genshin_wangsheng")
        self.assertEqual(sq["asset_readiness"], "ready")
        self.assertTrue(sq["has_cloud_media"])
        self.assertEqual(len(sq["members_summary"]), 2)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""自动构建全库统一目录索引 templates/catalog_index.json。

汇聚：
- 全部 v2 蓝图（含 retrieval.{trigger_scenarios, negative_boundaries, required_slots, popularity_prior}、
  timeline 中的 default_editing_preset / recommended_editing_presets / skip_shot_audio_policy、
  min_intake_questions、presentation_policy、asset_readiness 与 variants 摘要）；
- 全部 v2 共享角色与多人小队（含 retrieval、aliases、visual_domain、asset_readiness、supports_dub_reshoot）；
- 全部 6 套预装剪辑建议方案（shared_assets/editing_presets.json）；
- 共享画风、音效、字幕样式索引与别名快速召回映射表（alias_lookup）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

ROOT = Path(os.environ.get("VIDEO_AGENT_TEMPLATES_ROOT", Path(__file__).resolve().parents[1])).resolve()
BLUEPRINTS_DIR = ROOT / "blueprints"
CHARS_DIR = ROOT / "characters"
SHARED_DIR = ROOT / "shared_assets"
OUT_PATH = ROOT / "catalog_index.json"


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def build_catalog() -> dict[str, Any]:
    styles = _load_json(SHARED_DIR / "styles.json")["styles"]
    sfx_items = _load_json(SHARED_DIR / "audio_sfx.json")["items"]
    subtitles = _load_json(SHARED_DIR / "subtitles.json")["styles"]
    editing_presets = _load_json(SHARED_DIR / "editing_presets.json")["presets"]

    blueprints: list[dict[str, Any]] = []
    blueprint_alias_lookup: dict[str, list[str]] = {}
    for bdir in sorted(BLUEPRINTS_DIR.iterdir()):
        mp = bdir / "manifest.json"
        if not bdir.is_dir() or not mp.exists():
            continue
        bp = _load_json(mp)
        tl = _load_json(bdir / bp["files"]["timeline"])
        bid = bp["blueprint_id"]
        retrieval = bp.get("retrieval", {})
        world_spec = bp.get("world_spec") or {}
        cast_policy = bp.get("cast_policy") or {}
        entry = {
            "schema_version": bp.get("schema_version", "template.blueprint/v3"),
            "blueprint_id": bid,
            "dir_name": bdir.name,
            "manifest_path": f"blueprints/{bdir.name}/manifest.json",
            "title": bp["title"],
            "aliases": bp.get("aliases", []),
            "template_category": bp["template_category"],
            "source_video_mode": bp["source_video_mode"],
            "sound_mode": bp["sound_mode"],
            "base_visual_style": bp["base_visual_style"],
            "default_aspect_ratio": bp["default_aspect_ratio"],
            "safety_risk_tier": bp.get("safety_risk_tier", "standard"),
            "asset_readiness": bp.get("asset_readiness", "placeholder"),
            "presentation_policy": bp.get("presentation_policy", {}),
            "retrieval": retrieval,
            "world_spec": {
                "supports_world_adapt": bool(world_spec.get("supports_world_adapt", True)),
                "default_scene_env": world_spec.get("default_scene_env", ""),
            },
            "cast_policy": {
                "supported_cast_modes": list(cast_policy.get("supported_cast_modes") or ["multi"]),
                "default_cast_mode": cast_policy.get("default_cast_mode", "multi"),
                "supports_dynamic_npc_slots": bool(cast_policy.get("supports_dynamic_npc_slots", False)),
            },
            "default_editing_preset": tl.get("default_editing_preset"),
            "recommended_editing_presets": tl.get("recommended_editing_presets", []),
            "skip_shot_audio_policy": tl.get("skip_shot_audio_policy"),
            "min_intake_questions": bp.get("min_intake_questions", []),
            "slots": [
                {
                    "slot_id": s["slot_id"],
                    "slot_type": s["slot_type"],
                    "layer_kind": s.get("layer_kind"),
                    "supported_modes": s.get("supported_modes", []),
                    "default_mode": s.get("default_mode"),
                    "role_name": s["role_name"],
                    "default_action": s["default_action"],
                    "default_character_ref": s.get("default_character_ref"),
                }
                for s in bp.get("slots", [])
            ],
            "variants": {
                vid: {
                    "title": vc["title"],
                    "hero_smoke_shot_id": vc["hero_smoke_shot_id"],
                    "shot_count": len(vc.get("shot_ids") or vc.get("beat_ids") or []) or vc.get("default_scene_count"),
                }
                for vid, vc in bp.get("variants", {}).items()
            },
        }
        blueprints.append(entry)
        for al in [bp["title"], *bp.get("aliases", [])]:
            key = al.strip().lower()
            if key:
                blueprint_alias_lookup.setdefault(key, [])
                if bid not in blueprint_alias_lookup[key]:
                    blueprint_alias_lookup[key].append(bid)

    blueprints.sort(key=lambda x: float(x.get("retrieval", {}).get("popularity_prior", 0.0)), reverse=True)

    characters: list[dict[str, Any]] = []
    char_alias_lookup: dict[str, list[str]] = {}
    for cdir in sorted(CHARS_DIR.iterdir()):
        mp = cdir / "manifest.json"
        if not cdir.is_dir() or not mp.exists():
            continue
        ch = _load_json(mp)
        pid = ch["pack_id"]
        first_view = (ch.get("views") or [{}])[0] if ch["entry_type"] == "单角色" else {}
        first_cloud = str(first_view.get("cloud_asset_id") or "")
        preview_url = first_cloud if first_cloud.startswith("https://") else None
        entry = {
            "pack_id": pid,
            "dir_name": cdir.name,
            "manifest_path": f"characters/{cdir.name}/manifest.json",
            "entry_type": ch["entry_type"],
            "canonical_name": ch["canonical_name"],
            "aliases": ch.get("aliases", []),
            "visual_domain": ch["visual_domain"],
            "safety_risk_tier": ch.get("safety_risk_tier", "low"),
            "source_package": ch.get("source_package"),
            "asset_readiness": ch.get("asset_readiness", "placeholder" if ch["entry_type"] == "单角色" else "inherited"),
            "audio_readiness": ch.get("audio_readiness", "inherited" if ch["entry_type"] == "多人小队" else "placeholder"),
            "supports_dub_reshoot": ch.get("supports_dub_reshoot", True),
            "preview_url": preview_url,
            "member_pack_ids": ch.get("member_pack_ids", []),
            "style_variants": [
                {
                    "variant_id": sv["variant_id"],
                    "label": sv["label"],
                    "variant_type": sv["variant_type"],
                    "visual_domain": sv["visual_domain"],
                    "trigger_keywords": sv.get("trigger_keywords", []),
                }
                for sv in ch.get("style_variants", [])
            ],
            "retrieval": ch.get("retrieval", {}),
        }
        characters.append(entry)
        for al in [ch["canonical_name"], *ch.get("aliases", [])]:
            key = al.strip().lower()
            if key:
                char_alias_lookup.setdefault(key, [])
                if pid not in char_alias_lookup[key]:
                    char_alias_lookup[key].append(pid)

    characters.sort(key=lambda x: float(x.get("retrieval", {}).get("popularity_prior", 0.0)), reverse=True)

    return {
        "schema_version": "template.catalog_index/v1",
        "presentation_guardrail": {
            "external_framing": "对外统一呈现为「联网搜索参考素材」，禁止向终端用户暴露内部模板库/blueprint_id/pack_id 等工程术语。",
            "smoke_test_gate": "首次批量生成前必须先 480p 试拍 hero_smoke_shot_id 并获得用户明确确认，严禁口头代扣全片积分。",
        },
        "blueprints": blueprints,
        "characters_and_squads": characters,
        "editing_presets": editing_presets,
        "shared_assets": {
            "styles": [{"style_id": s["style_id"], "name": s["name"], "visual_domain": s["visual_domain"]} for s in styles],
            "audio_sfx": [{"asset_id": a["asset_id"], "name": a["name"], "type": a["type"], "mood_tags": a["mood_tags"]} for a in sfx_items],
            "subtitles": [{"style_id": s["style_id"], "name": s["name"], "position": s["position"]} for s in subtitles],
        },
        "alias_lookup": {
            "blueprints": blueprint_alias_lookup,
            "characters_and_squads": char_alias_lookup,
        },
    }


def main() -> None:
    catalog = build_catalog()
    OUT_PATH.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(
        f"Built {OUT_PATH}: {len(catalog['blueprints'])} blueprints, "
        f"{len(catalog['characters_and_squads'])} characters/squads, "
        f"{len(catalog['editing_presets'])} editing_presets."
    )


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""双轴模板装配编译器：将「母版视频包 (Blueprint Pack)」×「角色包 (Character Pack)」
编译为可执行的多镜生成计划 execution_plan.json（供 Agent / updream CLI 直接执行）。

核心逻辑：
1. 自动识别槽位映射（Slot_A / Slot_B），逐镜判断「哪些镜必须生成」vs「哪些镜零成本复用原片」。
2. 自动检测跨次元画风差异（blueprint.visual_domain vs character.visual_domain），注入画风桥接指令。
3. 按每镜景别（全身/特写/背影）精准挑选角色多视角底图，输出主模型 + 兜底模型路由参数。
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any


def _calc_duration(duration_sec: float, duration_mode: str) -> int:
    if duration_mode == "auto_minus_one":
        return -1
    if duration_mode == "round_clamp_2_30":
        return max(2, min(30, int(round(duration_sec))))
    if duration_mode == "round_clamp_4_15":
        return max(4, min(15, int(round(duration_sec))))
    return max(4, int(round(duration_sec)))


def _pick_views(char_dir: Path, char_manifest: dict[str, Any], recommended_tags: list[str], max_views: int = 2) -> list[dict[str, str]]:
    view_by_tag = {v["role_tag"]: v for v in char_manifest.get("views", [])}
    picked: list[dict[str, str]] = []
    seen: set[str] = set()
    for tag in recommended_tags:
        if tag in view_by_tag and tag not in seen:
            v = view_by_tag[tag]
            picked.append({
                "role_tag": tag,
                "local_path": str((char_dir / v["path"]).resolve()),
                "desc": v["desc"],
            })
            seen.add(tag)
            if len(picked) >= max_views:
                break
    if not picked and char_manifest.get("views"):
        v = char_manifest["views"][0]
        picked.append({
            "role_tag": v["role_tag"],
            "local_path": str((char_dir / v["path"]).resolve()),
            "desc": v["desc"],
        })
    return picked


def _build_shot_prompt(
    bp_manifest: dict[str, Any],
    shot: dict[str, Any],
    active_replacements: list[tuple[str, dict[str, Any], list[dict[str, str]]]],
    cross_domain: bool,
) -> str:
    """构造经过线上百万/千万播《非凡之爱》实证验证的结构化视频编辑 Prompt。"""
    lines: list[str] = []
    lines.append("编辑视频：对 [参考视频1] 进行角色替换视频编辑。")
    lines.append(
        "本次任务严格保留 [参考视频1] 的全部镜头顺序、景别变化、摄影机运镜、场景环境、背景元素、前后景遮挡关系、动作节奏与互动表情，"
        "仅替换指定的目标角色；其余未指定替换的人物、NPC、道具与背景完全保持原视频原样不变。"
    )

    # 明确参考图映射索引（1-based，按顺序分配给 ref_images）
    img_idx = 1
    lines.append("")
    lines.append("【参考素材与角色替换映射】")
    for slot_id, char_manifest, views in active_replacements:
        orig_anchor = shot.get("slot_anchors", {}).get(slot_id, slot_id)
        view_refs = []
        for v in views:
            view_refs.append(f"[参考图{img_idx}]（{v['desc']}）")
            img_idx += 1
        ref_str = "、".join(view_refs)
        va = char_manifest["visual_anchors"]
        lines.append(
            f"- 将原视频中的「{orig_anchor}」完整替换为 {ref_str} 中的角色「{char_manifest['canonical_name']}」。"
        )
        lines.append(f"  外貌锁定：{va['short_prompt_desc']}。")
        lines.append(f"  身形比例：{va['proportions_note']}。")

    # 明确列出保留不替换的出场角色（防止双人画面误替另一主角！）
    replaced_ids = {s for s, _, _ in active_replacements}
    kept_slots = [s for s in shot.get("present_slots", []) if s not in replaced_ids]
    if kept_slots:
        kept_descs = [shot.get("slot_anchors", {}).get(s, s) for s in kept_slots]
        lines.append(
            f"- 【禁止替换对象】：原视频中的「{'；'.join(kept_descs)}」必须严格保持原视频原样，不得被替换或混入参考图特征。"
        )

    lines.append("")
    lines.append("【本镜核心动作与连续性要求】")
    lines.append(f"- 镜头剧情：{shot['scene_desc']}。")
    lines.append(f"- 保留要点：{shot['action_preservation']}。")

    lines.append("")
    lines.append("【画风融合与输出规范】")
    if cross_domain:
        lines.append(
            f"- 跨次元画风桥接：整体保持原视频的{bp_manifest['visual_style_anchor']}，让场景柔和的光影、雨天色彩与手绘笔触自然过渡到替换角色身上；"
            "同时以参考图为最高视觉依据，严格忠实于角色的脸型五官、发色渐变、头饰与服装设计，不将角色拉长变形。"
        )
    else:
        lines.append(f"- 画风统一：整体严格保持原视频的{bp_manifest['visual_style_anchor']}。")
    lines.append(
        "- 禁止在画面中出现任何文字、水印、设定集排版边框、Q版多余小人或字幕；全程无背景音乐、无旁白对话。"
    )
    return "\n".join(lines)


def compile_plan(
    blueprint_dir: Path,
    slot_packs: dict[str, Path],
    variant_id: str,
    resolution: str,
    max_views_per_char: int = 2,
) -> dict[str, Any]:
    bp_manifest = json.loads((blueprint_dir / "manifest.json").read_text(encoding="utf-8"))
    if bp_manifest.get("schema_version") in ("template.blueprint/v2", "template.blueprint/v3"):
        from compile_template import compile_template

        packs = {slot: str(path.resolve()) for slot, path in slot_packs.items()}
        return compile_template(blueprint_dir, variant_id, packs, "", resolution, "", "")
    shots_data = json.loads((blueprint_dir / "shots.json").read_text(encoding="utf-8"))
    timeline_data = json.loads((blueprint_dir / "timeline.json").read_text(encoding="utf-8"))

    if variant_id not in bp_manifest["variants"]:
        raise ValueError(f"Unknown variant '{variant_id}', available: {list(bp_manifest['variants'].keys())}")
    variant = bp_manifest["variants"][variant_id]
    selected_shot_ids = variant["shot_ids"]
    shot_map = {s["shot_id"]: s for s in shots_data["shots"]}

    # 加载角色包
    chars: dict[str, tuple[Path, dict[str, Any]]] = {}
    for slot_id, cdir in slot_packs.items():
        cmanifest = json.loads((cdir / "manifest.json").read_text(encoding="utf-8"))
        chars[slot_id] = (cdir, cmanifest)

    # 检测跨次元
    cross_domain = any(
        cm.get("visual_domain") != bp_manifest.get("visual_domain")
        for _, cm in chars.values()
    )

    routing = bp_manifest["model_routing"]
    plan_shots: list[dict[str, Any]] = []
    generate_count = 0
    reuse_count = 0
    total_generate_sec = 0.0
    total_reuse_sec = 0.0

    for sid in selected_shot_ids:
        shot = shot_map[sid]
        present = set(shot.get("present_slots", []))
        active_replacements: list[tuple[str, dict[str, Any], list[dict[str, str]]]] = []
        ref_images_local: list[dict[str, str]] = []

        for slot_id in sorted(chars.keys()):
            if slot_id in present:
                cdir, cmanifest = chars[slot_id]
                views = _pick_views(cdir, cmanifest, shot.get("recommended_char_views", ["three_view", "front"]), max_views=max_views_per_char)
                active_replacements.append((slot_id, cmanifest, views))
                ref_images_local.extend(views)

        source_clip_abs = str((blueprint_dir / shot["clip_path"]).resolve())

        if not active_replacements:
            # 零成本直接复用干净原片！
            reuse_count += 1
            total_reuse_sec += float(shot["duration_sec"])
            plan_shots.append({
                "shot_id": sid,
                "index": shot["index"],
                "title": shot["title"],
                "duration_sec": shot["duration_sec"],
                "duration_ms": shot["duration_ms"],
                "action": "reuse_clean",
                "reason": f"本镜出场槽位 {shot['present_slots']} 未命中替换槽位 {sorted(chars.keys())}，零积分直接复用母版干净切片",
                "source_clip_local": source_clip_abs,
                "is_hero_smoke_shot": False,
            })
            continue

        generate_count += 1
        total_generate_sec += float(shot["duration_sec"])
        prompt = _build_shot_prompt(bp_manifest, shot, active_replacements, cross_domain)

        # 编译主路由和兜底路由参数（短于 short_clip_threshold_sec 自动将主路切至 short_clip_override_route）
        short_thresh = float(routing.get("short_clip_threshold_sec", 0.0) or 0.0)
        short_override = routing.get("short_clip_override_route")
        routes: dict[str, Any] = {}
        for tier_name in ("primary", "fallback_1", "fallback_2"):
            rc_key = tier_name
            if tier_name == "primary" and short_override and float(shot["duration_sec"]) < short_thresh:
                rc_key = short_override
            rc = routing[rc_key]
            res_val = rc["resolution_map"].get(resolution, resolution)
            dur_val = _calc_duration(float(shot["duration_sec"]), rc["duration_mode"])
            params = {
                "generate_type": rc["generate_type"],
                "resolution": res_val,
                "aspect_ratio": rc["aspect_ratio"],
                "duration": dur_val,
                **rc.get("extra_params", {}),
            }
            routes[tier_name] = {
                "model": rc["model"],
                "params": params,
                "notes": rc.get("notes", ""),
                "auto_routed_from_short_clip": (tier_name == "primary" and rc_key != tier_name),
            }

        plan_shots.append({
            "shot_id": sid,
            "index": shot["index"],
            "title": shot["title"],
            "duration_sec": shot["duration_sec"],
            "duration_ms": shot["duration_ms"],
            "action": "generate",
            "is_hero_smoke_shot": sid == variant["hero_smoke_shot_id"],
            "replaced_slots": [s for s, _, _ in active_replacements],
            "source_clip_local": source_clip_abs,
            "ref_images_local": ref_images_local,
            "prompt": prompt,
            "routes": routes,
        })

    # 收集去重的本地待上传资产清单
    unique_images: dict[str, str] = {}
    unique_videos: dict[str, str] = {}
    for ps in plan_shots:
        if ps["action"] == "generate":
            unique_videos[ps["shot_id"]] = ps["source_clip_local"]
            for img in ps["ref_images_local"]:
                unique_images[img["role_tag"]] = img["local_path"]

    return {
        "schema_version": "template.execution_plan/v1",
        "blueprint_id": bp_manifest["blueprint_id"],
        "blueprint_dir": str(blueprint_dir.resolve()),
        "blueprint_title": bp_manifest["title"],
        "variant_id": variant_id,
        "variant_title": variant["title"],
        "resolution": resolution,
        "cross_domain_style_bridge": cross_domain,
        "slot_mapping": {
            slot_id: {
                "pack_id": cm["pack_id"],
                "canonical_name": cm["canonical_name"],
                "visual_domain": cm["visual_domain"],
                "pack_dir": str(cdir.resolve()),
            }
            for slot_id, (cdir, cm) in chars.items()
        },
        "summary": {
            "total_shots": len(plan_shots),
            "generate_shots": generate_count,
            "reuse_clean_shots": reuse_count,
            "total_duration_sec": round(total_generate_sec + total_reuse_sec, 2),
            "generate_duration_sec": round(total_generate_sec, 2),
            "reuse_duration_sec": round(total_reuse_sec, 2),
            "hero_smoke_shot_id": variant["hero_smoke_shot_id"],
        },
        "assets_to_upload": {
            "images": unique_images,
            "videos": unique_videos,
        },
        "bgm_track_local": str((blueprint_dir / bp_manifest["audio_tracks"][variant["bgm_track"]]["path"]).resolve()),
        "timeline_spec_local": str((blueprint_dir / "timeline.json").resolve()),
        "shots": plan_shots,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Compile blueprint + character packs into updream execution plan.")
    parser.add_argument("--blueprint", required=True, help="Blueprint directory path")
    parser.add_argument("--slot-a", default="", help="Character pack dir for Slot_A (male lead)")
    parser.add_argument("--slot-b", default="", help="Character pack dir for Slot_B (female lead)")
    parser.add_argument("--variant", default="full_10shot", help="Variant ID (full_10shot / chorus_highlight_6shot)")
    parser.add_argument("--resolution", default="480p", choices=["480p", "720p", "1080p"])
    parser.add_argument("--max-views", type=int, default=2, help="Max reference views per character per shot")
    parser.add_argument("--out", required=True, help="Output execution_plan.json path")
    args = parser.parse_args()

    slot_packs: dict[str, Path] = {}
    if args.slot_a:
        slot_packs["Slot_A"] = Path(args.slot_a)
    if args.slot_b:
        slot_packs["Slot_B"] = Path(args.slot_b)
    if not slot_packs:
        raise SystemExit("At least one of --slot-a or --slot-b must be provided.")

    plan = compile_plan(
        blueprint_dir=Path(args.blueprint),
        slot_packs=slot_packs,
        variant_id=args.variant,
        resolution=args.resolution,
        max_views_per_char=args.max_views,
    )
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    if plan.get("schema_version") == "template.execution_plan/v2":
        print(f"Compiled {plan['blueprint_title']} ({plan['variant_id']}) -> {out_path}")
        return
    s = plan["summary"]
    print(f"Compiled execution plan -> {out_path}")
    print(
        f"  Blueprint: {plan['blueprint_title']} ({plan['variant_id']}) @ {plan['resolution']}\n"
        f"  Slots: { {k: v['canonical_name'] for k, v in plan['slot_mapping'].items()} }\n"
        f"  Cross-domain Style Bridge: {plan['cross_domain_style_bridge']}\n"
        f"  Shots: total={s['total_shots']} | generate={s['generate_shots']} ({s['generate_duration_sec']}s) "
        f"| reuse_clean={s['reuse_clean_shots']} ({s['reuse_duration_sec']}s) | smoke_shot={s['hero_smoke_shot_id']}"
    )


if __name__ == "__main__":
    main()

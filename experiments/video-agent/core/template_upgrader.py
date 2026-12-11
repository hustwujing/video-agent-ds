"""One-time Import-Time Semantic Upgrader: legacy (v1/v2/v5) -> strict native ``template.blueprint/v3``.

Eliminates runtime keyword guessing and per-template overlays at the root:
- Legacy templates are upgraded ONCE at import time into pure declarative ``template.blueprint/v3``
  files on disk (preserving raw legacy JSONs under ``.legacy_backup/``).
- Uses multimodal LLM + keyframe contact-sheet inspection (Bilibili LLM gateway) to semantically
  classify slots into orthogonal ``layer_kind`` values, extract visual ``scene_leak_guards``,
  separate scene-agnostic ``motion_primitive`` from ``default_scene_detail``, author per-layer
  ``preservation_rule`` / ``layer_directives``, and build ``qc_must_keep``.
- Validates the resulting blueprint against the exact authoritative ``validate_single_blueprint()``
  from ``templates/scripts/validate_templates.py``.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

from core.loader import (
    REPO_ROOT,
    _default_modes_for_layer_kind,
    _hydrate_reference_assets_from_bundle,
    _load_execution_policies,
    _normalize_prompts_doc,
    _normalize_slots,
    _normalize_variants,
    _resolve_local_file,
    load_json,
)

# Import the authoritative validator constants & single-blueprint validator directly from templates/scripts
_SCRIPTS_DIR = str((REPO_ROOT / "templates" / "scripts").resolve())
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from validate_templates import (  # noqa: E402
    VALID_BRIDGE_MODES,
    VALID_LAYER_KINDS,
    VALID_MODES_BY_LAYER_KIND,
    VALID_RATIOS,
    VALID_STYLES,
    validate_single_blueprint,
)

GATEWAY_URL = "https://llmapi.bilibili.co/v1/chat/completions"
VISION_UPGRADE_MODEL = "hy4-flash"
FALLBACK_UPGRADE_MODEL = "hy4"
TEXT_UPGRADE_MODEL = "hy4-flash"

_DEFAULT_REPAIR_PROMPT = (
    "【单镜定向返修】参考{{原片参考视频}}与{{角色参考图}}，"
    "锁定{{替换角色名与外貌特征}}（{{角色身形比例}}），遵循{{跨画风融合要求}}，"
    "重点修正以下质检问题：{{目标台词或剧情}}；保留{{本镜动作与连续性要求}}，严禁改动{{禁止替换对象清单}}。"
)


def _gateway_api_key() -> str | None:
    key = os.environ.get("BILIBILI_LLM_GATEWAY_API_KEY", "").strip()
    if key:
        return key
    try:
        res = subprocess.run(
            ["security", "find-generic-password", "-s", "bilibili-llm-gateway", "-w"],
            capture_output=True,
            text=True,
            timeout=6,
        )
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    except Exception:
        pass
    return None


def _strip_and_parse_json(raw: str) -> dict[str, Any]:
    txt = (raw or "").strip()
    if txt.startswith("```"):
        lines = txt.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        txt = "\n".join(lines).strip()
    try:
        obj = json.loads(txt)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    start = txt.find("{")
    end = txt.rfind("}")
    if start != -1 and end > start:
        obj = json.loads(txt[start : end + 1])
        if isinstance(obj, dict):
            return obj
    raise ValueError("LLM response did not contain a valid JSON object")


def _sample_blueprint_visual_sheet(bp_dir: Path, shots: list[dict[str, Any]], max_clips: int = 3) -> Path | None:
    """Sample 1 keyframe per representative clip into a compact contact sheet JPEG for visual leak analysis."""
    clip_paths: list[Path] = []
    if shots:
        picks: list[int] = [0]
        if len(shots) >= 3:
            picks.append(len(shots) // 2)
        if len(shots) >= 2:
            picks.append(len(shots) - 1)
        for idx in dict.fromkeys(picks):
            s = shots[idx]
            rel = s.get("clip_path") or s.get("source_clip_path")
            lp = _resolve_local_file(bp_dir, rel)
            if lp and Path(lp).exists():
                clip_paths.append(Path(lp))
                if len(clip_paths) >= max_clips:
                    break
    if not clip_paths:
        return None

    tmp_dir = Path(tempfile.mkdtemp(prefix="v3_upgrade_sheet_"))
    frame_paths: list[Path] = []
    for i, cp in enumerate(clip_paths):
        out_f = tmp_dir / f"f_{i}.jpg"
        r = subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-ss", "1.0", "-i", str(cp),
                "-frames:v", "1", "-vf", "scale='min(480,iw)':-2", "-q:v", "4",
                str(out_f),
            ],
            capture_output=True,
            timeout=20,
        )
        if r.returncode != 0 or not out_f.exists():
            r2 = subprocess.run(
                [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(cp),
                    "-frames:v", "1", "-vf", "scale='min(480,iw)':-2", "-q:v", "4",
                    str(out_f),
                ],
                capture_output=True,
                timeout=20,
            )
            if r2.returncode != 0 or not out_f.exists():
                continue
        frame_paths.append(out_f)

    if not frame_paths:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        return None
    if len(frame_paths) == 1:
        return frame_paths[0]

    sheet = tmp_dir / "contact_sheet.jpg"
    inputs: list[str] = []
    for fp in frame_paths:
        inputs.extend(["-i", str(fp)])
    n = len(frame_paths)
    fc = (
        "".join(f"[{i}:v]scale=420:420:force_original_aspect_ratio=decrease,pad=420:420:(ow-iw)/2:(oh-ih)/2:color=black[v{i}];" for i in range(n))
        + "".join(f"[v{i}]" for i in range(n))
        + f"hstack=inputs={n}[out]"
    )
    r_m = subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *inputs, "-filter_complex", fc, "-map", "[out]", "-q:v", "4", str(sheet)],
        capture_output=True,
        timeout=20,
    )
    if r_m.returncode == 0 and sheet.exists():
        return sheet
    return frame_paths[0]


def _call_gateway_json(
    system_prompt: str,
    user_prompt: str,
    image_path: Path | None = None,
    timeout_sec: int = 75,
) -> tuple[dict[str, Any], str]:
    api_key = _gateway_api_key()
    if not api_key:
        raise RuntimeError("No Bilibili LLM gateway API key configured")

    models_to_try: list[tuple[str, bool]] = []
    if image_path and image_path.exists():
        models_to_try.append((VISION_UPGRADE_MODEL, True))
        models_to_try.append((FALLBACK_UPGRADE_MODEL, True))
    models_to_try.append((TEXT_UPGRADE_MODEL, False))

    last_err: Exception | None = None
    img_data_url = ""
    if image_path and image_path.exists():
        b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
        img_data_url = f"data:image/jpeg;base64,{b64}"

    for model_id, with_img in models_to_try:
        user_content: Any
        if with_img and img_data_url:
            user_content = [
                {"type": "text", "text": user_prompt},
                {"type": "image_url", "image_url": {"url": img_data_url}},
            ]
        else:
            user_content = user_prompt
        body: dict[str, Any] = {
            "model": model_id,
            "temperature": 0.1,
            "max_tokens": 8192,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        req = urllib.request.Request(
            GATEWAY_URL,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw_resp = json.loads(resp.read().decode("utf-8"))
            msg = raw_resp["choices"][0]["message"].get("content") or ""
            parsed = _strip_and_parse_json(msg)
            return parsed, f"{model_id}{':vision' if with_img and img_data_url else ':text'}"
        except Exception as exc:
            last_err = exc
            continue
    raise RuntimeError(f"LLM semantic upgrade failed across models: {last_err}")


def _semantic_decompose_manifest_with_llm(
    manifest: dict[str, Any],
    playbook_excerpt: str,
    shots_sample: list[dict[str, Any]],
    sheet_path: Path | None,
) -> tuple[dict[str, Any], str]:
    sys_prompt = (
        "你是视频模板正交架构编译专家。请把一份旧版视频模板语义拆解为严格合规的 template.blueprint/v3 结构。\n"
        "严格遵守枚举：\n"
        "- layer_kind 仅允许：primary_cast | supporting_cast | background_cast | reaction_cutaway | foreground_overlay | rewritable_prop | fixed_prop | environment\n"
        "- 各 layer_kind 允许的 supported_modes：\n"
        "  * primary_cast: [replace_cast, keep_original]\n"
        "  * supporting_cast: [keep_original, replace_cast, remove_clean, stylize_match]\n"
        "  * background_cast: [keep_original, remove_clean, replace_group_sheet, replace_cast]\n"
        "  * reaction_cutaway: [keep_original, stylize_match, replace_cast, skip]\n"
        "  * foreground_overlay: [keep_original, stylize_match, replace_cast]\n"
        "  * rewritable_prop: [keep_original, rewrite_prop]\n"
        "  * fixed_prop: [keep_original, rewrite_prop]\n"
        "  * environment: [keep_original, replace_scene, style_transfer_scene]\n"
        "核心语义判断要求：\n"
        "1. 仔细区分背景群演/伴舞（background_cast）、独立反切观众反应镜（reaction_cutaway）、前景第一人称交互元素（foreground_overlay，必须填写具体 preservation_rule 与 forbid_leak_rule）、可改写道具（rewritable_prop）、固定收束道具（fixed_prop）、场景环境（environment）。\n"
        "2. 结合附带的模板关键帧画面（若有）与文本，总结 world_spec.default_scene_env（原片默认环境光影）以及 3~6 条具体的 world_spec.scene_leak_guards（跨画风/换场景时绝不可残留的原片具体背景元素或前景穿帮）。\n"
        "3. 如果模板涉及喜剧反差/暴力规避等安全约束，写入 world_spec.content_safety_directives，否则为空数组 []。\n"
        "只输出严格 JSON，不要输出任何额外说明文字。"
    )
    compact_slots = [
        {
            "slot_id": s["slot_id"],
            "slot_type": s.get("slot_type"),
            "role_name": s.get("role_name"),
            "original_anchor": s.get("original_anchor"),
            "default_action": s.get("default_action"),
            "default_prop_kit_refs": s.get("default_prop_kit_refs"),
            "nullable_when_cast_mode": s.get("nullable_when_cast_mode"),
        }
        for s in manifest.get("slots", [])
    ]
    compact_shots = [
        {
            "shot_id": s["shot_id"],
            "title": s.get("title"),
            "present_slots": s.get("present_slots"),
            "slot_anchors": s.get("slot_anchors"),
            "action": str(s.get("action_and_continuity") or s.get("rewrite_beat_goal") or "")[:180],
        }
        for s in shots_sample[:8]
    ]
    user_prompt = (
        f"请分析以下模板并输出 JSON：\n"
        f"标题：{manifest.get('title')}\n"
        f"类别：{manifest.get('template_category')} | 原片模式：{manifest.get('source_video_mode')} | 声音模式：{manifest.get('sound_mode')}\n"
        f"基准画风：{manifest.get('base_visual_style')} | 描述：{manifest.get('base_visual_style_desc') or manifest.get('gameplay') or ''}\n"
        f"retrieval：{json.dumps(manifest.get('retrieval') or {}, ensure_ascii=False)}\n"
        f"现有槽位：{json.dumps(compact_slots, ensure_ascii=False)}\n"
        f"代表分镜：{json.dumps(compact_shots, ensure_ascii=False)}\n"
        f"玩法说明节选：\n{playbook_excerpt[:1200]}\n\n"
        "返回严格 JSON 格式：\n"
        "{\n"
        '  "world_spec": {\n'
        '    "default_scene_env": "简洁描述原片默认环境与光影",\n'
        '    "scene_leak_guards": ["换场景/跨画风时严禁残留的原片视觉元素1", "..."],\n'
        '    "supports_world_adapt": true,\n'
        '    "content_safety_directives": []\n'
        "  },\n"
        '  "slots": {\n'
        '    "<slot_id>": {\n'
        '      "layer_kind": "...",\n'
        '      "supported_modes": ["..."],\n'
        '      "default_mode": "...",\n'
        '      "cross_style_default_mode": "...或null",\n'
        '      "original_anchor": "不含旧舞台背景词的纯主体中文锚点",\n'
        '      "preservation_rule": "foreground_overlay必填，其余可空字符串",\n'
        '      "forbid_leak_rule": "可选质检红线"\n'
        "    }\n"
        "  }\n"
        "}"
    )
    return _call_gateway_json(sys_prompt, user_prompt, image_path=sheet_path)


def _semantic_decompose_shots_batch_with_llm(
    manifest: dict[str, Any],
    slot_kinds_map: dict[str, dict[str, Any]],
    shots_batch: list[dict[str, Any]],
) -> tuple[dict[str, Any], str]:
    sys_prompt = (
        "你是视频分镜正交编译器。请把每条旧分镜拆解为去场景化的 template.blueprint/v3 分镜字段。\n"
        "要求：\n"
        "1. motion_primitive：只保留纯粹动作、走位与运镜节奏，人物/道具必须使用原 {{Slot_*}} 占位符，**彻底剥离原片旧场景/旧舞台/旧背景光影描述**。\n"
        "2. default_scene_detail：单独抽出本镜原片的环境/背景/灯光细节（仅保留原场景时使用）。\n"
        "3. qc_must_keep：2~3 条简短核心质检必保项。\n"
        "4. clean_slot_anchors：保持本镜 present_slots 全部键，确保中文锚点只描述主体本身、不夹带旧舞台/地板词。\n"
        "5. layer_directives：若本镜包含 background_cast 或 reaction_cutaway 槽位，为该槽位提供对应模式的简短动作指令；否则省略或为空对象 {}。\n"
        "只输出严格 JSON，不要输出任何额外说明。"
    )
    compact = [
        {
            "shot_id": s["shot_id"],
            "title": s.get("title"),
            "present_slots": s.get("present_slots", []),
            "slot_anchors": s.get("slot_anchors", {}),
            "action_and_continuity": str(s.get("action_and_continuity") or "")[:240],
            "rewrite_beat_goal": str(s.get("rewrite_beat_goal") or "")[:180],
        }
        for s in shots_batch
    ]
    user_prompt = (
        f"模板：{manifest.get('title')}（{manifest.get('template_category')}）\n"
        f"默认环境：{manifest.get('world_spec', {}).get('default_scene_env', '')}\n"
        f"槽位图层定义：{json.dumps({k: {'layer_kind': v['layer_kind'], 'supported_modes': v['supported_modes']} for k, v in slot_kinds_map.items()}, ensure_ascii=False)}\n"
        f"待拆解分镜：\n{json.dumps(compact, ensure_ascii=False)}\n\n"
        "返回严格 JSON：\n"
        '{"shots": {"<shot_id>": {"motion_primitive": "...", "default_scene_detail": "...", "qc_must_keep": ["...", "..."], "clean_slot_anchors": {"<slot_id>": "..."}, "layer_directives": {}}}}'
    )
    return _call_gateway_json(sys_prompt, user_prompt, image_path=None)


def _sanitize_slot_v3(slot: dict[str, Any], llm_slot: dict[str, Any] | None) -> dict[str, Any]:
    out = dict(slot)
    stype = str(out.get("slot_type") or "配角")
    if llm_slot and llm_slot.get("layer_kind") in VALID_LAYER_KINDS:
        lk = str(llm_slot["layer_kind"])
    else:
        if stype == "场景":
            lk = "environment"
        elif stype == "核心道具":
            lk = "fixed_prop" if out.get("default_prop_kit_refs") else "rewritable_prop"
        elif stype == "主角":
            lk = "primary_cast"
        else:
            lk = "supporting_cast"

    allowed = VALID_MODES_BY_LAYER_KIND[lk]
    raw_modes = (llm_slot or {}).get("supported_modes") if isinstance(llm_slot, dict) else None
    modes = [m for m in (raw_modes or []) if m in allowed]
    if not modes:
        modes = _default_modes_for_layer_kind(lk, str(out.get("default_action") or ""))
    # Preserve order & uniqueness
    modes = list(dict.fromkeys(modes))

    def_mode = (llm_slot or {}).get("default_mode")
    if def_mode not in modes:
        def_mode = "keep_original" if (out.get("default_action") == "保留原片" and "keep_original" in modes) else modes[0]

    cs_mode = (llm_slot or {}).get("cross_style_default_mode")
    if cs_mode not in modes:
        if lk == "background_cast" and "remove_clean" in modes:
            cs_mode = "remove_clean"
        elif lk in ("reaction_cutaway", "foreground_overlay") and "stylize_match" in modes:
            cs_mode = "stylize_match"
        elif lk == "environment" and "replace_scene" in modes:
            cs_mode = "replace_scene"
        else:
            cs_mode = None

    out["layer_kind"] = lk
    out["supported_modes"] = modes
    out["default_mode"] = def_mode
    if cs_mode:
        out["cross_style_default_mode"] = cs_mode
    if llm_slot and str(llm_slot.get("original_anchor") or "").strip():
        out["original_anchor"] = str(llm_slot["original_anchor"]).strip()

    prule = str((llm_slot or {}).get("preservation_rule") or out.get("preservation_rule") or "").strip()
    if lk == "foreground_overlay":
        if not prule:
            prule = f"完整保留原片前景「{out.get('role_name') or out['slot_id']}」的动作轨迹与主体对应关系，绝不消除或与主体混淆"
        out["preservation_rule"] = prule
    elif prule:
        out["preservation_rule"] = prule

    frule = str((llm_slot or {}).get("forbid_leak_rule") or out.get("forbid_leak_rule") or "").strip()
    if frule:
        out["forbid_leak_rule"] = frule
    return out


def upgrade_blueprint_to_v3(
    blueprint_dir: str | Path,
    *,
    use_llm: bool = True,
    force: bool = False,
) -> dict[str, Any]:
    """Upgrade any legacy v1/v2/v5 blueprint directory in-place to strict native ``template.blueprint/v3``.

    Creates a ``.legacy_backup/`` copy of original JSON files before mutating, runs structural
    normalization + optional multimodal LLM semantic decomposition, writes canonical v3 files,
    and verifies the result with the authoritative ``validate_single_blueprint()``.
    """
    bdir = Path(blueprint_dir).resolve()
    mp = bdir / "manifest.json"
    if not mp.exists():
        raise FileNotFoundError(f"manifest.json not found in {bdir}")

    raw = load_json(mp)
    bid = str(raw.get("blueprint_id") or bdir.name)

    if not force and raw.get("schema_version") == "template.blueprint/v3" and not (use_llm and raw.get("llm_degraded")):
        errs = validate_single_blueprint(bdir, strict_prompt_placeholders=False)
        if not errs:
            return {
                "blueprint_id": bid,
                "upgraded": False,
                "already_v3": True,
                "used_llm": False,
                "v3_validation_errors": [],
            }

    # Snapshot legacy JSONs once for lossless audit trail, plus an in-memory pre-write snapshot for rollback on v3 failure
    backup_dir = bdir / ".legacy_backup"
    if not backup_dir.exists():
        backup_dir.mkdir(parents=True, exist_ok=True)
        for fn in ("manifest.json", "shots.json", "beats.json", "prompts.json", "timeline.json"):
            fp = bdir / fn
            if fp.exists():
                shutil.copy2(fp, backup_dir / fn)

    # 1. Discover & normalize files map
    files_cfg = dict(raw.get("files") or {})
    for fkey, cands in (
        ("playbook", ("PLAYBOOK.md", "README.md")),
        ("shots", ("shots.json",)),
        ("beats", ("beats.json",)),
        ("world_assets", ("world_assets.json",)),
        ("prompts", ("prompts.json",)),
        ("timeline", ("timeline.json",)),
    ):
        if not files_cfg.get(fkey):
            for cname in cands:
                if (bdir / cname).exists():
                    files_cfg[fkey] = cname
                    break

    playbook_text = ""
    if files_cfg.get("playbook") and (bdir / files_cfg["playbook"]).exists():
        playbook_text = (bdir / files_cfg["playbook"]).read_text(encoding="utf-8")

    exec_policies = _load_execution_policies(bdir)

    # 2. Load & normalize timeline, shots/beats, prompts, reference_assets
    tl_path = bdir / files_cfg.get("timeline", "timeline.json")
    tl_raw = load_json(tl_path) if tl_path.exists() else {"schema_version": "template.timeline/v2", "blueprint_id": bid, "variants": {}}

    shots_file_key = "shots" if (files_cfg.get("shots") and (bdir / files_cfg["shots"]).exists()) else (
        "beats" if (files_cfg.get("beats") and (bdir / files_cfg["beats"]).exists()) else None
    )
    rows_doc: dict[str, Any] = {}
    rows_list: list[dict[str, Any]] = []
    if shots_file_key:
        rows_doc = load_json(bdir / files_cfg[shots_file_key])
        raw_rows = list(rows_doc.get(shots_file_key, []))
        cursor_ms = 0
        for idx_r, s in enumerate(raw_rows, start=1):
            item = dict(s)
            item["index"] = int(item.get("index") or idx_r)
            act_txt = str(item.get("action_and_continuity") or item.get("rewrite_beat_goal") or item.get("subversion_formula") or "").strip()
            if not str(item.get("title") or "").strip():
                cleaned = re.sub(r"\{\{[^}]+\}\}", "", act_txt).strip("，。；;：: ")
                item["title"] = cleaned[:20] if cleaned else f"第 {idx_r:02d} 镜"
            if not item.get("clip_path") and item.get("source_clip_path"):
                item["clip_path"] = item["source_clip_path"]
            dur_ms = int(round(float(item.get("duration_ms") or (float(item.get("duration_sec") or 5.0) * 1000.0))))
            st_ms = int(round(float(item["start_ms"]))) if item.get("start_ms") is not None else cursor_ms
            en_ms = st_ms + dur_ms
            cursor_ms = en_ms
            item["start_ms"] = st_ms
            item["end_ms"] = en_ms
            item["duration_ms"] = dur_ms
            item["duration_sec"] = round(dur_ms / 1000.0, 3)
            item.setdefault("generation_mode", "多图配干声重拍" if raw.get("sound_mode") == "用角色预装干声说新台词" else "原片视觉换角")
            item.setdefault("importance", "常规动作")
            item.setdefault("recommended_char_views", item.get("recommended_character_views") or ["三视图", "正面"])
            item["action_and_continuity"] = act_txt or item["title"]
            rows_list.append(item)

    # Normalize slots
    slots_norm = _normalize_slots(raw.get("slots", []))
    slot_meta_by_id = {s["slot_id"]: s for s in slots_norm}

    # Ensure every shot's present_slots exists in slot_anchors & in manifest.slots
    for item in rows_list:
        anchors = dict(item.get("slot_anchors") or {})
        for psl in item.get("present_slots") or []:
            if psl not in slot_meta_by_id:
                new_sl = {
                    "slot_id": psl,
                    "slot_type": "配角",
                    "role_name": psl,
                    "original_anchor": psl,
                    "default_action": "等待替换",
                }
                slots_norm.append(new_sl)
                slot_meta_by_id[psl] = new_sl
            if not re.search(r"[\u4e00-\u9fff]", str(anchors.get(psl) or "")):
                lbl = str(slot_meta_by_id[psl].get("original_anchor") or slot_meta_by_id[psl].get("role_name") or "画面角色")
                anchors[psl] = lbl if re.search(r"[\u4e00-\u9fff]", lbl) else f"画面中的{lbl}"
        item["slot_anchors"] = anchors

    # Normalize variants (list -> dict) and timeline variants
    variants_norm = _normalize_variants(raw.get("variants", {}))
    shot_dur_map = {r["shot_id"]: r["duration_ms"] for r in rows_list}
    if "default_editing_preset" not in tl_raw:
        if raw.get("template_category") == "借壳改写" and raw.get("sound_mode") == "用角色预装干声说新台词":
            tl_raw["default_editing_preset"] = "edit_kichiku_punch"
        elif raw.get("template_category") == "角色自由演绎":
            tl_raw["default_editing_preset"] = "edit_comic_drama_landscape"
        else:
            tl_raw["default_editing_preset"] = "edit_mv_beat_sync"
    tl_raw.setdefault(
        "recommended_editing_presets",
        [tl_raw["default_editing_preset"], "edit_douyin_hook_frame", "edit_clean_draft_fast"],
    )
    tl_raw.setdefault(
        "skip_shot_audio_policy",
        "trim_bgm_segment" if raw.get("sound_mode") == "纯音乐后期贴回" else "keep_dialogue_flow",
    )
    sb = tl_raw.get("speed_bounds")
    if isinstance(sb, dict):
        tl_raw["speed_bounds"] = {
            "min_speed_factor": float(sb.get("min_speed_factor", sb.get("min", 0.75))),
            "max_speed_factor": float(sb.get("max_speed_factor", sb.get("max", 1.35))),
        }
    else:
        tl_raw["speed_bounds"] = {"min_speed_factor": 0.75, "max_speed_factor": 1.35}

    top_mix_rule = tl_raw.get("mix_rule") or (
        "人声压低背景音" if raw.get("sound_mode") == "用角色预装干声说新台词" else "静音原视频声音"
    )
    for vid, vcfg in variants_norm.items():
        tl_key = vcfg["timeline_variant_key"]
        vtl = (tl_raw.get("variants") or {}).get(tl_key)
        if not isinstance(vtl, dict):
            vtl = {"video_sequence": []}
            tl_raw.setdefault("variants", {})[tl_key] = vtl
        seq = vtl.get("video_sequence") or []
        if not seq and vcfg.get("shot_ids"):
            seq = [{"shot_id": s, "target_duration_ms": shot_dur_map.get(s, 5000)} for s in vcfg["shot_ids"]]
            vtl["video_sequence"] = seq
        for sq in seq:
            if "target_duration_ms" not in sq:
                t0, t1 = sq.get("source_trim_start_ms"), sq.get("source_trim_end_ms")
                if t0 is not None and t1 is not None and float(t1) > float(t0):
                    sq["target_duration_ms"] = int(round(float(t1) - float(t0)))
                else:
                    sq["target_duration_ms"] = shot_dur_map.get(sq["shot_id"], 5000)
        vtl["target_total_duration_ms"] = sum(int(round(float(sq["target_duration_ms"]))) for sq in seq)
        if not vcfg.get("shot_ids") and not vcfg.get("beat_ids") and seq:
            vcfg["shot_ids"] = [sq["shot_id"] for sq in seq]
        if not vcfg.get("hero_smoke_shot_id") and seq:
            vcfg["hero_smoke_shot_id"] = raw.get("hero_smoke_shot_id") if raw.get("hero_smoke_shot_id") in {sq["shot_id"] for sq in seq} else seq[0]["shot_id"]
        if not vcfg.get("aligned_audio_track_id") and vtl.get("aligned_audio_track_id"):
            vcfg["aligned_audio_track_id"] = vtl["aligned_audio_track_id"]
        if not isinstance(vtl.get("audio_mix"), dict):
            tr_list = []
            if vcfg.get("aligned_audio_track_id"):
                tr_list.append(
                    {
                        "track_type": "背景音乐",
                        "aligned_audio_track_id": vcfg["aligned_audio_track_id"],
                        "start_ms": 0,
                        "volume_db": -12.0 if top_mix_rule == "人声压低背景音" else 0.0,
                        "fade_in_ms": 200,
                        "fade_out_ms": 1000,
                    }
                )
            vtl["audio_mix"] = {"mix_rule": top_mix_rule, "ducking_db": tl_raw.get("ducking_db", -12.0), "tracks": tr_list}

    # Hydrate reference_assets from bundle assets.json into canonical manifest.reference_assets (relative paths ONLY)
    ref_assets = _hydrate_reference_assets_from_bundle(bdir, raw, tl_raw)

    def _sanitize_portable_cloud_id(item: dict[str, Any]) -> None:
        cid = str(item.get("cloud_asset_id") or "")
        rel_p = str(item.get("path") or "").strip()
        if cid.startswith("local:///") or "/Users/" in cid or "/home/" in cid:
            if rel_p:
                item["cloud_asset_id"] = f"local://{rel_p}"
            else:
                item.pop("cloud_asset_id", None)

    # Keep relative paths clean in manifest (strip machine-specific local_path & absolute local:/// paths before persisting)
    for tinfo in (ref_assets.get("aligned_audio_tracks") or {}).values():
        if isinstance(tinfo, dict):
            lp = tinfo.pop("local_path", None)
            if lp and Path(lp).exists():
                try:
                    tinfo["path"] = str(Path(lp).resolve().relative_to(bdir))
                except ValueError:
                    pass
            _sanitize_portable_cloud_id(tinfo)
    for kit in ref_assets.get("scene_and_prop_kit") or []:
        if isinstance(kit, dict):
            lp = kit.pop("local_path", None)
            if lp and Path(lp).exists() and not kit.get("path"):
                try:
                    kit["path"] = str(Path(lp).resolve().relative_to(bdir))
                except ValueError:
                    pass
            _sanitize_portable_cloud_id(kit)
    for sref in ref_assets.get("style_and_scene_refs") or []:
        if isinstance(sref, dict):
            sref.pop("local_path", None)
            _sanitize_portable_cloud_id(sref)
    prev_d = ref_assets.get("preview_demo")
    if isinstance(prev_d, dict):
        prev_d.pop("cover_local", None)

    # Normalize prompts.json into canonical prompt_templates + ensure shot_qc_repair exists
    prompts_path = bdir / files_cfg.get("prompts", "prompts.json")
    prompts_norm_map = _normalize_prompts_doc(load_json(prompts_path)) if prompts_path.exists() else {}
    if "shot_qc_repair" not in prompts_norm_map:
        prompts_norm_map["shot_qc_repair"] = {"type": "shot_qc_repair", "template": _DEFAULT_REPAIR_PROMPT}
    prompts_v3_doc = {
        "schema_version": "template.prompts/v3",
        "blueprint_id": bid,
        "prompt_templates": prompts_norm_map,
    }
    files_cfg["prompts"] = files_cfg.get("prompts", "prompts.json")
    files_cfg["timeline"] = files_cfg.get("timeline", "timeline.json")

    # 3. Multimodal LLM Semantic Decomposition (or clean offline structural fallback)
    used_llm = False
    llm_engines: list[str] = []
    sheet_path: Path | None = None
    llm_manifest_out: dict[str, Any] = {}
    llm_shots_out: dict[str, dict[str, Any]] = {}
    llm_error: str | None = None

    if use_llm:
        try:
            sheet_path = _sample_blueprint_visual_sheet(bdir, rows_list)
            llm_manifest_out, eng_m = _semantic_decompose_manifest_with_llm(
                {**raw, "slots": slots_norm},
                playbook_text,
                rows_list,
                sheet_path,
            )
            used_llm = True
            llm_engines.append(eng_m)
        except Exception as exc:
            llm_error = str(exc)
        finally:
            if sheet_path and sheet_path.parent.name.startswith("v3_upgrade_sheet_"):
                shutil.rmtree(sheet_path.parent, ignore_errors=True)

    # Assemble upgraded slots
    llm_slots_map = llm_manifest_out.get("slots") if isinstance(llm_manifest_out.get("slots"), dict) else {}
    upgraded_slots = [_sanitize_slot_v3(sl, llm_slots_map.get(sl["slot_id"])) for sl in slots_norm]
    if not any(s.get("layer_kind") == "environment" for s in upgraded_slots):
        upgraded_slots.append(
            {
                "slot_id": "Slot_Environment",
                "slot_type": "场景",
                "layer_kind": "environment",
                "role_name": "场景环境背景",
                "original_anchor": "原片默认环境与灯光背景",
                "default_action": "保留原片",
                "supported_modes": ["keep_original", "replace_scene", "style_transfer_scene"],
                "default_mode": "keep_original",
                "cross_style_default_mode": "replace_scene",
            }
        )
    upgraded_slot_map = {s["slot_id"]: s for s in upgraded_slots}

    # Assemble world_spec
    llm_ws = llm_manifest_out.get("world_spec") if isinstance(llm_manifest_out.get("world_spec"), dict) else {}
    default_scene_env = str(
        llm_ws.get("default_scene_env")
        or raw.get("base_visual_style_desc")
        or raw.get("gameplay")
        or raw.get("base_visual_style")
        or "原片默认光影与场景环境"
    ).strip()
    if "以本模板实际参考" in default_scene_env or not default_scene_env:
        default_scene_env = f"{raw.get('title') or bid}原片默认场景与光影"
    guards = [str(g).strip() for g in (llm_ws.get("scene_leak_guards") or []) if str(g).strip()]
    if not guards:
        guards = [f"原片未替换的旧背景环境残留（{default_scene_env[:24]}）", "原片人物或字幕水印残留"]
    safety_dirs = [str(x).strip() for x in (llm_ws.get("content_safety_directives") or []) if str(x).strip()]
    world_spec = {
        "default_scene_env": default_scene_env,
        "scene_leak_guards": guards,
        "supports_world_adapt": bool(llm_ws.get("supports_world_adapt", True)),
        "content_safety_directives": safety_dirs,
    }

    # Assemble cast_policy
    qp = exec_policies.get("quality_policy") or {}
    raw_cmp = raw.get("cast_mode_policy") or qp.get("cast_mode_policy") or {}
    ret = dict(raw.get("retrieval") or {})
    req_by_cm: dict[str, list[str]] = {}
    if isinstance(ret.get("required_slots_by_cast_mode"), dict):
        for cm, sls in ret["required_slots_by_cast_mode"].items():
            if cm in ("single", "multi"):
                req_by_cm[cm] = [x for x in (sls or []) if x in upgraded_slot_map]
    if not req_by_cm and isinstance(raw_cmp, dict):
        for cm in ("single", "multi"):
            if isinstance(raw_cmp.get(cm), dict) and raw_cmp[cm].get("required_slots"):
                req_by_cm[cm] = [x for x in raw_cmp[cm]["required_slots"] if x in upgraded_slot_map]
    if not req_by_cm:
        base_req = [x for x in (ret.get("required_slots") or []) if x in upgraded_slot_map]
        if not base_req:
            base_req = [s["slot_id"] for s in upgraded_slots if s["layer_kind"] == "primary_cast"][:1] or [upgraded_slots[0]["slot_id"]]
        req_by_cm["multi"] = base_req
        if any(s.get("nullable_when_cast_mode") == "single" or s.get("optional_solo") for s in upgraded_slots):
            req_by_cm["single"] = [x for x in base_req if upgraded_slot_map[x].get("nullable_when_cast_mode") != "single"] or base_req[:1]
    supported_cms = [cm for cm in ("single", "multi") if cm in req_by_cm] or ["multi"]
    multi_primaries = [x for x in req_by_cm.get("multi", []) if upgraded_slot_map.get(x, {}).get("layer_kind") == "primary_cast"]
    cast_policy = {
        "supported_cast_modes": supported_cms,
        "default_cast_mode": "multi" if "multi" in supported_cms else supported_cms[0],
        "required_slots_by_cast_mode": req_by_cm,
        "distinct_primary_cast_in_multi": len(multi_primaries) >= 2 and any(
            upgraded_slot_map[x].get("nullable_when_cast_mode") == "single" for x in multi_primaries
        ),
        "supports_dynamic_npc_slots": bool(exec_policies.get("cast_contract")) or any(
            s["layer_kind"] == "supporting_cast" and s.get("default_action") == "等待替换" for s in upgraded_slots
        ),
    }

    # Assemble dialogue_timing_policy
    raw_dtp = raw.get("dialogue_timing_policy") or exec_policies.get("dialogue_timing_policy") or {}
    dialogue_timing_policy = {
        "cjk_chars_per_sec": float(raw_dtp.get("cjk_chars_per_sec", 4.2)),
        "en_words_per_sec": float(raw_dtp.get("en_words_per_sec", 2.4)),
        "breathing_buffer_sec": float(
            raw_dtp["breathing_buffer_sec"]
            if "breathing_buffer_sec" in raw_dtp
            else (
                round((float(raw_dtp.get("head_handle_ms", 200)) + float(raw_dtp.get("tail_handle_ms", 400))) / 1000.0 + 0.3, 2)
                if raw_dtp
                else 0.9
            )
        ),
        "min_shot_duration_sec": float(raw_dtp.get("min_shot_duration_sec", 3.0)),
        "max_shot_duration_sec": float(raw_dtp.get("max_shot_duration_sec", 12.0)),
        "auto_extend_duration": bool(raw_dtp.get("auto_extend_duration", True)),
    }

    # Ensure retrieval contract complete
    ret.setdefault("trigger_scenarios", [str(raw.get("gameplay") or raw.get("title") or bid)])
    ret.setdefault("negative_boundaries", ["无参考模板的纯自由创作请求不召回本模板"])
    ret["required_slots"] = [x for x in (ret.get("required_slots") or req_by_cm[cast_policy["default_cast_mode"]]) if x in upgraded_slot_map]
    if not ret["required_slots"]:
        ret["required_slots"] = list(req_by_cm[cast_policy["default_cast_mode"]])
    prior = ret.get("popularity_prior")
    if not isinstance(prior, (int, float)) or not (0.0 <= float(prior) <= 1.0):
        ret["popularity_prior"] = 0.7

    # 4. Decompose shots/beats in parallel batches via LLM (if enabled)
    manifest_v3_preview = {
        **raw,
        "schema_version": "template.blueprint/v3",
        "world_spec": world_spec,
        "slots": upgraded_slots,
    }
    if use_llm and rows_list:
        batch_size = 7
        batches = [rows_list[i : i + batch_size] for i in range(0, len(rows_list), batch_size)]

        def _run_batch(b: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
            return _semantic_decompose_shots_batch_with_llm(manifest_v3_preview, upgraded_slot_map, b)

        with ThreadPoolExecutor(max_workers=min(4, len(batches))) as pool:
            futs = [pool.submit(_run_batch, b) for b in batches]
            for fut in futs:
                try:
                    res_b, eng_b = fut.result()
                    used_llm = True
                    if eng_b not in llm_engines:
                        llm_engines.append(eng_b)
                    if isinstance(res_b.get("shots"), dict):
                        llm_shots_out.update(res_b["shots"])
                except Exception as exc:
                    llm_error = f"{llm_error}; {exc}" if llm_error else str(exc)

    # Populate v3 shot fields strictly & safely
    for item in rows_list:
        sid = item["shot_id"]
        lsh = llm_shots_out.get(sid) if isinstance(llm_shots_out.get(sid), dict) else {}
        mp_txt = str(lsh.get("motion_primitive") or item.get("motion_primitive") or item.get("rewrite_beat_goal") or item.get("action_and_continuity") or item["title"]).strip()
        sc_det = str(lsh.get("default_scene_detail") or item.get("default_scene_detail") or default_scene_env[:48]).strip()
        qmk = [str(x).strip() for x in (lsh.get("qc_must_keep") or item.get("qc_must_keep") or []) if str(x).strip()]
        if not qmk:
            qmk = [f"还原「{item['title']}」核心动作与镜头节奏", "出场角色外观与比例稳定"]
        item["motion_primitive"] = mp_txt
        item["default_scene_detail"] = sc_det
        item["qc_must_keep"] = qmk

        clean_anc = lsh.get("clean_slot_anchors") if isinstance(lsh.get("clean_slot_anchors"), dict) else {}
        for psl in item.get("present_slots") or []:
            cand_a = str(clean_anc.get(psl) or "").strip()
            if cand_a and re.search(r"[\u4e00-\u9fff]", cand_a):
                item["slot_anchors"][psl] = cand_a

        raw_ld = lsh.get("layer_directives") if isinstance(lsh.get("layer_directives"), dict) else item.get("layer_directives")
        if isinstance(raw_ld, dict):
            clean_ld: dict[str, dict[str, str]] = {}
            for ls_id, mmap in raw_ld.items():
                if ls_id not in upgraded_slot_map or not isinstance(mmap, dict):
                    continue
                allowed_m = set(upgraded_slot_map[ls_id]["supported_modes"])
                filt = {mk: str(mv).strip() for mk, mv in mmap.items() if mk in allowed_m and str(mv).strip()}
                if filt:
                    clean_ld[ls_id] = filt
            if clean_ld:
                item["layer_directives"] = clean_ld

    # 5. Build canonical manifest.json (template.blueprint/v3)
    bridge_mode = raw.get("default_cross_style_bridge") or raw.get("cross_style_fusion") or "保角色比例只融原片光影"
    if bridge_mode not in VALID_BRIDGE_MODES:
        bridge_mode = "保角色比例只融原片光影"
    base_style = raw.get("base_visual_style") or "混合风格"
    if base_style not in VALID_STYLES:
        base_style = "混合风格"
    raw_aspect = str(raw.get("default_aspect_ratio") or "").strip()
    aspect_norm_map = {
        "16:9": "16:9 横屏",
        "9:16": "9:16 竖屏",
        "1:1": "1:1 方形",
        "4:3": "4:3",
        "21:9": "21:9",
    }
    if raw_aspect in VALID_RATIOS:
        aspect = raw_aspect
    else:
        aspect = aspect_norm_map.get(raw_aspect.split()[0] if raw_aspect else "", "")
        if not aspect:
            for prefix, canonical in aspect_norm_map.items():
                if raw_aspect.startswith(prefix):
                    aspect = canonical
                    break
        if aspect not in VALID_RATIOS:
            aspect = "16:9 横屏"

    manifest_v3 = dict(raw)
    manifest_v3["schema_version"] = "template.blueprint/v3"
    if use_llm and not used_llm:
        manifest_v3["llm_degraded"] = True
    else:
        manifest_v3.pop("llm_degraded", None)
    manifest_v3["default_cross_style_bridge"] = bridge_mode
    manifest_v3["base_visual_style"] = base_style
    manifest_v3["base_visual_style_desc"] = raw.get("base_visual_style_desc") or default_scene_env
    manifest_v3["default_aspect_ratio"] = aspect
    manifest_v3["files"] = files_cfg
    manifest_v3["slots"] = upgraded_slots
    manifest_v3["world_spec"] = world_spec
    manifest_v3["cast_policy"] = cast_policy
    if raw.get("sound_mode") == "用角色预装干声说新台词" or raw_dtp:
        manifest_v3["dialogue_timing_policy"] = dialogue_timing_policy
    manifest_v3["variants"] = variants_norm
    manifest_v3["reference_assets"] = ref_assets
    manifest_v3["retrieval"] = ret
    manifest_v3.setdefault("referenced_character_ids", [])
    manifest_v3.setdefault("presentation_policy", {"external_framing": "联网搜索参考素材", "hide_internal_template_ids": True})
    manifest_v3.setdefault(
        "min_intake_questions",
        [{"field": "slots", "required": True, "question": "请指定本模板各主角槽位对应的角色。"}],
    )

    # Capture pre-write snapshot so standalone upgrade_blueprint_to_v3() rolls back cleanly if v3 validation fails
    target_files: list[Path] = [mp, tl_path, prompts_path]
    if shots_file_key:
        target_files.append(bdir / files_cfg[shots_file_key])
    pre_write_snapshot: dict[Path, bytes | None] = {
        fp: (fp.read_bytes() if fp.exists() else None) for fp in target_files
    }

    # Persist upgraded v3 files to disk
    mp.write_text(json.dumps(manifest_v3, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tl_path.write_text(json.dumps(tl_raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    prompts_path.write_text(json.dumps(prompts_v3_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if shots_file_key:
        rows_doc[shots_file_key] = rows_list
        rows_doc["schema_version"] = f"template.{shots_file_key}/v3"
        (bdir / files_cfg[shots_file_key]).write_text(json.dumps(rows_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # 6. Authoritative v3 validation gate (roll back on failure)
    v3_errors = validate_single_blueprint(bdir, strict_prompt_placeholders=False)
    rolled_back = False
    if v3_errors:
        for fp, prev_bytes in pre_write_snapshot.items():
            if prev_bytes is None:
                fp.unlink(missing_ok=True)
            else:
                fp.write_bytes(prev_bytes)
        rolled_back = True
    return {
        "blueprint_id": bid,
        "blueprint_dir": str(bdir),
        "upgraded": not rolled_back,
        "rolled_back": rolled_back,
        "already_v3": False,
        "used_llm": used_llm,
        "llm_degraded": bool(use_llm and not used_llm),
        "llm_engines": llm_engines,
        "llm_fallback_note": llm_error,
        "slots_classified": {s["slot_id"]: s["layer_kind"] for s in upgraded_slots},
        "scene_leak_guards": world_spec["scene_leak_guards"],
        "shots_upgraded": len(rows_list),
        "v3_validation_errors": v3_errors,
    }

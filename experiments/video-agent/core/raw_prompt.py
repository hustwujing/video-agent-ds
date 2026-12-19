"""Source a2c5188 raw shot binding; uses the exact existing reference index."""
from __future__ import annotations
import re
from typing import Any
from shared.runtime_config import value
from .shot_compiler import (_BINDING_HEADER, _VIDEO_TAG, _classify_ref_role,
    _strip_multiline_speaker_prefixes, format_ref_audio_binding,
    format_ref_image_binding, is_character_sheet, is_concrete_ref)

_IMG_TAG_RE = re.compile(r"\[\s*参考图\s*(\d+)\s*\]")

_AUD_TAG_RE = re.compile(r"\[\s*参考音频\s*(\d+)\s*\]")

_SEMANTIC_TOKEN_RE = re.compile(r"@([\w.-]+)\{\s*([^{}]*?)\s*\}")

_SEMANTIC_TOKEN_PAREN_INNER = r"(?:[^()（）\n@{}]|[（(][^()（）\n@{}]{1,16}[）)]){1,24}"
_SLOT_ID_PREFIX_RE = re.compile(r'^Slot_[A-Za-z0-9_]+$', re.IGNORECASE)

_SEMANTIC_TOKEN_BIND_RE = re.compile(
    _SEMANTIC_TOKEN_RE.pattern + rf"(?:([（(])({_SEMANTIC_TOKEN_PAREN_INNER})([）)]))?"
)

def _clean_slot_prefix_from_dialogue_line(line: str) -> str:
    """Ensure raw slot IDs (e.g. 'Slot_Host：' or '钟离：Slot_Host：') never leak into compiled dialogue cues."""
    s = str(line or "").strip()
    if not s:
        return ""
    m = re.match(r"^([^：:\n]{1,24})[：:]\s*(.+)$", s)
    if not m:
        return s
    first = m.group(1).strip()
    rest = m.group(2).strip()
    if _SLOT_ID_PREFIX_RE.match(first):
        return re.sub(r'^(?:Slot_[A-Za-z0-9_]+[：:]\s*)+', '', rest, flags=re.IGNORECASE)
    m2 = re.match(r"^(Slot_[A-Za-z0-9_]+)[：:]\s*(.+)$", rest, re.IGNORECASE)
    if m2:
        return f"{first}：{m2.group(2).strip()}"
    return s

def thin_bind_raw_prompt(
    shot: dict[str, Any],
    state: dict[str, Any] | None = None,
    raw_prompt: str | None = None,
) -> tuple[str, dict[str, Any]]:
    """Prepend authoritative 1-based ref header, resolve semantic tokens verbatim, and apply concise tail guardrails.

    Supported semantic tokens in ``raw_prompt``:
      - ``@img{<slot_id|pack_id|name|scene_ref|design:<id>|upload:<id>|...>}`` -> ``[参考图N]``
      - ``@audio{<slot_id|pack_id|name|upload:<id>|audio_id>}`` -> ``[参考音频M]``
      - ``@video{ref_clip}`` -> ``[参考视频1]`` (when a reference video clip is actually attached)
    Unresolvable tokens reject compilation before publication or provider submission.
    """
    spec = shot.get("shot_spec") if isinstance(shot.get("shot_spec"), dict) else {}
    prose_input = raw_prompt if raw_prompt is not None else spec.get('raw_prompt') or shot.get('raw_prompt') or ''
    if not isinstance(prose_input, str) or len(prose_input.encode()) > value('SCRIPT_WRITER_FIELD_BYTES'):
        raise ValueError('单镜原文超过字节上限')
    if len(shot.get('ref_images') or []) > 100 or len(shot.get('ref_audios') or []) > 100:
        raise ValueError('单镜素材引用超过上限')
    designs_by_id = {
        str(d["design_id"]): d
        for d in ((state or {}).get("design_image_stage") or [])
        if isinstance(d, dict) and d.get("design_id")
    }
    concrete_refs = [r for r in (shot.get("ref_images") or []) if is_concrete_ref(r)]
    has_clip = bool(shot.get("source_clip_local") or shot.get("source_clip_asset_id") or shot.get("uploaded_clip_url"))
    if "audio_enabled" in spec:
        audio_enabled = bool(spec.get("audio_enabled"))
    else:
        _p_params = ((shot.get("adapter_routes") or {}).get("primary") or {}).get("params") or {}
        route_sound = _p_params.get("sound") if "sound" in _p_params else _p_params.get("supports_audio")
        audio_enabled = bool(route_sound) if route_sound is not None else bool(shot.get("ref_audios"))
    concrete_auds = (
        [a for a in (shot.get("ref_audios") or []) if is_concrete_ref(a) and not a.get("inactive_for_shot")]
        if audio_enabled
        else []
    )

    pack_to_slots: dict[str, list[str]] = {}
    pack_to_names: dict[str, set[str]] = {}
    slot_to_names: dict[str, str] = {}
    for sl, entries in (spec.get("slot_bindings") or {}).items():
        sl_s = str(sl).strip()
        names_for_sl: list[str] = []
        for e in (entries or []):
            if not isinstance(e, dict):
                continue
            pid = str(e.get("pack_id") or "").strip()
            nm = str(e.get("name") or "").strip()
            if pid and sl_s:
                if sl_s not in pack_to_slots.get(pid, []):
                    pack_to_slots.setdefault(pid, []).append(sl_s)
            if pid and nm:
                pack_to_names.setdefault(pid, set()).add(nm)
            if nm and nm not in names_for_sl:
                names_for_sl.append(nm)
        if sl_s and names_for_sl:
            slot_to_names[sl_s] = "与".join(names_for_sl)
            slot_to_names[sl_s.lower()] = slot_to_names[sl_s]

    for bc in ((state or {}).get("bound_characters") or []):
        if not isinstance(bc, dict):
            continue
        pid = str(bc.get("pack_id") or "").strip()
        cn = str(bc.get("canonical_name") or "").strip()
        if pid and cn:
            pack_to_names.setdefault(pid, set()).add(cn)
        sids = list(bc.get("slot_ids") or ([bc["slot_id"]] if bc.get("slot_id") else []))
        for sl in sids:
            sl_s = str(sl or "").strip()
            if not sl_s:
                continue
            if pid and sl_s not in pack_to_slots.get(pid, []):
                pack_to_slots.setdefault(pid, []).append(sl_s)
            if cn and sl_s not in slot_to_names:
                slot_to_names[sl_s] = cn
                slot_to_names[sl_s.lower()] = cn

    scene_ref_keys = spec.get("scene_ref_keys") or (state or {}).get("scene_ref_keys") or {}
    img_idxs_by_key: dict[str, list[int]] = {}
    scene_count = 0
    scene_indices = []
    for idx, r in enumerate(concrete_refs, start=1):
        keys: set[str] = set()
        pid = str(r.get("pack_id") or "").strip()
        if pid:
            keys.add(pid)
            keys.update(pack_to_slots.get(pid, []))
            keys.update(pack_to_names.get(pid, set()))
        sr = str(r.get("stage_ref") or "").strip()
        d_obj = designs_by_id.get(sr.removeprefix("design:")) if sr.startswith("design:") else {}
        if sr:
            keys.add(sr)
            if sr.startswith("design:"):
                did = sr.removeprefix("design:")
                keys.add(did)
                if (d_obj or {}).get("title"):
                    keys.add(str(d_obj["title"]).strip())
                rp_list: list[str] = []
                rp_one = str(r.get("replaces_pack_id") or (d_obj or {}).get("replaces_pack_id") or "").strip()
                if rp_one:
                    rp_list.append(rp_one)
                for rp_item in (r.get("replaces_pack_ids") or (d_obj or {}).get("replaces_pack_ids") or []):
                    if str(rp_item or "").strip():
                        rp_list.append(str(rp_item).strip())
                for rp_id in rp_list:
                    keys.add(rp_id)
                    keys.update(pack_to_slots.get(rp_id, []))
                    keys.update(pack_to_names.get(rp_id, set()))
        for field in ("slot_id", "owner_name", "canonical_name", "upload_id", "ref_key", "label", "asset_code", "frame_id", "research_image_id", "ref_token"):
            val = str(r.get(field) or "").strip()
            if val:
                keys.add(val)
                if field == "upload_id":
                    keys.add(f"upload:{val}")
                elif field == "frame_id":
                    keys.add(f"frame:{val}")
                elif field == "research_image_id":
                    keys.add(f"research_img:{val}")
        role = _classify_ref_role(r, designs_by_id)
        if role == "scene":
            scene_indices.append(idx)
        if role == "scene" or str(r.get("layer_role") or "").lower() in ("scene", "scene_anchor") or r.get("kind") in ("scene_or_style_ref", "scene_direction_view"):
            scene_count += 1
            keys.update({"scene", "scene_ref", "场景", "场景参考图", f"scene_{scene_count}", f"scene_ref_{scene_count}"})
            if isinstance(scene_ref_keys, dict):
                for rkey, target in scene_ref_keys.items():
                    if not target or target in (r.get("upload_id"), r.get("local_path"), sr):
                        keys.add(str(rkey).strip())
        elif role == "prop":
            keys.update({"prop", "prop_ref"})
        elif role == "style":
            keys.update({"style", "style_ref"})
        for k in keys:
            if not k:
                continue
            img_idxs_by_key.setdefault(k, []).append(idx)
            img_idxs_by_key.setdefault(k.lower(), []).append(idx)

    aud_idx_by_key: dict[str, int] = {}
    for aidx, a in enumerate(concrete_auds, start=1):
        akeys: set[str] = set()
        pid = str(a.get("pack_id") or "").strip()
        if pid:
            akeys.add(pid)
            akeys.update(pack_to_slots.get(pid, []))
            akeys.update(pack_to_names.get(pid, set()))
        for field in ("canonical_name", "owner_name", "upload_id", "audio_id", "asset_code"):
            val = str(a.get(field) or "").strip()
            if val:
                akeys.add(val)
                if field == "upload_id":
                    akeys.add(f"upload:{val}")
        for k in akeys:
            if not k:
                continue
            aud_idx_by_key.setdefault(k, aidx)
            aud_idx_by_key.setdefault(k.lower(), aidx)

    src_text = str(raw_prompt if raw_prompt is not None else (spec.get("raw_prompt") or shot.get("raw_prompt") or ""))
    prose = _BINDING_HEADER.sub("", src_text)
    prose = re.sub(r"^【当前实绑参考索引】[\s\S]*?(?:\n\n|\Z)", "", prose).strip()
    raw_hardcoded = (
        _IMG_TAG_RE.findall(prose) + _AUD_TAG_RE.findall(prose) + _VIDEO_TAG.findall(prose)
    )
    unresolved: list[str] = []
    resolved_imgs: set[int] = set()
    resolved_auds: set[int] = set()

    def _bind_tokens_in_text(text_in: str) -> str:
        def _replace_tok(m: re.Match[str]) -> str:
            kind = m.group(1)
            key = m.group(2).strip()
            open_p, inner_p, close_p = m.group(3) or "", m.group(4) or "", m.group(5) or ""
            paren_suffix = f"{open_p}{inner_p}{close_p}" if open_p else ""
            raw_tok = f"@{kind}{{{key}}}"
            if kind not in ("img", "audio", "video"):
                if key.lower() not in img_idxs_by_key:
                    if kind.lower() not in img_idxs_by_key:
                        unresolved.append(raw_tok)
                        return inner_p or slot_to_names.get(key.lower()) or slot_to_names.get(kind.lower()) or key or kind
                    key = kind
                kind = "img"
            if not key:
                unresolved.append(raw_tok)
                return inner_p if (kind == "img" and inner_p) else ""
            if kind == "img":
                idxs = img_idxs_by_key.get(key) or img_idxs_by_key.get(key.lower())
                if idxs:
                    uniq = list(dict.fromkeys(idxs))
                    resolved_imgs.update(uniq)
                    return "、".join(f"[参考图{i}]" for i in uniq) + paren_suffix
                unresolved.append(raw_tok)
                if inner_p:
                    return inner_p
                return slot_to_names.get(key) or slot_to_names.get(key.lower()) or ""
            if kind == "audio":
                aidx = aud_idx_by_key.get(key) or aud_idx_by_key.get(key.lower())
                if aidx is not None:
                    resolved_auds.add(aidx)
                    return f"[参考音频{aidx}]{paren_suffix}"
                unresolved.append(raw_tok)
                if inner_p and not any(kw in inner_p for kw in ("干声", "音频", "音色")):
                    return paren_suffix
                return ""
            if kind == "video" and has_clip:
                return f"[参考视频1]{paren_suffix}"
            unresolved.append(raw_tok)
            return ""

        out = text_in
        for _ in range(3):
            if not _SEMANTIC_TOKEN_RE.search(out):
                break
            nxt = _SEMANTIC_TOKEN_BIND_RE.sub(_replace_tok, out)
            if nxt == out:
                def _strip_any(m2: re.Match[str]) -> str:
                    unresolved.append(m2.group(0))
                    return ""
                out = _SEMANTIC_TOKEN_RE.sub(_strip_any, out)
                break
            out = nxt
        return out

    bound_body = _bind_tokens_in_text(prose)
    if unresolved:
        bound_body = re.sub(r"[ \t]{2,}", " ", bound_body).strip()

    # Deterministic tail guardrails — appended ONLY when missing from the director's prose
    guardrails: list[str] = []
    mentioned = resolved_imgs | {int(i) for i in _IMG_TAG_RE.findall(bound_body)}
    missing_scenes = "、".join(f"[参考图{i}]" for i in scene_indices if i not in mentioned)
    if missing_scenes:
        guardrails.append(f"场景环境与画风对齐{missing_scenes}，机位以本镜描述为准。")
    # If dialogue or voice_direction was explicitly patched onto a raw_prompt shot without rewriting prose, ensure it reaches the model
    if audio_enabled:
        if spec.get("dialogue_patched"):
            dlg_src = str(shot.get("dialogue_text") or spec.get("dialogue_goal") or "").strip()
            if dlg_src:
                missing_lines: list[str] = []
                for raw_ln in dlg_src.splitlines():
                    ln = _clean_slot_prefix_from_dialogue_line(raw_ln)
                    if not ln:
                        continue
                    bound_ln = _bind_tokens_in_text(ln).strip()
                    if not bound_ln:
                        continue
                    spoken = _strip_multiline_speaker_prefixes(bound_ln) or bound_ln
                    if spoken not in bound_body and bound_ln not in bound_body:
                        missing_lines.append(bound_ln)
                if missing_lines:
                    miss_dlg = "；".join(missing_lines)
                    if len(concrete_auds) == 1 and "[参考音频1]" not in bound_body and "[参考音频1]" not in miss_dlg:
                        guardrails.append(f"使用[参考音频1]说台词：{miss_dlg}。")
                    else:
                        guardrails.append(f"台词：{miss_dlg}。")
        vdir_val = str(shot.get("voice_direction") or spec.get("voice_direction") or "").strip()
        if vdir_val and spec.get("voice_direction_patched"):
            bound_vdir = _bind_tokens_in_text(vdir_val).strip()
            if bound_vdir and bound_vdir not in bound_body:
                guardrails.append(f"声音与表演指导：{bound_vdir}。")

    sheet_idxs = [i for i, r in enumerate(concrete_refs, start=1) if is_character_sheet(r)]
    if sheet_idxs and not any(kw in bound_body for kw in ("排版", "分屏", "多视角", "纯色底", "纯色背景", "白底")):
        sheet_tags = "、".join(f"[参考图{i}]" for i in sheet_idxs)
        guardrails.append(f"{sheet_tags}仅取角色外观服饰与头身比例，纯色背景与多视角排版不入画。")

    subtitles = shot.get("native_subtitles") if "native_subtitles" in shot else spec.get("native_subtitles")
    if subtitles is False and not any(kw in bound_body for kw in ("无字幕", "无画面字幕", "不要字幕", "禁止字幕")):
        guardrails.append("无画面字幕，无多余水印。")

    native_bgm = shot.get("native_bgm") if "native_bgm" in shot else spec.get("native_bgm")
    has_dialogue = bool(
        str(shot.get("dialogue_text") or "").strip()
        or shot.get("dialogue_lines")
        or spec.get("dialogue_lines")
        or spec.get("dialogue_goal")
    )
    has_speakers = bool(shot.get("speakers") or spec.get("speakers"))
    has_singing_cue = any(kw in bound_body for kw in ("哼唱", "张口", "开口唱", "演唱", "歌声", "对口型", "唱歌", "吟唱"))
    has_silent_cue = any(kw in bound_body for kw in ("无对白", "闭嘴", "不开口", "不念词", "不发声", "无台词", "严禁人声", "纯视觉"))
    if not has_dialogue and (not audio_enabled or not has_speakers) and native_bgm is not True and not has_silent_cue and not has_singing_cue:
        has_visible_chars = bool(
            spec.get("present_slots")
            or shot.get("present_slots")
            or any(_classify_ref_role(r, designs_by_id) in ("lead", "dancer_sheet", "crowd") for r in concrete_refs)
        )
        guardrails.append(
            "全程无对白，画面中人物保持闭嘴不开口念词。" if has_visible_chars else "全程无对白，仅保留自然环境音。"
        )

    if spec.get("opening_frame_composition"):
        bound_ofc = _bind_tokens_in_text(str(spec["opening_frame_composition"]).strip())
        if bound_ofc and bound_ofc not in bound_body:
            guardrails.append(f"起幅构图参考：{bound_ofc}")

    if guardrails:
        sep = "\n" if bound_body else ""
        bound_body = f"{bound_body}{sep}{''.join(guardrails)}"
    if unresolved:
        bound_body = re.sub(r"[ \t]{2,}", " ", bound_body).strip()

    header_lines: list[str] = []
    if has_clip:
        header_lines.append("- 参考视频（按提交顺序严格对应）：[参考视频1]（原片动作/运镜/节奏参考切片）")
    if concrete_refs:
        header_lines.append(f"- 参考图（按提交顺序严格对应）：{format_ref_image_binding(concrete_refs)}")
    if concrete_auds:
        header_lines.append(f"- 参考音频（按提交顺序严格对应）：{format_ref_audio_binding(concrete_auds)}")

    final_prompt = (
        ("【当前实绑参考索引】\n" + "\n".join(header_lines) + ("\n" + bound_body if bound_body else ""))
        if header_lines
        else bound_body
    )
    # Labels and patched fields can contain tokens too.
    if _SEMANTIC_TOKEN_RE.search(final_prompt):
        final_prompt = _bind_tokens_in_text(final_prompt)
    if unresolved:
        raise ValueError('镜头原文包含无法绑定到实际素材的引用，请核对原稿')
    diag = {
        "concrete_img_count": len(concrete_refs),
        "concrete_aud_count": len(concrete_auds),
        "resolved_img_indices": sorted(resolved_imgs),
        "resolved_aud_indices": sorted(resolved_auds),
        "unresolved_tokens": unresolved,
        "raw_hardcoded_tags_in_prose_count": len(raw_hardcoded),
        "appended_guardrails": guardrails,
    }
    return final_prompt, diag

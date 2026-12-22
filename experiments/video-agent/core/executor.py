"""Pure plan helpers. Generation is exclusively dispatched by the media worker."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from .orchestrator import (_BINDING_HEADER, _align_named_image_tags, _is_concrete_ref,
                           _sync_shot_ref_index_block)
from .shot_compiler import apply_submission_defaults, missing_dialogue, needs_source_video


def _next_take_version(existing_takes: list[dict[str, Any]] | None, fallback_path: Path | None = None,
                       *, floor: int = 0) -> int:
    if type(floor) is not int or not 0 <= floor < 2**31:
        raise ValueError('历史 Take 版本下界无效，拒绝覆盖已有产物')
    mx = floor
    for tk in existing_takes or []:
        try:
            mx = max(mx, int(tk.get("version") or 0))
        except Exception:
            pass
    if mx == 0 and fallback_path and fallback_path.exists():
        return 2
    return mx + 1


_IMAGE_TAG_WS = re.compile(r"\[\s*参考图\s*(\d+)\s*\]")
_AUDIO_TAG = re.compile(r"\[\s*参考音频\s*(\d+)\s*\]")
_VIDEO_TAG = re.compile(r"\[\s*参考视频\s*(\d+)\s*\]")


def _submission_prompt(
    shot: dict[str, Any],
    images: list[dict[str, Any]],
    audios: list[dict[str, Any]] | None = None,
    state: dict[str, Any] | None = None,
    has_ref_video: bool | None = None,
) -> str:
    """Render image, audio & video numbers from exactly the references submitted on this route while preserving state/designs."""
    from .confirmed_dialogue import check_submission, submission_shot
    shot = submission_shot(shot, state or {})
    raw_prompt = str(shot.get("prompt", "") or "")
    header_match = _BINDING_HEADER.match(raw_prompt)
    header_text = header_match.group(0) if header_match else ""
    original = [r for r in shot.get("ref_images", []) if _is_concrete_ref(r)]
    body = _BINDING_HEADER.sub("", raw_prompt)
    # Compose against the untouched manual prompt on each submission, before validating
    # references. Repairs can replace the structured fields without accumulating old cues.
    route_sound = shot.get("adapter_routes", {}).get("primary", {}).get("params", {}).get("sound")
    audio_enabled = (shot.get("shot_spec") or {}).get("audio_enabled", route_sound)
    if shot.get("custom_prompt_override") and audio_enabled:
        direction = str(shot.get("voice_direction") or "").strip()
        if direction and direction not in body:
            body += f"\n声音指导：{direction}"
        dialogue = missing_dialogue(body, str(shot.get("dialogue_text") or "").strip(), direction)
        if dialogue and 'confirmed_dialogue' not in shot:
            body += f"\n台词：{dialogue}"
    body = _align_named_image_tags(body, original)
    by_asset = {r["asset_id"]: i for i, r in enumerate(images, 1) if r.get("asset_id")}
    by_stage = {str(r["stage_ref"]): i for i, r in enumerate(images, 1) if r.get("stage_ref")}
    by_upload = {str(r["upload_id"]): i for i, r in enumerate(images, 1) if r.get("upload_id")}
    by_local = {str(r["local_path"]): i for i, r in enumerate(images, 1) if r.get("local_path")}
    by_pack = {r["pack_id"]: i for i, r in enumerate(images, 1) if r.get("pack_id")}

    def wire_index(match: re.Match[str]) -> str:
        number = int(match[1])
        ref = original[number - 1] if 1 <= number <= len(original) else {}
        index = (
            by_asset.get(ref.get("asset_id"))
            or by_stage.get(str(ref.get("stage_ref") or ""))
            or by_upload.get(str(ref.get("upload_id") or ""))
            or by_local.get(str(ref.get("local_path") or ""))
            or by_pack.get(ref.get("pack_id"))
        )
        if index is None:
            raise ValueError(f"本路由未绑定正文引用的[参考图{number}]")
        return f"[参考图{index}]"

    body = _IMAGE_TAG_WS.sub(wire_index, body)

    # Align and validate [参考音频N] against the exact audio list submitted on this route
    orig_all_auds = [a for a in shot.get("ref_audios", []) if _is_concrete_ref(a)]
    orig_active_auds = [a for a in orig_all_auds if not a.get("inactive_for_shot")]
    wire_auds = (
        list(audios)
        if audios is not None
        else list(orig_active_auds)
    )
    if _AUDIO_TAG.search(body):
        by_audio = {a["asset_id"]: i for i, a in enumerate(wire_auds, 1) if a.get("asset_id")}
        aud_by_local = {str(a.get("local_path")): i for i, a in enumerate(wire_auds, 1) if a.get("local_path")}
        aud_by_key: dict[tuple[str, str], int] = {}
        aud_by_pack: dict[str, int] = {}
        aud_by_name: dict[str, list[int]] = {}
        orig_known_names: set[str] = set()
        for a in orig_all_auds:
            cn = str(a.get("canonical_name") or "").strip()
            if cn:
                orig_known_names.add(cn)
        for i, a in enumerate(wire_auds, 1):
            pid = str(a.get("pack_id") or "")
            aid = str(a.get("audio_id") or a.get("asset_code") or a.get("upload_id") or "")
            if pid and aid:
                aud_by_key[(pid, aid)] = i
            if pid and pid not in aud_by_pack:
                aud_by_pack[pid] = i
            cname = str(a.get("canonical_name") or "").strip()
            if cname:
                aud_by_name.setdefault(cname, []).append(i)

        # Named annotation lookup from BOTH header ("- [参考音频N] = <name>干声") and body ("[参考音频N]（<name>干声...）")
        named_aud_map: dict[int, int] = {}
        for tag_num, ann in re.findall(r"\[\s*参考音频\s*(\d+)\s*\]\s*=\s*([^\n·（(]+)", header_text):
            clean_ann = re.sub(r"(?:参考)?(?:角色)?干声.*$", "", ann.strip()).strip()
            cands = aud_by_name.get(clean_ann, [])
            if len(cands) == 1:
                named_aud_map[int(tag_num)] = cands[0]
            elif clean_ann in orig_known_names and not cands:
                raise ValueError(f"本路由未绑定正文引用的[参考音频{tag_num}]（{clean_ann}）")
        for tag_num, ann in re.findall(r"\[\s*参考音频\s*(\d+)\s*\]\s*[（(]([^，,·：:）)\n]+)", body):
            clean_ann = re.sub(r"(?:参考)?干声$", "", ann.strip()).strip()
            cands = aud_by_name.get(clean_ann, [])
            if len(cands) == 1:
                old_n = int(tag_num)
                if old_n in named_aud_map and named_aud_map[old_n] != cands[0]:
                    raise ValueError(f"[参考音频{old_n}] 同时指向两条不同干声，请修正提示词")
                named_aud_map[old_n] = cands[0]
            elif clean_ann in orig_known_names and not cands:
                raise ValueError(f"本路由未绑定正文引用的[参考音频{tag_num}]（{ann.strip()}）")

        has_inactive_auds = any(a.get("inactive_for_shot") for a in orig_all_auds)
        header_has_auds = bool(_AUDIO_TAG.search(header_text))
        # If there are inactive audios and no active-only binding header mapped them, resolve against full orig_all_auds
        # so an unannotated [参考音频1] pointing to inactive track #1 fails strictly instead of silently swapping to track #2!
        if has_inactive_auds and not header_has_auds:
            orig_aud_base = orig_all_auds
        else:
            mentioned_aud_nums = [int(n) for n in _AUDIO_TAG.findall(body)]
            use_all_base = any(n > len(orig_active_auds) for n in mentioned_aud_nums) and len(orig_all_auds) >= max(mentioned_aud_nums, default=0)
            orig_aud_base = orig_all_auds if use_all_base else orig_active_auds

        def wire_audio_index(match: re.Match[str]) -> str:
            number = int(match[1])
            if number in named_aud_map:
                return f"[参考音频{named_aud_map[number]}]"
            ref_a = orig_aud_base[number - 1] if 1 <= number <= len(orig_aud_base) else {}
            if not ref_a:
                raise ValueError(f"本路由未绑定正文引用的[参考音频{number}]")
            if ref_a.get("inactive_for_shot"):
                raise ValueError(f"本路由未绑定正文引用的[参考音频{number}]（该音频已标记为本镜非说话人）")
            pid = str(ref_a.get("pack_id") or "")
            aid = str(ref_a.get("audio_id") or ref_a.get("asset_code") or ref_a.get("upload_id") or "")
            index = (
                by_audio.get(ref_a.get("asset_id"))
                or (aud_by_local.get(str(ref_a.get("local_path"))) if ref_a.get("local_path") else None)
                or (aud_by_key.get((pid, aid)) if (pid and aid) else None)
                or (aud_by_pack.get(pid) if pid else None)
            )
            if index is None:
                cname = str(ref_a.get("canonical_name") or "").strip()
                cands = aud_by_name.get(cname, [])
                if len(cands) == 1:
                    index = cands[0]
            if index is None:
                raise ValueError(f"本路由未绑定正文引用的[参考音频{number}]")
            return f"[参考音频{index}]"

        body = _AUDIO_TAG.sub(wire_audio_index, body)

    # Determine whether this submission actually carries a reference video
    if has_ref_video is None:
        eff_has_video = bool(shot.get("source_clip_local") or shot.get("source_clip_asset_id"))
    else:
        eff_has_video = bool(has_ref_video)

    if not eff_has_video and _VIDEO_TAG.search(body):
        raise ValueError("本路由未提交参考视频，但正文仍引用了[参考视频N]")
    if not eff_has_video and needs_source_video(shot):
        raise ValueError("本镜要求沿用原片动作或运镜，但本路由未提交参考视频。请绑定源视频，或明确改为独立创作。")

    # Clear superseded_ref_images on the wire copy so _sync_shot_ref_index_block never mutates the already-frozen images list
    wire: dict[str, Any] = {
        **shot,
        "ref_images": list(images),
        "ref_audios": list(wire_auds),
        "superseded_ref_images": [],
        "prompt": body,
    }
    if not eff_has_video:
        wire["source_clip_local"] = None
        wire["source_clip_asset_id"] = None
    _sync_shot_ref_index_block(wire, state)
    if not eff_has_video and _VIDEO_TAG.search(wire.get("prompt", "")):
        # Strip any dangling [参考视频1] synthesized by shot_spec when no ref video is actually submitted
        wire["prompt"] = re.sub(r"参考\s*\[\s*参考视频\s*\d+\s*\][^，。；;]*[，。；;]?", "", wire["prompt"])
        wire["prompt"] = re.sub(r"^\s*-\s*\[\s*参考视频\s*\d+\s*\][^\n]*\n?", "", wire["prompt"], flags=re.MULTILINE)
    result = apply_submission_defaults(shot, wire["prompt"], images, bool(audio_enabled), state)
    return check_submission(shot, raw_prompt, result, bool(audio_enabled))

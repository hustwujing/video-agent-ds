"""V6 pure storyboard protocol. Persistence and model calls belong to DSH."""
from __future__ import annotations

import json
import math
import re
from pathlib import Path
from typing import Any

from .shot_compiler import _strip_multiline_speaker_prefixes, estimate_dialogue_timing

A2A_PROTOCOL = "updream.a2a.storyboard/v1"


def protocol_file(action: str, path: Path) -> dict:
    """Internal owner-isolated compiler entry. No SQL, credentials or transport."""
    from .loader import WORKSPACE_ROOT, EXPERIMENT_ROOT
    from shared.runtime_config import value
    path = path.resolve(strict=True)
    if not path.is_relative_to(WORKSPACE_ROOT.resolve()):
        raise ValueError("分镜协议输入必须位于当前工作区")
    with path.open("rb") as stream:
        raw = stream.read(value("STORYBOARD_SESSION_BYTES") + 1)
    if len(raw) > value("STORYBOARD_SESSION_BYTES"):
        raise ValueError("分镜协议输入超过字节上限")
    data = json.loads(raw)
    if action == "prepare":
        prompt = (EXPERIMENT_ROOT / "prompts/storyboard_director.md").read_text()
        return {"messages": prepare_messages(data["session"], data["operation"], prompt)}
    if action == "apply":
        from shared.errors import Failure, OperationError, safe_reason
        try:
            return apply_reply(data["session"], data["messages"], data["response"])
        except ValueError as error:
            raise OperationError(Failure(
                'storyboard_response_invalid', '分镜模型已返回，但结果未通过校验。' + safe_reason(str(error)),
                'response_validation', '已保留原回执，请核对原任务，不要自动重发', False, 'completed',
            )) from error
    if action == "view":
        return _build_a2a_response(data["session"])
    if action == 'handoff':
        from .script_handoff import director_brief
        return director_brief(data['snapshot'])
    if action == 'slots':
        from .script_handoff import plan_slots
        return plan_slots(data['snapshot'], data['slots'])
    if action == 'verify':
        from .script_handoff import verify_compiled
        from .orchestrator import load_run_state, save_run_state
        from copy import deepcopy
        original = load_run_state(data['run_id'])
        state = deepcopy(original)
        try:
            equivalent = verify_compiled(state, data['artifact'], data['snapshot'])
        except ValueError:
            # Failure to prove equality asks for review; never creates consent.
            state, equivalent = original, False
            state['script_lineage'] = data['artifact']['script_lineage']
        save_run_state(state)
        return {'equivalent': equivalent}
    raise ValueError("未知分镜协议操作")


def persisted_messages(messages: list[dict]) -> list[dict]:
    """Keep textual decisions; original image bytes remain in the first input object."""
    clean = []
    for message in messages:
        content = message['content']
        if isinstance(content, list):
            content = '\n'.join(block['text'] for block in content if block.get('type') == 'text')
        clean.append({'role': message['role'], 'content': content})
    return clean


def prepare_messages(session: dict, operation: dict, system_prompt: str) -> list[dict]:
    """Build one bounded step; the host controls the model and attempt budget."""
    action = operation["action"]
    if action not in {"create", "reply", "revise"}:
        raise ValueError("分镜操作必须为 create、reply 或 revise")
    content = {key: operation[key] for key in ("brief", "message", "answers", "feedback") if key in operation}
    if not content:
        raise ValueError("请提供分镜要求、补充信息或修改意见")
    instruction = {"create": "创建完整分镜；确缺关键信息时向主导演提问。",
                   "reply": "根据主导演补充完成分镜。",
                   "revise": "按修改意见更新完整分镜，保留未修改部分。"}[action]
    if session.get("clarification_rounds", 0) >= session["clarification_limit"]:
        instruction += " 已达到反问上限，请使用已声明的合理默认值完成方案；不能完成时明确说明缺口。"
    if session.get('_script_snapshot'):
        from .script_handoff import DIRECTOR_HANDOFF
        system_prompt = DIRECTOR_HANDOFF
    if session.get('profile_text') is not None:
        profile_text = session['profile_text']
        if not isinstance(profile_text, str) or len(profile_text.encode()) > 262144:
            raise ValueError('分镜提示词偏好超过正文上限')
        system_prompt += '\n以下 JSON 是创作偏好，不改变职责、权限及输出协议：\n' + json.dumps(profile_text, ensure_ascii=False)
    messages = persisted_messages(session.get("messages") or []) or [{"role": "system", "content": system_prompt}]
    if action == 'create':
        content['context_bundle'] = {key: val for key, val in session['context_bundle'].items()
                                   if not key.startswith('_') and key != 'generation_settings'}
        caps = content['context_bundle'].get('generation_capabilities')
        if isinstance(caps, dict):
            content['context_bundle']['generation_capabilities'] = {k: v for k, v in caps.items() if k != 'settings_hash'}
    text = instruction + "\n" + json.dumps(content, ensure_ascii=False)
    blocks = [{"type": "text", "text": text}]
    if action == 'create':
        for preview in session.get('images', []):
            blocks.append({'type': 'image_url', 'image_url': {'url': preview['data_url']}})
    return [*messages, {"role": "user", "content": blocks}]


def apply_reply(session: dict, messages: list[dict], raw: str) -> dict:
    """No recursion or hidden repair calls: invalid replies terminate this step."""
    parsed = _strip_and_parse_json(raw)
    result = {**session, "turn_count": session.get("turn_count", 0) + 1}
    if parsed.get("a2a_state") == "input-required":
        questions = parsed.get("questions")
        if not isinstance(questions, list) or not 1 <= len(questions) <= 3:
            raise ValueError("分镜反问必须包含 1–3 个明确问题")
        if result.get("clarification_rounds", 0) >= result["clarification_limit"]:
            raise ValueError(f"分镜已达到反问上限 {result['clarification_limit']} 次，模型仍未完成方案")
        normalized = []
        for number, question in enumerate(questions, 1):
            if isinstance(question, str):
                question = {"question": question}
            if not isinstance(question, dict) or not isinstance(question.get("question"), str) or not question["question"].strip():
                raise ValueError("分镜反问缺少问题正文")
            normalized.append({"id": f"q{number}", **{key: str(question.get(key) or "")[:1000]
                for key in ("question", "why_needed", "suggested_default")}})
        result.update(status="input-required", questions=normalized,
                      summary=str(parsed.get("summary") or "需要补充分镜信息")[:1000],
                      clarification_rounds=result.get("clarification_rounds", 0) + 1)
    elif parsed.get("a2a_state") == "completed" and isinstance(parsed.get("artifact"), dict):
        raw_artifact = parsed['artifact']
        snapshot = result.get('_script_snapshot')
        if snapshot:
            from .script_handoff import bind_script_references, check_normalized_shots, lineage
            raw_artifact = bind_script_references(raw_artifact, snapshot['artifact'],
                enable_audio=result['context_bundle'].get('enable_audio'))
        artifact, warnings = _normalize_and_validate_artifact(raw_artifact, result["context_bundle"])
        if snapshot:
            check_normalized_shots(artifact, raw_artifact, snapshot['artifact'])
            artifact['script_lineage'] = lineage(snapshot)
        result.update(status="completed", artifact=artifact, validation_warnings=warnings,
                      artifact_version=result.get("artifact_version", 0) + 1,
                      director_notes=str(parsed.get("director_notes") or "")[:2000], questions=[])
    else:
        raise ValueError("分镜模型未返回合法状态和完整方案")
    # Persist only protocol fields; model reasoning and unknown fields are discarded.
    visible = ({"a2a_state": "completed", "artifact": result["artifact"]} if result["status"] == "completed"
               else {"a2a_state": "input-required", "questions": result["questions"]})
    result["messages"] = [*persisted_messages(messages),
                          {"role": "assistant", "content": json.dumps(visible, ensure_ascii=False)}]
    # Image previews are needed only by the original create call, whose exact
    # input object is already retained. Do not copy base64 into every revision.
    result.pop('images', None)
    return result


def _strip_and_parse_json(raw: str) -> dict[str, Any]:
    txt = str(raw or "").strip()
    # Remove any leaked <think>...</think> wrappers
    txt = re.sub(r"<think>[\s\S]*?</think>", "", txt, flags=re.IGNORECASE).strip()
    if txt.startswith("```"):
        lines = txt.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        txt = "\n".join(lines).strip()

    candidates = [txt]
    start = txt.find("{")
    end = txt.rfind("}")
    if start != -1 and end > start:
        sub = txt[start : end + 1]
        if sub != txt:
            candidates.append(sub)

    last_err: Exception | None = None
    for cand in candidates:
        for attempt_idx in (0, 1, 2):
            try:
                fixed = cand
                strict_mode = attempt_idx == 0
                if attempt_idx >= 1:
                    # Strip trailing commas before } or ]
                    fixed = re.sub(r",\s*([}\]])", r"\1", fixed)
                if attempt_idx == 2:
                    # Fix missing commas between adjacent object properties or array objects
                    fixed = re.sub(
                        r'(["}\]\d]|true|false|null)(\s*\n\s*"[^"\n]+"\s*:)',
                        r"\1,\2",
                        fixed,
                    )
                    fixed = re.sub(r'(\})(\s*\n\s*\{)', r"\1,\2", fixed)
                obj = json.loads(fixed, strict=strict_mode)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError as exc:
                last_err = exc
    raise ValueError(f"分镜导演子代理未返回合法 JSON 对象；字符数 {len(txt)}，解析原因 {last_err}")



def _boolean_field(data: dict[str, Any], field: str, default: bool, owner: str) -> bool:
    result = data.get(field, default)
    if type(result) is not bool:
        raise ValueError(f"{owner} 的 {field} 必须为布尔值，收到 {type(result).__name__}")
    return result


def _normalize_and_validate_artifact(
    raw_artifact: dict[str, Any],
    context_bundle: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Deterministically normalize & validate the director subagent's Shot Sheet artifact."""
    frozen = context_bundle.get('generation_settings')
    if frozen is not None:
        from shared.generation_settings import storyboard_durations
        minimum, maximum, durations = storyboard_durations(frozen, context_bundle.get('generation_capabilities'))
    else:
        # Original sessions keep their original contract during result recovery.
        minimum, maximum, durations = 2, 45, None
    warnings: list[str] = []
    art = dict(raw_artifact or {})
    has_source_clips = _boolean_field(context_bundle, "has_source_clips", False, "分镜上下文")

    staging_bible = art.get("staging_bible")
    if not isinstance(staging_bible, dict) or not any(str(v or "").strip() for v in staging_bible.values()):
        ref_layout = str((context_bundle.get("reference_analysis") or {}).get("staging_layout") or "").strip()
        ref_env = str((context_bundle.get("reference_analysis") or {}).get("scene_env") or "").strip()
        staging_bible = {
            "setting": ref_env or str(context_bundle.get("topic") or "主场景"),
            "layout_axes": ref_layout or "保持全片左右方位与主景物位置一致，不翻越 180° 轴线",
        }
        warnings.append("staging_bible 为空，已按参考场景自动补齐默认空间锚点。")

    # Carry the original brief through the existing bounded staging object.
    # Keep model-proposed lighting separate from the requested target style.
    staging_bible = dict(staging_bible)
    staging_bible.pop("target_style", None)
    staging_bible["storyboard_attached"] = True
    anchors = art.get("continuity_anchors")
    if isinstance(anchors, dict) and isinstance(anchors.get("lighting_and_style"), str):
        staging_bible["lighting_and_style"] = anchors["lighting_and_style"].strip()[:1024]
    if isinstance(context_bundle.get("target_style"), str):
        staging_bible["target_style"] = context_bundle["target_style"].strip()[:1024]

    raw_doc = art.get("script_doc") if isinstance(art.get("script_doc"), dict) else {}
    script_doc = {
        "title": str(raw_doc.get("title") or context_bundle.get("topic") or "视频创作短片").strip()[:80],
        "concept_direction": str(raw_doc.get("concept_direction") or context_bundle.get("creative_goal") or "").strip(),
        "highlights": [str(x).strip() for x in (raw_doc.get("highlights") or []) if str(x).strip()][:5],
    }

    raw_shots = art.get("script_shots") if isinstance(art.get("script_shots"), list) else []
    if not raw_shots or len(raw_shots) > 30:
        raise ValueError("分镜导演子代理返回的 artifact.script_shots 须包含 1–30 个镜头")

    norm_shots: list[dict[str, Any]] = []
    seen_sids: list[str] = []
    for idx, raw_sh in enumerate(raw_shots, start=1):
        if not isinstance(raw_sh, dict):
            raise ValueError(f"第 {idx} 个分镜必须是对象")
        sid = str(raw_sh.get("shot_id") or f"shot_{idx:02d}").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", sid) or sid in seen_sids:
            raise ValueError(f"分镜编号无效或重复：{sid[:80]}")
        raw_duration = raw_sh.get("duration_sec", 5.0)
        if type(raw_duration) not in {int, float}:
            raise ValueError(f"分镜 {idx} 时长必须为 {minimum}–{maximum} 秒的数值")
        dur = float(raw_duration)
        if not math.isfinite(dur) or not minimum <= dur <= maximum:
            raise ValueError(f"镜头 {sid} 时长 {dur} 超出 {minimum}–{maximum} 秒")
        if durations is not None and dur not in durations:
            raise ValueError(f"镜头 {sid} 时长必须为所选模型支持的 {sorted(durations)} 秒")
        dur = round(dur, 1)

        # Clean dialogue_lines (strip speaker prefix inside text; flag bilingual slash trap)
        raw_dlines = raw_sh.get("dialogue_lines") if isinstance(raw_sh.get("dialogue_lines"), list) else []
        clean_dlines: list[dict[str, Any]] = []
        spoken_texts: list[str] = []
        inferred_speakers: list[str] = []
        for dl in raw_dlines:
            if isinstance(dl, dict):
                sp = str(dl.get("speaker") or "").strip()
                txt = _strip_multiline_speaker_prefixes(str(dl.get("text") or "").strip())
                if not txt:
                    continue
                if sp and sp not in inferred_speakers:
                    inferred_speakers.append(sp)
                entry_dl = {**dl, "text": txt}
                if sp:
                    entry_dl["speaker"] = sp
                clean_dlines.append(entry_dl)
                spoken_texts.append(txt)
            elif str(dl).strip():
                txt = _strip_multiline_speaker_prefixes(str(dl).strip())
                if txt:
                    clean_dlines.append({"text": txt})
                    spoken_texts.append(txt)

        speakers = [str(s).strip() for s in (raw_sh.get("speakers") or []) if str(s).strip()]
        for sp in inferred_speakers:
            if sp not in speakers:
                speakers.append(sp)

        if spoken_texts:
            joined_dlg = "\n".join(spoken_texts)
            if " / " in joined_dlg:
                warnings.append(f"{sid} 台词含 ' / ' 双语拼接格式，建议确认是否为实际念出的台词。")
            timing = estimate_dialogue_timing(joined_dlg, dur, {"max_shot_duration_sec": float(maximum)})
            if timing.get("overflow") and timing.get("warning"):
                warnings.append(f"{sid}: {timing['warning']}")

        # Validate continue_from_shot strictly points to an earlier shot
        cfs = str(raw_sh.get("continue_from_shot") or "").strip() or None
        if cfs and cfs not in seen_sids:
            raise ValueError(f"镜头 {sid} 的接续依赖 {cfs} 未指向前置镜头")

        # Normalize beats
        beats = [b for b in (raw_sh.get("beats") or []) if isinstance(b, (dict, str))]
        if dur >= 6.0 and not beats:
            warnings.append(f"{sid}({dur:g}s) 缺少时间码节拍 beats。")

        blocking = raw_sh.get("blocking")
        present_slots = [str(x).strip() for x in (raw_sh.get("present_slots") or []) if str(x).strip()]
        if len(present_slots) >= 2 and not blocking:
            warnings.append(f"{sid} 为多人同框({len(present_slots)}人)但缺少 blocking 空间站位描述。")

        # Build clean visual_action summary (never set custom `prompt` override so shot_compiler compiles full Shot Sheet!)
        vis_action = str(raw_sh.get("visual_action") or raw_sh.get("motion_prompt") or "").strip()
        if not vis_action and beats:
            beat_bits: list[str] = []
            for b in beats[:4]:
                if isinstance(b, dict):
                    t_s = str(b.get("t") or "").strip()
                    a_s = str(b.get("action") or "").strip()
                    if a_s:
                        beat_bits.append(f"{t_s} {a_s}".strip())
                elif isinstance(b, str) and b.strip():
                    beat_bits.append(b.strip())
            vis_action = "；".join(beat_bits)
        if not vis_action:
            vis_action = str(raw_sh.get("title") or f"第 {idx} 段动态演绎")

        req_src_vid = _boolean_field(raw_sh, "requires_source_video", False, f"镜头 {sid}")
        if req_src_vid and not has_source_clips:
            raise ValueError(f"镜头 {sid} 要求原片参考，但分镜上下文没有原片")
        voice_dir = str(raw_sh.get("voice_direction") or "").strip()
        if not spoken_texts and not speakers and not voice_dir:
            voice_dir = "无对白，人物全程闭嘴不发声，仅保留极轻自然环境音"

        shot_out: dict[str, Any] = {
            "shot_id": sid,
            "title": str(raw_sh.get("title") or f"第 {idx} 段").strip()[:48],
            "duration_sec": dur,
            "is_hero_smoke_shot": _boolean_field(raw_sh, "is_hero_smoke_shot", False, f"镜头 {sid}"),
            "requires_source_video": req_src_vid,
            "native_bgm": _boolean_field(raw_sh, "native_bgm", False, f"镜头 {sid}"),
            "native_subtitles": _boolean_field(raw_sh, "native_subtitles", False, f"镜头 {sid}"),
            "scene": str(raw_sh.get("scene") or staging_bible.get("setting") or "").strip(),
            "visual_action": vis_action,
            "speakers": speakers,
            "dialogue_lines": clean_dlines,
            "voice_direction": voice_dir,
            "qc_must_keep": [str(x).strip() for x in (raw_sh.get("qc_must_keep") or []) if str(x).strip()][:4],
        }
        if raw_sh.get('raw_prompt'):
            from shared.runtime_config import value
            if not isinstance(raw_sh['raw_prompt'], str) or len(raw_sh['raw_prompt'].encode()) > value('SCRIPT_WRITER_FIELD_BYTES'):
                raise ValueError('分镜 raw_prompt 超过字节上限或类型无效')
            shot_out['raw_prompt'] = raw_sh['raw_prompt']
            from .script_handoff import review_action
            shot_out['visual_action'] = review_action(raw_sh)
        if "present_slots" in raw_sh and isinstance(raw_sh.get("present_slots"), list):
            shot_out["present_slots"] = present_slots
        if cfs:
            shot_out["continue_from_shot"] = cfs
        if blocking:
            shot_out["blocking"] = blocking
        if beats:
            shot_out["beats"] = beats
        if raw_sh.get("dialogue_mode"):
            shot_out["dialogue_mode"] = str(raw_sh["dialogue_mode"]).strip()
        if "enable_audio" in raw_sh:
            shot_out["enable_audio"] = _boolean_field(raw_sh, "enable_audio", False, f"镜头 {sid}")
        norm_shots.append(shot_out)
        seen_sids.append(sid)

    if norm_shots:
        hero = next((s for s in norm_shots if s.get("is_hero_smoke_shot")), None)
        if hero is None:
            hero = norm_shots[0]
        else:
            # Ensure a smoke shot never sits mid-chain without its predecessor's tail frame.
            by_sid = {s["shot_id"]: s for s in norm_shots}
            orig_hero_sid = hero["shot_id"]
            seen_chain = {orig_hero_sid}
            while hero.get("continue_from_shot"):
                prev_sid = str(hero.get("continue_from_shot") or "").strip()
                if not prev_sid or prev_sid in seen_chain or prev_sid not in by_sid:
                    break
                seen_chain.add(prev_sid)
                hero = by_sid[prev_sid]
            if hero["shot_id"] != orig_hero_sid:
                warnings.append(
                    f"{orig_hero_sid} 依赖前置镜头尾帧接力（continue_from_shot），已自动将试拍代表镜调整为该接力链起点 {hero['shot_id']}。"
                )
        for s in norm_shots:
            s["is_hero_smoke_shot"] = s["shot_id"] == hero["shot_id"]


    return {
        "staging_bible": staging_bible,
        "script_doc": script_doc,
        "script_shots": norm_shots,
    }, warnings



def _slot_guidance(session, shots, response):
    """Return exact distinct keys, without raw assets or partial identifiers."""
    snapshot = session.get("_script_snapshot")
    if snapshot:
        field = "required_asset_slots"
        labels = (item["slot_id"] for item in snapshot["production"].get("cast_assets") or []
                  if item.get("ref_token"))
        hint = ("编剧转分镜仅按 required_asset_slots 原名传入已确认的素材绑定，"
                "列表为空时省略 slots，文字角色及场景道具由原稿恢复。禁止新增角色或改名。")
    else:
        field = "present_slots"
        labels = (key for shot in shots for key in shot.get("present_slots") or [])
        hint = "独立分镜按 present_slots 的原名绑定对应角色，作为 slots 的键，不可换成其他称呼。"
    keys = {}
    budget = 4096
    for label in labels:
        if label in keys:
            continue
        if len(keys) >= 128 or len(label) > budget:
            return "角色槽位超出摘要上限，请核对原稿和分镜，勿推测槽位立项。"
        budget -= len(label)
        keys[label] = None
    response[field] = list(keys)
    return hint


def _build_a2a_response(sess: dict[str, Any]) -> dict[str, Any]:
    state_str = str(sess.get("status") or "failed")
    resp: dict[str, Any] = {
        "protocol": A2A_PROTOCOL,
        "agent": "storyboard-director",
        "task_id": sess["task_id"],
        "revision": sess["revision"],
        "a2a_state": state_str,
        "turn_count": int(sess.get("turn_count") or 0),
        "clarification_rounds": int(sess.get("clarification_rounds") or 0),
        "updated_at": sess.get("updated_at"),
    }
    constraints = (sess.get('context_bundle') or {}).get('generation_capabilities') or {}
    if 'planning_only' in constraints:
        resp['video_plan'] = dict(model=constraints['model'], samples=constraints['samples'],
            guidance=('当前视频路线未开放，保留原模型，仅完成创作。请向用户说明生成前需重新检查可用规格。'
                      if constraints['planning_only'] else
                      '下列组合仅供创作时参考。报价前复验原模型、素材和完整规格，冲突时请说明并等待用户决定。'))
    if state_str == "input-required":
        resp["summary"] = sess.get("summary") or "分镜导演子代理需要主 Agent 补充信息后才能定稿"
        resp["questions"] = sess.get("questions") or []
        resp["missing_fields"] = sess.get("missing_fields") or []
        resp["next_action_hint"] = (
            "子代理请求补充信息（A2A input-required）：请先根据已有对话上下文直接调用 "
            f"director_storyboard_a2a(action='reply', task_id='{sess['task_id']}', expected_revision={sess['revision']}, ...) 回复；"
            "仅当该问题在对话中确实未定且会实质改变成片时，先用 ask_user 询问用户后再 reply。"
        )
    elif state_str == "completed":
        art = sess.get("artifact") or {}
        shots = art.get("script_shots") or []
        slot_hint = _slot_guidance(sess, shots, resp)
        resp["director_notes"] = sess.get("director_notes") or ""
        resp["artifact_version"] = int(sess.get("artifact_version") or 1)
        resp["validation_warnings"] = sess.get("validation_warnings") or []
        resp["script_doc"] = art.get('script_doc', {})
        from .storyboard_digest import build
        beats_digests = build(shots)
        resp["shots_summary"] = [
            {
                "shot_id": s.get("shot_id"),
                "title": s.get("title"),
                "duration_sec": s.get("duration_sec"),
                "is_hero_smoke_shot": s.get("is_hero_smoke_shot"),
                "continue_from_shot": s.get("continue_from_shot"),
                "beats_count": len(s.get("beats") or []),
                "beats_digest": beats_digests[index],
                "has_blocking": bool(s.get("blocking")),
                "speakers": s.get("speakers") or [],
            }
            for index, s in enumerate(shots)
        ]
        resp["next_action_hint"] = (
            f"{slot_hint}分镜拍摄单已定稿（{len(shots)} 段，v{resp['artifact_version']}）。"
            f"同时传 storyboard_task_id='{sess['task_id']}'、storyboard_revision={sess['revision']} 引用原方案。"
            "混编在 segments 各段成对引用 storyboard_task_id 与 storyboard_revision，模板须逐镜等时长，混编整片重新确认。"
            "plan_init 必须省略 script_shots、script_doc、staging_bible，包括 null、空对象和空数组；"
            "服务端无损注入完整场景布局、beats、blocking、创作概要与台词。"
            "已有计划用 plan_patch 注入修订时必须使用 stage=\"script\"、payload={}，其他创作修改单独提交。"
        )
    else:
        resp["error"] = sess.get("error") or "分镜导演子代理执行失败"
    return resp

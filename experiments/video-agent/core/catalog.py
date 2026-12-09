"""Catalog retrieval abstraction (CatalogProvider) with local hybrid index & Fit Check.

Design goals for scaling from 5 blueprints to 1000+ online templates:
1. Agent tools only depend on the CatalogProvider contract (``search`` / ``get``),
   never scanning local directory paths directly.
2. Hybrid scoring: exact/substring alias boost + CJK/ASCII bigram & token overlap
   + facet filtering + negative_boundaries penalty + popularity prior.
3. Deterministic Fit Check: explains WHY a candidate matched, flags intent/modality
   mismatches (e.g. user wants dialogue rewrite on a music-only swap template),
   and distinguishes ``high_confidence`` vs ``ambiguous_ask_user`` vs ``no_match_free_create``.
4. Compliance presentation: formats user-facing labels as 「联网搜索参考素材」
   without leaking internal paths or ``pending_upload://`` URIs.
"""

from __future__ import annotations

import math
import re
from abc import ABC, abstractmethod
from typing import Any

from .loader import (
    OVERLAYS_ROOT,
    load_all_blueprints,
    load_all_characters,
    load_blueprint,
    load_character_pack,
    load_json,
    load_shared_assets,
)

# Intent keywords used by deterministic Fit Check
INTENT_KEYWORDS = {
    "wants_dialogue_or_rewrite": ["改词", "改台词", "配音", "干声", "说话", "对白", "换道具", "算力卡", "显卡", "漫剧", "短剧", "剧情"],
    "wants_parody_contrast": ["见面就打", "关系极差", "互殴", "互坑", "对抗路", "反差", "魔改", "0原片", "不要原片"],
    "wants_pure_swap": ["换角", "换主角", "纯换", "原片", "还原", "翻拍", "mv", "卡点", "跳舞", "热舞"],
    "wants_vertical": ["9:16", "竖屏", "抖音"],
    "wants_multi_blend": ["前半段", "后半段", "前半", "后半", "混剪", "融合", "拼接", "串烧", "结合", "先拍", "再切", "转成", "再接", "混搭", "还要带", "加上"],
}

# Patterns that indicate a mention is being used as the ACTOR/ROLE rather than the plot skeleton
ACTOR_ROLE_PATTERNS = [
    re.compile(r"(?:用|让|把|找|请|由)([^，。！？；,\.\!\?;拍演跳做唱]{1,14})(?:拍|演|跳|唱|来演|来拍|主演|客串)"),
    re.compile(r"主角(?:是|用|换|换成)([^，。！？；,\.\!\?;]{1,14})"),
]


def _extract_actor_spans(query: str) -> list[str]:
    spans: list[str] = []
    for pat in ACTOR_ROLE_PATTERNS:
        for m in pat.finditer(query or ""):
            val = m.group(1).strip().lower()
            if val:
                spans.append(val)
    return spans


def _tokenize(text: str) -> set[str]:
    """Tokenize mixed Chinese + English text into lowercase words and CJK bigrams."""
    s = (text or "").lower()
    tokens: set[str] = set()
    # ASCII words / numbers
    for w in re.findall(r"[a-z0-9]+", s):
        if len(w) >= 2:
            tokens.add(w)
    # Chinese runs -> unigrams (if short) + bigrams + full runs
    for run in re.findall(r"[\u4e00-\u9fff]+", s):
        if len(run) <= 4:
            tokens.add(run)
        for i in range(len(run)):
            if i + 2 <= len(run):
                tokens.add(run[i : i + 2])
            if i + 3 <= len(run):
                tokens.add(run[i : i + 3])
    return tokens


def _detect_query_intents(query: str) -> set[str]:
    q = (query or "").lower()
    found: set[str] = set()
    for intent, kws in INTENT_KEYWORDS.items():
        if any(kw in q for kw in kws):
            found.add(intent)
    return found


class CatalogProvider(ABC):
    """Interface shared by local mock index and future online ES/Vector service."""

    @abstractmethod
    def search(
        self,
        query: str,
        entity_types: list[str] | None = None,
        filters: dict[str, Any] | None = None,
        top_k: int = 5,
        include_distractors: bool = False,
        offset: int = 0,
    ) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def get(self, entity_type: str, entity_id: str) -> dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def list_editing_presets(self, category: str | None = None) -> list[dict[str, Any]]:
        raise NotImplementedError


class LocalCatalogProvider(CatalogProvider):
    """Local hybrid index implementation (drop-in replaceable with online API)."""

    def __init__(self) -> None:
        self._blueprints = load_all_blueprints()
        self._characters = load_all_characters()
        self._shared = load_shared_assets()
        ov_path = OVERLAYS_ROOT / "catalog_overrides.json"
        self._distractors = load_json(ov_path).get("distractor_catalog_entries", []) if ov_path.exists() else []

    def _build_documents(self, include_distractors: bool = False) -> list[dict[str, Any]]:
        docs: list[dict[str, Any]] = []
        for bid, bp in self._blueprints.items():
            ret = bp.get("retrieval", {})
            trigs = ret.get("trigger_scenarios", [])
            preview_cover = (bp.get("reference_assets") or {}).get("preview_demo", {}).get("cover_local")
            docs.append(
                {
                    "entity_type": "blueprint",
                    "id": bid,
                    "title": bp["title"],
                    "aliases": bp.get("aliases", []),
                    "template_category": bp["template_category"],
                    "source_video_mode": bp["source_video_mode"],
                    "sound_mode": bp["sound_mode"],
                    "default_aspect_ratio": bp["default_aspect_ratio"],
                    "safety_risk_tier": bp.get("safety_risk_tier", "standard"),
                    "trigger_scenarios": trigs,
                    "summary": trigs[0] if trigs else (bp.get("base_visual_style") or ""),
                    "preview_local": preview_cover,
                    "negative_boundaries": ret.get("negative_boundaries", []),
                    "required_slots": ret.get("required_slots", []),
                    "tags": ret.get("tags", []),
                    "popularity_prior": float(ret.get("popularity_prior", 0.5)),
                    "default_editing_preset": bp["timeline"].get("default_editing_preset"),
                    "recommended_editing_presets": bp["timeline"].get("recommended_editing_presets", []),
                    "variants": {
                        vid: {"title": v["title"], "hero_smoke_shot_id": v.get("hero_smoke_shot_id")}
                        for vid, v in bp.get("variants", {}).items()
                    },
                    "asset_readiness": bp.get("asset_readiness", "ready" if bp.get("has_local_media") else "placeholder"),
                    "min_intake_questions": bp.get("min_intake_questions", []),
                    "presentation_policy": bp.get("presentation_policy", {}),
                    "has_local_media": bp.get("has_local_media", False),
                    "is_index_only": False,
                }
            )
        if include_distractors:
            for d in self._distractors:
                ret = d.get("retrieval", {})
                docs.append(
                    {
                        "entity_type": d["entity_type"],
                        "id": d["id"],
                        "title": d["title"],
                        "aliases": d.get("aliases", []),
                        "template_category": d.get("template_category", ""),
                        "source_video_mode": d.get("source_video_mode", ""),
                        "sound_mode": d.get("sound_mode", ""),
                        "default_aspect_ratio": d.get("default_aspect_ratio", "16:9 横屏"),
                        "safety_risk_tier": d.get("safety_risk_tier", "standard"),
                        "trigger_scenarios": ret.get("trigger_scenarios", []),
                        "negative_boundaries": ret.get("negative_boundaries", []),
                        "required_slots": ret.get("required_slots", []),
                        "tags": ret.get("tags", []),
                        "popularity_prior": float(ret.get("popularity_prior", 0.5)),
                        "default_editing_preset": "edit_mv_beat_sync",
                        "recommended_editing_presets": ["edit_mv_beat_sync", "edit_douyin_hook_frame"],
                        "variants": {},
                        "has_local_media": False,
                        "is_index_only": True,
                    }
                )
        for cid, ch in self._characters.items():
            cret = ch.get("retrieval") or {}
            triggers = list(cret.get("trigger_scenarios", []))
            fallback_p = ch.get("persona_summary") or ch.get("squad_dynamics") or ""
            if fallback_p and fallback_p not in triggers:
                triggers.append(fallback_p)
            pv = ch.get("primary_view") or {}
            preview_local = ch.get("preview_local") or pv.get("local_path") or next(
                (v.get("local_path") for v in ch.get("views", []) if v.get("local_path")), None
            )
            preview_url = ch.get("preview_url") or pv.get("preview_url") or next(
                (v.get("preview_url") for v in ch.get("views", []) if v.get("preview_url")), None
            )
            local_audio_cnt = (
                (int(ch.get("preloaded_audio_count", 0)) if ch.get("has_local_audio") else 0)
                if ch["entry_type"] == "多人小队"
                else sum(1 for a in ch.get("preloaded_audio", []) if a.get("local_path"))
            )
            ready_audio_cnt = (
                int(ch.get("preloaded_audio_count", 0))
                if ch["entry_type"] == "多人小队"
                else sum(1 for a in ch.get("preloaded_audio", []) if a.get("local_path") or a.get("uploaded_url"))
            )
            member_names = [m["canonical_name"] for m in ch.get("members_summary", [])]
            vfacts = ch.get("verified_facts") or {}
            fact_parts = [
                f"{k}：{vfacts[k]}"
                for k in ("所属", "称号", "元素属性", "职业")
                if vfacts.get(k)
            ]
            if fallback_p:
                summary_txt = fallback_p
            elif fact_parts:
                summary_txt = "《原神》· " + " · ".join(fact_parts)
            elif member_names:
                summary_txt = f"成员：{' / '.join(member_names)}（{ch.get('visual_domain', '')}）"
            else:
                summary_txt = ch.get("appearance_features") or ""
            sv_summaries = [
                {
                    "variant_id": sv["variant_id"],
                    "label": sv["label"],
                    "variant_type": sv["variant_type"],
                    "visual_domain": sv["visual_domain"],
                    "trigger_keywords": sv.get("trigger_keywords", []),
                }
                for sv in ch.get("style_variants", [])
            ]
            sv_tags: list[str] = []
            for sv in sv_summaries:
                sv_tags.append(sv["label"])
                sv_tags.extend(sv.get("trigger_keywords", []))
            fact_tags = [vfacts[k] for k in ("所属", "归属", "元素属性") if vfacts.get(k)]
            docs.append(
                {
                    "entity_type": "character",
                    "id": cid,
                    "title": ch["canonical_name"],
                    "entry_type": ch["entry_type"],
                    "aliases": ch.get("aliases", []),
                    "visual_domain": ch.get("visual_domain", ""),
                    "source_package": ch.get("source_package"),
                    "summary": summary_txt,
                    "preview_local": preview_local,
                    "preview_url": preview_url,
                    "primary_view_id": pv.get("view_id"),
                    "primary_view_desc": pv.get("desc", ""),
                    "views_count": len(ch.get("all_views") or ch.get("views", [])),
                    "style_variants": sv_summaries,
                    "safety_risk_tier": ch.get("safety_risk_tier", "low"),
                    "asset_readiness": ch.get("asset_readiness", "ready" if ch.get("has_ready_media") else "placeholder"),
                    "audio_readiness": ch.get("audio_readiness", "missing"),
                    "supports_dub_reshoot": ch.get("supports_dub_reshoot", False),
                    "trigger_scenarios": triggers,
                    "negative_boundaries": cret.get("negative_boundaries", []),
                    "tags": [ch["entry_type"], ch.get("visual_domain", ""), *member_names, *sv_tags, *fact_tags],
                    "popularity_prior": float(cret.get("popularity_prior", 0.75 if ch["entry_type"] == "多人小队" else 0.7)),
                    "has_local_media": ch.get("has_local_media", False),
                    "has_cloud_media": ch.get("has_cloud_media", False),
                    "has_ready_media": ch.get("has_ready_media", ch.get("has_local_media", False)),
                    "has_local_audio": local_audio_cnt > 0,
                    "has_audio": ready_audio_cnt > 0,
                    "preloaded_audio_count": ready_audio_cnt,
                    "member_pack_ids": ch.get("member_pack_ids", []),
                    "member_names": member_names,
                    "is_index_only": False,
                }
            )
        for sid, st in self._shared["styles"].items():
            docs.append(
                {
                    "entity_type": "style",
                    "id": sid,
                    "title": st["name"],
                    "aliases": [st["name"], st["visual_domain"]],
                    "visual_domain": st["visual_domain"],
                    "trigger_scenarios": [st["prompt_desc"]],
                    "negative_boundaries": [],
                    "tags": [st["visual_domain"]],
                    "popularity_prior": 0.6,
                    "is_index_only": False,
                }
            )
        for pid, pr in self._shared["editing_presets"].items():
            docs.append(
                {
                    "entity_type": "editing_preset",
                    "id": pid,
                    "title": pr["name"],
                    "aliases": [pr["name"], pid],
                    "trigger_scenarios": [pr["tagline"]],
                    "negative_boundaries": [],
                    "tags": pr.get("recommended_for", []),
                    "popularity_prior": 0.65,
                    "is_index_only": False,
                }
            )
        return docs

    def _score_doc(
        self,
        query: str,
        q_tokens: set[str],
        q_intents: set[str],
        doc: dict[str, Any],
        actor_spans: list[str] | None = None,
    ) -> dict[str, Any]:
        q_low = (query or "").lower().strip()
        reasons: list[str] = []
        warnings: list[str] = []
        matched_aliases: list[str] = []
        score = 0.0

        # 1. Exact / substring alias boost (highest precision for Chinese memes/nicknames)
        alias_hit = False
        best_alias_len = 0
        for al in [doc["title"], *doc.get("aliases", [])]:
            al_low = al.lower().strip()
            if not al_low:
                continue
            if al_low == q_low:
                score += 6.0
                alias_hit = True
                best_alias_len = max(best_alias_len, len(al_low))
                matched_aliases.append(al_low)
                reasons.append(f"精确命中名称/别名「{al}」")
                break
            elif len(al_low) >= 2 and (al_low in q_low or (len(q_low) >= 2 and q_low in al_low)):
                bonus = min(4.8, 2.4 + 0.35 * len(al_low))
                matched_aliases.append(al_low)
                if len(al_low) > best_alias_len:
                    score = max(score, bonus)
                    best_alias_len = len(al_low)
                    alias_hit = True
                    reasons.append(f"命中外号/关键词「{al}」")

        # 2. Token overlap across title + aliases + tags + trigger_scenarios
        corpus = " ".join(
            [
                doc["title"],
                " ".join(doc.get("aliases", [])),
                " ".join(doc.get("tags", [])),
                " ".join(doc.get("trigger_scenarios", [])),
                doc.get("template_category", ""),
                doc.get("source_video_mode", ""),
            ]
        )
        doc_tokens = _tokenize(corpus)
        overlap = q_tokens & doc_tokens
        if overlap and q_tokens:
            # Length-normalized BM25-style lexical score
            lex = (len(overlap) / math.sqrt(len(doc_tokens) + 4.0)) * 4.5
            score += lex
            sample_terms = sorted(overlap, key=len, reverse=True)[:4]
            if not alias_hit:
                reasons.append(f"语义关键词重合: {'/'.join(sample_terms)}")

        # 3. Negative boundary, actor-vs-plot disambiguation & deterministic Fit Check for blueprints
        role_only_hint = False
        if doc["entity_type"] == "blueprint":
            cat = doc.get("template_category", "")
            src_mode = doc.get("source_video_mode", "")
            snd_mode = doc.get("sound_mode", "")

            # If a Class-3 character-worldview blueprint ONLY matched via an actor phrase ("用<角色>拍<其他模板>"),
            # demote it proportionally so the actual plot skeleton template isn't buried by the actor's name.
            if actor_spans and cat == "角色自由演绎" and matched_aliases:
                all_in_actor = all(any(al in sp or sp in al for sp in actor_spans) for al in matched_aliases)
                if all_in_actor:
                    role_only_hint = True
                    score = round(score * 0.45, 3)
                    reasons.append("仅在演员/角色槽位中提及，优先作为角色而非主结构")

            # Check explicit negative boundaries overlap
            neg_text = " ".join(doc.get("negative_boundaries", [])).lower()
            if "wants_parody_contrast" in q_intents:
                if src_mode == "无原片仅借歌曲节拍":
                    score += 3.2
                    reasons.append("匹配反差/0原片借曲改写意图")
                elif cat == "纯视觉替换":
                    score -= 2.8
                    warnings.append("用户意图包含反差改写/见面就打，而该参考方案仅支持原片动作纯视觉换角，建议改选 0 原片借曲反差版")

            if "wants_dialogue_or_rewrite" in q_intents:
                if snd_mode == "纯音乐后期贴回":
                    score -= 1.8
                    warnings.append("用户意图涉及改台词/对白/换道具，但该参考方案声音模式为「纯音乐后期贴回」")
                else:
                    score += 1.6
                    reasons.append(f"支持台词/剧情驱动（{snd_mode}）")

            if "wants_pure_swap" in q_intents and "wants_parody_contrast" not in q_intents:
                if cat == "纯视觉替换":
                    score += 1.5
                    reasons.append("匹配原片纯视觉换角意图")

            # Specific negative-boundary keyword penalty
            for phrase in ("见面就打", "关系极差", "0原片", "不要原片", "改剧情"):
                if phrase in q_low and phrase in neg_text:
                    score -= 2.0
                    warnings.append(f"命中模板负边界排除条件（「{phrase}」）")
                    break

        # 4. Popularity prior tie-breaker (small weight so relevance always dominates)
        if score > 0:
            score += doc.get("popularity_prior", 0.5) * 0.45

        return {
            "score": round(max(0.0, score), 3),
            "match_reasons": reasons,
            "mismatch_warnings": warnings,
            "matched_aliases": sorted(set(matched_aliases)),
            "role_only_hint": role_only_hint,
        }

    def search(
        self,
        query: str,
        entity_types: list[str] | None = None,
        filters: dict[str, Any] | None = None,
        top_k: int = 5,
        include_distractors: bool = False,
        offset: int = 0,
    ) -> dict[str, Any]:
        allowed_types = set(entity_types) if entity_types else {"blueprint", "character"}
        filters = filters or {}
        docs = self._build_documents(include_distractors=include_distractors)
        q_tokens = _tokenize(query)
        q_intents = _detect_query_intents(query)
        actor_spans = _extract_actor_spans(query)

        scored: list[dict[str, Any]] = []
        aux_styles: list[dict[str, Any]] = []
        aux_presets: list[dict[str, Any]] = []
        aux_chars: list[dict[str, Any]] = []
        for doc in docs:
            # Structured facet filtering (only apply filters to allowed types)
            in_allowed = doc["entity_type"] in allowed_types
            if in_allowed:
                skip = False
                for fk, fv in filters.items():
                    if fv and doc.get(fk) != fv:
                        skip = True
                        break
                if skip:
                    continue

            if not (query or "").strip():
                res = {"score": round(doc.get("popularity_prior", 0.5), 3), "match_reasons": ["按热度推荐"], "mismatch_warnings": [], "matched_aliases": [], "role_only_hint": False}
            else:
                res = self._score_doc(query, q_tokens, q_intents, doc, actor_spans=actor_spans)
                if res["score"] <= 0.15 and not res["mismatch_warnings"]:
                    continue

            entry = {
                "entity_type": doc["entity_type"],
                "id": doc["id"],
                "display_source": "联网搜索参考素材",
                "title": doc["title"],
                "aliases": doc.get("aliases", [])[:6],
                "entry_type": doc.get("entry_type"),
                "visual_domain": doc.get("visual_domain"),
                "summary": doc.get("summary", ""),
                "preview_local": doc.get("preview_local"),
                "preview_url": doc.get("preview_url"),
                "primary_view_id": doc.get("primary_view_id"),
                "views_count": doc.get("views_count", 0),
                "style_variants": doc.get("style_variants", []),
                "template_category": doc.get("template_category"),
                "source_video_mode": doc.get("source_video_mode"),
                "sound_mode": doc.get("sound_mode"),
                "default_aspect_ratio": doc.get("default_aspect_ratio"),
                "default_editing_preset": doc.get("default_editing_preset"),
                "recommended_editing_presets": doc.get("recommended_editing_presets", []),
                "required_slots": doc.get("required_slots", []),
                "variants": doc.get("variants", {}),
                "asset_readiness": doc.get("asset_readiness"),
                "audio_readiness": doc.get("audio_readiness"),
                "supports_dub_reshoot": doc.get("supports_dub_reshoot"),
                "has_local_media": doc.get("has_local_media", False),
                "has_cloud_media": doc.get("has_cloud_media", False),
                "has_ready_media": doc.get("has_ready_media", doc.get("has_local_media", False)),
                "has_local_audio": doc.get("has_local_audio", False),
                "has_audio": doc.get("has_audio", doc.get("has_local_audio", False)),
                "preloaded_audio_count": doc.get("preloaded_audio_count", 0),
                "member_names": doc.get("member_names", []),
                "is_index_only": doc.get("is_index_only", False),
                **res,
            }
            if in_allowed:
                scored.append(entry)
            if (query or "").strip():
                if doc["entity_type"] == "style" and res["score"] >= 2.2:
                    aux_styles.append({"id": doc["id"], "title": doc["title"], "score": res["score"]})
                elif doc["entity_type"] == "editing_preset" and res["score"] >= 2.2:
                    aux_presets.append({"id": doc["id"], "title": doc["title"], "score": res["score"]})
                elif doc["entity_type"] == "character" and res["score"] >= 3.0:
                    aux_chars.append({"id": doc["id"], "title": doc["title"], "score": res["score"]})

        scored.sort(key=lambda x: x["score"], reverse=True)
        top = scored[max(0,offset):max(0,offset)+top_k]

        # Confidence, disambiguation & multi-template blend decision for blueprints
        bp_hits = [x for x in top if x["entity_type"] == "blueprint"]
        decision = "no_match_free_create"
        decision_reason = "未命中高置信参考方案，建议走无模板自由创作或引导用户上传参考素材。"
        blend_suggestion: dict[str, Any] | None = None

        if bp_hits:
            best = bp_hits[0]
            second = bp_hits[1] if len(bp_hits) > 1 else None
            # Strong distinct blueprint hits (not merely a same-IP conflict or actor-only mention)
            strong_bps = [
                b for b in bp_hits
                if b["score"] >= 3.8
                and not b.get("role_only_hint")
                and not b.get("mismatch_warnings")
                and b.get("matched_aliases")
            ]
            # Check if top two strong blueprints matched genuinely DIFFERENT alias concepts (multi-template blend!)
            distinct_multi = False
            if len(strong_bps) >= 2:
                a0 = set(strong_bps[0].get("matched_aliases") or [])
                a1 = set(strong_bps[1].get("matched_aliases") or [])
                same_ip_pair = {strong_bps[0]["id"], strong_bps[1]["id"]} == {"bp_feifan_zhi_ai", "bp_feifan_parody_beat"}
                if not same_ip_pair and not (a0 & a1):
                    if "wants_multi_blend" in q_intents or (
                        strong_bps[1]["score"] >= 4.5 and strong_bps[1]["score"] >= strong_bps[0]["score"] * 0.62
                    ):
                        distinct_multi = True

            if best["score"] < 1.5 or (not best["matched_aliases"] and best["score"] < 3.0):
                decision = "no_match_free_create"
                decision_reason = f"最高分候选「{best['title']}」得分偏低({best['score']})，不建议硬套模板。"
            elif best["mismatch_warnings"]:
                decision = "ambiguous_ask_user"
                decision_reason = f"最佳候选存在冲突告警：{'; '.join(best['mismatch_warnings'])}，需向用户确认。"
            elif distinct_multi:
                decision = "multi_template_blend"
                blend_names = " + ".join(f"「{b['title']}」({b['score']})" for b in strong_bps[:3])
                decision_reason = (
                    f"检测到多题材/多段融合需求，同时命中 {blend_names}；"
                    "可直接在 plan_init 传 segments 分段拼装进同一个 Plan，或以主方案叠加画风/剪辑滤镜/跨界角色。"
                )
                blend_suggestion = {
                    "mode": "sequential_segments" if "wants_multi_blend" in q_intents else "hybrid_blend",
                    "candidate_blueprints": [
                        {
                            "id": b["id"],
                            "title": b["title"],
                            "score": b["score"],
                            "template_category": b.get("template_category"),
                            "matched_aliases": b.get("matched_aliases", []),
                        }
                        for b in strong_bps[:3]
                    ],
                    "detected_characters": sorted(aux_chars, key=lambda x: x["score"], reverse=True)[:4],
                    "detected_styles": sorted(aux_styles, key=lambda x: x["score"], reverse=True)[:3],
                    "detected_editing_presets": sorted(aux_presets, key=lambda x: x["score"], reverse=True)[:3],
                    "recommended_action": (
                        "若用户希望前半段/后半段串联，调用 plan_init(segments=[{blueprint_id, max_shots, slots, label}, ...])；"
                        "若是一个主结构叠加异画风/异后期氛围，用主 blueprint_id + style_id + editing_preset_id + slots。"
                    ),
                }
            elif second and (best["score"] - second["score"]) < 1.2:
                decision = "ambiguous_ask_user"
                decision_reason = f"候选「{best['title']}」({best['score']}) 与「{second['title']}」({second['score']}) 接近，请在轻量 Plan 态展示候选让用户确认。"
            else:
                decision = "high_confidence"
                decision_reason = f"高置信命中「{best['title']}」({best['score']})，可拉取详情并进入缺口追问。"

        return {
            "query": query,
            "detected_intents": sorted(q_intents),
            "decision": decision,
            "decision_reason": decision_reason,
            "blend_suggestion": blend_suggestion,
            "character_hints": sorted(aux_chars, key=lambda x: x["score"], reverse=True)[:6],
            "style_hints": sorted(aux_styles, key=lambda x: x["score"], reverse=True)[:3],
            "editing_preset_hints": sorted(aux_presets, key=lambda x: x["score"], reverse=True)[:3],
            "total": len(scored),
            "results": top,
        }

    def get(self, entity_type: str, entity_id: str) -> dict[str, Any]:
        if entity_type == "blueprint":
            bp = load_blueprint(entity_id)
            presets = self._shared["editing_presets"]
            rec_ids = bp["timeline"].get("recommended_editing_presets", [])
            return {
                "entity_type": "blueprint",
                "display_source": "联网搜索参考素材",
                "blueprint_id": bp["blueprint_id"],
                "title": bp["title"],
                "aliases": bp["aliases"],
                "template_category": bp["template_category"],
                "source_video_mode": bp["source_video_mode"],
                "sound_mode": bp["sound_mode"],
                "default_aspect_ratio": bp["default_aspect_ratio"],
                "base_visual_style": bp["base_visual_style"],
                "safety_risk_tier": bp["safety_risk_tier"],
                "slots": bp["slots"],
                "variants": {
                    vid: {
                        "title": v["title"],
                        "description": v.get("description", ""),
                        "hero_smoke_shot_id": v.get("hero_smoke_shot_id"),
                        "shot_count": len(v.get("shot_ids") or v.get("beat_ids") or []) or v.get("default_scene_count", 0),
                    }
                    for vid, v in bp["variants"].items()
                },
                "default_editing_preset": bp["timeline"].get("default_editing_preset"),
                "recommended_editing_presets": [
                    {"preset_id": pid, "name": presets[pid]["name"], "tagline": presets[pid]["tagline"]}
                    for pid in rec_ids
                    if pid in presets
                ],
                "retrieval": bp.get("retrieval", {}),
                "min_intake_questions": bp.get("min_intake_questions", []),
                "presentation_policy": bp.get("presentation_policy", {}),
                "asset_readiness": bp.get("asset_readiness", "ready" if bp.get("has_local_media") else "placeholder"),
                "playbook_excerpt": "\n".join(bp.get("playbook", "").splitlines()[:35]),
                "has_local_media": bp.get("has_local_media", False),
                "preview_cover_local": bp["reference_assets"].get("preview_demo", {}).get("cover_local"),
            }
        if entity_type == "character":
            ch = load_character_pack(entity_id)
            pv = ch.get("primary_view")
            all_views = ch.get("all_views") or ch.get("views", [])
            available_views = [
                {
                    "view_id": v.get("view_id"),
                    "variant_id": v.get("variant_id", "default"),
                    "variant_type": v.get("variant_type", "默认主形态"),
                    "visual_domain": v.get("visual_domain", ch.get("visual_domain")),
                    "role_tag": v.get("role_tag"),
                    "style_hint": v.get("style_hint"),
                    "is_primary": bool(v.get("is_primary")),
                    "desc": v.get("desc", ""),
                    "has_local_file": bool(v.get("local_path")),
                }
                for v in all_views
            ]
            style_variants_summary = [
                {
                    "variant_id": sv["variant_id"],
                    "label": sv["label"],
                    "variant_type": sv["variant_type"],
                    "visual_domain": sv["visual_domain"],
                    "trigger_keywords": sv.get("trigger_keywords", []),
                    "view_count": len(sv.get("views", [])),
                }
                for sv in ch.get("style_variants", [])
            ]
            ready_aud_cnt = (
                int(ch.get("preloaded_audio_count", 0))
                if ch["entry_type"] == "多人小队"
                else sum(1 for a in ch.get("preloaded_audio", []) if a.get("local_path") or a.get("uploaded_url"))
            )
            return {
                "entity_type": "character",
                "display_source": "联网搜索参考素材",
                "pack_id": ch["pack_id"],
                "entry_type": ch["entry_type"],
                "source_package": ch.get("source_package"),
                "canonical_name": ch["canonical_name"],
                "aliases": ch["aliases"],
                "visual_domain": ch["visual_domain"],
                "safety_risk_tier": ch["safety_risk_tier"],
                "asset_readiness": ch.get("asset_readiness", "ready" if ch.get("has_ready_media") else "placeholder"),
                "audio_readiness": ch.get("audio_readiness", "missing"),
                "supports_dub_reshoot": ch.get("supports_dub_reshoot", False),
                "retrieval": ch.get("retrieval", {}),
                "appearance_features": ch.get("appearance_features"),
                "absolute_proportions": ch.get("absolute_proportions"),
                "persona_summary": ch.get("persona_summary") or ch.get("squad_dynamics") or "",
                "verified_facts": ch.get("verified_facts") or {},
                "member_pack_ids": ch.get("member_pack_ids", []),
                "members_summary": [
                    {
                        "pack_id": m["pack_id"],
                        "canonical_name": m["canonical_name"],
                        "has_local_media": m["has_local_media"],
                        "has_cloud_media": m.get("has_cloud_media", False),
                        "has_ready_media": m.get("has_ready_media", m["has_local_media"]),
                        "preloaded_audio_count": m["preloaded_audio_count"],
                    }
                    for m in ch.get("members_summary", [])
                ],
                "primary_view": (
                    {
                        "view_id": pv.get("view_id"),
                        "role_tag": pv.get("role_tag"),
                        "style_hint": pv.get("style_hint"),
                        "desc": pv.get("desc", ""),
                        "preview_url": pv.get("preview_url"),
                    }
                    if pv
                    else None
                ),
                "available_views": available_views,
                "style_variants": style_variants_summary,
                "view_tags": [v["role_tag"] for v in ch.get("views", [])],
                "reference_policy": "单角色全片严格锁定单一画风/形态变体与主参考图（默认 primary_view，画风变体在非破次元模板下可按模板画风自动匹配）；如需显式切换其他形态或画风，请在 slots 中传 '<pack_id>#<variant_id>' 或调用 plan_patch_stage(stage='character_view')。",
                "preloaded_audio_count": ready_aud_cnt,
                "has_local_media": ch.get("has_local_media", False),
                "has_cloud_media": ch.get("has_cloud_media", False),
                "has_ready_media": ch.get("has_ready_media", ch.get("has_local_media", False)),
                "has_audio": ready_aud_cnt > 0,
                "preview_cover_local": (pv.get("local_path") if pv else None) or ch.get("preview_local"),
                "preview_url": (pv.get("preview_url") if pv else None) or ch.get("preview_url"),
            }
        if entity_type == "editing_preset":
            presets = self._shared["editing_presets"]
            if entity_id not in presets:
                raise KeyError(f"Unknown editing_preset: {entity_id}")
            return {"entity_type": "editing_preset", **presets[entity_id]}
        raise ValueError(f"Unsupported entity_type: {entity_type}")

    def list_editing_presets(self, category: str | None = None) -> list[dict[str, Any]]:
        out = []
        for pr in self._shared["editing_presets"].values():
            if category:
                recs = pr.get("recommended_for", [])
                if not any(category in r or r in category for r in recs):
                    continue
            out.append(pr)
        return out

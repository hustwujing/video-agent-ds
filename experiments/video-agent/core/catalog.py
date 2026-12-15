"""Pure, host-agnostic catalog search & retrieval provider (zero Python NLU rules).

This module is strictly a **catalog search engine**, NOT a semantic intent router:
- Indexes blueprints, characters/squads, shared styles, and editing presets.
- Ranks candidates via exact/boundary/fuzzy alias matching + per-type IDF lexical scoring.
- Exposes full structured metadata (``trigger_scenarios``, ``negative_boundaries``,
  ``sound_mode``, ``source_video_mode``, ``total_duration_sec``, ``required_slots``,
  ``asset_readiness``, ``audio_readiness``, ``style_variants``) directly to the Agent LLM
  so all semantic intent classification, negation handling, boundary checks, multi-template
  blending, and missing-character decisions live cleanly in the LLM layer.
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

# Blueprint-only facet filters (must NOT filter out character / style / editing_preset documents)
_BLUEPRINT_ONLY_FILTERS = {
    "template_category",
    "source_video_mode",
    "sound_mode",
    "default_aspect_ratio",
}

# Punctuation/whitespace boundary for 1-char CJK aliases (e.g. 魈, 琴, 空, 荧)
_SINGLE_CHAR_LEFT_BOUND = r"(?:^|[\s,，、。！？；：:\(\（\"'“”《》「」/\\])"
_SINGLE_CHAR_RIGHT_BOUND = r"(?=$|[\s,，、。！？；：:\)\）\"'“”《》「」/\\])"


def _compact_ascii(text: str) -> str:
    """Normalize ASCII runs by lowercasing and removing spaces/underscores/hyphens."""
    return re.sub(r"[\s_\-]+", "", (text or "").lower())


def _levenshtein_bounded(a: str, b: str, max_dist: int = 1) -> int:
    """Compute Levenshtein edit distance with early cutoff at ``max_dist + 1``."""
    if a == b:
        return 0
    la, lb = len(a), len(b)
    if abs(la - lb) > max_dist:
        return max_dist + 1
    prev = list(range(lb + 1))
    for i, ca in enumerate(a, 1):
        curr = [i]
        row_min = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            v = min(curr[-1] + 1, prev[j] + 1, prev[j - 1] + cost)
            curr.append(v)
            if v < row_min:
                row_min = v
        if row_min > max_dist:
            return max_dist + 1
        prev = curr
    return prev[-1]


def _fuzzy_ascii_alias_hit(al_compact: str, query: str) -> bool:
    """Allow general 1-edit typo tolerance for long ASCII aliases (>= 8 chars) without hardcoding typos."""
    if len(al_compact) < 8:
        return False
    for m in re.finditer(r"[a-z0-9][a-z0-9\s_\-]{5,40}[a-z0-9]", (query or "").lower()):
        cand = _compact_ascii(m.group(0))
        if abs(len(cand) - len(al_compact)) <= 1 and _levenshtein_bounded(al_compact, cand, max_dist=1) <= 1:
            return True
    return False


def _alias_matches_with_boundary(alias_low: str, q_low: str, entity_type: str) -> bool:
    """Check whether an alias appears in query with clean ASCII/1-char CJK boundaries."""
    if not alias_low or not q_low:
        return False
    if len(alias_low) == 1:
        if entity_type == "character" and re.fullmatch(r"[\u4e00-\u9fff]", alias_low):
            if alias_low == q_low:
                return True
            pat = re.compile(_SINGLE_CHAR_LEFT_BOUND + re.escape(alias_low) + _SINGLE_CHAR_RIGHT_BOUND)
            return bool(pat.search(q_low))
        return False
    if alias_low in q_low:
        if re.fullmatch(r"[a-z0-9]+", alias_low) and len(alias_low) <= 3:
            return bool(re.search(rf"(?<![a-z0-9]){re.escape(alias_low)}(?![a-z0-9])", q_low))
        return True
    if len(q_low) >= 3 and q_low in alias_low and (len(q_low) / max(1, len(alias_low))) >= 0.55:
        return True
    return False


def _tokenize(text: str) -> set[str]:
    """Tokenize mixed Chinese + English text into lowercase ASCII words and CJK bigrams/trigrams."""
    s = (text or "").lower()
    tokens: set[str] = set()
    for w in re.findall(r"[a-z0-9]+", s):
        if len(w) >= 2:
            tokens.add(w)
    for run in re.findall(r"[\u4e00-\u9fff]+", s):
        if len(run) <= 4:
            tokens.add(run)
        for i in range(len(run)):
            if i + 2 <= len(run):
                tokens.add(run[i : i + 2])
            if i + 3 <= len(run):
                tokens.add(run[i : i + 3])
    return tokens


def _doc_corpus_tokens(doc: dict[str, Any]) -> set[str]:
    corpus = " ".join(
        [
            str(doc.get("title") or ""),
            " ".join(str(x) for x in (doc.get("aliases") or [])),
            " ".join(str(x) for x in (doc.get("tags") or [])),
            " ".join(str(x) for x in (doc.get("trigger_scenarios") or [])),
            str(doc.get("template_category") or ""),
            str(doc.get("source_video_mode") or ""),
            str(doc.get("sound_mode") or ""),
        ]
    )
    return _tokenize(corpus)


class CatalogProvider(ABC):
    """Interface shared by local index and future online ES/Vector service."""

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
    """Pure local hybrid lexical/alias catalog search (drop-in replaceable with online API)."""

    def __init__(self,documents: list[dict[str,Any]]|None=None) -> None:
        self._documents=list(documents) if documents is not None else None
        if self._documents is not None:
            self._blueprints={};self._characters={};self._shared={'editing_presets':{}};self._distractors=[]
            return
        self._blueprints = load_all_blueprints()
        self._characters = load_all_characters()
        self._shared = load_shared_assets()
        ov_path = OVERLAYS_ROOT / "catalog_overrides.json"
        self._distractors = load_json(ov_path).get("distractor_catalog_entries", []) if ov_path.exists() else []

    def _build_documents(self, include_distractors: bool = False) -> list[dict[str, Any]]:
        if self._documents is not None:return list(self._documents)
        docs: list[dict[str, Any]] = []
        for bid, bp in self._blueprints.items():
            ret = bp.get("retrieval", {})
            trigs = list(ret.get("trigger_scenarios", []))
            preview_cover = (bp.get("reference_assets") or {}).get("preview_demo", {}).get("cover_local")
            docs.append(
                {
                    "entity_type": "blueprint",
                    "id": bid,
                    "title": bp["title"],
                    "aliases": list(bp.get("aliases", [])),
                    "template_category": bp["template_category"],
                    "source_video_mode": bp["source_video_mode"],
                    "sound_mode": bp["sound_mode"],
                    "default_aspect_ratio": bp["default_aspect_ratio"],
                    "safety_risk_tier": bp.get("safety_risk_tier", "standard"),
                    "trigger_scenarios": trigs,
                    "summary": trigs[0] if trigs else (bp.get("base_visual_style") or ""),
                    "preview_local": preview_cover,
                    "negative_boundaries": list(ret.get("negative_boundaries", [])),
                    "required_slots": list(ret.get("required_slots", [])),
                    "ip_family": ret.get("ip_family"),
                    "tags": list(ret.get("tags", [])),
                    "popularity_prior": float(ret.get("popularity_prior", 0.5)),
                    "default_editing_preset": bp["timeline"].get("default_editing_preset"),
                    "recommended_editing_presets": list(bp["timeline"].get("recommended_editing_presets", [])),
                    "total_duration_sec": round(
                        sum(float(s.get("duration_sec") or 0.0) for s in (bp.get("shots") or bp.get("beats") or []))
                        or float((bp.get("timeline") or {}).get("total_duration_sec") or 0.0),
                        1,
                    ),
                    "variants": {
                        vid: {"title": v["title"], "hero_smoke_shot_id": v.get("hero_smoke_shot_id")}
                        for vid, v in bp.get("variants", {}).items()
                    },
                    "asset_readiness": bp.get("asset_readiness", "ready" if bp.get("has_local_media") else "placeholder"),
                    "min_intake_questions": list(bp.get("min_intake_questions", [])),
                    "presentation_policy": dict(bp.get("presentation_policy", {})),
                    "has_local_media": bp.get("has_local_media", False),
                    "is_index_only": False,
                }
            )
        if include_distractors:
            for d in self._distractors:
                ret = d.get("retrieval", {})
                trigs = list(ret.get("trigger_scenarios", []))
                docs.append(
                    {
                        "entity_type": d["entity_type"],
                        "id": d["id"],
                        "title": d["title"],
                        "aliases": list(d.get("aliases", [])),
                        "template_category": d.get("template_category", ""),
                        "source_video_mode": d.get("source_video_mode", ""),
                        "sound_mode": d.get("sound_mode", ""),
                        "default_aspect_ratio": d.get("default_aspect_ratio", "16:9 横屏"),
                        "safety_risk_tier": d.get("safety_risk_tier", "standard"),
                        "trigger_scenarios": trigs,
                        "summary": trigs[0] if trigs else d["title"],
                        "negative_boundaries": list(ret.get("negative_boundaries", [])),
                        "required_slots": list(ret.get("required_slots", [])),
                        "tags": list(ret.get("tags", [])),
                        "popularity_prior": float(ret.get("popularity_prior", 0.5)),
                        "default_editing_preset": "edit_mv_beat_sync",
                        "recommended_editing_presets": ["edit_mv_beat_sync", "edit_douyin_hook_frame"],
                        "variants": {},
                        "asset_readiness": "index_only",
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
                ip_label = str(
                    ch.get("ip_family")
                    or ch.get("franchise")
                    or ch.get("work_title")
                    or vfacts.get("作品")
                    or ""
                ).strip()
                prefix_ip = f"《{ip_label}》· " if ip_label else ""
                summary_txt = prefix_ip + " · ".join(fact_parts)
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
                    "trigger_keywords": list(sv.get("trigger_keywords", [])),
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
                    "aliases": list(ch.get("aliases", [])),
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
                    "supports_native_dialogue": True,
                    "voice_note": (
                        "含预装干声，可挂载 [参考音频N] 锁定专属音色"
                        if ready_audio_cnt > 0
                        else "纯视觉角色（无预装干声），可正常分配台词与 speakers，由视频模型按人设情绪原生自然配音开口"
                    ),
                    "trigger_scenarios": triggers,
                    "negative_boundaries": list(cret.get("negative_boundaries", [])),
                    "tags": [ch["entry_type"], ch.get("visual_domain", ""), *member_names, *sv_tags, *fact_tags],
                    "popularity_prior": float(cret.get("popularity_prior", 0.75 if ch["entry_type"] == "多人小队" else 0.7)),
                    "has_local_media": ch.get("has_local_media", False),
                    "has_cloud_media": ch.get("has_cloud_media", False),
                    "has_ready_media": ch.get("has_ready_media", ch.get("has_local_media", False)),
                    "has_local_audio": local_audio_cnt > 0,
                    "has_audio": ready_audio_cnt > 0,
                    "preloaded_audio_count": ready_audio_cnt,
                    "member_pack_ids": list(ch.get("member_pack_ids", [])),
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
                    "summary": st["prompt_desc"],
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
                    "summary": pr.get("tagline") or pr.get("description") or "",
                    "trigger_scenarios": [pr.get("tagline") or ""],
                    "negative_boundaries": [],
                    "tags": list(pr.get("recommended_for", [])),
                    "popularity_prior": 0.65,
                    "is_index_only": False,
                }
            )
        return docs

    def _compute_idf_by_type(self, docs: list[dict[str, Any]]) -> tuple[dict[tuple[str, str], set[str]], dict[str, dict[str, float]]]:
        """Compute corpus-driven per-entity-type IDF weights (zero hardcoded stopwords)."""
        doc_tokens_map: dict[tuple[str, str], set[str]] = {}
        df_by_type: dict[str, dict[str, int]] = {}
        count_by_type: dict[str, int] = {}
        for d in docs:
            et = d["entity_type"]
            toks = _doc_corpus_tokens(d)
            doc_tokens_map[(et, d["id"])] = toks
            count_by_type[et] = count_by_type.get(et, 0) + 1
            df_map = df_by_type.setdefault(et, {})
            for t in toks:
                df_map[t] = df_map.get(t, 0) + 1

        idf_by_type: dict[str, dict[str, float]] = {}
        for et, n_docs in count_by_type.items():
            idf_map: dict[str, float] = {}
            for tok, df in df_by_type.get(et, {}).items():
                # Standard smooth IDF: corpus-ubiquitous boilerplate naturally approaches ~0.15,
                # while unique distinguishing terms get ~1.8-4.5 automatically.
                idf_map[tok] = max(0.0, math.log((n_docs + 1.0) / (df + 0.5)))
            idf_by_type[et] = idf_map
        return doc_tokens_map, idf_by_type

    def _score_doc(
        self,
        query: str,
        q_tokens: set[str],
        doc: dict[str, Any],
        doc_tokens: set[str],
        idf_map: dict[str, float],
    ) -> dict[str, Any]:
        q_low = (query or "").lower().strip()
        q_compact = _compact_ascii(query)
        reasons: list[str] = []
        matched_aliases: list[str] = []
        score = float(doc.get('_milvus_score') or 0)

        # 1. Exact / boundary-aware / 1-edit ASCII alias matching
        alias_hit = False
        best_alias_len = 0
        for al in [doc["title"], *doc.get("aliases", [])]:
            al_low = str(al or "").lower().strip()
            al_compact = _compact_ascii(al_low)
            if not al_low:
                continue
            is_ascii_al = bool(re.fullmatch(r"[a-z0-9\s_\-]+", al_low))
            if al_low == q_low or (is_ascii_al and len(al_compact) >= 4 and al_compact == q_compact):
                score += 6.0
                alias_hit = True
                best_alias_len = max(best_alias_len, len(al_low))
                matched_aliases.append(al_low)
                reasons.append(f"精确命中名称/别名「{al}」")
                break
            elif _alias_matches_with_boundary(al_low, q_low, doc["entity_type"]) or (
                is_ascii_al and len(al_compact) >= 5 and al_compact in q_compact
            ):
                eff_len = max(2, len(al_low)) if (doc["entity_type"] == "character" and len(al_low) == 1) else len(al_low)
                bonus = 4.2 if (doc["entity_type"] == "character" and len(al_low) == 1) else min(4.8, 2.4 + 0.35 * eff_len)
                matched_aliases.append(al_low)
                if eff_len > best_alias_len:
                    score = max(score, bonus)
                    best_alias_len = eff_len
                    alias_hit = True
                    reasons.append(f"命中名称/别名「{al}」")
            elif is_ascii_al and _fuzzy_ascii_alias_hit(al_compact, query):
                matched_aliases.append(al_low)
                if len(al_compact) > best_alias_len:
                    score = max(score, 3.8)
                    best_alias_len = len(al_compact)
                    alias_hit = True
                    reasons.append(f"近似命中别名「{al}」")

        # 2. Pure corpus-IDF lexical scoring (zero hardcoded stopwords or intent wordlists)
        overlap = q_tokens & doc_tokens
        if overlap and q_tokens:
            # Collapse subsumed overlapping n-grams (e.g. "二次"/"次元" inside "二次元")
            # so a single 3-char word counts as one lexical match instead of three.
            maximal_overlap = [t for t in overlap if not any(t != o and t in o for o in overlap)]
            weighted_hits = sum(idf_map.get(t, 0.5) for t in maximal_overlap)
            rare_hits = [t for t in maximal_overlap if idf_map.get(t, 0.0) >= 0.75 and len(t) >= 2]
            lex = (weighted_hits / math.sqrt(len(doc_tokens) + 6.0)) * 2.8
            # Without an alias match, require distinguishing (high-IDF) lexical evidence so
            # generic words never produce false-positive hits on unrelated queries.
            if not alias_hit:
                min_rare = 2 if doc["entity_type"] in ("blueprint", "character") else 1
                if len(rare_hits) < min_rare or lex < 0.85:
                    lex = 0.0
            if lex > 0:
                score += lex
                sample_terms = sorted(rare_hits or maximal_overlap, key=lambda t: idf_map.get(t, 0.0), reverse=True)[:4]
                if not alias_hit and sample_terms:
                    reasons.append(f"关键词匹配: {'/'.join(sample_terms)}")

        # 3. Light popularity tie-breaker only when relevant
        if score > 0:
            score += doc.get("popularity_prior", 0.5) * 0.3

        return {
            "score": round(max(0.0, score), 3),
            "match_reasons": reasons,
            "matched_aliases": sorted(set(matched_aliases)),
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
        doc_tokens_map, idf_by_type = self._compute_idf_by_type(docs)
        q_tokens = _tokenize(query)
        q_stripped = (query or "").strip()

        scored: list[dict[str, Any]] = []
        aux_styles: list[dict[str, Any]] = []
        aux_presets: list[dict[str, Any]] = []
        aux_chars: list[dict[str, Any]] = []

        for doc in docs:
            in_allowed = doc["entity_type"] in allowed_types
            if in_allowed:
                skip = False
                for fk, fv in filters.items():
                    if not fv:
                        continue
                    if fk in _BLUEPRINT_ONLY_FILTERS and doc["entity_type"] != "blueprint":
                        continue
                    if doc.get(fk) != fv:
                        skip = True
                        break
                if skip:
                    continue

            if not q_stripped:
                res = {
                    "score": round(doc.get("popularity_prior", 0.5), 3),
                    "match_reasons": ["按热度浏览"],
                    "matched_aliases": [],
                }
            else:
                res = self._score_doc(
                    query,
                    q_tokens,
                    doc,
                    doc_tokens_map.get((doc["entity_type"], doc["id"]), set()),
                    idf_by_type.get(doc["entity_type"], {}),
                )
                if res["score"] <= 0.15:
                    continue

            entry = {
                "entity_type": doc["entity_type"],
                "id": doc["id"],
                "display_source": "联网搜索参考素材",
                "title": doc["title"],
                "aliases": doc.get("aliases", [])[:6],
                "entry_type": doc.get("entry_type"),
                "visual_domain": doc.get("visual_domain"),
                "source_package": doc.get("source_package"),
                "summary": doc.get("summary", ""),
                "trigger_scenarios": doc.get("trigger_scenarios", []),
                "negative_boundaries": doc.get("negative_boundaries", []),
                "preview_local": doc.get("preview_local"),
                "preview_url": doc.get("preview_url"),
                "primary_view_id": doc.get("primary_view_id"),
                "primary_view_desc": doc.get("primary_view_desc", ""),
                "views_count": doc.get("views_count", 0),
                "style_variants": doc.get("style_variants", []),
                "template_category": doc.get("template_category"),
                "source_video_mode": doc.get("source_video_mode"),
                "sound_mode": doc.get("sound_mode"),
                "total_duration_sec": doc.get("total_duration_sec"),
                "default_aspect_ratio": doc.get("default_aspect_ratio"),
                "default_editing_preset": doc.get("default_editing_preset"),
                "recommended_editing_presets": doc.get("recommended_editing_presets", []),
                "required_slots": doc.get("required_slots", []),
                "ip_family": doc.get("ip_family"),
                "variants": doc.get("variants", {}),
                "asset_readiness": doc.get("asset_readiness"),
                "audio_readiness": doc.get("audio_readiness"),
                "supports_dub_reshoot": doc.get("supports_dub_reshoot"),
                "supports_native_dialogue": doc.get("supports_native_dialogue"),
                "voice_note": doc.get("voice_note"),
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
            # Give ask_user the exact token, including the different character prefix.
            prefix = {"character": "char", "blueprint": "blueprint", "style": "style"}.get(doc["entity_type"])
            if prefix and not doc.get("is_index_only"):
                entry["ref_token"] = f"{prefix}:{doc['id']}"
            # The studio pairs actors with a template's required cast. Required
            # slots can also be props, environments or foreground overlays.
            if not q_stripped and doc["entity_type"] == "blueprint" and not doc.get("is_index_only"):
                entry["slots"] = [
                    {key: slot.get(key) for key in ("slot_id", "layer_kind", "role_name")}
                    for slot in ((doc.get("full_metadata") or {}).get("slots", [])
                                 if self._documents is not None else self._blueprints[doc["id"]]["slots"])
                ]
            if in_allowed:
                scored.append(entry)
            if q_stripped:
                if doc["entity_type"] == "style" and res["score"] >= 1.5:
                    aux_styles.append({"id": doc["id"], "title": doc["title"], "score": res["score"]})
                elif doc["entity_type"] == "editing_preset" and res["score"] >= 1.5:
                    aux_presets.append({"id": doc["id"], "title": doc["title"], "score": res["score"]})
                elif doc["entity_type"] == "character" and (res.get("matched_aliases") or res["score"] >= 2.0):
                    aux_chars.append({"id": doc["id"], "title": doc["title"], "score": res["score"]})

        scored.sort(key=lambda x: x["score"], reverse=True)

        # Fair mixed ranking: when both blueprints and characters are requested, ensure top
        # matching blueprints aren't crowded out of top_k by multiple character alias hits.
        page=scored[max(0,int(offset)):]
        all_bp_hits = [x for x in page if x["entity_type"] == "blueprint"]
        if q_stripped and {"blueprint", "character"}.issubset(allowed_types) and all_bp_hits:
            top = page[:top_k]
            top_ids = {(x["entity_type"], x["id"]) for x in top}
            missing_bps = [b for b in all_bp_hits[:2] if (b["entity_type"], b["id"]) not in top_ids and b["score"] >= 1.5]
            if missing_bps:
                kept_bp = [x for x in top if x["entity_type"] == "blueprint"]
                kept_other = [x for x in top if x["entity_type"] != "blueprint"]
                must_bps = sorted([*kept_bp, *missing_bps], key=lambda x: x["score"], reverse=True)[: min(2, top_k)]
                must_keys = {(x["entity_type"], x["id"]) for x in must_bps}
                rem = sorted(
                    [x for x in [*kept_bp, *kept_other] if (x["entity_type"], x["id"]) not in must_keys],
                    key=lambda x: x["score"],
                    reverse=True,
                )[: max(0, top_k - len(must_bps))]
                top = sorted([*must_bps, *rem], key=lambda x: x["score"], reverse=True)
        else:
            top = page[:top_k]

        return {
            "query": query,
            "entity_types": sorted(allowed_types),
            "filters": filters,
            "total_matched": len(scored),
            "results": top,
            "character_hints": sorted(aux_chars, key=lambda x: x["score"], reverse=True)[:6],
            "style_hints": sorted(aux_styles, key=lambda x: x["score"], reverse=True)[:3],
            "editing_preset_hints": sorted(aux_presets, key=lambda x: x["score"], reverse=True)[:3],
        }

    def get(self, entity_type: str, entity_id: str) -> dict[str, Any]:
        if self._documents is not None:
            document=next((dict(row) for row in self._documents if row.get('entity_type')==entity_type and row.get('id')==entity_id),None)
            if not document:raise KeyError(entity_id)
            metadata=document.pop('full_metadata',{}) or {}
            if entity_type=='blueprint':
                return {**document,'display_source':'联网搜索参考素材','blueprint_id':entity_id,
                        'slots':metadata.get('slots',[]),'retrieval':metadata.get('retrieval',{}),
                        'min_intake_questions':metadata.get('min_intake_questions',[]),
                        'presentation_policy':metadata.get('presentation_policy',{}),
                        'base_visual_style':metadata.get('base_visual_style','')}
            if entity_type=='character':
                return {**document,'display_source':'联网搜索参考素材','pack_id':entity_id,
                        'canonical_name':document.get('title',''),'retrieval':metadata.get('retrieval',{}),
                        'appearance_features':metadata.get('appearance_features'),
                        'absolute_proportions':metadata.get('absolute_proportions'),
                        'verified_facts':metadata.get('verified_facts',{})}
            return {**metadata,**document,'entity_type':entity_type,'display_source':'联网搜索参考素材'}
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
                "adaptability_summary": {
                    "schema_version": (bp.get("adaptability") or {}).get("schema_version"),
                    "composable_layers": {
                        lk: {
                            "kind": lv.get("kind"),
                            "role_name": lv.get("role_name"),
                            "supported_modes": lv.get("supported_modes"),
                            "default_mode": lv.get("default_mode"),
                        }
                        for lk, lv in ((bp.get("adaptability") or {}).get("composable_layers") or {}).items()
                    },
                    "cast_mode_policy": (bp.get("adaptability") or {}).get("cast_mode_policy") or {},
                    "supports_dynamic_npc_slots": bool((bp.get("adaptability") or {}).get("supports_dynamic_npc_slots")),
                },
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
                "supports_native_dialogue": True,
                "voice_note": (
                    "含预装干声，可挂载 [参考音频N] 锁定专属音色"
                    if ready_aud_cnt > 0
                    else "纯视觉角色（无预装干声），可正常分配台词与 speakers，由视频模型按人设情绪原生自然配音开口"
                ),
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
        if entity_type == "style":
            styles = self._shared.get("styles") or {}
            if entity_id not in styles:
                raise KeyError(f"Unknown style: {entity_id}")
            return {"entity_type": "style", **styles[entity_id]}
        raise ValueError(f"Unsupported entity_type: {entity_type}")

    def list_editing_presets(self, category: str | None = None) -> list[dict[str, Any]]:
        if self._documents is not None:
            rows=[]
            for document in self._documents:
                if document.get('entity_type')!='editing_preset':continue
                preset=document.get('full_metadata') or document
                if category and not any(category in value or value in category for value in preset.get('recommended_for',document.get('tags',[]))):continue
                rows.append(preset)
            return rows
        out = []
        for pr in self._shared["editing_presets"].values():
            if category:
                recs = pr.get("recommended_for", [])
                if not any(category in r or r in category for r in recs):
                    continue
            out.append(pr)
        return out

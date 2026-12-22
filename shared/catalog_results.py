"""Source a2c51887 relevance gates and score fusion over bounded shared candidates.

No corpus loading, vector training, remote request or per-user cache lives here.
"""
from typing import Any
from .runtime_config import value

_BLUEPRINT_ONLY_FILTERS = {'template_category', 'source_video_mode', 'sound_mode', 'default_aspect_ratio'}


class Results:
    def __init__(self, documents, signals):
        if len(documents) > value('LIBRARY_SEARCH_CANDIDATES'):
            raise ValueError('Catalog reranking candidate bound exceeded')
        self.documents = documents
        self.signals = signals

    def search(
        self,
        query: str,
        entity_types: list[str] | None = None,
        filters: dict[str, Any] | None = None,
        top_k: int = 5,
        offset: int = 0,
    ) -> dict[str, Any]:
        allowed_types = set(entity_types) if entity_types else {"blueprint", "character"}
        filters = filters or {}
        docs = self.documents
        # One extra row is the server-side has_more sentinel used by Studio.
        top_k = max(1, min(int(top_k), value("LIST_MAX_PAGE_SIZE")+1))
        offset = max(0, int(offset))
        if offset + top_k > value("LIBRARY_SEARCH_SCAN_LIMIT"):
            raise ValueError("Catalog page exceeds scan budget")
        q_stripped = (query or "").strip()

        scored: list[dict[str, Any]] = []
        aux_styles: list[dict[str, Any]] = []
        aux_presets: list[dict[str, Any]] = []
        aux_chars: list[dict[str, Any]] = []

        if not q_stripped:
            for doc in docs:
                in_allowed = doc["entity_type"] in allowed_types
                if in_allowed and self._fails_filters(doc, filters):
                    continue
                if not in_allowed:
                    continue
                res = {
                    "score": round(doc.get("popularity_prior", 0.5), 3),
                    "match_reasons": ["按热度浏览"],
                    "matched_aliases": [],
                }
                scored.append(self._format_search_entry(doc, res, include_slots=True))
            scored.sort(key=lambda x: x["score"], reverse=True)
            return {
                "query": query,
                "entity_types": sorted(allowed_types),
                "filters": filters,
                "total_matched": len(scored),
                "results": scored[offset:offset+top_k],
                "character_hints": [],
                "style_hints": [],
                "editing_preset_hints": [],
            }

        # Evaluate Track 1 across all docs (keeping filtered-out non-allowed docs for aux hints)
        candidates: list[tuple[dict[str, Any], bool, dict[str, Any], dict[str, Any]]] = []
        lex_rank_pools: dict[str, list[tuple[float, str]]] = {}
        sem_rank_pools: dict[str, list[tuple[float, str]]] = {}

        for doc in docs:
            et = doc["entity_type"]
            in_allowed = et in allowed_types
            if in_allowed and self._fails_filters(doc, filters):
                continue

            facts = self.signals[(doc["entity_type"], doc["id"])]
            lex, sem = facts['lexical'], facts['semantic']

            # Hybrid cross-track reinforcement: if lexical had a partial signal + semantic is close
            hybrid_reinforced = (
                not lex["lex_qualified"]
                and not sem["sem_qualified"]
                and et == "blueprint"
                and lex["bm25_raw"] >= 1.8
                and sem["concept_cos"] >= 0.38
                and bool(sem.get("has_non_generic"))
            )

            if not (lex["lex_qualified"] or sem["sem_qualified"] or hybrid_reinforced):
                continue

            if lex["lex_qualified"]:
                lex_rank_pools.setdefault(et, []).append((lex["lex_total"], doc["id"]))
            if sem["sem_qualified"] or hybrid_reinforced:
                sem_rank_pools.setdefault(et, []).append((sem["sem_sim"], doc["id"]))
            candidates.append((doc, in_allowed, lex, sem))

        # Per-type RRF ranks for Track 1 and Track 2
        lex_ranks: dict[tuple[str, str], int] = {}
        for et, pool in lex_rank_pools.items():
            pool.sort(key=lambda x: x[0], reverse=True)
            for rank, (_sc, did) in enumerate(pool, 1):
                lex_ranks[(et, did)] = rank

        sem_ranks: dict[tuple[str, str], int] = {}
        for et, pool in sem_rank_pools.items():
            pool.sort(key=lambda x: x[0], reverse=True)
            for rank, (_sc, did) in enumerate(pool, 1):
                sem_ranks[(et, did)] = rank

        # Calibrated Hybrid Score Fusion (Lexical + Semantic Cosine + RRF + Popularity)
        rrf_k = 20.0
        for doc, in_allowed, lex, sem in candidates:
            et = doc["entity_type"]
            did = doc["id"]
            key = (et, did)
            reasons = list(lex["reasons"])

            if not lex["alias_hit"] and lex["lex_qualified"] and lex["sample_terms"]:
                reasons.append(f"BM25关键词匹配: {'/'.join(lex['sample_terms'])}")

            sem_sim = float(sem["sem_sim"])
            if sem["sem_qualified"] or (not lex["lex_qualified"] and sem_sim > 0.0):
                sem_points = 3.4 * sem_sim
                if not lex["alias_hit"]:
                    if sem.get("dense_cos", 0.0) >= 0.55:
                        reasons.append(f"稠密语义向量匹配(cos={sem['dense_cos']:.2f})")
                    elif sem.get("matched_concepts"):
                        reasons.append(f"语义向量匹配(cos={sem_sim:.2f}): {'/'.join(sem['matched_concepts'])}")
                    else:
                        reasons.append(f"语义向量匹配(cos={sem_sim:.2f})")
            else:
                # Mild semantic tie-break for pure lexical hits
                sem_points = 0.75 * sem_sim

            r_lex = lex_ranks.get(key)
            r_sem = sem_ranks.get(key)
            rrf_bonus = 0.0
            if r_lex is not None:
                rrf_bonus += 0.35 * (rrf_k / (rrf_k + r_lex))
            if r_sem is not None:
                rrf_bonus += 0.35 * (rrf_k / (rrf_k + r_sem))

            total_score = lex["lex_total"] + sem_points + rrf_bonus + doc.get("popularity_prior", 0.5) * 0.3
            if et == "character" and lex.get("match_confidence") == "weak":
                total_score *= 0.5
            if total_score <= 0.15:
                continue

            res = {
                "score": round(max(0.0, total_score), 3),
                "match_reasons": reasons,
                "matched_aliases": lex["matched_aliases"],
            }
            if et == "character":
                res["match_confidence"] = lex.get("match_confidence") or "weak"
            entry = self._format_search_entry(doc, res, include_slots=False)
            if in_allowed:
                scored.append(entry)

            if et == "style" and res["score"] >= 1.5:
                aux_styles.append({"id": did, "title": doc["title"], "score": res["score"]})
            elif et == "editing_preset" and res["score"] >= 1.5:
                aux_presets.append({"id": did, "title": doc["title"], "score": res["score"]})
            elif et == "character" and res["match_confidence"] != "weak" and (lex["alias_hit"] or res["score"] >= 2.0):
                aux_chars.append({"id": did, "title": doc["title"], "score": res["score"]})

        scored.sort(key=lambda x: x["score"], reverse=True)

        # Fair mixed ranking: when both blueprints and characters are requested, ensure top
        # matching blueprints aren't crowded out of top_k by multiple character alias hits.
        page = scored[offset:]
        all_bp_hits = [x for x in page if x["entity_type"] == "blueprint"]
        if {"blueprint", "character"}.issubset(allowed_types) and all_bp_hits:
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

    @staticmethod
    def _fails_filters(doc: dict[str, Any], filters: dict[str, Any]) -> bool:
        for fk, fv in filters.items():
            if not fv:
                continue
            if fk in _BLUEPRINT_ONLY_FILTERS and doc["entity_type"] != "blueprint":
                continue
            if doc.get(fk) != fv:
                return True
        return False

    @staticmethod
    def _format_search_entry(
        doc: dict[str, Any],
        res: dict[str, Any],
        *,
        include_slots: bool,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "entity_type": doc["entity_type"],
            **({"match_confidence": "weak"} if doc["entity_type"] == "character" else {}),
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
            "preview_video_local": doc.get("preview_video_local"),
            **({"preview_cover_local": doc.get("preview_local")} if doc["entity_type"] == "blueprint" else {}),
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
        if include_slots and doc["entity_type"] == "blueprint" and not doc.get("is_index_only"):
            entry["slots"] = [dict(slot) for slot in (doc.get("_slots_summary") or [])]
        return entry

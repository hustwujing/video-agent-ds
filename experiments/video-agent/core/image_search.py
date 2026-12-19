"""Task-specific image retrieval, ranking and reference image registration."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import urllib.parse
from http.client import HTTPException
from abc import ABC, abstractmethod
from .search_runtime import SearchPool, check_wave
from pathlib import Path
from typing import Any, Callable

from . import media_crawler as crawler
from . import web_research as web
from .catalog import _tokenize
from .media_crawler import HttpFetcher, load_search_site_profiles
from contextvars import ContextVar
from shared.discovery_contract import HTTP_WORKERS, MAX_CANDIDATES, MAX_RESULTS, MAX_PAGE, validate_options
from shared.discovery_diagnostics import observe, record
from shared.errors import OperationError

Candidate = dict[str, Any]


def _host(site: str) -> str:
    site = str(site or "").strip().removeprefix("site:")
    host = web._hostname_of(site if "://" in site or site.startswith("//") else "//" + site).rstrip(".")
    return host if re.fullmatch(r"[a-z0-9.-]+", host) else ""


def _matches(host: str, domains) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def targeted_sites(task_type: str, preferred_sites: list[str] | None) -> list[str]:
    profile = load_search_site_profiles()["profiles"].get(task_type, {})
    return list(dict.fromkeys(filter(None, [
        *map(_host, preferred_sites or []), *profile.get("site_search_domains", []),
    ])))


def _domain_score(cand, profile, preferred_sites, profiles):
    url = cand.get("image_url") or ""
    host = _host(url or cand.get("domain") or cand.get("source_domain"))
    hosts = {host, _host(cand.get("source_url"))} - {""}
    weights = profiles["domain_weights"]
    first = profile["tier1_domains"]
    score, tier = 0.0, "general"
    if isinstance(first, dict):
        for group, domains in first.items():
            if any(_matches(h, domains) for h in hosts):
                score, tier = profile["tier1_weights"][group], "tier1"
                break
    elif any(_matches(h, first) for h in hosts):
        score, tier = profile["tier1_weight"], "tier1"
    if tier == "general" and any(_matches(h, profile.get("tier2_domains", [])) for h in hosts):
        score, tier = weights["tier2"], "tier2"
    preferred = list(filter(None, map(_host, preferred_sites or [])))
    if any(_matches(h, preferred) for h in hosts):
        score = weights["preferred"]
    penalties = profile.get("penalized_domains", {})
    penalty = next((v for d, v in penalties.items() if any(_matches(h, [d]) for h in hosts)), None)
    if penalty is None and any(_matches(h, profiles["low_quality_seo_domains"]) for h in hosts):
        penalty = weights["low_quality_seo"]
    if penalty is not None:
        score, tier = penalty, "fallback"
    for pattern, value in profile.get("penalized_path_patterns", {}).items():
        if pattern in url.lower():
            score, tier = score + value, "fallback"
    return score, tier


_GENERIC_IMAGE_TERMS = {
    "立绘", "人设", "设定", "设定图", "概念设定图", "拟人", "拟人化", "二创", "插画", "图片",
    "参考图", "高清", "动漫", "萌娘百科", "百科", "场景", "背景", "无人物", "表情包", "梗图",
    "原图", "头像", "封面", "三视图", "角色", "人物", "全身", "半身", "特写", "风格", "画风",
    "anime", "portrait", "landscape", "photo", "art", "character",
}

_GENERIC_SHORT_LATIN_TERMS = {
    "ai", "2d", "3d", "4k", "8k", "hd", "cg", "oc", "pv", "mv", "vs",
    "ip", "ui", "ux", "qa", "it", "pc", "vr", "ar", "bg", "tv", "cn",
    "jp", "en", "uk", "us", "id", "no", "ok", "up", "op", "ed", "sp",
    "ex", "re", "v2", "v3", "v4", "chan", "tan", "kun", "san",
}

_PERSONA_ATTR_TERMS = (
    "娘化", "拟人", "拟人化", "美少女", "少女", "萌娘", "龙娘", "白龙娘", "猫娘",
    "狐娘", "兔娘", "机娘", "大小姐", "圣女", "魔女", "巫女", "女仆", "少年", "正太",
    "御姐", "萝莉", "吉祥物", "看板娘", "虚拟形象",
)

_ART_COLLECTION_CUES = (
    "立绘", "原画", "人设", "设定图", "三视图", "差分", "插画", "壁纸", "同人", "画师", "约稿", "表情包",
)

_STRONG_CHAR_ART_NOISE_CJK_CUES = (
    "教程", "生成教程", "怎么用", "如何使用", "怎么使用", "如何调教",
    "安装", "下载安装", "部署", "接入", "一次接入", "提示词", "工作流", "插件", "参数",
    "评测", "测评", "实测", "上手", "免费用", "白嫖", "定价", "收费",
    "a股", "融资", "市值", "股价", "财报", "开发成本", "商业化", "发布会", "重磅发布",
    "引争议", "批评", "失控风险", "开源模型", "算力", "芯片",
)
_STRONG_CHAR_ART_NOISE_ASCII_RE = re.compile(
    r"(?<![a-z])(?:pricing|development\s+cost|how\s+to\s+use|api\s*key|tutorial|guide|prompt|workflow)s?(?![a-z])"
)
_SOFT_CHAR_ART_NOISE_TITLE_CUES = (
    "调教", "大模型", "多模态", "永别了",
)

_TRUSTED_CHAR_ART_TIER1_KINDS = frozenset({"bwiki_art", "moegirl_main"})

_CHAR_ART_NOISE_HOSTS = (
    "finance.sina.com.cn", "tech.sina.com.cn", "36kr.com", "ithome.com", "huxiu.com",
    "cls.cn", "eastmoney.com", "wallstreetcn.com", "csdn.net", "juejin.cn",
    "cnblogs.com", "segmentfault.com", "qiniu.com",
)

_MOEGIRL_DIRECT_IMAGE_HOSTS = ("storage.moegirl.org.cn", "img.moegirl.org.cn")
_SO360_ART_ANCHORS = ("立绘", "二次元", "萌娘百科", "原画", "插画", "人设", "设定图")


def _has_art_collection_cue(text: str) -> bool:
    s = str(text or "").lower()
    return any(cue in s for cue in _ART_COLLECTION_CUES)


def _infer_image_visual_domain(task_type: str, style_hint: str = "", source_kind: str = "") -> str:
    """Derive a coarse visual domain solely from explicit retrieval task/style metadata."""
    st = str(style_hint or "").strip().lower()
    tt = str(task_type or "").strip().lower()
    sk = str(source_kind or "").strip().lower()
    if st == "photo" or tt == "real_photo":
        return "写实真人"
    if st in ("anime", "illustration", "concept_art"):
        return "二维动漫"
    if tt == "character_art" and st != "photo" and sk != "bilibili_cover":
        return "二维动漫"
    return ""


def _primary_subject_keys(query: str) -> list[str]:
    """Extract the leading subject anchor(s) from a search query so off-topic hits do not win on domain/adjectives."""
    raw_parts = [p.strip() for p in re.split(r"[\s/、,，·|]+", str(query or "")) if p.strip()]
    seed_games = {k.lower() for k in load_search_site_profiles().get("bwiki_slug_seeds", {})}
    non_generic = [
        p.lower() for p in raw_parts
        if p.lower() not in _GENERIC_IMAGE_TERMS and not p.lower().startswith("site:")
    ]
    if not non_generic:
        return []
    # Skip a leading game-name prefix (e.g. "原神 胡桃") when a concrete character/subject token immediately follows.
    start = (
        1
        if len(non_generic) >= 2
        and non_generic[0] in seed_games
        and non_generic[1] not in _GENERIC_SHORT_LATIN_TERMS
        else 0
    )
    if all(p in _GENERIC_SHORT_LATIN_TERMS for p in non_generic[start:]):
        return []
    first = non_generic[start]
    keys: list[str] = []

    def _add(tok: str) -> None:
        if tok and tok not in keys:
            keys.append(tok)

    def _add_latin(tok: str) -> None:
        if tok and tok not in _GENERIC_SHORT_LATIN_TERMS:
            _add(tok)

    if first in _GENERIC_SHORT_LATIN_TERMS:
        # Never anchor on bare generic short Latin tokens like "ai" alone; pair with the next concrete token.
        if start + 1 < len(non_generic) and non_generic[start + 1] not in _GENERIC_SHORT_LATIN_TERMS:
            _add(f"{first} {non_generic[start + 1]}")
        else:
            next_concrete = next((p for p in non_generic[start + 1:] if p not in _GENERIC_SHORT_LATIN_TERMS), "")
            if next_concrete:
                _add(next_concrete)
                for latin in re.findall(r"[a-z0-9]{2,}", next_concrete):
                    _add_latin(latin)
    else:
        _add(first)
        for latin in re.findall(r"[a-z0-9]{2,}", first):
            _add_latin(latin)

    # Optionally include a distinct non-generic ASCII identifier in the immediate next token (e.g. a bilingual alias),
    # without swallowing trailing CJK descriptive modifiers or generic short tokens like "ai".
    if start + 1 < len(non_generic) and first not in _GENERIC_SHORT_LATIN_TERMS:
        second = non_generic[start + 1]
        if second not in _GENERIC_SHORT_LATIN_TERMS:
            second_latins = [lat for lat in re.findall(r"[a-z0-9]{2,}", second) if lat not in _GENERIC_SHORT_LATIN_TERMS]
            for latin in second_latins:
                _add_latin(latin)
            if second_latins and re.fullmatch(r"[a-z0-9._-]+", second):
                _add(second)
    return keys


def _concise_subject_query(query: str) -> str:
    """Return a concise subject query for strict article search engines (e.g. Bilibili opus)."""
    raw_parts = [p.strip() for p in re.split(r"[\s/、,，·|]+", str(query or "")) if p.strip()]
    kept = [p for p in raw_parts if p.lower() not in _GENERIC_IMAGE_TERMS and not p.lower().startswith("site:")]
    if not kept:
        return str(query or "").strip()
    seed_games = {k.lower() for k in load_search_site_profiles().get("bwiki_slug_seeds", {})}
    if len(kept) >= 2 and kept[0].lower() in seed_games:
        return f"{kept[0]} {kept[1]}"

    first = kept[0]
    # When the leading subject is a pure Latin/brand token (e.g. ChatGPT/Claude/Gemini),
    # preserve a paired persona/character attribute (e.g. 娘化/拟人/美少女/白龙娘) so strict search
    # engines do not degenerate to bare product names and pull software tutorial screenshots.
    if re.fullmatch(r"[a-z0-9._-]+", first, re.IGNORECASE):
        first_idx = next((i for i, p in enumerate(raw_parts) if p == first), 0)
        trailing_raw = [
            p for p in raw_parts[first_idx + 1:]
            if not p.lower().startswith("site:") and p.lower() not in _GENERIC_SHORT_LATIN_TERMS
        ]
        for tok in trailing_raw:
            if tok in _PERSONA_ATTR_TERMS or (len(tok) >= 2 and tok.endswith("娘")):
                return f"{first} {tok}"
        for tok in kept[1:]:
            if tok.lower() not in _GENERIC_SHORT_LATIN_TERMS and tok.lower() != first.lower():
                return f"{first} {tok}"
        return first

    if len(kept) == 1:
        return first
    # Keep first subject anchor plus any immediate distinct ASCII alias (drop trailing CJK appearance adjectives
    # and generic short Latin filler such as "AI" or redundant prefixes already inside first).
    second = kept[1]
    if (
        re.search(r"[a-z0-9]{2,}", second, re.IGNORECASE)
        and second.lower() not in _GENERIC_SHORT_LATIN_TERMS
        and second.lower() not in first.lower()
    ):
        return f"{first} {second}"
    return first


def _matches_primary_subject(cand: Candidate, query: str) -> bool | None:
    """Return True/False when title/URL can be checked against primary subject anchors, else None."""
    title = str(cand.get("title") or "").strip()
    if not title:
        return None
    keys = _primary_subject_keys(query)
    if not keys:
        return None
    source_url = urllib.parse.unquote(str(cand.get("source_url") or ""))
    haystack = f"{title} {source_url}".lower()
    return any(k in haystack for k in keys)


def _is_noisy_character_art_candidate(cand: Candidate, task_type: str = "") -> bool:
    """Flag obvious software-tutorial / UI-screenshot / finance-tech news hits on character_art queries."""
    if task_type != "character_art":
        return False
    if cand.get("engine") not in ("bing", "360", "bilibili_opus"):
        return False
    if cand.get("domain_tier") == "tier1":
        return False
    img_host = _host(cand.get("image_url") or "")
    if _matches(img_host, ("storage.moegirl.org.cn", "img.moegirl.org.cn", "patchwiki.biligame.com")):
        return False
    src_host = _host(cand.get("source_url") or "")
    if src_host and _matches(src_host, _CHAR_ART_NOISE_HOSTS):
        return True
    title_low = str(cand.get("title") or "").strip().lower()
    if not title_low:
        return False
    # Strong tutorial / software-install / AI-tool / finance-news signals override art cues like "立绘".
    if (
        any(cue in title_low for cue in _STRONG_CHAR_ART_NOISE_CJK_CUES)
        or _STRONG_CHAR_ART_NOISE_ASCII_RE.search(title_low)
    ):
        return True
    if _has_art_collection_cue(title_low):
        return False
    return any(cue in title_low for cue in _SOFT_CHAR_ART_NOISE_TITLE_CUES)


def _is_moegirl_gallery_item(cand: Candidate) -> bool:
    return (
        cand.get("source_kind") == "moegirl_gallery"
        or (cand.get("engine") == "moegirl" and cand.get("is_pageimage") is False)
    )


def _is_trusted_tier1_skip_item(cand: Candidate, query: str, task_type: str, tier: str) -> bool:
    if tier != "tier1" or _is_offtopic_web_candidate(cand, query, task_type):
        return False
    if task_type != "character_art":
        return True
    if _is_moegirl_gallery_item(cand):
        return False
    return str(cand.get("source_kind") or "") in _TRUSTED_CHAR_ART_TIER1_KINDS


def _is_exempt_from_source_url_quota(
    item: Candidate,
    task_type: str = "",
    *,
    tier: str | None = None,
) -> bool:
    eff_tier = tier if tier is not None else str(item.get("domain_tier") or "")
    if eff_tier == "tier1":
        return True
    if (
        item.get("engine") == "bilibili_opus"
        and _has_art_collection_cue(item.get("title") or "")
        and not _is_noisy_character_art_candidate(item, task_type)
    ):
        return True
    return False


def _apply_final_source_url_quota(
    images: list[Candidate],
    task_type: str = "",
    max_per_source: int = 2,
    *,
    tier_fn: Callable[[Candidate], str] | None = None,
) -> list[Candidate]:
    """Enforce per-source_url diversity after ranking/VLM filtering before final slicing.

    Non-tier1 sources (excluding verified clean bilibili_opus artist collections) are capped at
    ``max_per_source`` in the primary slice; overflow items are appended afterward so callers only
    backfill from overflow when distinct sources yield fewer than the requested count.
    """
    if not images or max_per_source < 1:
        return list(images)
    primary: list[Candidate] = []
    overflow: list[Candidate] = []
    source_counts: dict[str, int] = {}
    for item in images:
        tier = tier_fn(item) if tier_fn is not None else str(item.get("domain_tier") or "")
        if _is_exempt_from_source_url_quota(item, task_type, tier=tier):
            primary.append(item)
            continue
        src_raw = str(item.get("source_url") or "").strip()
        img_raw = str(item.get("image_url") or "").strip()
        src_key = src_raw.split("#", 1)[0].rstrip("/")
        img_key = img_raw.split("#", 1)[0].rstrip("/")
        if not src_key or src_key == img_key:
            primary.append(item)
            continue
        cnt = source_counts.get(src_key, 0)
        if cnt < max_per_source:
            source_counts[src_key] = cnt + 1
            primary.append(item)
        else:
            overflow.append(item)
    return [*primary, *overflow]


def _is_offtopic_web_candidate(cand: Candidate, query: str, task_type: str = "") -> bool:
    if cand.get("engine") not in ("bing", "360", "bilibili_opus"):
        return False
    if _matches_primary_subject(cand, query) is False:
        return True
    return _is_noisy_character_art_candidate(cand, task_type)


def score_image_candidate(cand, query, task_type, aspect_hint, preferred_sites, profiles) -> float:
    score, _ = _domain_score(cand, profiles["profiles"][task_type], preferred_sites, profiles)
    tokens = _tokenize(query)
    score += len(tokens & _tokenize(cand.get("title") or "")) / max(1, len(tokens))
    subject_hit = _matches_primary_subject(cand, query)
    if _is_offtopic_web_candidate(cand, query, task_type):
        # Strip positive domain bonus and demote off-topic search hits below genuine subject matches.
        score = min(score, 0.0) - 2.5
    elif subject_hit is True and cand.get("source_kind") == "bilibili_cover":
        score += 1.5
    elif cand.get("source_kind") == "moegirl_main" or cand.get("is_pageimage") is True:
        score += 0.5
    w, h = int(cand.get("width") or 0), int(cand.get("height") or 0)
    if min(w, h) > 0:
        aspect = "square" if 0.9 <= w / h <= 1.1 else "portrait" if w < h else "landscape"
        score += float(aspect_hint == aspect)
        if max(w, h) >= 600:
            score += 0.8
    return score


_nested_search = ContextVar('nested_image_search', default=False)


def _parallel(items, fn, workers=HTTP_WORKERS, *, phase='source'):
    """At most two HTTP workers per job; nested providers execute serially."""
    if len(items) > MAX_CANDIDATES:
        raise ValueError('检索候选超过服务端边界')

    def invoke(item):
        token = _nested_search.set(True)
        try:
            return fn(item)[:MAX_CANDIDATES]
        except OperationError as error:
            if not isinstance(item, SiteGuidedWebImageProvider) or error.failure.code != 'discovery_model_budget':
                raise
            record('discovery_source_unavailable', 'guided_budget', error)
            return []
        except (ValueError, OSError, KeyError, TypeError, HTTPException) as error:
            record('discovery_image_unavailable' if phase == 'download' else 'discovery_source_unavailable',
                   'image_download' if phase == 'download' else type(item).__name__, error)
            return []
        finally:
            _nested_search.reset(token)

    if _nested_search.get():
        return [result for item in items for result in invoke(item)][:MAX_CANDIDATES]
    with SearchPool(max_workers=min(workers, HTTP_WORKERS)) as pool:
        results = []
        for result in pool.map(invoke, items):
            results.extend(result)
        return results[:MAX_CANDIDATES]


class ImageSearchProvider(ABC):
    @abstractmethod
    def search(self, query: str, *, task_type: str, aspect_hint: str, style_hint: str,
               page: int, limit: int, preferred_sites: list[str],
               http_fetcher: HttpFetcher | None) -> list[Candidate]:
        """Return original image URLs and metadata without downloading the images."""


class MoegirlImageProvider(ImageSearchProvider):
    """Fetch watermark-free original character/prop images via Moegirl's official MediaWiki API."""

    def search(self, query, *, task_type, page, limit, preferred_sites, http_fetcher, **kwargs):
        if task_type not in ("character_art", "prop_weapon"):
            return []
        url_titles = [
            crawler.extract_moegirl_title_from_url(u)
            for u in [*(preferred_sites or []), *(m.group() for m in web._URL_RE.finditer(query))]
        ]
        url_titles = [t for t in dict.fromkeys(url_titles) if t]
        if url_titles:
            images = crawler.fetch_moegirl_page_images(url_titles, limit=limit, page=page, http_fetcher=http_fetcher)
            if images:
                return images
        return crawler.search_moegirl_images(query, limit=limit, page=page, http_fetcher=http_fetcher)


class BWikiImageProvider(ImageSearchProvider):
    def __init__(self):
        self.searched: set[str] = set()
        self.seeds = load_search_site_profiles()["bwiki_slug_seeds"]

    def from_urls(self, urls, query, limit, http_fetcher, *, task_type):
        slugs = [crawler.extract_bwiki_slug_from_url(u) for u in urls]
        return self._files(slugs, query, task_type, limit, http_fetcher)

    def _files(self, slugs, query, task_type, limit, http_fetcher):
        new = [s for s in dict.fromkeys(slugs) if s and s not in self.searched][:3]
        self.searched.update(new)

        def search_slug(slug):
            stripped = query
            terms = [term for term, target in self.seeds.items() if target == slug]
            for term in sorted(terms, key=len, reverse=True):
                stripped = re.sub(re.escape(term), " ", stripped, flags=re.IGNORECASE)
            stripped = " ".join(stripped.split()) or query

            def lookup(keyword):
                return crawler.search_bwiki_images(slug, keyword, limit=limit, http_fetcher=http_fetcher)

            if task_type != "character_art":
                images = lookup(stripped)
                return lookup(query) if not images and stripped != query else images
            if "立绘" in stripped:
                return lookup(stripped)
            images = lookup(f"{stripped} 立绘")
            if len(images) >= limit:
                return images
            unique = {im["image_url"]: im for im in images}
            for im in lookup(stripped):
                unique.setdefault(im["image_url"], im)
            return list(unique.values())[:limit]

        return _parallel(new, search_slug) if new else []

    def search(self, query, *, task_type, preferred_sites, limit, http_fetcher, **kwargs):
        self.searched.clear()
        slugs = [crawler.extract_bwiki_slug_from_url(u) for u in preferred_sites or []]
        slugs.extend(crawler.extract_bwiki_slug_from_url(m.group()) for m in web._URL_RE.finditer(query))
        slugs.extend(slug for term, slug in self.seeds.items() if term.casefold() in query.casefold())
        return self._files(slugs, query, task_type, limit, http_fetcher)


def _opus_images(url, title, http_fetcher):
    opus = crawler.crawl_bilibili_opus(url, http_fetcher=http_fetcher) or {}
    return [
        {**im, "image_url": im["url"], "title": opus.get("title") or title,
         "source_url": opus.get("url") or url, "source_kind": "bilibili_opus_art", "engine": "bilibili_opus"}
        for im in (opus.get("images") or [])[:4] if im.get("url")
    ]


class BilibiliOpusArtProvider(ImageSearchProvider):
    def search(self, query, *, task_type, page, limit, http_fetcher, **kwargs):
        if task_type not in ("character_art", "scene_env", "prop_weapon", "meme_frame"):
            return []
        search_q = _concise_subject_query(query) if task_type == "character_art" else query
        articles = crawler.search_bilibili_articles(search_q, page=page, limit=min(limit, 5), http_fetcher=http_fetcher)
        if not articles and search_q != query:
            articles = crawler.search_bilibili_articles(query, page=page, limit=min(limit, 5), http_fetcher=http_fetcher)
        tokens = _tokenize(search_q) or _tokenize(query)
        matched = []
        for a in articles:
            title = str(a.get("title") or "")
            if tokens and not (tokens & _tokenize(title)):
                continue
            probe = {"title": title, "source_url": a.get("url") or "", "engine": "bilibili_opus"}
            if task_type == "character_art" and _is_offtopic_web_candidate(probe, query, task_type):
                continue
            matched.append(a)
        # Prefer articles with explicit artwork/illustration cues ahead of general posts.
        matched.sort(key=lambda a: (1 if _has_art_collection_cue(a.get("title") or "") else 0), reverse=True)
        matched = matched[:3]
        images = [
            {"image_url": u, "title": a["title"], "source_url": a["url"],
             "source_kind": "bilibili_opus_art", "engine": "bilibili_opus"}
            for a in matched for u in a.get("image_urls", [])[:8]
        ]
        if matched:
            images.extend(_parallel(matched[:2], lambda a: _opus_images(a["url"], a["title"], http_fetcher)))
        return images


class BingImageProvider(ImageSearchProvider):
    def search(self, query, *, task_type, aspect_hint, style_hint, page, limit, http_fetcher, **kwargs):
        profiles = load_search_site_profiles()
        profile = profiles["profiles"][task_type]
        boosts = profile.get("soft_query_boosts", [])
        queries = [query]
        if boosts and not any(word in query.lower() for word in profile.get("boost_conflicts", [])):
            boost = " ".join(word for word in boosts[0].split() if word not in query)
            if boost and task_type == "character_art" and page == 1 and style_hint != "photo":
                queries.append(f"{query} {boost}")
            elif boost and task_type != "character_art":
                queries = [f"{query} {boost}"]
        return _parallel(queries, lambda q: crawler.search_bing_images(
            q, page=page, limit=limit, aspect_hint=aspect_hint, style_hint=style_hint,
            min_size=profiles["bing_qft"]["default_min_size"], http_fetcher=http_fetcher,
        ))


class So360ImageProvider(ImageSearchProvider):
    def search(self, query, *, page, limit, http_fetcher, **kwargs):
        task_type = str(kwargs.get("task_type") or "")
        style_hint = str(kwargs.get("style_hint") or "any")
        queries = [query]
        if task_type == "character_art" and page == 1 and style_hint != "photo":
            profiles = load_search_site_profiles()
            profile = profiles["profiles"].get(task_type, {})
            boosts = profile.get("soft_query_boosts", [])
            has_anchor = any(word in query for word in _SO360_ART_ANCHORS)
            has_conflict = any(word in query.lower() for word in profile.get("boost_conflicts", []))
            if boosts and not has_anchor and not has_conflict:
                # Pick the shortest non-redundant boost (e.g. "立绘") to steer 360 toward character art.
                raw_boost = min((b for b in boosts if b.strip()), key=len, default="")
                boost = " ".join(word for word in raw_boost.split() if word not in query)
                if boost:
                    queries.append(f"{query} {boost}")
        if len(queries) == 1:
            return crawler.search_360_images(query, limit=limit, page=page, http_fetcher=http_fetcher)
        raw = _parallel(queries, lambda q: crawler.search_360_images(q, limit=limit, page=page, http_fetcher=http_fetcher))
        unique = {}
        for item in raw:
            u = item.get("image_url")
            if u:
                unique.setdefault(u, item)
        return list(unique.values())


def _source_images(query, sources, hints, wiki, limit, http_fetcher, *, task_type):
    images = [{"image_url": u, "source_url": u, "title": query, "engine": "web",
               "source_kind": "web_image"} for u in hints[:8] if isinstance(u, str)]
    pages = {}
    for src in sources:
        if isinstance(src, str):
            src = {"url": src}
        if isinstance(src, dict) and not src.get("low_quality") and src.get("url"):
            pages[str(src["url"])] = src.get("title") or query
    def extract(url):
        if not url.startswith(("http://", "https://")) or web.extract_bvid(url):
            return []
        check_wave()
        host = _host(url)
        # Never let waf_domains block direct Moegirl CDN image URLs (storage.moegirl.org.cn / img.moegirl.org.cn).
        if _matches(host, _MOEGIRL_DIRECT_IMAGE_HOSTS):
            if crawler.is_watermark_or_blocked_image_url(url):
                return []
            return [{"image_url": url, "source_url": url, "title": pages[url],
                     "engine": "moegirl", "source_kind": "moegirl_art"}]
        # For Moegirl Wiki article URLs behind HTML WAF, use Moegirl's official MediaWiki API instead of scraping HTML.
        moegirl_title = crawler.extract_moegirl_title_from_url(url)
        if moegirl_title:
            return crawler.fetch_moegirl_page_images(moegirl_title, limit=limit, http_fetcher=http_fetcher)
        if (_matches(host, load_search_site_profiles()["waf_domains"])
                or crawler.is_watermark_or_blocked_image_url(url) or web._is_low_quality_domain(url)):
            return []
        if crawler.extract_bilibili_opus_or_cv_id(url)[1]:
            return _opus_images(url, pages[url], http_fetcher)
        fetch = http_fetcher or web._default_http_fetch
        status, headers, raw, final = fetch(web.validate_public_http_url(url), {}, 3, 2 * 1024 * 1024)
        if status != 200 or not raw:
            record('discovery_source_unavailable', 'source_page', ValueError(f'HTTP {status}; empty={not raw}'))
            return []
        if headers.get("content-type", "").startswith("image/"):
            return [{"image_url": final, "source_url": url, "title": pages[url], "engine": "web"}]
        found = crawler.extract_webpage_media(raw.decode("utf-8", errors="ignore"), final, max_images=4)
        return [{**im, "image_url": im["url"], "source_url": final, "title": im.get("title") or pages[url],
                 "engine": "web", "source_kind": "wiki_image"} for im in found["images"]]

    # Run BWIKI URL extraction and webpage media extraction in parallel.
    tasks: list[Callable[[], list[Candidate]]] = []
    if wiki:
        wiki_urls = [*pages, *(im["image_url"] for im in images)]
        tasks.append(lambda: wiki.from_urls(wiki_urls, query, limit, http_fetcher, task_type=task_type))
    if pages:
        tasks.append(lambda: _parallel(list(pages)[:4], extract))
    if tasks:
        images.extend(_parallel(tasks, lambda fn: fn(), workers=len(tasks)))
    return images


class SiteGuidedWebImageProvider(ImageSearchProvider):
    def __init__(self, responses_invoker=None, wiki=None):
        self.invoke = responses_invoker
        self.wiki = wiki

    def search(self, query, *, task_type, preferred_sites, page, limit, http_fetcher, **kwargs):
        sites = targeted_sites(task_type, preferred_sites)
        if not sites or (http_fetcher and not self.invoke):
            return []
        constraints = " ".join("site:" + h for h in sites)
        payload = {
            "model": web.SEARCH_MODEL, "tools": [{"type": "deepseek_web_search"}],
            "instructions": "最多执行 1 次精准检索，按优先顺序检索高清原图，搜索词仅带一个站点约束：" + constraints
                            + '。拿到链接后立即输出真实链接 JSON {"image_url_hints":[],"sources":[{"url":""}]}。',
            "input": f"{query} 第{page}页", "max_output_tokens": 1000,
        }
        raw = self.invoke(payload) if self.invoke else web._default_responses_call(payload, timeout=12)
        parsed = web._parse_responses_output(raw)
        data = parsed["parsed_json"] or raw
        sources = [*parsed["sources"], *parsed["opened_pages"], *(data.get("sources") or [])]
        wiki = self.wiki
        if not wiki and "bwiki_files" in load_search_site_profiles()["profiles"][task_type]["direct_connectors"]:
            wiki = BWikiImageProvider()
        return _source_images(query, sources, data.get("image_url_hints") or [], wiki, limit, http_fetcher,
                              task_type=task_type)


def _vlm_order(query: str, images: list[Candidate], task_type="character_art") -> list[int]:
    sheet = web._build_labeled_preview_sheet(images)
    if not sheet:
        raise ValueError("无法生成快筛拼图")
    encoded = base64.b64encode(Path(sheet).read_bytes()).decode("ascii")
    if task_type in ("", "character_art"):
        exclusions = (
            "聊天界面截图、软件/网页UI截图、财经/科技新闻配图、信息图表、四格漫画、多人合照、大字宣传海报、"
            "营销大字封面、水印图、明显跑题或无关角色图，以及含政治/军事敏感元素的图片"
        )
    else:
        exclusions = (
            "明显跑题或无关图片、水印图、低清残缺图、软件/网页无关UI界面或无关新闻营销大字封面，"
            "以及含政治/军事敏感元素的图片"
        )
    prompt = (
        f"按与「{query}」的相关性和画面洁净度从好到差筛选并排序。忽略拼图编号栏，严格剔除：{exclusions}；"
        '若全部不合格则返回 {"keep":[]}。只输出保留的编号，左上角为 1，按行排列。JSON 格式 {"keep":[2,1]}。'
    )
    payload = {
        "model": web.FALLBACK_GRID_VLM,
        "max_tokens": 512,
        "thinking": {"type": "disabled"},
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + encoded}},
        ]}],
    }
    from shared.vision import complete
    from shared.discovery_models import invoke, remaining_timeout
    answer = invoke('image_filter', payload, lambda request_key: complete(
        payload['messages'], model=payload['model'], max_tokens=payload['max_tokens'],
        thinking=payload['thinking'], timeout=remaining_timeout(15), request_id=request_key))
    return web._parse_json_lenient(answer)["keep"]


def _filter_images(query, images, vlm_filter_fn, task_type="character_art"):
    """Filters return ordered 1-based indices or an ordered subset of the input records."""
    try:
        numbered = [dict(img, index=i) for i, img in enumerate(images, 1)]
        if vlm_filter_fn is None or vlm_filter_fn is _vlm_order:
            order = _vlm_order(query, numbered, task_type)
        else:
            order = vlm_filter_fn(query, numbered)
        if isinstance(order, dict):
            order = order["keep"]
        if not isinstance(order, list):
            raise ValueError('Invalid filter order')
        indices = [item["index"] if isinstance(item, dict) else item for item in order]
        if any(type(i) is not int or not 1 <= i <= len(images) for i in indices):
            raise ValueError('Invalid filter indices')
        return [images[i - 1] for i in dict.fromkeys(indices)], True
    except OperationError as error:
        if error.failure.code != 'discovery_model_budget':
            raise
        record('discovery_filter_unavailable', 'filter_budget', error)
        return images, False
    except (ValueError, KeyError, TypeError, OSError) as error:
        record('discovery_filter_unavailable', 'image_filter', error)
        return images, False


def _digest(record):
    if re.fullmatch(r'[0-9a-f]{40}', record.get('content_sha1') or ''):
        return record['content_sha1']
    return hashlib.sha1(Path(record["local_path"]).read_bytes()).hexdigest()


def prefetch_direct_candidates(
    query: str,
    task_type: str = "character_art",
    *,
    aspect_hint: str = "any",
    style_hint: str = "any",
    preferred_sites: list[str] | None = None,
    page: int = 1,
    limit: int = 4,
    http_fetcher: HttpFetcher | None = None,
) -> tuple[list[Candidate], BWikiImageProvider | None]:
    """Run direct image connectors in parallel so callers (e.g. discover_reference) can overlap them with LLM search."""
    q = str(query or "").strip()
    if not q:
        return [], None
    profiles = load_search_site_profiles()
    profile = profiles["profiles"].get(task_type)
    if not profile:
        return [], None
    if aspect_hint == "any":
        aspect_hint = profile.get("default_aspect_hint", "any")
    if style_hint == "any":
        style_hint = profile.get("default_style_hint", "any")
    checked = validate_options(dict(query=q, task_type=task_type, page=page, limit=limit,
                                    preferred_sites=preferred_sites or []), images=True)
    limit, page = checked["limit"], checked["page"]
    sites = preferred_sites or []
    connectors = profile["direct_connectors"]
    wiki = BWikiImageProvider() if "bwiki_files" in connectors else None
    providers = {
        "bwiki_files": wiki, "moegirl_files": MoegirlImageProvider(), "bilibili_opus": BilibiliOpusArtProvider(),
        "bing_images": BingImageProvider(), "so360_images": So360ImageProvider(),
    }
    provider_limit = max(4, limit * 2)

    def _run_provider(provider: ImageSearchProvider) -> list[Candidate]:
        return provider.search(
            q, task_type=task_type, aspect_hint=aspect_hint, style_hint=style_hint,
            page=page, limit=provider_limit, preferred_sites=sites, http_fetcher=http_fetcher,
        )

    candidates = _parallel([providers[c] for c in connectors if providers.get(c)], _run_provider)
    if wiki:
        candidates.extend(wiki.from_urls(
            [c.get("source_url") or "" for c in candidates], q, provider_limit, http_fetcher, task_type=task_type,
        ))
    return candidates[:MAX_CANDIDATES], wiki


@observe
def search_images(
    query: str,
    task_type: str = "character_art",
    aspect_hint: str = "any",
    style_hint: str = "any",
    preferred_sites: list[str] | None = None,
    page: int = 1,
    exclude_tokens: list[str] | None = None,
    limit: int = 4,
    enable_site_guided: bool = True,
    enable_vlm_filter: bool | None = None,
    http_fetcher: HttpFetcher | None = None,
    responses_invoker: web.ResponsesInvoker | None = None,
    vlm_filter_fn: Callable | None = None,
    *,
    sources: list[Candidate] | None = None,
    image_url_hints: list[str] | None = None,
    bili_details: list[Candidate] | None = None,
    character_name: str = "",
    build_preview: bool = True,
    enforce_min_dim: bool = True,
    prefetched_candidates: list[Candidate] | None = None,
    prefetched_wiki: BWikiImageProvider | None = None,
    prefetched_query: str = "",
    exclude_keywords: list[str] | None = None,
    candidate_filter_fn: Callable[[Candidate], bool] | None = None,
    candidate_character_name_fn: Callable[[Candidate], str] | None = None,
) -> dict[str, Any]:
    """Retrieve images directly or reuse already researched sources from discover_reference.

    An injected HTTP transport never implicitly enables live gateway calls. Supply
    responses_invoker or vlm_filter_fn(query, numbered_images) for those stages.
    """
    checked = validate_options({
        'query': query, 'task_type': task_type, 'aspect_hint': aspect_hint, 'style_hint': style_hint,
        'preferred_sites': preferred_sites or [], 'page': page, 'exclude_tokens': [] if exclude_tokens is None else exclude_tokens,
        'exclude_keywords': [] if exclude_keywords is None else exclude_keywords,
        'limit': limit, 'enable_site_guided': enable_site_guided,
        **({'enable_vlm_filter': enable_vlm_filter} if enable_vlm_filter is not None else {}),
    }, images=True)
    query = checked['query']
    for values in (sources, image_url_hints, bili_details, prefetched_candidates):
        if values is not None and (not isinstance(values, list) or len(values) > MAX_CANDIDATES):
            raise ValueError('检索源候选超过服务端边界')
    profiles = load_search_site_profiles()
    if task_type not in profiles["profiles"]:
        raise ValueError(f"未知搜图任务类型: {task_type}")
    profile = profiles["profiles"][task_type]
    web._emit_progress('reference_images', '正在按用途检索并筛选参考图片', task_type=task_type)
    if aspect_hint == "any":
        aspect_hint = profile.get("default_aspect_hint", "any")
    if style_hint == "any":
        style_hint = profile.get("default_style_hint", "any")
    sites = preferred_sites or []
    connectors = profile["direct_connectors"]
    wiki = prefetched_wiki if prefetched_wiki is not None else (BWikiImageProvider() if "bwiki_files" in connectors else None)
    providers = {
        "bwiki_files": wiki, "moegirl_files": MoegirlImageProvider(), "bilibili_opus": BilibiliOpusArtProvider(),
        "bing_images": BingImageProvider(), "so360_images": So360ImageProvider(),
    }
    provider_limit = max(4, limit * 2)

    def search(provider):
        return provider.search(query, task_type=task_type, aspect_hint=aspect_hint, style_hint=style_hint,
                               page=page, limit=provider_limit, preferred_sites=sites, http_fetcher=http_fetcher)

    candidates: list[Candidate] = []
    if prefetched_candidates is not None:
        candidates.extend(prefetched_candidates)
        if sources or image_url_hints:
            candidates.extend(_source_images(
                query, sources or [], image_url_hints or [], wiki, provider_limit, http_fetcher, task_type=task_type
            ))
        # Only re-run direct connectors if canonical refinement changed the subject AND prefetch + sources came up short.
        if prefetched_query and prefetched_query.strip().casefold() != query.strip().casefold():
            ontopic_so_far = [c for c in candidates if not _is_offtopic_web_candidate(c, query)]
            if len(ontopic_so_far) < min(limit, 2):
                candidates.extend(_parallel([providers[c] for c in connectors if providers.get(c)], search))
                if wiki:
                    candidates.extend(wiki.from_urls(
                        [c.get("source_url") or "" for c in candidates], query, provider_limit, http_fetcher, task_type=task_type
                    ))
    else:
        # Overlap direct search connectors with source-page extraction when caller passed sources/hints.
        stage_tasks: list[Callable[[], list[Candidate]]] = [
            lambda p=providers[c]: search(p) for c in connectors if providers.get(c)
        ]
        if sources or image_url_hints:
            stage_tasks.append(
                lambda: _source_images(
                    query, sources or [], image_url_hints or [], wiki, provider_limit, http_fetcher, task_type=task_type
                )
            )
        candidates = _parallel(stage_tasks, lambda fn: fn(), workers=max(1, len(stage_tasks)))
        if wiki:
            candidates.extend(wiki.from_urls(
                [c.get("source_url") or "" for c in candidates], query, provider_limit, http_fetcher, task_type=task_type
            ))
    candidates.extend(
        {"image_url": det["pic"], "title": det.get("title"), "source_url": det.get("url"),
         "source_kind": "bilibili_cover", "engine": "bilibili_videos"}
        for det in bili_details or [] if det.get("pic")
    )

    excluded = set(checked["exclude_tokens"])
    excluded_words = tuple(word.casefold() for word in checked.get("exclude_keywords", []))
    seen_hashes = set()
    for token in excluded:
        cached = web.resolve_research_image(token)
        if cached:
            try:
                seen_hashes.add(_digest(cached))
            except OSError as error:
                record("discovery_image_unavailable", "excluded_image", error)

    def usable(c):
        url = c.get("image_url") or ""
        if excluded_words:
            for key in ("title", "file_title", "source_url", "image_url"):
                value = urllib.parse.unquote(str(c.get(key) or "")).casefold()
                if any(word in value for word in excluded_words):
                    return False
        return ((candidate_filter_fn is None or candidate_filter_fn(c))
                and url.startswith(("https://", "http://")) and not crawler._is_low_quality_image_url(url)
                and not crawler.is_watermark_or_blocked_image_url(c.get("source_url") or "")
                and "research_img:" + hashlib.sha1(url.encode()).hexdigest()[:12] not in excluded)

    candidates = [c for c in candidates if usable(c)]
    tier2_floor = float(profiles.get("domain_weights", {}).get("tier2", 2.0))
    direct_good: set[str] = set()
    opus_good_counts: dict[str, int] = {}
    for c in candidates:
        if _is_offtopic_web_candidate(c, query, task_type):
            continue
        ds = _domain_score(c, profile, sites, profiles)
        if c.get("engine") == "bilibili_opus" and ds[1] != "tier1":
            # Prevent a single non-art Bilibili article from filling direct_good and short-circuiting site-guided search.
            src_key = str(c.get("source_url") or c["image_url"])
            cap = 2 if _has_art_collection_cue(c.get("title") or "") else 1
            seen_cnt = opus_good_counts.get(src_key, 0)
            if seen_cnt < cap:
                opus_good_counts[src_key] = seen_cnt + 1
                direct_good.add(c["image_url"])
            continue
        if (
            ds[1] == "tier1"
            or (ds[1] == "tier2" and c.get("engine") != "360")
            or (ds[0] >= tier2_floor and c.get("engine") != "360")
            or (ds[1] == "general" and c.get("engine") != "360")
        ):
            direct_good.add(c["image_url"])
    force_guided = any(_matches(_host(s), profiles["waf_domains"]) for s in sites)
    can_run_guided = bool(responses_invoker or not http_fetcher)
    guided_ran = False
    if enable_site_guided and (len(direct_good) < min(2, limit) or force_guided) and can_run_guided:
        guided_ran = True
        guided = SiteGuidedWebImageProvider(responses_invoker, wiki)
        candidates.extend(c for c in _parallel([guided], search) if usable(c))

    def rank(c):
        return score_image_candidate(c, query, task_type, aspect_hint, sites, profiles)

    unique = {}
    for c in sorted(candidates, key=rank, reverse=True):
        unique.setdefault(c["image_url"], c)
    seen_cand_urls: set[str] = set(unique)

    # Enforce per-source_url diversity on non-tier1 general/news/tutorial sources so one Weibo/news/tutorial
    # post cannot monopolize all candidate slots (while preserving clean artist sprite-sheet collections).
    ordered = _apply_final_source_url_quota(
        list(unique.values())[:MAX_CANDIDATES],
        task_type,
        max_per_source=2,
        tier_fn=lambda c: _domain_score(c, profile, sites, profiles)[1],
    )

    def download(c):
        fallback = c.get("fallback_url") or ""
        if fallback and not usable({**c, "image_url":fallback}):
            fallback = ""
        src_kind = c.get("source_kind") or "web_image"
        vdom = _infer_image_visual_domain(task_type, style_hint, src_kind)
        rec = web.download_public_reference_image(
            c["image_url"], http_fetcher=http_fetcher, title=c.get("title") or query,
            character_name=candidate_character_name_fn(c) if candidate_character_name_fn else character_name,
            source_url=c.get("source_url") or c["image_url"],
            source_kind=src_kind, enforce_min_dim=enforce_min_dim,
            accept_url=lambda url: usable({**c, "image_url": url}),
            fallback_url="" if crawler.is_watermark_or_blocked_image_url(fallback) else fallback,
            timeout=4, visual_domain=vdom, style_hint=style_hint, task_type=task_type,
        )
        if rec["ref_token"] in excluded or crawler.is_watermark_or_blocked_image_url(rec["image_url"]):
            return []
        w, h = rec["width"], rec["height"]
        rec.update(
            source_kind=src_kind,
            source_domain=_host(c["image_url"]),
            domain_tier=_domain_score(c, profile, sites, profiles)[1],
            engine=c.get("engine") or "web",
            aspect_ratio=round(w / h, 4) if h else None,
        )
        if "is_pageimage" in c:
            rec["is_pageimage"] = bool(c["is_pageimage"])
        if c.get("file_title"):
            rec["file_title"] = str(c["file_title"])
        if c.get("page_title"):
            rec["page_title"] = str(c["page_title"])
        if vdom:
            rec["visual_domain"] = vdom
        return [(rec, _digest(rec))]

    env_vlm = os.getenv("VIDEO_AGENT_IMAGE_VLM_FILTER", "auto").strip().lower()
    if enable_vlm_filter is None:
        enable_vlm_filter = env_vlm != "0"
    vlm_allowed = bool(enable_vlm_filter) and bool(vlm_filter_fn or not http_fetcher)
    vlm_cap = MAX_RESULTS

    download_budget = MAX_CANDIDATES

    def _download_ordered(cand_list: list[Candidate], cap_count: int) -> tuple[list[Candidate], list[Candidate]]:
        nonlocal download_budget
        on_q = [c for c in cand_list if not _is_offtopic_web_candidate(c, query, task_type)]
        off_q = [c for c in cand_list if _is_offtopic_web_candidate(c, query, task_type)]
        out_recs: list[Candidate] = []
        bsize = min(max(4, cap_count + 2), 10)
        queues = [on_q, off_q] if on_q else [cand_list]
        for q_idx, queue in enumerate(queues):
            if q_idx > 0 and len(out_recs) >= min(limit, 2):
                break
            for start in range(0, len(queue), bsize):
                if download_budget <= 0:
                    return out_recs, off_q
                batch = queue[start:start + min(bsize, download_budget)]
                download_budget -= len(batch)
                for rec, digest in _parallel(batch, download, phase="download"):
                    if digest in seen_hashes or digest in excluded:
                        continue
                    seen_hashes.add(digest)
                    out_recs.append(rec)
                if len(out_recs) >= cap_count:
                    break
            if len(out_recs) >= cap_count:
                break
        return out_recs, off_q

    def _prepare_ranked(recs: list[Candidate]) -> tuple[list[Candidate], int]:
        recs.sort(key=rank, reverse=True)
        # Deterministically shed off-topic generic web hits when enough subject-matched images already exist,
        # recording raw off-topic count BEFORE shedding so auto-mode VLM is not falsely short-circuited to 0.
        on_t = [im for im in recs if not _is_offtopic_web_candidate(im, query, task_type)]
        raw_off = len(recs) - len(on_t)
        if len(on_t) >= min(limit, 2) and raw_off > 0:
            recs = on_t
        recs = _apply_final_source_url_quota(recs, task_type, max_per_source=2)
        return recs, raw_off

    def _needs_vlm_screening(recs: list[Candidate], raw_off: int, has_off_ordered: bool) -> bool:
        if not recs:
            return False
        top_all_trusted = all(
            _is_trusted_tier1_skip_item(im, query, task_type, im["domain_tier"])
            for im in recs[:limit]
        )
        if top_all_trusted:
            return False
        has_mg_gallery = task_type == "character_art" and any(_is_moegirl_gallery_item(im) for im in recs)
        non_t1_unverified = sum(
            im["engine"] in ("360", "bilibili_opus") and im["domain_tier"] != "tier1"
            for im in recs
        )
        generic_cnt = sum(
            im["engine"] in ("bing", "360", "bilibili_opus")
            and (im["domain_tier"] != "tier1" or _is_offtopic_web_candidate(im, query, task_type))
            for im in recs
        )
        return (
            has_mg_gallery
            or raw_off > 0
            or has_off_ordered
            or non_t1_unverified > 0
            or (len(recs) > limit and generic_cnt * 2 > len(recs))
        )

    on_topic_ordered = [c for c in ordered if not _is_offtopic_web_candidate(c, query, task_type)]
    top_candidates_all_tier1 = (
        len(on_topic_ordered) >= limit
        and all(
            _is_trusted_tier1_skip_item(c, query, task_type, _domain_score(c, profile, sites, profiles)[1])
            for c in on_topic_ordered[:limit]
        )
    )
    target_download = vlm_cap if (vlm_allowed and not top_candidates_all_tier1) else limit
    images, off_topic_ordered = _download_ordered(ordered, target_download)
    images, raw_offtopic = _prepare_ranked(images)
    filtered = False
    if vlm_allowed and _needs_vlm_screening(images, raw_offtopic, bool(off_topic_ordered)):
        images, filtered = _filter_images(query, images[:vlm_cap], vlm_filter_fn, task_type=task_type)

    # One bounded site-guided backfill if initial guided search did not run and VLM/downloads left < min(2, limit).
    if (
        enable_site_guided
        and download_budget > 0
        and not guided_ran
        and can_run_guided
        and len(images) < min(2, limit)
    ):
        guided = SiteGuidedWebImageProvider(responses_invoker, wiki)
        guided_cands = [
            c for c in _parallel([guided], search)
            if usable(c) and c["image_url"] not in seen_cand_urls
        ]
        if guided_cands:
            guided_unique: dict[str, Candidate] = {}
            for c in sorted(guided_cands, key=rank, reverse=True):
                guided_unique.setdefault(c["image_url"], c)
            guided_ordered = _apply_final_source_url_quota(
                list(guided_unique.values())[:MAX_CANDIDATES],
                task_type,
                max_per_source=2,
                tier_fn=lambda c: _domain_score(c, profile, sites, profiles)[1],
            )
            bf_cap = vlm_cap if vlm_allowed else limit
            bf_images, bf_off_ordered = _download_ordered(guided_ordered, bf_cap)
            bf_images, bf_raw_off = _prepare_ranked(bf_images)
            if bf_images and vlm_allowed and (
                filtered or _needs_vlm_screening(bf_images, bf_raw_off, bool(bf_off_ordered))
            ):
                bf_images, bf_filtered = _filter_images(query, bf_images[:vlm_cap], vlm_filter_fn, task_type=task_type)
                filtered = filtered or bf_filtered
            if bf_images:
                existing_urls = {im.get("image_url") for im in images}
                for im in bf_images:
                    if im.get("image_url") not in existing_urls:
                        existing_urls.add(im.get("image_url"))
                        images.append(im)

    # Re-enforce per-source_url diversity after VLM ordering/backfill right before final [:limit] slicing.
    images = _apply_final_source_url_quota(images, task_type, max_per_source=2)
    has_more = len(images) >= limit and page < MAX_PAGE
    images = [dict(rec, index=i) for i, rec in enumerate(images[:limit], 1)]
    sheet = web._build_labeled_preview_sheet(images, heading=query) if images and build_preview else None
    if images and build_preview and not sheet:
        record('discovery_preview_unavailable', 'preview_sheet')
    return {
        "stage": "image_search", "status": "images_ready" if images else "no_image_found",
        "query": query, "task_type": task_type, "aspect_hint": aspect_hint, "style_hint": style_hint,
        "page": page, "next_page": page + 1 if has_more else None, "has_more": has_more,
        "sites_targeted": targeted_sites(task_type, sites), "vlm_filtered": filtered,
        "images": images, "preview_images": images, "preview_sheet_path": sheet or "",
        "next_action_rule": (
            "已检索到高清参考图（ref_token='research_img:<id>'），请调用 ask_user(gate_type='reference_select', "
            "media_modality='image', ...) 弹出图片确认门供用户选择；正文仅限 1~2 句精炼导语（<=80字）。"
            if images else "未找到可用参考图，请更换关键词或请用户上传参考图。"
        ),
    }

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
from shared.discovery_contract import HTTP_WORKERS, MAX_CANDIDATES, MAX_PAGE, validate_options
from shared.discovery_diagnostics import observe, record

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
    # Skip a leading game-name prefix (e.g. "原神 胡桃") when a character/subject token immediately follows.
    start = 1 if len(non_generic) >= 2 and non_generic[0] in seed_games else 0
    first = non_generic[start]
    keys: list[str] = []

    def _add(tok: str) -> None:
        if tok and tok not in keys:
            keys.append(tok)

    _add(first)
    if first.endswith("娘") and len(first) >= 3:
        _add(first[:-1])
    for latin in re.findall(r"[a-z0-9]{2,}", first):
        _add(latin)

    # Optionally include a distinct ASCII identifier in the immediate next token (e.g. "Claude娘 ZipZipPipe"
    # or "GPT娘 ChatGPT拟人"), without swallowing CJK appearance adjectives like "橙发" or "银发".
    if start + 1 < len(non_generic):
        second = non_generic[start + 1]
        second_latins = re.findall(r"[a-z0-9]{2,}", second)
        for latin in second_latins:
            _add(latin)
        if second_latins and re.fullmatch(r"[a-z0-9._-]+", second):
            _add(second)
    return keys


def _concise_subject_query(query: str) -> str:
    """Return a concise subject query for strict article search engines (e.g. Bilibili opus)."""
    raw_parts = [p.strip() for p in re.split(r"[\s/、,，·|]+", str(query or "")) if p.strip()]
    kept = [p for p in raw_parts if p.lower() not in _GENERIC_IMAGE_TERMS and not p.lower().startswith("site:")]
    if not kept:
        return str(query or "").strip()
    if len(kept) == 1:
        return kept[0]
    seed_games = {k.lower() for k in load_search_site_profiles().get("bwiki_slug_seeds", {})}
    if kept[0].lower() in seed_games:
        return f"{kept[0]} {kept[1]}"
    # Keep first subject anchor plus any immediate ASCII alias (drop trailing CJK appearance adjectives).
    if re.search(r"[a-z0-9]{2,}", kept[1], re.IGNORECASE):
        return f"{kept[0]} {kept[1]}"
    return kept[0]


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


def _is_offtopic_web_candidate(cand: Candidate, query: str) -> bool:
    if cand.get("engine") not in ("bing", "360"):
        return False
    return _matches_primary_subject(cand, query) is False


def score_image_candidate(cand, query, task_type, aspect_hint, preferred_sites, profiles) -> float:
    score, _ = _domain_score(cand, profiles["profiles"][task_type], preferred_sites, profiles)
    tokens = _tokenize(query)
    score += len(tokens & _tokenize(cand.get("title") or "")) / max(1, len(tokens))
    subject_hit = _matches_primary_subject(cand, query)
    if _is_offtopic_web_candidate(cand, query):
        # Strip positive domain bonus and demote off-topic search hits below genuine subject matches.
        score = min(score, 0.0) - 2.5
    elif subject_hit is True and cand.get("source_kind") == "bilibili_cover":
        score += 1.5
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
        matched = [a for a in articles if not tokens or tokens & _tokenize(a["title"])][:3]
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
        return crawler.search_360_images(query, limit=limit, page=page, http_fetcher=http_fetcher)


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
        if (_matches(_host(url), load_search_site_profiles()["waf_domains"])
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


def _vlm_order(query: str, images: list[Candidate]) -> list[int]:
    sheet = web._build_labeled_preview_sheet(images)
    if not sheet:
        raise ValueError("无法生成快筛拼图")
    encoded = base64.b64encode(Path(sheet).read_bytes()).decode("ascii")
    prompt = (f"按与「{query}」的相关性和画面洁净度排序。忽略编号栏，剔除营销大字、水印、跑题和无关角色图；"
              '若全部跑题则返回 {"keep":[]}。只输出从好到差保留的编号，左上角为 1，按行排列。JSON 格式 {"keep":[2,1]}。')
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
        payload['messages'], model=payload['model'], max_tokens=200, timeout=remaining_timeout(15), request_id=request_key))
    return web._parse_json_lenient(answer)["keep"]


def _filter_images(query, images, vlm_filter_fn):
    """Filters return ordered 1-based indices or an ordered subset of the input records."""
    try:
        numbered = [dict(img, index=i) for i, img in enumerate(images, 1)]
        order = (vlm_filter_fn or _vlm_order)(query, numbered)
        if isinstance(order, dict):
            order = order["keep"]
        if not isinstance(order, list):
            raise ValueError('Invalid filter order')
        indices = [item["index"] if isinstance(item, dict) else item for item in order]
        if any(type(i) is not int or not 1 <= i <= len(images) for i in indices):
            raise ValueError('Invalid filter indices')
        return [images[i - 1] for i in dict.fromkeys(indices)], True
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
    limit, page = max(1, int(limit)), max(1, int(page))
    sites = preferred_sites or []
    connectors = profile["direct_connectors"]
    wiki = BWikiImageProvider() if "bwiki_files" in connectors else None
    providers = {
        "bwiki_files": wiki, "bilibili_opus": BilibiliOpusArtProvider(),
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
    return candidates, wiki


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
) -> dict[str, Any]:
    """Retrieve images directly or reuse already researched sources from discover_reference.

    An injected HTTP transport never implicitly enables live gateway calls. Supply
    responses_invoker or vlm_filter_fn(query, numbered_images) for those stages.
    """
    checked = validate_options({
        'query': query, 'task_type': task_type, 'aspect_hint': aspect_hint, 'style_hint': style_hint,
        'preferred_sites': preferred_sites or [], 'page': page, 'exclude_tokens': exclude_tokens or [],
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
        "bwiki_files": wiki, "bilibili_opus": BilibiliOpusArtProvider(),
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

    excluded = set(exclude_tokens or [])
    seen_hashes = set()
    for token in excluded:
        record = web.resolve_research_image(token)
        if record:
            try:
                seen_hashes.add(_digest(record))
            except OSError:
                pass

    def usable(c):
        url = c.get("image_url") or ""
        return (url.startswith(("https://", "http://")) and not crawler._is_low_quality_image_url(url)
                and not crawler.is_watermark_or_blocked_image_url(c.get("source_url") or "")
                and "research_img:" + hashlib.sha1(url.encode()).hexdigest()[:12] not in excluded)

    candidates = [c for c in candidates if usable(c)]
    direct_good = {
        c["image_url"]
        for c in candidates
        if _domain_score(c, profile, sites, profiles)[1] != "fallback" and not _is_offtopic_web_candidate(c, query)
    }
    force_guided = any(_matches(_host(s), profiles["waf_domains"]) for s in sites)
    if enable_site_guided and (len(direct_good) < min(2, limit) or force_guided) and (responses_invoker or not http_fetcher):
        guided = SiteGuidedWebImageProvider(responses_invoker, wiki)
        candidates.extend(c for c in _parallel([guided], search) if usable(c))

    def rank(c):
        return score_image_candidate(c, query, task_type, aspect_hint, sites, profiles)

    unique = {}
    for c in sorted(candidates, key=rank, reverse=True):
        unique.setdefault(c["image_url"], c)

    def download(c):
        fallback = c.get("fallback_url") or ""
        src_kind = c.get("source_kind") or "web_image"
        vdom = _infer_image_visual_domain(task_type, style_hint, src_kind)
        rec = web.download_public_reference_image(
            c["image_url"], http_fetcher=http_fetcher, title=c.get("title") or query,
            character_name=character_name, source_url=c.get("source_url") or c["image_url"],
            source_kind=src_kind, enforce_min_dim=enforce_min_dim,
            fallback_url="" if crawler.is_watermark_or_blocked_image_url(fallback) else fallback,
            timeout=4, visual_domain=vdom, style_hint=style_hint, task_type=task_type,
        )
        if rec["ref_token"] in excluded or crawler.is_watermark_or_blocked_image_url(rec["image_url"]):
            return []
        w, h = rec["width"], rec["height"]
        rec.update(source_domain=_host(c["image_url"]), domain_tier=_domain_score(c, profile, sites, profiles)[1],
                   engine=c.get("engine") or "web", aspect_ratio=round(w / h, 4) if h else None)
        if vdom:
            rec["visual_domain"] = vdom
        return [(rec, _digest(rec))]

    images = []
    batch_size = min(max(4, limit + 2), 10)
    ordered = list(unique.values())[:MAX_CANDIDATES]
    on_topic_ordered = [c for c in ordered if not _is_offtopic_web_candidate(c, query)]
    off_topic_ordered = [c for c in ordered if _is_offtopic_web_candidate(c, query)]
    # Download on-topic candidates first so huge off-topic files do not waste bandwidth or latency.
    dl_queues = [on_topic_ordered, off_topic_ordered] if on_topic_ordered else [ordered]
    for q_idx, queue in enumerate(dl_queues):
        if q_idx > 0 and len(images) >= min(limit, 2):
            break
        for start in range(0, len(queue), batch_size):
            for rec, digest in _parallel(queue[start:start + batch_size], download, phase="download"):
                if digest in seen_hashes or digest in excluded:
                    continue
                seen_hashes.add(digest)
                images.append(rec)
            if len(images) >= limit:
                break
        if len(images) >= limit:
            break
    images.sort(key=rank, reverse=True)
    # Deterministically shed off-topic generic web hits when enough subject-matched images already exist.
    on_topic = [im for im in images if not _is_offtopic_web_candidate(im, query)]
    if len(on_topic) >= min(limit, 2) and len(on_topic) < len(images):
        images = on_topic
    env_vlm = os.getenv("VIDEO_AGENT_IMAGE_VLM_FILTER", "auto").strip().lower()
    if enable_vlm_filter is None:
        if env_vlm == "0":
            enable_vlm_filter = False
        elif env_vlm == "1":
            enable_vlm_filter = True
        else:
            # Auto mode: avoid duplicating a slow VLM pass when on-topic hits exist (director already inspects the sheet).
            enable_vlm_filter = vlm_filter_fn is not None or any(_is_offtopic_web_candidate(im, query) for im in images)
    filtered = False
    offtopic = sum(_is_offtopic_web_candidate(im, query) for im in images)
    generic = sum(im["engine"] in ("bing", "360") and (im["domain_tier"] != "tier1" or _is_offtopic_web_candidate(im, query)) for im in images)
    needs_vlm = (offtopic > 0 and bool(images)) or (
        (env_vlm == "1" or vlm_filter_fn is not None) and len(images) > limit and generic * 2 > len(images)
    )
    if enable_vlm_filter and needs_vlm and (vlm_filter_fn or not http_fetcher):
        images, filtered = _filter_images(query, images, vlm_filter_fn)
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

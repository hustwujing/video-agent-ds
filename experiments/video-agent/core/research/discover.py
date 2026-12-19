"""Local character attribution and evidence ranking before image registration."""
from __future__ import annotations

import re
import urllib.parse
from typing import Any, Callable

from ..web_research import (
    _BV_RE, _URL_RE, _VISUAL_QUERY_STRIP_RE, _RELEVANCE_STOP_TOKENS,
    _collapse_acronym_punct, _hostname_of, detect_url_platform,
    extract_aid, extract_bvid, load_search_site_profiles,
)


_ENCYCLOPEDIA_OR_FORUM_DOMAINS = (
    "moegirl.org.cn",
    "moegirl.uk",
    "wikipedia.org",
    "baike.baidu.com",
    "wiki.biligame.com",
    "fandom.com",
    "huijiwiki.com",
    "prts.wiki",
    "zhihu.com",
    "ngabbs.com",
    "nga.cn",
    "pttcomics.com",
    "ptt.cc",
    "tieba.baidu.com",
    "reddit.com",
    "miyoushe.com",
    "kurobbs.com",
)


def _is_encyclopedia_or_forum_url(url: str) -> bool:
    host = _hostname_of(url)
    return bool(host) and any(host == d or host.endswith("." + d) for d in _ENCYCLOPEDIA_OR_FORUM_DOMAINS)


def _is_video_source_url(url: str) -> bool:
    u = str(url or "").strip()
    if not u:
        return False
    if extract_bvid(u) or extract_aid(u):
        return True
    host = _hostname_of(u)
    if host == "b23.tv":
        return True
    if (host == "bilibili.com" or host.endswith(".bilibili.com")) and "/video/" in urllib.parse.urlparse(u).path.lower():
        return True
    return detect_url_platform(u) in ("douyin", "xiaohongshu")


_CLEAN_ART_TRUSTED_SOURCE_KINDS = ("bwiki_art", "moegirl_main", "moegirl_art")

_CLEAN_ART_POSITIVE_TITLE_CUES = (
    "立绘", "原画", "人设", "设定图", "三视图", "差分", "插画", "壁纸", "同人", "画师", "约稿", "角色图",
)

_CLEAN_ART_NOISE_TITLE_CUES = (
    "教程", "安装", "攻略", "怎么用", "如何使用", "怎么使用", "部署", "接入", "配置",
    "新闻", "快讯", "评测", "测评", "实测", "截图", "界面", "官网", "登录", "注册",
    "收费", "定价", "免费用", "白嫖", "发布会", "融资", "市值", "股价", "财报",
    "tutorial", "install", "setup", "guide", "screenshot", "pricing", "how to", "api key",
)

_CLEAN_ART_NOISE_URL_CUES = (
    "logo", "favicon", "icon", "banner", "avatar", "badge", "stub", "disambig", "qr_code", "qrcode", "screenshot",
)


def _has_clean_character_art(preview_images: list[dict[str, Any]]) -> bool:
    """Return True only when preview_images includes a verified or high-trust clean character art reference."""
    for im in preview_images:
        if not isinstance(im, dict):
            continue
        src_kind = str(im.get("source_kind") or "").strip().lower()
        tier = str(im.get("domain_tier") or "").strip().lower()
        title_low = str(im.get("title") or "").strip().lower()
        img_url_low = urllib.parse.unquote(str(im.get("image_url") or "")).lower()
        if src_kind == "bilibili_cover":
            continue
        has_noise_title = any(cue in title_low for cue in _CLEAN_ART_NOISE_TITLE_CUES)
        has_noise_url = any(cue in img_url_low for cue in _CLEAN_ART_NOISE_URL_CUES)
        # 1) High-trust official/wiki art or tier1 non-junk source (never blindly trust unscreened moegirl_gallery)
        if src_kind in _CLEAN_ART_TRUSTED_SOURCE_KINDS and not has_noise_url and not has_noise_title:
            return True
        if tier == "tier1" and src_kind != "moegirl_gallery" and not has_noise_url and not has_noise_title:
            return True
        # 2) VLM visually verified candidate (excluding bilibili_cover)
        if im.get("vlm_filtered") is True:
            return True
        # 3) Bilibili opus artwork with explicit illustration/art cues and no tutorial/news/screenshot noise
        if (
            src_kind == "bilibili_opus_art"
            and not has_noise_title
            and not has_noise_url
            and any(cue in title_low for cue in _CLEAN_ART_POSITIVE_TITLE_CUES)
        ):
            return True
    return False


_CHAR_ATTR_STOP_TERMS = _RELEVANCE_STOP_TOKENS | {
    "拟人", "拟人化", "萌娘百科", "维基百科", "百度百科", "百科", "百科词条", "词条",
    "立绘", "原画", "人设", "设定", "设定图", "概念设定图", "三视图", "插画", "同人",
    "官方", "官图", "图片", "照片", "壁纸", "头像", "参考图", "高清", "原图", "封面",
    "动漫", "二次元", "漫画", "动画", "游戏", "手书", "展示", "演示", "介绍", "解析",
    "对比", "区别", "合集", "全身", "半身", "特写", "外貌", "形象", "版本", "画风",
    "风格", "背景", "场景", "无人物", "表情包", "梗图", "教程", "攻略",
    "和", "与", "跟", "及", "以及", "或", "的",
    "vs", "and", "or", "with", "wiki", "moegirl", "anime", "character", "art",
    "portrait", "image", "photo", "official", "design", "reference", "sheet",
    "ai", "2d", "3d", "4k", "8k", "hd", "cg", "oc", "pv", "mv", "up", "bv",
    "cn", "jp", "en", "uk", "us", "pc", "ui", "ux", "bg", "tv",
}

_CHAR_ATTR_VARIANT_SUFFIXES = (
    "版", "版本", "风", "风格", "造型", "皮肤", "形态", "模式", "款式", "配色", "服装", "礼服",
)

_MULTI_ENTITY_CONNECTOR_RE = re.compile(
    r"\s*(?:"
    r"[/／、,，&＆+＋×]"
    r"|(?<![A-Za-z])[Vv][Ss]\.?(?=\s|[\u4e00-\u9fff]|[A-Z]|$)"
    r"|\s+[Aa][Nn][Dd]\s+"
    r"|(?<=[\u4e00-\u9fffA-Za-z0-9]{2})(?:以及|和|与|跟|及)(?=[\u4e00-\u9fffA-Za-z0-9]{2})"
    r"|\s+(?:以及|和|与|跟|及)\s+"
    r")\s*"
)

_MOEGIRL_FILE_TITLE_EXT_RE = re.compile(
    r"(?:file|文件)\s*:\s*[^\r\n]+?\.(?:jpe?g|png|webp|gif|bmp|avif)(?=$|[\s)\]）】」』,，;；|/\\-])",
    re.IGNORECASE,
)
_MOEGIRL_FILE_TITLE_FALLBACK_RE = re.compile(r"(?:file|文件)\s*:\s*[^\r\n]+", re.IGNORECASE)

_QUERY_TUTORIAL_INTENT_CUES = (
    "教程", "安装", "部署", "配置", "怎么用", "如何使用", "怎么使用",
    "怎么安装", "如何安装", "手把手", "入门", "教学", "指南", "攻略",
    "上手", "环境搭建", "搭环境",
)
_QUERY_TUTORIAL_INTENT_ASCII_RE = re.compile(
    r"(?<![a-z])(?:tutorial|install|setup|set\s+up|guide|how\s+to|deploy|config(?:ure)?)(?![a-z])",
    re.IGNORECASE,
)
_SPECULATIVE_TUTORIAL_STRONG_CUES = (
    "手把手", "教你安装", "教你部署", "教你配置", "教你用", "教你使用", "教你怎么用",
    "带你安装", "带你部署", "带你配置", "保姆级教程", "保姆级安装", "保姆级配置", "保姆级部署",
    "喂饭级教程", "安装教程", "配置教程", "部署教程", "使用教程", "入门教程", "新手教程",
    "详细教程", "完整教程", "接入教程", "注册教程", "怎么安装", "如何安装", "下载安装",
    "一键安装", "一键部署", "本地部署", "环境配置", "环境搭建",
)
_SPECULATIVE_TUTORIAL_ASCII_RE = re.compile(
    r"(?<![a-z])(?:"
    r"how\s+to\s+(?:install|setup|set\s+up|use|configure|deploy)"
    r"|(?:install(?:ation)?|setup|deployment)\s+(?:guide|tutorial)"
    r"|step[\s-]+by[\s-]+step\s+(?:guide|tutorial)"
    r")(?![a-z])",
    re.IGNORECASE,
)
_SPECULATIVE_TUTORIAL_WORD_CUES = ("教程", "教学", "指南", "攻略", "入门")
_SPECULATIVE_TUTORIAL_WORD_ASCII_RE = re.compile(r"(?<![a-z])(?:tutorial|guide)(?![a-z])", re.IGNORECASE)
_SPECULATIVE_INSTALL_ACTION_CUES = ("安装", "部署", "配置")
_SPECULATIVE_INSTALL_ACTION_ASCII_RE = re.compile(
    r"(?<![a-z])(?:install(?:ation)?|setup|set\s+up|deploy)(?![a-z])",
    re.IGNORECASE,
)
_SPECULATIVE_SOFTWARE_CONTEXT_CJK_CUES = (
    "环境", "编程", "代码", "插件", "终端", "命令行", "接口", "密钥",
    "服务器", "客户端", "软件", "下载", "注册", "接入", "工具", "模型",
)
_SPECULATIVE_SOFTWARE_CONTEXT_ASCII_RE = re.compile(
    r"(?<![a-z])(?:code|cli|api|sdk|mcp|ide|vscode|git|github|python|node|npm|docker|linux|windows|macos|terminal|plugin|prompt|workflow|cursor)(?![a-z])",
    re.IGNORECASE,
)


def _strip_entity_wrappers(text: str) -> str:
    return re.sub(r"^[《》「」『』【】()（）\"'“”‘’]+|[《》「」『』【】()（）\"'“”‘’]+$", "", str(text or "").strip())


def _split_camel_case(text: str) -> str:
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", str(text or ""))
    s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", s)
    return s


def _matches_entity_matcher(text: str, matcher: tuple[str, bool, bool]) -> bool:
    if not text:
        return False
    term, is_ascii, is_acronym = matcher
    low = text.lower()
    if not is_ascii:
        return term in low
    split_low = _split_camel_case(text).lower()
    pat = rf"(?<![a-z]){re.escape(term)}(?![a-z])"
    if re.search(pat, low) or re.search(pat, split_low):
        return True
    if is_acronym and len(term) >= 3:
        if re.search(rf"(?:(?<![a-z]){re.escape(term)}|{re.escape(term)}(?![a-z]))", low):
            return True
    return False


def _extract_entity_matchers_from_phrase(raw_phrase: str) -> list[tuple[str, bool, bool]]:
    phrase = _strip_entity_wrappers(raw_phrase)
    low = phrase.lower()
    if len(low) < 2 or low in _CHAR_ATTR_STOP_TERMS or low.isdigit():
        return []
    out: dict[str, tuple[str, bool, bool]] = {}

    def _add(term: str, is_ascii: bool, is_acronym: bool) -> None:
        if len(term) < 2 or term in _CHAR_ATTR_STOP_TERMS or term.isdigit():
            return
        prev = out.get(term)
        if prev is None or (is_acronym and not prev[2]):
            out[term] = (term, is_ascii, is_acronym)

    phrase_ascii = bool(re.fullmatch(r"[a-z0-9._-]+", low))
    _add(low, phrase_ascii, phrase_ascii and phrase.isupper() and len(low) >= 3)
    for lat in re.findall(r"[A-Za-z][A-Za-z0-9]{1,}", phrase):
        lat_low = lat.lower()
        _add(lat_low, True, lat.isupper() and len(lat_low) >= 3)
        for part in _split_camel_case(lat).split():
            if part.isupper() and len(part) >= 3:
                _add(part.lower(), True, True)
    return list(out.values())


def _split_multi_entity_parts(text: str) -> list[str]:
    """Split a phrase joined by multi-entity connectors into valid individual entity segments."""
    cleaned = _strip_entity_wrappers(text)
    if not cleaned or not _MULTI_ENTITY_CONNECTOR_RE.search(cleaned):
        return []
    raw_parts = _MULTI_ENTITY_CONNECTOR_RE.split(cleaned)
    parts: list[str] = []
    for raw in raw_parts:
        part = _strip_entity_wrappers(raw)
        if len(part) < 2 or part.lower() in _CHAR_ATTR_STOP_TERMS or part.isdigit():
            continue
        if not _extract_entity_matchers_from_phrase(part):
            continue
        if part not in parts:
            parts.append(part)
    return parts if len(parts) >= 2 else []


def _extract_query_entity_clusters(
    raw_query: str,
    *,
    appearance_anchors: list[str] | None = None,
) -> list[tuple[list[str], list[tuple[str, bool, bool]]]]:
    """Extract mutually distinct entity clusters from a user query."""
    if not str(raw_query or "").strip():
        return []
    q = _URL_RE.sub(" ", str(raw_query or ""))
    q = _BV_RE.sub(" ", q)
    q = _VISUAL_QUERY_STRIP_RE.sub(" ", q)
    raw_segs = [s.strip() for s in re.split(r"[\s,，、/／|&＆+＋×]+", q) if s.strip()]
    query_tokens: list[str] = []
    for seg in raw_segs:
        for part in re.split(
            r"(?<=[\u4e00-\u9fffA-Za-z0-9]{2})(?:以及|和|与|跟|及)(?=[\u4e00-\u9fffA-Za-z0-9]{2})"
            r"|(?<![A-Za-z])[Vv][Ss]\.?(?=\s|[\u4e00-\u9fff]|[A-Z]|$)",
            seg,
        ):
            tok = _strip_entity_wrappers(part)
            if tok:
                query_tokens.append(tok)

    franchise_seeds = {str(k).lower() for k in (load_search_site_profiles().get("bwiki_slug_seeds") or {})}

    anchor_text_low = " ".join(str(a or "").lower() for a in (appearance_anchors or []))
    clusters: list[tuple[list[str], dict[str, tuple[str, bool, bool]]]] = []
    for tok in query_tokens:
        tok_low = tok.lower()
        if (
            len(tok_low) < 2
            or tok_low in _CHAR_ATTR_STOP_TERMS
            or tok_low in franchise_seeds
            or tok_low.isdigit()
            or any(tok_low.endswith(suf) and len(tok_low) > len(suf) for suf in _CHAR_ATTR_VARIANT_SUFFIXES)
        ):
            continue
        if anchor_text_low and tok_low in anchor_text_low:
            continue
        tok_matchers = _extract_entity_matchers_from_phrase(tok)
        if not tok_matchers:
            continue
        matched_cluster: tuple[list[str], dict[str, tuple[str, bool, bool]]] | None = None
        for c_tokens, c_map in clusters:
            c_ms = list(c_map.values())
            if any(_matches_entity_matcher(tok, cm) for cm in c_ms) or any(
                _matches_entity_matcher(ct, tm) for ct in c_tokens for tm in tok_matchers
            ):
                matched_cluster = (c_tokens, c_map)
                break
        if matched_cluster is None:
            c_map = {m[0]: m for m in tok_matchers}
            clusters.append(([tok], c_map))
        else:
            c_tokens, c_map = matched_cluster
            if tok not in c_tokens:
                c_tokens.append(tok)
            for m in tok_matchers:
                prev = c_map.get(m[0])
                if prev is None or (m[2] and not prev[2]):
                    c_map[m[0]] = m
    return [(c_tokens, list(c_map.values())) for c_tokens, c_map in clusters]


def _phrase_matches_entity_group(
    phrase: str,
    phrase_matchers: list[tuple[str, bool, bool]],
    group_tokens: list[str],
    group_matchers: list[tuple[str, bool, bool]],
) -> bool:
    return any(_matches_entity_matcher(phrase, gm) for gm in group_matchers) or any(
        _matches_entity_matcher(gt, pm) for gt in group_tokens for pm in phrase_matchers
    )


def _is_joint_multi_entity_phrase(
    phrase: str,
    query_clusters: list[tuple[list[str], list[tuple[str, bool, bool]]]],
    *,
    base_target_tokens: list[str] | None = None,
    base_target_matchers: list[tuple[str, bool, bool]] | None = None,
) -> bool:
    """Return True when a connector-joined phrase spans >= 2 distinct entities from the query/target."""
    parts = _split_multi_entity_parts(phrase)
    if len(parts) < 2:
        return False
    hit_clusters: set[int] = set()
    hits_base_target = False
    hits_non_target_cluster = False
    for part in parts:
        part_base = re.sub(r"[（(][^（）()]{1,28}[）)]", "", part).strip() or part
        p_matchers = _extract_entity_matchers_from_phrase(part_base)
        if not p_matchers:
            continue
        part_is_base_target = bool(
            base_target_matchers
            and _phrase_matches_entity_group(part_base, p_matchers, base_target_tokens or [], base_target_matchers)
        )
        if part_is_base_target:
            hits_base_target = True
        for idx, (c_tokens, c_matchers) in enumerate(query_clusters):
            if _phrase_matches_entity_group(part_base, p_matchers, c_tokens, c_matchers):
                hit_clusters.add(idx)
                if base_target_matchers and not part_is_base_target:
                    cluster_is_target = any(
                        _matches_entity_matcher(ct, bm) for ct in c_tokens for bm in base_target_matchers
                    ) or any(
                        _matches_entity_matcher(bt, cm) for bt in (base_target_tokens or []) for cm in c_matchers
                    )
                    if not cluster_is_target:
                        hits_non_target_cluster = True
    return len(hit_clusters) >= 2 or (hits_base_target and hits_non_target_cluster)


def _extract_joint_canonical_characters(
    canonical_title: str,
    raw_query: str,
    *,
    appearance_anchors: list[str] | None = None,
) -> list[str]:
    """Detect when canonical_title joins >= 2 distinct character names present in raw_query."""
    parts = _split_multi_entity_parts(canonical_title)
    if len(parts) < 2:
        return []
    clusters = _extract_query_entity_clusters(raw_query, appearance_anchors=appearance_anchors)
    if len(clusters) < 2:
        return []
    selected: list[str] = []
    used_clusters: set[int] = set()
    for part in parts:
        part_base = re.sub(r"[（(][^（）()]{1,28}[）)]", "", part).strip() or part
        p_matchers = _extract_entity_matchers_from_phrase(part_base)
        if not p_matchers:
            continue
        matched_idxs = [
            idx for idx, (c_tokens, c_matchers) in enumerate(clusters)
            if _phrase_matches_entity_group(part_base, p_matchers, c_tokens, c_matchers)
        ]
        if len(matched_idxs) == 1 and matched_idxs[0] not in used_clusters:
            used_clusters.add(matched_idxs[0])
            selected.append(part_base or part)
    return selected if len(selected) >= 2 else []


def _extract_character_attribution_matchers(
    canonical_title: str,
    aliases: list[str],
    raw_query: str,
    *,
    appearance_anchors: list[str] | None = None,
) -> tuple[list[tuple[str, bool, bool]], list[tuple[str, bool, bool]]]:
    ct_raw = str(canonical_title or "").strip()
    ct_base = re.sub(r"[（(][^（）()]{1,28}[）)]", "", ct_raw).strip()
    query_clusters = _extract_query_entity_clusters(raw_query, appearance_anchors=appearance_anchors)
    joint_chars = _extract_joint_canonical_characters(
        ct_raw, raw_query, appearance_anchors=appearance_anchors,
    )

    base_target_names: list[str] = []
    for name in (ct_base, ct_raw, *joint_chars):
        s = str(name or "").strip()
        if s and s not in base_target_names:
            base_target_names.append(s)
    base_target_map: dict[str, tuple[str, bool, bool]] = {}
    for name in base_target_names:
        for m in _extract_entity_matchers_from_phrase(name):
            prev = base_target_map.get(m[0])
            if prev is None or (m[2] and not prev[2]):
                base_target_map[m[0]] = m
    base_target_matchers = list(base_target_map.values())

    target_names: list[str] = list(base_target_names)
    for alias in (aliases or []):
        s = str(alias or "").strip()
        if not s or s in target_names:
            continue
        if _is_joint_multi_entity_phrase(
            s,
            query_clusters,
            base_target_tokens=base_target_names if not joint_chars else [],
            base_target_matchers=base_target_matchers if not joint_chars else [],
        ):
            continue
        target_names.append(s)

    target_map: dict[str, tuple[str, bool, bool]] = {}
    for name in target_names:
        for m in _extract_entity_matchers_from_phrase(name):
            prev = target_map.get(m[0])
            if prev is None or (m[2] and not prev[2]):
                target_map[m[0]] = m
    target_matchers = list(target_map.values())
    if not target_matchers or not query_clusters:
        return target_matchers, []

    competing_map: dict[str, tuple[str, bool, bool]] = {}
    for c_tokens, c_matchers in query_clusters:
        if any(_matches_entity_matcher(ct, tm) for ct in c_tokens for tm in target_matchers):
            continue
        if any(_matches_entity_matcher(tn, cm) for tn in target_names for cm in c_matchers):
            continue
        for cm in c_matchers:
            prev = competing_map.get(cm[0])
            if prev is None or (cm[2] and not prev[2]):
                competing_map[cm[0]] = cm
    return target_matchers, list(competing_map.values())


def _decode_url_attribution_text(url: str) -> str:
    u = str(url or "").strip()
    if not u:
        return ""
    parsed = urllib.parse.urlparse(u)
    raw = f"{parsed.path} {parsed.query}".strip()
    decoded = urllib.parse.unquote(raw)
    if "%" in decoded:
        decoded = urllib.parse.unquote(decoded)
    return decoded


def _decode_url_basename(url: str) -> str:
    u = str(url or "").strip()
    if not u:
        return ""
    path = urllib.parse.urlparse(u).path.rstrip("/")
    if not path:
        return ""
    seg = path.rsplit("/", 1)[-1]
    decoded = urllib.parse.unquote(seg)
    if "%" in decoded:
        decoded = urllib.parse.unquote(decoded)
    return decoded.strip()


def _extract_file_title_from_text(text: str) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    m = _MOEGIRL_FILE_TITLE_EXT_RE.search(s)
    if m:
        return m.group(0).strip()
    m2 = _MOEGIRL_FILE_TITLE_FALLBACK_RE.search(s)
    return m2.group(0).strip() if m2 else ""


def _item_file_identity_text(item: Any, item_kind: str) -> str:
    """Extract the file-level identity (file_title, embedded File:... name, and URL basename) without page prefixes."""
    parts: list[str] = []

    def _add(val: str) -> None:
        v = str(val or "").strip()
        if v and v not in parts:
            parts.append(v)

    if item_kind == "url":
        _add(_decode_url_basename(str(item or "")))
    elif item_kind == "source":
        if isinstance(item, dict):
            _add(_decode_url_basename(str(item.get("url") or "")))
            _add(_extract_file_title_from_text(str(item.get("title") or "")))
        else:
            _add(_decode_url_basename(str(item or "")))
    elif item_kind == "image_record":
        if isinstance(item, dict):
            _add(str(item.get("file_title") or ""))
            _add(_extract_file_title_from_text(str(item.get("title") or "")))
            _add(_decode_url_basename(str(item.get("image_url") or "")))
        else:
            _add(_extract_file_title_from_text(str(item or "")))
    return " ".join(parts).strip()


def _item_attribution_text(
    item: Any,
    item_kind: str,
    *,
    source_titles_by_url: dict[str, str] | None = None,
) -> str:
    if item_kind == "url":
        u = str(item or "").strip()
        extra_title = (source_titles_by_url or {}).get(u, "")
        return f"{_decode_url_attribution_text(u)} {extra_title}".strip()
    if item_kind == "source":
        if isinstance(item, dict):
            return f"{_decode_url_attribution_text(str(item.get('url') or ''))} {str(item.get('title') or '')}".strip()
        return _decode_url_attribution_text(str(item or ""))
    if item_kind == "bili_detail":
        if isinstance(item, dict):
            tags = " ".join(str(t) for t in (item.get("tags") or []))
            return f"{str(item.get('title') or '')} {tags}".strip()
        return str(item or "")
    if item_kind == "image_record":
        if isinstance(item, dict):
            return " ".join(
                part for part in (
                    str(item.get("file_title") or ""),
                    str(item.get("title") or ""),
                    str(item.get("page_title") or ""),
                    _decode_url_attribution_text(str(item.get("image_url") or "")),
                    _decode_url_attribution_text(str(item.get("source_url") or "")),
                )
                if part
            ).strip()
        return str(item or "")
    return str(item or "")


def _matches_character_attribution_item(
    item: Any,
    target_matchers: list[tuple[str, bool, bool]],
    competing_matchers: list[tuple[str, bool, bool]],
    *,
    item_kind: str = "source",
    source_titles_by_url: dict[str, str] | None = None,
) -> bool:
    """Return True if item is not attributed to a competing character, prioritizing file-level identity."""
    if not competing_matchers:
        return True
    file_text = _item_file_identity_text(item, item_kind)
    if file_text:
        file_hits_target = any(_matches_entity_matcher(file_text, m) for m in target_matchers)
        file_hits_competing = any(_matches_entity_matcher(file_text, m) for m in competing_matchers)
        if file_hits_competing and not file_hits_target:
            return False
        if file_hits_target:
            return True
    text = _item_attribution_text(item, item_kind, source_titles_by_url=source_titles_by_url)
    if any(_matches_entity_matcher(text, m) for m in target_matchers):
        return True
    if any(_matches_entity_matcher(text, m) for m in competing_matchers):
        return False
    return True


def _build_character_attribution_filter(
    canonical_title: str,
    aliases: list[str] | None = None,
    raw_query: str = "",
    *,
    item_kind: str = "image_record",
    appearance_anchors: list[str] | None = None,
    source_titles_by_url: dict[str, str] | None = None,
) -> Callable[[Any], bool] | None:
    """Build a reusable predicate rejecting candidates attributed to competing characters."""
    if not str(canonical_title or "").strip():
        return None
    target_matchers, competing_matchers = _extract_character_attribution_matchers(
        canonical_title,
        aliases or [],
        raw_query,
        appearance_anchors=appearance_anchors,
    )
    if not competing_matchers:
        return None
    return lambda item: _matches_character_attribution_item(
        item,
        target_matchers,
        competing_matchers,
        item_kind=item_kind,
        source_titles_by_url=source_titles_by_url,
    )


def _build_joint_character_name_resolver(
    canonical_title: str,
    joint_characters: list[str],
    aliases: list[str] | None = None,
    *,
    visual_keyword: str = "",
    item_kind: str = "image_record",
) -> Callable[[Any], str]:
    """Resolve an individual sub-character name for solo images under a joint multi-character canonical_title."""
    sub_groups: list[tuple[str, list[str], dict[str, tuple[str, bool, bool]]]] = []
    for sub in joint_characters:
        s_clean = str(sub or "").strip()
        if not s_clean:
            continue
        s_base = re.sub(r"[（(][^（）()]{1,28}[）)]", "", s_clean).strip() or s_clean
        ms = _extract_entity_matchers_from_phrase(s_base)
        if ms:
            sub_groups.append((s_clean, [s_base, s_clean], {m[0]: m for m in ms}))

    for alias in (aliases or []):
        a_clean = str(alias or "").strip()
        if not a_clean or _split_multi_entity_parts(a_clean):
            continue
        a_ms = _extract_entity_matchers_from_phrase(a_clean)
        if not a_ms:
            continue
        matched_subs = [
            idx for idx, (_sub, tokens, mmap) in enumerate(sub_groups)
            if _phrase_matches_entity_group(a_clean, a_ms, tokens, list(mmap.values()))
        ]
        if len(matched_subs) == 1:
            _sub, tokens, mmap = sub_groups[matched_subs[0]]
            if a_clean not in tokens:
                tokens.append(a_clean)
            for m in a_ms:
                prev = mmap.get(m[0])
                if prev is None or (m[2] and not prev[2]):
                    mmap[m[0]] = m

    sub_matchers = [(sub, list(mmap.values())) for sub, _tokens, mmap in sub_groups]
    synthetic_titles = {
        s.strip().casefold()
        for s in (canonical_title, visual_keyword)
        if str(s or "").strip()
    }

    def _resolve(item: Any) -> str:
        if not sub_matchers:
            return canonical_title
        file_text = _item_file_identity_text(item, item_kind)
        if file_text:
            file_hits = [sub for sub, ms in sub_matchers if any(_matches_entity_matcher(file_text, m) for m in ms)]
            if len(file_hits) == 1:
                return file_hits[0]
            if len(file_hits) >= 2:
                return canonical_title
        if isinstance(item, dict) and item_kind == "image_record":
            raw_title = str(item.get("title") or "").strip()
            img_u = str(item.get("image_url") or "").strip()
            src_u = str(item.get("source_url") or "").strip()
            # Ignore synthetic fallback titles injected by _source_images(hints) when source_url == image_url.
            use_title = (
                ""
                if raw_title and raw_title.casefold() in synthetic_titles and (not src_u or src_u == img_u)
                else raw_title
            )
            fb_text = " ".join(
                part for part in (
                    str(item.get("file_title") or ""),
                    use_title,
                    str(item.get("page_title") or ""),
                    _decode_url_attribution_text(img_u),
                    _decode_url_attribution_text(src_u),
                )
                if part
            ).strip()
        else:
            fb_text = _item_attribution_text(item, item_kind)
        full_hits = [sub for sub, ms in sub_matchers if any(_matches_entity_matcher(fb_text, m) for m in ms)]
        if len(full_hits) == 1:
            return full_hits[0]
        if len(full_hits) >= 2:
            return canonical_title
        return ""

    return _resolve


def _filter_character_attributed_items(
    items: list[Any],
    canonical_title: str,
    aliases: list[str] | None = None,
    raw_query: str = "",
    *,
    item_kind: str = "source",
    appearance_anchors: list[str] | None = None,
    source_titles_by_url: dict[str, str] | None = None,
) -> list[Any]:
    """Filter out multi-character query items attributed to a competing character rather than canonical_title."""
    if not items or not str(canonical_title or "").strip():
        return list(items)
    pred = _build_character_attribution_filter(
        canonical_title,
        aliases or [],
        raw_query,
        item_kind=item_kind,
        appearance_anchors=appearance_anchors,
        source_titles_by_url=source_titles_by_url,
    )
    if pred is None:
        return list(items)
    return [item for item in items if pred(item)]


def _query_has_tutorial_intent(raw_query: str) -> bool:
    q = str(raw_query or "").strip()
    if not q:
        return False
    q_low = q.lower()
    return any(cue in q_low for cue in _QUERY_TUTORIAL_INTENT_CUES) or bool(
        _QUERY_TUTORIAL_INTENT_ASCII_RE.search(q_low)
    )


def _is_software_tutorial_video_title(title: str) -> bool:
    t = str(title or "").strip()
    if not t:
        return False
    t_low = t.lower()
    if any(cue in t_low for cue in _SPECULATIVE_TUTORIAL_STRONG_CUES) or _SPECULATIVE_TUTORIAL_ASCII_RE.search(t_low):
        return True
    has_tutorial_word = any(cue in t_low for cue in _SPECULATIVE_TUTORIAL_WORD_CUES) or bool(
        _SPECULATIVE_TUTORIAL_WORD_ASCII_RE.search(t_low)
    )
    has_install_action = any(cue in t_low for cue in _SPECULATIVE_INSTALL_ACTION_CUES) or bool(
        _SPECULATIVE_INSTALL_ACTION_ASCII_RE.search(t_low)
    )
    has_software_ctx = any(cue in t_low for cue in _SPECULATIVE_SOFTWARE_CONTEXT_CJK_CUES) or bool(
        _SPECULATIVE_SOFTWARE_CONTEXT_ASCII_RE.search(t_low)
    )
    if has_tutorial_word and (has_install_action or has_software_ctx):
        return True
    if has_install_action and has_software_ctx:
        return True
    return False


def _extract_core_query_terms(query: str) -> list[str]:
    """Extract meaningful non-stop terms from a query for speculative video title match checks."""
    q = _BV_RE.sub(" ", str(query or ""))
    q = _VISUAL_QUERY_STRIP_RE.sub(" ", q)
    parts = [p.strip() for p in re.split(r"[\s/、,，·|]+", q) if p.strip()]
    terms: list[str] = []
    seen: set[str] = set()
    for part in parts:
        low = _collapse_acronym_punct(part).strip()
        if len(low) < 2 or low in _RELEVANCE_STOP_TOKENS or low in ("ai", "mv", "pv", "dj", "up", "bv"):
            continue
        if low.isdigit() or low in seen:
            continue
        seen.add(low)
        terms.append(low)
    return terms


def _is_high_match_speculative_video(
    detail: dict[str, Any],
    core_query_terms: list[str],
    raw_query: str = "",
) -> bool:
    """Require strong title-level relevance before promoting speculative native B站 hits in scope='web'."""
    title = str(detail.get("title") or "")
    query_for_intent = raw_query if str(raw_query or "").strip() else " ".join(core_query_terms)
    if not _query_has_tutorial_intent(query_for_intent) and _is_software_tutorial_video_title(title):
        return False
    exact = int(detail.get("_exact_title_match") or 0)
    rel = float(detail.get("_relevance_score") or 0.0)
    if exact >= 1 and rel >= 4.0:
        return True
    if len(core_query_terms) >= 2 and rel >= 6.0:
        title_low = title.lower()
        title_norm = _collapse_acronym_punct(title_low)
        matched = 0
        for term in core_query_terms:
            if re.fullmatch(r"[a-z0-9._-]+", term):
                pat = rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])"
                if re.search(pat, title_low) or re.search(pat, title_norm):
                    matched += 1
            elif term in title_low or term in title_norm:
                matched += 1
        required = 2 if len(core_query_terms) == 2 else max(2, (len(core_query_terms) * 2 + 2) // 3)
        if matched >= required:
            return True
    return False

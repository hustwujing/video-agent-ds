"""Two-stage context-isolated external reference discovery & on-demand target video analysis.

Design principles:
1. Context-rot isolation for lightweight director models (e.g. hy4-flash):
   - All Bilibili Gateway ``/v1/responses`` (``deepseek-v4.1-flash`` + ``deepseek_web_search``)
     calls run in stateless isolated sub-calls inside this module.
   - Raw web pages, SEO farm text, and foreign AI terminology ("AI换脸/绿幕模板/GIF生成器")
     are scrubbed before returning a compact (<=400 token) structured brief to the main director.
2. Strict two-stage on-demand workflow:
   - Stage 1 (``discover_reference``): lightweight discovery & URL metadata lookup ONLY
     (scoped ``site:bilibili.com`` / ``site:zh.moegirl.org.cn`` search, fast Bilibili
     ``view/detail`` metadata fetch, automatic re-query against ``LocalCatalogProvider``).
     NEVER downloads/parses target videos before explicit user confirmation.
   - Stage 2 (``analyze_confirmed_reference``): hard-gated by ``user_confirmed=True``.
     Only runs deep multimodal analysis (Bilibili preview stream with ``videoshot`` fallback
     or user-uploaded video -> Whisper ASR + VLM shooting decomposition -> validated
     ``draft_shot_specs`` + representative ``scratch_frame``) on the ONE confirmed target.
3. Safety & compliance boundaries:
   - Strict SSRF validation on all user-supplied URLs and redirects.
   - External Bilibili preview streams are cached strictly under ``runs/_research/`` for
     read-only comprehension and NEVER silently bound as generation source clips.
"""

from __future__ import annotations

import concurrent.futures
from contextlib import contextmanager
from .search_runtime import SearchPool, check_wave
import fcntl
import gzip
import hashlib
import ipaddress
import json
import logging
import math
import mimetypes
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable, Iterator
from shared.discovery_diagnostics import ReferenceSourceError, observe, optional_detail_blocked, record
from shared.discovery_contract import (MAX_IMAGE_BYTES, MAX_CANDIDATES, MAX_RESULTS, validate_image_dimensions,
                                       IMAGE_INDEX_MAX_BYTES, IMAGE_INDEX_MAX_RECORDS)
from shared.http_read import decode_body, read_body
from shared.reference_response import detail_response
from shared.errors import Failure, OperationError

from .catalog import LocalCatalogProvider, _tokenize
from .loader import RUNS_ROOT, load_all_characters, load_shared_assets
from .media_crawler import (
    build_image_gallery_grid,
    capture_video_window,
    crawl_bilibili_opus,
    crawl_douyin_url,
    crawl_xiaohongshu_url,
    detect_image_ext as _crawler_detect_image_ext,
    download_external_video_stream,
    extract_bilibili_opus_or_cv_id,
    extract_webpage_media,
    fetch_bilibili_dash_stream,
    is_trusted_media_cdn,
    is_watermark_or_blocked_image_url,
    normalize_http_url,
    parse_image_dimensions,
    load_search_site_profiles,
    # Preserve the original module-level crawler exports for existing callers.
    search_360_images,
    search_bilibili_articles,
    search_bilibili_videos,
    search_bing_images,
)
from .media_ops import extract_run_style_frame
from .shot_compiler import estimate_dialogue_timing
from .uploads import AUDIO_EXTS, IMAGE_EXTS, VIDEO_EXTS, get_upload, register_upload_file
from .video_read import (
    VIDEO_MODEL,
    _build_hd_keyframe_grid,
    _call_doubao_video_understand,
    _call_keyframe_grid_vlm,
    _inline_video_url,
    _parse_fps,
    _parse_json_lenient,
    transcribe_audio_local,
)

RESPONSES_ENDPOINT = "https://llmapi.bilibili.co/v1/responses"
SEARCH_MODEL = "deepseek-v4.1-flash"
FALLBACK_GRID_VLM = "hy4-flash"

RESEARCH_DIR = RUNS_ROOT / "_research"
RESEARCH_CACHE_DIR = RESEARCH_DIR / "cache"
RESEARCH_IMAGES_INDEX = RESEARCH_CACHE_DIR / "images_index.json"

MAX_DIRECT_MEDIA_BYTES = 60 * 1024 * 1024
MAX_PREVIEW_VIDEO_BYTES = 24 * 1024 * 1024
MAX_PREVIEW_DURATION_SEC = 210
MAX_CLIP_CAPTURE_SEC = 90.0

DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_BV_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b")
_AV_RE = re.compile(r"(?:^|[/\s?&=])av(\d{3,12})(?:[/\s?&#]|$)", re.IGNORECASE)
# Support balanced parentheses in Wikipedia/Moegirl URLs like https://zh.moegirl.org.cn/胡桃(原神)
_URL_RE = re.compile(
    r"https?://(?:[^\s<>'\"（）()】，。]+|\([^\s<>'\"()]*\))+",
    re.IGNORECASE,
)

# Terms from external SEO articles that poison lightweight director models into hallucinating unsupported tools
_POISON_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"AI\s*换脸(?:技术|二创|视频)?", re.IGNORECASE), "角色替换二创"),
    (re.compile(r"绿幕(?:抠像)?模板", re.IGNORECASE), "原片参考素材"),
    (re.compile(r"AI\s*渲染大赛", re.IGNORECASE), "热门二创玩法"),
    (re.compile(r"GIF\s*(?:Meme\s*)?(?:Maker|Generator|生成器)", re.IGNORECASE), "动图参考"),
    (re.compile(r"对口型换脸", re.IGNORECASE), "角色演绎"),
]

def _is_character_reference_query(query: str, eff_scope: str) -> bool:
    """Driven solely by the caller's explicit search scope (zero Python keyword guessing)."""
    _ = query
    return str(eff_scope or "").strip().lower() in ("moegirl", "character")

ResponsesInvoker = Callable[[dict[str, Any]], dict[str, Any]]
HttpFetcher = Callable[[str, dict[str, str], int, int], tuple[int, dict[str, str], bytes, str]]
VlmAnalyzer = Callable[[Path | None, Path | None, str, dict[str, Any]], tuple[dict[str, Any], str]]
AsrRunner = Callable[[Path], dict[str, Any]]


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _emit_progress(stage: str, message: str, **extra: Any) -> None:
    payload = {"stage": stage, "message": message, "ts": int(time.time()), **extra}
    try:
        sys.stderr.write("[PROGRESS] " + json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stderr.flush()
    except (OSError, ValueError, KeyError, TypeError) as error:
        record('discovery_source_unavailable', 'reference_source', error)
        pass


def _sanitize_text(text: str, max_len: int = 260) -> str:
    """Clean markdown clutter, emojis, and external AI face-swap jargon that corrupt weak models."""
    s = str(text or "")
    s = re.sub(r"```[\s\S]*?```", " ", s)
    s = re.sub(r"#+ *", "", s)
    s = re.sub(r"\*{1,2}([^*]+)\*{1,2}", r"\1", s)
    # Remove common decorative emojis that inflate tokens and encourage essay style
    s = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]+", "", s)
    for pat, repl in _POISON_REPLACEMENTS:
        s = pat.sub(repl, s)
    s = re.sub(r"\s+", " ", s).strip()
    if max_len > 0 and len(s) > max_len:
        s = s[: max_len - 1].rstrip("，,；;、 ") + "…"
    return s


def extract_bvid(text: str) -> str | None:
    m = _BV_RE.search(str(text or ""))
    return m.group(1) if m else None


def normalize_bilibili_url(url_or_bvid: str) -> str | None:
    bv = extract_bvid(url_or_bvid)
    if not bv:
        return None
    return f"https://www.bilibili.com/video/{bv}/"


def _hostname_of(url: str) -> str:
    try:
        return (urllib.parse.urlparse(url).hostname or "").lower()
    except (OSError, ValueError, KeyError, TypeError) as error:
        record('discovery_source_unavailable', 'reference_source', error)
        return ""


def _is_low_quality_domain(url: str) -> bool:
    host = _hostname_of(url)
    return any(host == d or host.endswith("." + d) for d in load_search_site_profiles()["low_quality_seo_domains"])


_OCTAL_OR_INT_IP_RE = re.compile(r"^(?:0x[0-9a-f]+|[0-9]+)$", re.IGNORECASE)
_DOTTED_NUM_HOST_RE = re.compile(r"^[0-9a-fx]+(?:\.[0-9a-fx]+){1,3}$", re.IGNORECASE)


class _BilibiliNotFoundError(ReferenceSourceError):
    """Raised when Bilibili view/detail returns an invalid/deleted/private video code."""


class _BilibiliDetailHTTPError(ReferenceSourceError):
    """A completed read-only metadata GET returned a known non-200 status.

    This is not a model outcome or permission to retry the request. Only
    optional candidate enrichment may reuse already obtained WBI metadata.
    """
    def __init__(self, status: int, diagnostic=None):
        super().__init__('detail', 'http_non200', status=status, diagnostic=diagnostic)


def extract_aid(text: str) -> str | None:
    m = _AV_RE.search(str(text or ""))
    return m.group(1) if m else None


def _strip_url_query_for_note(url: str) -> str:
    """Return scheme://host/path without sensitive query tokens or fragments."""
    try:
        p = urllib.parse.urlparse(str(url or "").strip())
        return f"{p.scheme}://{p.netloc}{p.path}"[:90]
    except (OSError, ValueError, KeyError, TypeError) as error:
        record('discovery_source_unavailable', 'reference_source', error)
        return ""


def _is_private_or_unsafe_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None and _is_private_or_unsafe_ip(str(mapped)):
        return True
    return bool(
        (not ip.is_global)
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_public_http_url(url: str) -> str:
    """Strict SSRF guard: allow only public http(s) URLs resolving to non-private IPs."""
    raw = str(url or "").strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"仅支持 http/https 链接，收到协议: {parsed.scheme or '空'}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("链接缺少有效域名")
    if host in ("localhost", "ip6-localhost") or host.endswith(".local") or host.endswith(".internal"):
        raise ValueError(f"禁止访问本机或内网域名: {host}")
    # Reject integer/hex IP literals and octal/leading-zero dotted IPv4 forms (e.g. 0177.0.0.1, 0x7f.0.0.1)
    if _OCTAL_OR_INT_IP_RE.fullmatch(host):
        raise ValueError(f"禁止使用非标准数字 IP 地址: {host}")
    if _DOTTED_NUM_HOST_RE.fullmatch(host):
        parts = host.split(".")
        if len(parts) != 4 or any(
            p.startswith("0x") or (len(p) > 1 and p.startswith("0")) or not p.isdigit() for p in parts
        ):
            raise ValueError(f"禁止使用八进制或非标准 IP 地址: {host}")
    # Direct IP literal check
    try:
        ipaddress.ip_address(host)
        if _is_private_or_unsafe_ip(host):
            raise ValueError(f"禁止访问私网或环回 IP: {host}")
        return raw
    except ValueError as exc:
        if "禁止访问" in str(exc):
            raise
    # DNS resolution check
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"域名解析失败 ({host}): {exc}") from exc
    if not infos:
        raise ValueError(f"域名未解析到有效地址: {host}")
    for info in infos:
        sockaddr = info[4]
        ip_str = sockaddr[0] if sockaddr else ""
        if _is_private_or_unsafe_ip(ip_str):
            raise ValueError(f"目标域名 {host} 解析到受限内网地址，已拦截")
    return raw


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        abs_url = urllib.parse.urljoin(req.full_url, newurl)
        validate_public_http_url(abs_url)
        return super().redirect_request(req, fp, code, msg, headers, abs_url)


def _resolve_short_redirect_url(url: str, http_fetcher: HttpFetcher | None = None) -> str:
    """Resolve short links like b23.tv safely with SSRF checks without downloading huge HTML bodies."""
    safe_url = validate_public_http_url(url)
    if http_fetcher is not None:
        _st, _hdrs, _body, final_url = http_fetcher(safe_url, {}, 10, 2 * 1024 * 1024)
        return final_url
    req = urllib.request.Request(safe_url, headers={"User-Agent": DEFAULT_UA}, method="GET")
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    with opener.open(req, timeout=10) as resp:
        final_url = resp.geturl()
        validate_public_http_url(final_url)
        return final_url


_TRUSTED_BILIBILI_CDN_RE = re.compile(
    r"^(?:[a-z][a-z0-9-]*\.)+(?:bilivideo\.com|bilivideo\.cn|hdslb\.com|biliapi\.net)$"
)
_DISALLOWED_CDN_LABELS = {"localhost", "local", "internal", "intranet", "metadata"}


def _is_trusted_bilibili_cdn(url: str) -> bool:
    parsed = urllib.parse.urlparse(str(url or "").strip())
    if parsed.scheme not in ("http", "https"):
        return False
    if parsed.port not in (None, 80, 443):
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or not _TRUSTED_BILIBILI_CDN_RE.fullmatch(host):
        return False
    labels = host.split(".")
    if any(lbl in _DISALLOWED_CDN_LABELS for lbl in labels):
        return False
    return True


class _TrustedBiliRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        abs_url = urllib.parse.urljoin(req.full_url, newurl)
        if not (_is_trusted_bilibili_cdn(abs_url) or is_trusted_media_cdn(abs_url)):
            validate_public_http_url(abs_url)
        return super().redirect_request(req, fp, code, msg, headers, abs_url)


def _fetch_trusted_bilibili_media(
    url: str,
    headers: dict[str, str],
    timeout: int,
    max_bytes: int,
    http_fetcher: HttpFetcher,
) -> tuple[int, dict[str, str], bytes, str]:
    """Fetch CDN assets returned directly by trusted platform APIs (allows office bcache/CDN IPs)."""
    if http_fetcher is not _default_http_fetch:
        return http_fetcher(url, headers, timeout, max_bytes)
    if not (_is_trusted_bilibili_cdn(url) or is_trusted_media_cdn(url)):
        return _default_http_fetch(url, headers, timeout, max_bytes)
    hdrs = {"User-Agent": DEFAULT_UA, **(headers or {})}
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    opener = urllib.request.build_opener(_TrustedBiliRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_u = resp.geturl()
            if not (_is_trusted_bilibili_cdn(final_u) or is_trusted_media_cdn(final_u)):
                validate_public_http_url(final_u)
            raw = decode_body(read_body(resp, max_bytes, timeout), max_bytes)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), resp_headers, raw, final_u
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        return int(exc.code), resp_headers, b"", url


def _default_http_fetch(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 12,
    max_bytes: int = 2 * 1024 * 1024,
) -> tuple[int, dict[str, str], bytes, str]:
    safe_url = validate_public_http_url(url)
    hdrs = {"User-Agent": DEFAULT_UA, "Accept-Encoding": "gzip", **(headers or {})}
    req = urllib.request.Request(safe_url, headers=hdrs, method="GET")
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            validate_public_http_url(final_url)
            raw = decode_body(read_body(resp, max_bytes, timeout), max_bytes)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), resp_headers, raw, final_url
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        raw = b""
        with exc:
            # Preserve the original HTTP failure even if the denial page is malformed.
            if (exc.code == 412 and safe_url.startswith("https://api.bilibili.com/x/web-interface/view/detail?")
                    and exc.geturl() == safe_url):
                limit = min(65536, max_bytes)
                try:
                    raw = decode_body(read_body(exc, limit, min(timeout, 2)), limit)
                except (OSError, ValueError, HTTPException, EOFError, zlib.error):
                    raw = b""
        return int(exc.code), resp_headers, raw, safe_url


def _default_responses_call(body: dict[str, Any], timeout: int = 45) -> dict[str, Any]:
    from shared.vision import responses
    from shared.discovery_models import invoke, remaining_timeout
    return invoke('responses', body, lambda request_key: responses(body, timeout=remaining_timeout(timeout), request_id=request_key))


def normalize_search_query(query: str) -> str:
    """Normalize whitespace in a caller-supplied search query without regex semantic rewriting."""
    return re.sub(r"\s+", " ", str(query or "")).strip()


def infer_search_scope(query: str, requested_scope: str = "auto") -> str:
    """Resolve search scope from explicit caller argument (defaults 'auto' to general 'web')."""
    _ = query
    sc = (requested_scope or "auto").strip().lower()
    if sc in ("auto", ""):
        return "web"
    if sc in ("bilibili", "moegirl", "character", "web"):
        return sc
    raise ValueError(f"Unsupported search scope: {requested_scope!r} (expected one of auto/bilibili/moegirl/character/web)")


def detect_url_platform(url: str) -> str:
    host = _hostname_of(url)
    path_low = urllib.parse.urlparse(url).path.lower()
    if host == "b23.tv" or host == "bilibili.com" or host.endswith(".bilibili.com"):
        return "bilibili"
    if host == "douyin.com" or host.endswith(".douyin.com") or host.endswith(".iesdouyin.com"):
        return "douyin"
    if host == "xiaohongshu.com" or host.endswith(".xiaohongshu.com") or host == "xhslink.com":
        return "xiaohongshu"
    if host.endswith("moegirl.org.cn") or host.endswith("moegirl.uk") or "zhihu.com" in host or "wikipedia.org" in host:
        return "wiki_article"
    ext = Path(path_low).suffix
    if ext in IMAGE_EXTS or ext in VIDEO_EXTS or ext in AUDIO_EXTS:
        return "direct_media"
    return "webpage"


def _ensure_research_dirs() -> None:
    RESEARCH_DIR.mkdir(parents=True, exist_ok=True)
    RESEARCH_CACHE_DIR.mkdir(parents=True, exist_ok=True)


def _save_research_record(ref_id: str, data: dict[str, Any], suffix: str = ".json") -> Path:
    _ensure_research_dirs()
    safe_id = re.sub(r"[^0-9A-Za-z._-]+", "_", ref_id).strip("._") or f"ref_{int(time.time())}"
    path = RESEARCH_DIR / f"{safe_id}{suffix}"
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def load_research_record(ref_id: str) -> dict[str, Any]:
    safe_id = re.sub(r"[^0-9A-Za-z._-]+", "_", str(ref_id or "").strip()).strip("._")
    path = RESEARCH_DIR / f"{safe_id}.json"
    if not path.exists():
        raise FileNotFoundError(f"未找到检索候选记录: {ref_id}（请先调用 reference_discover）")
    return json.loads(path.read_text(encoding="utf-8"))


def load_research_analysis(research_ref_id: str) -> dict[str, Any]:
    safe_id = re.sub(r"[^0-9A-Za-z._-]+", "_", str(research_ref_id or "").strip()).strip("._")
    path = RESEARCH_DIR / f"{safe_id}.analysis.json"
    if not path.exists():
        raise FileNotFoundError(
            f"未找到目标视频结构化解析记录: {research_ref_id}（请先在用户确认目标视频后调用 reference_analyze）"
        )
    return json.loads(path.read_text(encoding="utf-8"))


class _BilibiliIdentityError(ReferenceSourceError):
    def __init__(self, message: str):
        super().__init__("detail", "invalid_response")
        self.public_message = message


def _extract_bilibili_page_num(url: str) -> int:
    query = urllib.parse.urlparse(url).query
    pages = urllib.parse.parse_qs(query, keep_blank_values=True).get("p", ["1"])
    if len(pages) != 1 or not re.fullmatch(r"0*[1-9][0-9]*", pages[0]):
        raise _BilibiliIdentityError("链接中需要一个有效的正整数分集号")
    try:
        return int(pages[0])
    except ValueError as error:
        raise _BilibiliIdentityError("链接中的分集号过长") from error


def _selected_part_cid(view: dict[str, Any], bvid: str, aid: str, page_num: int) -> int:
    # Check the raw response before discovery defaults can substitute the first part.
    actual = view.get("bvid")
    if (not isinstance(actual, str) or not _BV_RE.fullmatch(actual)
            or (bvid and actual != bvid) or (aid and str(view.get("aid")) != aid)):
        raise _BilibiliIdentityError("无法核对所选视频与返回的稿件")
    pages = view.get("pages", [])
    if not isinstance(pages, list) or not 1 <= page_num <= max(1, len(pages)):
        raise _BilibiliIdentityError("视频详情中找不到所选分集")
    part = pages[page_num - 1] if pages else view
    if (not isinstance(part, dict) or type(part.get("page", page_num)) is not int
            or part.get("page", page_num) != page_num):
        raise _BilibiliIdentityError("视频详情与所选分集不符")
    cid = part.get("cid")
    if type(cid) is not int or cid <= 0:
        raise _BilibiliIdentityError("视频详情缺少有效的分集标识")
    if page_num == 1 and "cid" in view and (type(view["cid"]) is not int or view["cid"] != cid):
        raise _BilibiliIdentityError("视频详情中的首集标识不一致")
    return cid


def _fetch_bilibili_view_detail(
    bvid: str = "",
    http_fetcher: HttpFetcher | None = None,
    page_num: int = 1,
    aid: str = "",
    timeout: int = 10,
    *,
    require_identity: bool = False,
) -> dict[str, Any]:
    fetcher = http_fetcher or _default_http_fetch
    if bvid:
        api_url = f"https://api.bilibili.com/x/web-interface/view/detail?bvid={urllib.parse.quote(bvid)}"
    elif aid:
        api_url = f"https://api.bilibili.com/x/web-interface/view/detail?aid={urllib.parse.quote(str(aid))}"
    else:
        raise _BilibiliNotFoundError('detail', 'invalid_response')
    status, _hdrs, raw, _final = fetcher(
        api_url,
        {"Referer": "https://www.bilibili.com/"},
        max(2, int(timeout or 10)),
        2 * 1024 * 1024,
    )
    if status != 200:
        from shared import telemetry
        diagnostic = detail_response(status, _hdrs, raw)
        telemetry.event('reference.detail_unavailable', level=logging.ERROR, status=status,
                        response_diagnostic=diagnostic,
                        error_code='reference_detail_http_error', error_phase='reference_metadata',
                        side_effect_state='none', reason='bilibili_detail_http_non200',
                        retry_limit=0)
        raise _BilibiliDetailHTTPError(status, diagnostic)
    try:
        j = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as error:
        if require_identity:
            raise _BilibiliIdentityError("所选视频详情格式无效") from error
        raise
    code = j.get("code") if isinstance(j, dict) else None
    if type(code) is not int or not -(2**31) <= code < 2**31:
        raise ReferenceSourceError('detail', 'invalid_response')
    if code in (-400, -404, 62002, 62004, 62012):
        raise _BilibiliNotFoundError('detail', 'api_rejected', api_code=code)
    if code != 0:
        raise ReferenceSourceError('detail', 'api_rejected', api_code=code)
    data = j.get("data")
    view = data.get("View") if isinstance(data, dict) else None
    if not isinstance(view, dict) or not view:
        raise ReferenceSourceError('detail', 'invalid_response')
    if require_identity:
        sel_cid = _selected_part_cid(view, bvid, aid, page_num)
    tags = [str(t.get("tag_name") or "").strip() for t in (data.get("Tags") or []) if t.get("tag_name")][:10]
    pic = str(view.get("pic") or "").strip()
    if pic.startswith("//"):
        pic = "https:" + pic
    elif pic.startswith("http://"):
        pic = "https://" + pic[len("http://") :]
    stat = view.get("stat") or {}
    pages = view.get("pages") or []
    eff_page = 1
    if not require_identity:
        sel_cid = int(view.get("cid") or (pages[0].get("cid") if pages else 0) or 0)
    sel_dur = int(view.get("duration") or 0)
    sel_part = ""
    if pages and 1 <= page_num <= len(pages):
        eff_page = page_num
        p_obj = pages[page_num - 1]
        if not require_identity:
            sel_cid = int(p_obj.get("cid") or sel_cid)
        if p_obj.get("duration"):
            sel_dur = int(p_obj["duration"])
        if len(pages) > 1 and p_obj.get("part"):
            sel_part = _sanitize_text(str(p_obj["part"]), 60)
    base_bvid = str(view.get("bvid") or bvid)
    base_title = _sanitize_text(str(view.get("title") or ""), 120)
    full_title = f"{base_title}（P{eff_page}: {sel_part}）" if sel_part else base_title
    canonical_url = f"https://www.bilibili.com/video/{base_bvid}/" + (f"?p={eff_page}" if eff_page > 1 else "")
    return {
        "bvid": base_bvid,
        "cid": sel_cid,
        "page_num": eff_page,
        "part_title": sel_part,
        "title": full_title,
        "duration_sec": sel_dur,
        "owner": str((view.get("owner") or {}).get("name") or ""),
        "tname": str(view.get("tname") or ""),
        "desc": _sanitize_text(str(view.get("desc") or ""), 180),
        "tags": tags,
        "pic": pic,
        "pages_count": len(pages),
        "view_count": int(stat.get("view") or 0),
        "like_count": int(stat.get("like") or 0),
        "url": canonical_url,
    }


def _relink_local_catalog(search_terms: list[str]) -> dict[str, Any] | None:
    """Match canonical names to ready blueprints or usable rewrites without source clips."""
    cleaned = [t.strip() for t in search_terms if t and t.strip()]
    if not cleaned:
        return None
    cat = LocalCatalogProvider()
    best_hit: dict[str, Any] | None = None
    best_score = 0.0
    tried: set[str] = set()
    specific_terms = [t for t in cleaned[:5] if len(t) >= 3]
    candidates = [*specific_terms[:4]]
    if specific_terms:
        candidates.append(" ".join(specific_terms[:2]))
    for term in candidates:
        t_norm = term.strip()
        if len(t_norm) < 3 or t_norm in tried:
            continue
        tried.add(t_norm)
        try:
            res = cat.search(query=t_norm, entity_types=["blueprint"], top_k=3)
        except (OSError, ValueError, KeyError, TypeError) as error:
            record('discovery_source_unavailable', 'reference_source', error)
            continue
        results = res.get("results") or []
        if results:
            top = results[0]
            t_low = t_norm.lower()
            t_compact = re.sub(r"[\s_\-]+", "", t_low)
            matched_als = [str(a).lower().strip() for a in (top.get("matched_aliases") or []) if str(a).strip()]
            # Require forward alias match inside the candidate term (not reverse partial match from generic tags)
            forward_alias = any(
                al in t_low or (len(re.sub(r"[\s_\-]+", "", al)) >= 5 and re.sub(r"[\s_\-]+", "", al) in t_compact)
                for al in matched_als
            )
            scenarios = [s for s in top.get("trigger_scenarios") or [] if s and str(s).strip()]
            usable_placeholder = (
                top.get("asset_readiness") == "placeholder"
                and (top.get("template_category") == "借壳改写" or top.get("has_local_media") is True)
                and (scenarios or str(top.get("gameplay") or "").strip())
            )
            if (
                top.get("entity_type") == "blueprint"
                and not top.get("is_index_only")
                and (top.get("asset_readiness") == "ready" or usable_placeholder)
                and forward_alias
                and float(top.get("score") or 0.0) >= 4.2
                and float(top.get("score") or 0.0) > best_score
            ):
                best_score = float(top["score"])
                best_hit = {
                    "blueprint_id": top["id"],
                    "title": top["title"],
                    "template_category": top.get("template_category"),
                    "asset_readiness": top.get("asset_readiness"),
                    "trigger_scenarios": scenarios[:2],
                    "negative_boundaries": top.get("negative_boundaries") or [],
                    "score": top["score"],
                    "matched_via": t_norm,
                }
    return best_hit


def _parse_responses_output(raw_resp: dict[str, Any]) -> dict[str, Any]:
    """Extract queries, cleaned sources, opened pages, and final text from a /v1/responses payload."""
    queries: list[str] = []
    sources: list[dict[str, Any]] = []
    opened: list[str] = []
    answer_parts: list[str] = []
    seen_urls: set[str] = set()

    for item in raw_resp.get("output") or []:
        itype = item.get("type")
        if itype == "web_search_call":
            act = item.get("action") or {}
            atype = act.get("type")
            if atype == "search":
                for q in act.get("queries") or []:
                    qs = str(q or "").strip()
                    if qs and qs not in queries:
                        queries.append(qs)
                for s in act.get("sources") or []:
                    u = str(s.get("url") or "").split("#", 1)[0].strip()
                    if not u or u in seen_urls:
                        continue
                    seen_urls.add(u)
                    sources.append(
                        {
                            "url": u,
                            "title": _sanitize_text(str(s.get("title") or ""), 90),
                            "site_name": str(s.get("site_name") or _hostname_of(u)),
                            "snippet": _sanitize_text(str(s.get("snippet") or ""), 140),
                            "low_quality": _is_low_quality_domain(u),
                        }
                    )
            elif atype == "open_page":
                u = str(act.get("url") or "").split("#", 1)[0].strip()
                if u and u not in opened:
                    opened.append(u)
        elif itype == "message":
            for c in item.get("content") or []:
                if c.get("type") == "output_text" and c.get("text"):
                    answer_parts.append(str(c["text"]))

    answer_text = "\n".join(answer_parts).strip()
    if not answer_text and raw_resp.get("output_text"):
        answer_text = str(raw_resp["output_text"]).strip()

    parsed_json: dict[str, Any] = {}
    if answer_text:
        try:
            obj = _parse_json_lenient(answer_text)
            if isinstance(obj, dict):
                parsed_json = obj
        except (OSError, ValueError, KeyError, TypeError) as error:
            record('discovery_source_unavailable', 'reference_source', error)
            parsed_json = {}

    return {
        "queries": queries,
        "sources": sources,
        "opened_pages": opened,
        "answer_text": answer_text,
        "parsed_json": parsed_json,
        "usage": raw_resp.get("usage") or {},
    }


def _build_stage1_search_payload(
    clean_query: str, raw_query: str, scope: str, context_hint: str,
    task_type: str = "", preferred_sites: list[str] | None = None, page: int = 1,
) -> dict[str, Any]:
    from .image_search import targeted_sites

    if scope == "bilibili":
        site_rule = (
            "1. 你只能检索 B 站站内信息，所有搜索词必须带 site:bilibili.com，最多执行 1 次精准搜索，找到可靠出处后立即停止检索并输出精简 JSON，不要反复扩写或打开多个慢速网页。\n"
            "2. 重点找出该热梗/作品在 B 站的标准名称、常见原曲/BGM 名、核心画面一句话概括、是否存在同名多版本，以及最相关的 1~3 个 BV 视频链接。"
        )
        user_input = f"site:bilibili.com {clean_query}"
    elif scope == "moegirl":
        site_rule = (
            "1. 你只能检索萌娘百科，所有搜索词必须带 site:zh.moegirl.org.cn，最多执行 1 次精准搜索，确认词条后立即停止检索并输出精简 JSON，不要打开多个慢速网页。\n"
            "2. 重点提取该角色/作品的标准中文名、外貌与服饰核心视觉锚点（发色/发型/瞳色/标志服装/配饰）、性格与关键搭档关系、作品出处。"
        )
        user_input = f"site:zh.moegirl.org.cn {clean_query}"
    elif scope == "character":
        site_rule = (
            "1. 重点检索该角色的真实外貌设定与社区主流形象参考（最优先 site:zh.moegirl.org.cn，其次 site:wiki.biligame.com），最多执行 1 次精准搜索，拿到可靠摘要即停止并直接输出 JSON，严禁连续翻页打开多个慢速网页或采信垃圾营销页。\n"
            "2. 务必如实区分：该角色是「有官方统一立绘」还是「社区多版本拟人/二创形象」（如无官方唯一形象，必须明确说明并列出 2~3 种最常见的社区外观方向到 disambiguation_options）。\n"
            "3. 在 appearance_anchors 中列出 3~6 条客观视觉锚点（发色发型、瞳色、代表色/品牌标志、服装配饰、气质/画风），同时尽量附上 1~3 个 B 站相关角色展示/手书视频 BV 号（bvid_hints）以便提取参考封面图供用户确认。"
        )
        user_input = f"{clean_query} 形象 外貌 设定 立绘 B站"
    else:
        site_rule = (
            "1. 最多执行 1 次精准搜索，确认可靠出处后立即停止检索并输出 JSON，不要反复扩写或打开多个慢速网页；优先采信权威百科、B 站与主流中文来源，严禁采信海外 AI 换脸站或垃圾营销页。\n"
            "2. 重点提取标准名称、核心出处、关键视觉或剧情事实、是否存在多版本歧义。"
        )
        user_input = clean_query

    if scope not in ("bilibili", "moegirl"):
        sites = targeted_sites(task_type or ("character_art" if scope == "character" else ""), preferred_sites)
        if sites:
            site_rule += "\n按以下站点优先检索，每次选一个站点约束：" + " ".join(f"site:{h}" for h in sites)
    if scope in ("moegirl", "character"):
        site_rule += "\n提取原图直链到 image_url_hints，优先 storage.moegirl.org.cn 与 patchwiki.biligame.com。"
    if page > 1:
        user_input += f"\n检索第 {page} 页的其他候选。"
    if context_hint:
        user_input += f"\n（创作背景：{context_hint[:120]}）"
    if raw_query and raw_query != clean_query:
        user_input += f"\n（用户原话：{raw_query[:120]}）"

    extra_char_fields = (
        ',"has_official_design":false,"appearance_anchors":["发色/发型","服装/配饰","代表色/标志元素"]'
        ',"image_url_hints":["https://..."]'
        if scope in ("moegirl", "character")
        else (',"image_url_hints":["https://..."]' if scope == "web" else "")
    )
    instructions = (
        "你是视频创作系统的只读外部信息核验子代理。严格遵守以下要求：\n"
        + site_rule
        + "\n3. 不得编造不确定的角色名、外貌、作者或曲名；无法确定请明确写不确定；严禁使用“AI换脸”“绿幕模板”“GIF生成器”等表述。\n"
        + "4. 最终只输出一个精简合法 JSON 对象（不要额外长篇散文），格式：\n"
        + '{"canonical_title":"标准名","aliases":["别名1"],"original_audio":"原曲或BGM(无则空)",'
        + '"summary":"<=90字客观摘要","is_ambiguous":false,'
        + '"disambiguation_options":[{"title":"版本名","distinguishing_feature":"<=40字区别特征"}],'
        + '"visual_or_lore_facts":["<=45字事实1","<=45字事实2"],'
        + '"bvid_hints":["BVxxxxxxxxxx"]'
        + extra_char_fields
        + "}"
    )
    # NOTE: Do NOT pass text.format.json_object together with deepseek_web_search (gateway returns HTTP 400 code 400001).
    # Keep max_output_tokens generous (>=2800) because server-side reasoning tokens share this budget on Tencent /v1/responses.
    return {
        "model": SEARCH_MODEL,
        "instructions": instructions,
        "input": user_input,
        "tools": [{"type": "deepseek_web_search"}],
        "max_output_tokens": 2800,
    }


def _discover_url_reference(
    url: str,
    context_hint: str,
    http_fetcher: HttpFetcher,
    responses_invoker: ResponsesInvoker,
) -> dict[str, Any]:
    safe_url = validate_public_http_url(url)
    platform = detect_url_platform(safe_url)
    _emit_progress("reference_url", f"正在轻量识别链接（{platform}）…", platform=platform)

    # 1. Xiaohongshu: real pure-HTTP crawl (xhslink.com short link + window.__INITIAL_STATE__)
    if platform == "xiaohongshu":
        _emit_progress("reference_crawl", "正在抓取小红书页面元信息、封面与媒体地址…", platform="xiaohongshu")
        xhs_fetcher = None if http_fetcher is _default_http_fetch else http_fetcher
        crawled = crawl_xiaohongshu_url(
            safe_url,
            http_fetcher=xhs_fetcher,
            url_validator=validate_public_http_url,
        )
        if not crawled.get("ok"):
            return {
                "stage": "discover",
                "mode": "url",
                "status": "unsupported_platform",
                "platform": "xiaohongshu",
                "source_url": crawled.get("url") or safe_url,
                "needs_share_link": True,
                "summary": (
                    f"未能免登读取该小红书页面（{crawled.get('error') or '缺少 xsec_token 或触发风控'}）。"
                    "请从小红书 App 点击「分享 → 复制链接」粘贴带 xhslink.com 或 xsec_token 的完整分享链接，或直接上传本地素材。"
                ),
                "preview_images": [],
                "video_candidates": [],
                "requires_user_confirmation": False,
                "next_action_rule": "请友好提示用户从小红书 App 复制完整分享链接（含 xhslink.com/xsec_token）重试，或保存图片/短视频后直接本地上传。",
            }

        note_id = str(crawled.get("note_id") or hashlib.sha1(safe_url.encode("utf-8")).hexdigest()[:10])
        title = _sanitize_text(str(crawled.get("title") or crawled.get("desc") or "小红书参考笔记"), 100)
        desc = _sanitize_text(str(crawled.get("desc") or ""), 180)
        tags = [_sanitize_text(str(t), 30) for t in (crawled.get("tags") or []) if str(t).strip()][:8]
        note_type = str(crawled.get("note_type") or ("video" if crawled.get("video_url") else "image_gallery"))
        img_urls = list(crawled.get("image_urls") or [])
        if crawled.get("cover_url") and crawled["cover_url"] not in img_urls:
            img_urls.insert(0, str(crawled["cover_url"]))

        # Download cover / gallery images (up to 4 for gallery, 2 for video)
        max_imgs = 4 if note_type == "image_gallery" else 2
        preview_images = _download_image_candidates(
            [
                (u, title if i == 0 else f"{title}·图{i + 1}", str(crawled.get("url") or safe_url), "xhs_cover" if i == 0 else "xhs_image", "")
                for i, u in enumerate(img_urls)
            ],
            fetch_fn=http_fetcher,
            max_images=max_imgs,
            referer="https://www.xiaohongshu.com/",
        )
        cover_rec = preview_images[0] if preview_images else None
        ref_id = f"ref_xhs_{re.sub(r'[^0-9A-Za-z_-]+', '_', note_id)[:24]}"
        candidate_record = {
            "ref_id": ref_id,
            "kind": "video_candidate" if note_type == "video" else "image_gallery_post",
            "platform": "xiaohongshu",
            "note_id": note_id,
            "note_type": note_type,
            "title": title,
            "desc": desc,
            "owner": str(crawled.get("owner") or ""),
            "duration_sec": int(crawled.get("duration_sec") or 0),
            "like_count": int(crawled.get("like_count") or 0),
            "collect_count": int(crawled.get("collect_count") or 0),
            "tags": tags,
            "cover_url": str(crawled.get("cover_url") or (img_urls[0] if img_urls else "")),
            "image_urls": img_urls[:9],
            "video_url": str(crawled.get("video_url") or ""),
            "video_urls": list(crawled.get("video_urls") or [])[:4],
            "url": str(crawled.get("url") or safe_url),
            "created_at": _now_iso(),
        }
        _save_research_record(ref_id, candidate_record)
        relink = _relink_local_catalog([title, *tags[:4], desc[:60]])
        can_analyze = bool(candidate_record["video_url"] or candidate_record["image_urls"])
        candidate_card: dict[str, Any] = {
            "ref_id": ref_id,
            "platform": "xiaohongshu",
            "note_id": note_id,
            "note_type": note_type,
            "title": title,
            "duration_sec": candidate_record["duration_sec"],
            "owner": candidate_record["owner"],
            "tags": tags[:6],
            "desc": desc[:120],
            "url": candidate_record["url"],
            "can_analyze_video": can_analyze,
        }
        if candidate_record["cover_url"]:
            candidate_card["cover_url"] = candidate_record["cover_url"]
        if cover_rec:
            candidate_card["cover_ref_token"] = cover_rec["ref_token"]
        kind_label = f"视频（{candidate_record['duration_sec']}s）" if note_type == "video" else f"图文笔记（{len(img_urls)} 图）"
        return {
            "stage": "discover",
            "mode": "url",
            "status": "matched_local_blueprint" if relink else "candidates_need_confirmation",
            "platform": "xiaohongshu",
            "canonical_title": title,
            "summary": f"已抓取小红书{kind_label}《{title}》（作者：{candidate_record['owner'] or '未知'}，已缓存 {len(preview_images)} 张封面/参考图）。"
            + (f"正文摘要：{desc[:80]}" if desc else ""),
            "matched_local_blueprint": relink,
            "preview_images": preview_images,
            "video_candidates": [candidate_card],
            "requires_user_confirmation": True,
            "next_action_rule": (
                "已抓取小红书链接的真实封面/配图与媒体地址。若用户当轮已明确要求直接照此拆解或拍摄，可直接调用 "
                f"reference_analyze(ref_id='{ref_id}', user_confirmed=True)；"
                "若为角色/画风参考图，已缓存为 research_img:<id> 可直接传入 add_ref_image/world_adapt 的 source_refs。"
            ),
        }

    # 2. Bilibili link (video BV/AV, b23.tv short URL, ?p=N multi-part, AND opus/dynamic/article posts)
    if platform == "bilibili":
        bvid = extract_bvid(safe_url)
        aid = extract_aid(safe_url) if not bvid else None
        opus_kind, opus_id = extract_bilibili_opus_or_cv_id(safe_url)
        final_url = safe_url
        if not bvid and not aid and not opus_id:
            try:
                final_url = _resolve_short_redirect_url(
                    safe_url,
                    http_fetcher=None if http_fetcher is _default_http_fetch else http_fetcher,
                )
            except (OSError, ValueError, KeyError, TypeError) as error:
                record('discovery_source_unavailable', 'reference_source', error)
                final_url = safe_url
            bvid = extract_bvid(final_url)
            aid = extract_aid(final_url) if not bvid else None
            opus_kind, opus_id = extract_bilibili_opus_or_cv_id(final_url)

        # 2a. Bilibili Opus / Dynamic / Article (/opus/<id>, t.bilibili.com/<id>, /read/cv<id>)
        if not bvid and not aid and opus_id:
            _emit_progress("reference_crawl", "正在抓取 B 站图文动态/专栏内容与配图…", platform="bilibili_opus")
            opus_fetcher = None if http_fetcher is _default_http_fetch else http_fetcher
            opus = crawl_bilibili_opus(final_url, http_fetcher=opus_fetcher)
            if opus and opus.get("embedded_bvid") and not opus.get("images"):
                bvid = str(opus["embedded_bvid"])
            elif opus:
                title = _sanitize_text(str(opus.get("title") or "B站图文动态"), 100)
                text_body = _sanitize_text(str(opus.get("content_text") or ""), 280)
                raw_imgs = [it.get("url") for it in (opus.get("images") or []) if isinstance(it, dict) and it.get("url")]
                preview_images = _download_image_candidates(
                    [
                        (u, title if i == 0 else f"{title}·图{i + 1}", str(opus.get("url") or final_url), "bilibili_opus_art", "")
                        for i, u in enumerate(raw_imgs)
                    ],
                    fetch_fn=http_fetcher,
                    max_images=4,
                    referer="https://www.bilibili.com/",
                )
                ref_id = f"ref_opus_{re.sub(r'[^0-9A-Za-z_-]+', '_', str(opus.get('dyn_id') or opus_id))[:24]}"
                _save_research_record(
                    ref_id,
                    {
                        "ref_id": ref_id,
                        "kind": "image_gallery_post",
                        "platform": "bilibili_opus",
                        "dyn_id": str(opus.get("dyn_id") or opus_id),
                        "title": title,
                        "owner": str(opus.get("author_name") or ""),
                        "desc": text_body,
                        "image_urls": raw_imgs[:9],
                        "url": str(opus.get("url") or final_url),
                        "created_at": _now_iso(),
                    },
                )
                return {
                    "stage": "discover",
                    "mode": "url",
                    "status": "knowledge_ready",
                    "platform": "bilibili_opus",
                    "source_url": str(opus.get("url") or final_url),
                    "canonical_title": title,
                    "summary": f"已抓取 B 站图文《{title}》（作者：{opus.get('author_name') or '未知'}，共提取 {len(raw_imgs)} 张高清配图，已缓存 {len(preview_images)} 张参考图）。"
                    + (f"内容摘要：{text_body[:120]}" if text_body else ""),
                    "facts": [text_body[:180]] if text_body else [],
                    "preview_images": preview_images,
                    "video_candidates": (
                        [
                            {
                                "ref_id": ref_id,
                                "platform": "bilibili_opus",
                                "note_type": "image_gallery",
                                "title": title,
                                "owner": str(opus.get("author_name") or ""),
                                "url": str(opus.get("url") or final_url),
                                "can_analyze_video": bool(raw_imgs),
                                **({"cover_ref_token": preview_images[0]["ref_token"]} if preview_images else {}),
                            }
                        ]
                        if raw_imgs
                        else []
                    ),
                    "requires_user_confirmation": False,
                    "next_action_rule": (
                        "已抓取 B 站图文内容与高清参考图（ref_token='research_img:<id>'），可直接用于角色/画风图生图定妆，"
                        f"或经用户确认后调用 reference_analyze(ref_id='{ref_id}', user_confirmed=True) 做多图分镜拆解。"
                    ),
                }

        if not bvid and not aid:
            return {
                "stage": "discover",
                "mode": "url",
                "status": "no_reliable_result",
                "platform": "bilibili",
                "source_url": safe_url,
                "summary": "该 B 站链接未包含可识别的视频 BV/AV 号或图文动态 ID。",
                "preview_images": [],
                "video_candidates": [],
                "requires_user_confirmation": False,
                "next_action_rule": "请向用户确认具体视频 BV/图文链接或直接上传参考素材。",
            }

        try:
            page_num = _extract_bilibili_page_num(final_url)
            detail = _fetch_bilibili_view_detail(
                bvid or "", http_fetcher, page_num=page_num, aid=aid or "", require_identity=True,
            )
        except _BilibiliNotFoundError:
            return {
                "stage": "discover",
                "mode": "url",
                "status": "not_found",
                "platform": "bilibili",
                "source_url": safe_url,
                "summary": "未能读取到该 B 站视频，链接可能已失效、稿件已删除或受访问限制。",
                "preview_images": [],
                "video_candidates": [],
                "requires_user_confirmation": False,
                "next_action_rule": "请友好提醒用户核对链接是否有效（若是老 av 号可换 BV 链接），或直接上传本地参考视频片段。",
            }
        except (ReferenceSourceError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            record('discovery_source_unavailable', 'bilibili_detail', exc)
            return {
                "stage": "discover",
                "mode": "url",
                "status": "fetch_error",
                "platform": "bilibili",
                "source_url": safe_url,
                "summary": (exc.public_message if isinstance(exc, ReferenceSourceError) else "暂时无法读取该 B 站视频信息") + "。",
                "preview_images": [],
                "video_candidates": [],
                "requires_user_confirmation": False,
                "next_action_rule": ("请用户核对稿件和分集链接，或直接上传本地参考视频片段。"
                                     if isinstance(exc, _BilibiliIdentityError)
                                     else "请提醒用户网络/接口暂时异常，可稍后重试或直接上传本地参考视频片段。"),
            }

        # Download Bilibili video cover as research_img:<id> in Stage 1
        preview_images: list[dict[str, Any]] = []
        cover_rec: dict[str, Any] | None = None
        if detail.get("pic"):
            preview_images = _download_image_candidates(
                [(str(detail["pic"]), str(detail["title"] or "B站视频封面"), str(detail["url"]), "bilibili_cover", "")],
                fetch_fn=http_fetcher,
                max_images=1,
                referer="https://www.bilibili.com/",
            )
            if preview_images:
                cover_rec = preview_images[0]

        ref_id = f"ref_bv_{detail['bvid']}" + (f"_p{detail['page_num']}" if detail["page_num"] > 1 else "")
        candidate_record = {
            "ref_id": ref_id,
            "kind": "video_candidate",
            "platform": "bilibili",
            "created_at": _now_iso(),
            **detail,
            **({"cover_ref_token": cover_rec["ref_token"]} if cover_rec else {}),
        }
        _save_research_record(ref_id, candidate_record)

        relink = _relink_local_catalog([detail["title"], *detail["tags"][:4], detail["desc"][:60]])
        candidate_card = {
            "ref_id": ref_id,
            "platform": "bilibili",
            "bvid": detail["bvid"],
            "page_num": detail["page_num"],
            "title": detail["title"],
            "duration_sec": detail["duration_sec"],
            "owner": detail["owner"],
            "tags": detail["tags"][:6],
            "desc": detail["desc"][:120],
            "url": detail["url"],
            "can_analyze_video": True,
        }
        if detail.get("pic"):
            candidate_card["cover_url"] = detail["pic"]
        if cover_rec:
            candidate_card["cover_ref_token"] = cover_rec["ref_token"]
        return {
            "stage": "discover",
            "mode": "url",
            "status": "matched_local_blueprint" if relink else "candidates_need_confirmation",
            "platform": "bilibili",
            "canonical_title": detail["title"],
            "summary": f"已读取 B 站视频《{detail['title']}》（{detail['duration_sec']}s，UP主：{detail['owner']}）"
            + ("，已抓取视频封面图。" if cover_rec else "。")
            + (f"简介/配乐线索：{detail['desc'][:80]}" if detail["desc"] else ""),
            "matched_local_blueprint": relink,
            "preview_images": preview_images,
            "video_candidates": [candidate_card],
            "requires_user_confirmation": True,
            "next_action_rule": (
                "已读取用户贴入链接的元信息与视频封面。若用户当轮已明确要求直接照这条链接拆解或拍摄，可直接调用 reference_analyze(ref_id=..., user_confirmed=True)；"
                "若用户只是询问内容或尚未决定是否照此拍摄，则先简述标题、时长并等用户确认后再解析。对外严禁提及内部模板或系统拦截术语。"
            ),
        }

    # 3. Direct media URL (.mp4/.png/.jpg/.mp3) with strict Content-Type & ffprobe validation
    if platform == "direct_media":
        _emit_progress("reference_download", "正在安全拉取并校验直链参考素材…")
        try:
            status, hdrs, raw, final_url = http_fetcher(safe_url, {}, 25, MAX_DIRECT_MEDIA_BYTES)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            return {
                "stage": "discover",
                "mode": "url",
                "status": "invalid_media",
                "platform": "direct_media",
                "source_url": _strip_url_query_for_note(safe_url),
                "summary": f"直链拉取失败（{str(exc)[:100]}），链接可能防盗链、体积超限或拒绝公开访问。",
                "video_candidates": [],
                "requires_user_confirmation": False,
                "next_action_rule": "请友好提醒用户该直链无法直接拉取，建议直接上传本地文件。",
            }
        if status != 200 or not raw:
            return {
                "stage": "discover",
                "mode": "url",
                "status": "invalid_media",
                "platform": "direct_media",
                "source_url": safe_url,
                "summary": f"直链拉取失败（HTTP {status}），链接可能已失效或拒绝公开访问。",
                "video_candidates": [],
                "requires_user_confirmation": False,
                "next_action_rule": "请友好提醒用户该直链无法打开，建议改用有效链接或直接上传本地文件。",
            }
        ctype = (hdrs.get("content-type") or "").split(";", 1)[0].strip().lower()
        head_low = raw[:256].lstrip().lower()
        if (
            ctype.startswith("text/")
            or ctype in ("application/json", "application/xml", "application/xhtml+xml")
            or head_low.startswith((b"<!doctype html", b"<html", b"<?xml"))
        ):
            return {
                "stage": "discover",
                "mode": "url",
                "status": "invalid_media",
                "platform": "direct_media",
                "source_url": final_url,
                "summary": "该链接实际返回的是网页或错误页，并非有效的视频、图片或音频文件。",
                "video_candidates": [],
                "requires_user_confirmation": False,
                "next_action_rule": "请友好告知用户该链接不是有效的媒体直链（可能是失效页或跳转页），建议直接上传本地文件。",
            }
        path_name = Path(urllib.parse.urlparse(final_url).path).name or "url_asset"
        ext = Path(path_name).suffix.lower()
        if not ext and ctype:
            ext = mimetypes.guess_extension(ctype) or ".bin"
            path_name = f"{path_name}{ext}"
        with tempfile.TemporaryDirectory(prefix="url_media_") as td:
            tmp_file = Path(td) / path_name
            tmp_file.write_bytes(raw)
            up = register_upload_file(
                tmp_file,
                filename=path_name,
                note="",
                mime_hint=ctype,
            )
        is_valid_media = True
        if up["kind"] == "video" and (float(up.get("duration_sec") or 0) <= 0.05 or int(up.get("width") or 0) <= 0):
            is_valid_media = False
        elif up["kind"] == "audio" and float(up.get("duration_sec") or 0) <= 0.05:
            is_valid_media = False
        elif up["kind"] == "image":
            sig = raw[:12]
            has_img_magic = (
                sig.startswith(b"\xff\xd8\xff")
                or sig.startswith(b"\x89PNG\r\n\x1a\n")
                or sig.startswith((b"GIF87a", b"GIF89a", b"BM"))
                or (sig.startswith(b"RIFF") and sig[8:12] == b"WEBP")
            )
            if not has_img_magic and int(up.get("width") or 0) <= 0:
                is_valid_media = False
        if not is_valid_media:
            from .uploads import delete_upload

            delete_upload(up["upload_id"])
            return {
                "stage": "discover",
                "mode": "url",
                "status": "invalid_media",
                "platform": "direct_media",
                "source_url": final_url,
                "summary": "下载到的文件内容损坏或无法解码（非有效音视频/图像），已自动丢弃。",
                "video_candidates": [],
                "requires_user_confirmation": False,
                "next_action_rule": "请友好提示用户链接文件无效，建议检查链接或直接本地上传。",
            }
        return {
            "stage": "discover",
            "mode": "url",
            "status": "media_uploaded",
            "platform": "direct_media",
            "source_url": final_url,
            "upload_id": up["upload_id"],
            "upload_ref": f"upload:{up['upload_id']}",
            "kind": up["kind"],
            "filename": up["filename"],
            "duration_sec": up.get("duration_sec", 0.0),
            "width": up.get("width", 0),
            "height": up.get("height", 0),
            "summary": f"已将直链素材保存为 upload:{up['upload_id']}（{up['kind']}，{up['filename']}）。",
            "requires_user_confirmation": up["kind"] == "video",
            "next_action_rule": (
                "若用户确认照该视频拍，可调用 reference_analyze(ref_id='upload:" + up["upload_id"] + "', user_confirmed=True) 解析结构；"
                "若为角色/场景图，可直接绑定到 plan_init.slots 或 custom_refs。"
            ),
        }

    # 4. Douyin URL: real server-side pure-HTTP crawl (cover + video stream + gallery), fallback to search metadata
    if platform == "douyin":
        _emit_progress("reference_crawl", "正在抓取抖音链接元信息、封面与视频地址…", platform="douyin")
        dy_fetcher = None if http_fetcher is _default_http_fetch else http_fetcher
        dy_crawled = crawl_douyin_url(
            safe_url,
            http_fetcher=dy_fetcher,
            url_validator=validate_public_http_url,
        )
        if dy_crawled:
            aweme_id = str(dy_crawled.get("aweme_id") or hashlib.sha1(safe_url.encode("utf-8")).hexdigest()[:10])
            title = _sanitize_text(str(dy_crawled.get("title") or "抖音参考视频"), 110)
            desc = _sanitize_text(str(dy_crawled.get("desc") or title), 180)
            tags = [_sanitize_text(str(t), 30) for t in (dy_crawled.get("tags") or []) if str(t).strip()][:8]
            music_hint = _sanitize_text(str(dy_crawled.get("music_hint") or ""), 80)
            note_type = str(dy_crawled.get("note_type") or "video")
            img_urls = list(dy_crawled.get("image_urls") or [])
            cover_urls = list(dy_crawled.get("cover_urls") or [])
            if dy_crawled.get("cover_url") and dy_crawled["cover_url"] not in cover_urls:
                cover_urls.insert(0, str(dy_crawled["cover_url"]))

            # Download cover (and gallery images for /note/图文)
            cand_imgs: list[tuple[str, str, str, str, str]] = []
            if note_type == "image_gallery" and img_urls:
                for i, u in enumerate(img_urls):
                    cand_imgs.append((u, title if i == 0 else f"{title}·图{i + 1}", str(dy_crawled.get("url") or safe_url), "douyin_cover" if i == 0 else "douyin_image", ""))
            else:
                fb_cov = cover_urls[1] if len(cover_urls) > 1 else ""
                if cover_urls:
                    cand_imgs.append((cover_urls[0], title, str(dy_crawled.get("url") or safe_url), "douyin_cover", fb_cov))

            preview_images = _download_image_candidates(
                cand_imgs,
                fetch_fn=http_fetcher,
                max_images=4 if note_type == "image_gallery" else 1,
                referer="https://www.douyin.com/",
            )
            cover_rec = preview_images[0] if preview_images else None
            ref_id = f"ref_dy_{aweme_id}"
            candidate_record = {
                "ref_id": ref_id,
                "kind": "video_candidate" if note_type == "video" else "image_gallery_post",
                "platform": "douyin",
                "aweme_id": aweme_id,
                "note_type": note_type,
                "title": title,
                "desc": desc,
                "owner": str(dy_crawled.get("owner") or ""),
                "duration_sec": int(dy_crawled.get("duration_sec") or 0),
                "view_count": int(dy_crawled.get("view_count") or 0),
                "like_count": int(dy_crawled.get("like_count") or 0),
                "tags": tags,
                "music_hint": music_hint,
                "cover_url": str(dy_crawled.get("cover_url") or ""),
                "video_url": str(dy_crawled.get("video_url") or ""),
                "video_urls": list(dy_crawled.get("video_urls") or [])[:4],
                "image_urls": img_urls[:9],
                "url": str(dy_crawled.get("url") or safe_url),
                "created_at": _now_iso(),
            }
            _save_research_record(ref_id, candidate_record)
            relink = _relink_local_catalog([title, music_hint, *tags[:4]])
            can_analyze = bool(candidate_record["video_url"] or candidate_record["image_urls"])
            candidate_card = {
                "ref_id": ref_id,
                "platform": "douyin",
                "aweme_id": aweme_id,
                "note_type": note_type,
                "title": title,
                "duration_sec": candidate_record["duration_sec"],
                "owner": candidate_record["owner"],
                "tags": tags[:6],
                "url": candidate_record["url"],
                "can_analyze_video": can_analyze,
            }
            if candidate_record["cover_url"]:
                candidate_card["cover_url"] = candidate_record["cover_url"]
            if cover_rec:
                candidate_card["cover_ref_token"] = cover_rec["ref_token"]
            kind_label = f"视频（{candidate_record['duration_sec']}s）" if note_type == "video" else f"图文（{len(img_urls)} 图）"
            return {
                "stage": "discover",
                "mode": "url",
                "status": "matched_local_blueprint" if relink else "candidates_need_confirmation",
                "platform": "douyin",
                "canonical_title": title,
                "summary": f"已抓取抖音{kind_label}《{title}》（作者：{candidate_record['owner'] or '未知'}）"
                + (f"，配乐：{music_hint}" if music_hint else "")
                + ("，已抓取封面图。" if cover_rec else "。"),
                "original_audio_hint": music_hint,
                "matched_local_blueprint": relink,
                "preview_images": preview_images,
                "video_candidates": [candidate_card],
                "requires_user_confirmation": True,
                "next_action_rule": (
                    "已抓取抖音链接的真实封面、元信息与媒体流地址。若用户当轮已明确要求直接照此拆解或拍摄，可直接调用 "
                    f"reference_analyze(ref_id='{ref_id}', user_confirmed=True)；"
                    "若用户只是询问内容或尚未决定，先简述标题、时长与封面并等用户确认后再解析。"
                ),
            }

        # Fallback: lightweight metadata via isolated deepseek_web_search
        _emit_progress("reference_search", "抖音直连抓取未命中，正在回退检索链接元信息…")
        body = {
            "model": SEARCH_MODEL,
            "instructions": (
                "请仅打开并读取用户提供的抖音视频链接标题、标签和简介，不要编造未看到的画面动作或脑补角色名。"
                '只输出精简 JSON：{"title":"...","tags":["..."],"music_hint":"...","summary":"<=80字客观信息"}'
            ),
            "input": f"读取该抖音链接的标题与标签信息：{safe_url}" + (f"\n背景：{context_hint[:80]}" if context_hint else ""),
            "tools": [{"type": "deepseek_web_search"}],
            "max_output_tokens": 1500,
        }
        raw_resp = responses_invoker(body)
        parsed = _parse_responses_output(raw_resp)
        pj = parsed["parsed_json"]
        title = _sanitize_text(str(pj.get("title") or ""), 100)
        tags = [_sanitize_text(str(t), 30) for t in (pj.get("tags") or []) if str(t).strip()][:6]
        music_hint = _sanitize_text(str(pj.get("music_hint") or ""), 60)
        summary = _sanitize_text(str(pj.get("summary") or parsed["answer_text"]), 160)
        relink = _relink_local_catalog([title, music_hint, *tags])
        ref_id = f"ref_url_{hashlib.sha1(safe_url.encode('utf-8')).hexdigest()[:10]}"
        _save_research_record(
            ref_id,
            {
                "ref_id": ref_id,
                "kind": "video_candidate",
                "platform": "douyin",
                "title": title or "抖音参考视频",
                "tags": tags,
                "music_hint": music_hint,
                "summary": summary,
                "url": safe_url,
                "created_at": _now_iso(),
            },
        )
        return {
            "stage": "discover",
            "mode": "url",
            "status": "matched_local_blueprint" if relink else "metadata_only",
            "platform": "douyin",
            "canonical_title": title or "抖音视频",
            "summary": summary or "已识别抖音页面基础信息，但当前未能直连读取视频流与画面帧。",
            "original_audio_hint": music_hint,
            "matched_local_blueprint": relink,
            "preview_images": [],
            "video_candidates": [
                {
                    "ref_id": ref_id,
                    "platform": "douyin",
                    "title": title or "抖音参考视频",
                    "tags": tags,
                    "url": safe_url,
                    "can_analyze_video": False,
                    "note": "直连抓取未成功，当前仅可读页面标题与标签",
                }
            ],
            "requires_user_confirmation": True,
            "next_action_rule": (
                "当前仅读取到抖音页面元信息。若已匹配到现成参考方案请先向用户确认是否直接沿用；"
                "否则请向用户核实标题/主题，如需 1:1 原片换角请引导用户保存 8~15 秒本地视频片段后上传。"
            ),
        }

    # 5. Wiki / general webpage URL (text summary + clean og:image/content reference images)
    #    Use a generous fetch cap (12MB) so extensionless image URLs (e.g. WeChat mmbiz_jpg > 1MB) succeed cleanly!
    _emit_progress("reference_webpage", "正在读取参考网页摘要与配图…")
    extracted_text = ""
    _LOGIN_WALL_CUES = ("请先登录", "请登录", "登录查看", "安全验证", "人机验证", "访问受限", "403 forbidden", "enable javascript", "captcha")
    try:
        st, hdrs, raw, final_url = http_fetcher(safe_url, {}, 12, 12 * 1024 * 1024)
        ctype = (hdrs.get("content-type") or "").split(";", 1)[0].strip().lower()
        # Handle direct media URLs whose path had no file extension
        if st == 200 and (ctype.startswith("image/") or ctype.startswith("video/") or ctype.startswith("audio/")):
            ext = mimetypes.guess_extension(ctype) or ".bin"
            if ext == ".jpe":
                ext = ".jpg"
            with tempfile.TemporaryDirectory(prefix="url_media_") as td:
                tmp_file = Path(td) / f"url_asset{ext}"
                tmp_file.write_bytes(raw)
                up = register_upload_file(tmp_file, filename=tmp_file.name, note="", mime_hint=ctype)
            is_valid_extless = True
            if up["kind"] == "video" and (float(up.get("duration_sec") or 0) <= 0.05 or int(up.get("width") or 0) <= 0):
                is_valid_extless = False
            elif up["kind"] == "audio" and float(up.get("duration_sec") or 0) <= 0.05:
                is_valid_extless = False
            elif up["kind"] == "image":
                sig = raw[:12]
                has_img_magic = (
                    sig.startswith(b"\xff\xd8\xff")
                    or sig.startswith(b"\x89PNG\r\n\x1a\n")
                    or sig.startswith((b"GIF87a", b"GIF89a", b"BM"))
                    or (sig.startswith(b"RIFF") and sig[8:12] == b"WEBP")
                )
                if not has_img_magic and int(up.get("width") or 0) <= 0:
                    is_valid_extless = False
            if not is_valid_extless:
                from .uploads import delete_upload

                delete_upload(up["upload_id"])
                return {
                    "stage": "discover",
                    "mode": "url",
                    "status": "invalid_media",
                    "platform": "direct_media",
                    "source_url": _strip_url_query_for_note(final_url),
                    "summary": "下载到的文件内容损坏或无法解码（非有效音视频/图像），已自动丢弃。",
                    "video_candidates": [],
                    "requires_user_confirmation": False,
                    "next_action_rule": "请友好提示用户链接文件无效，建议检查链接或直接本地上传。",
                }
            return {
                "stage": "discover",
                "mode": "url",
                "status": "media_uploaded",
                "platform": "direct_media",
                "source_url": _strip_url_query_for_note(final_url),
                "upload_id": up["upload_id"],
                "upload_ref": f"upload:{up['upload_id']}",
                "kind": up["kind"],
                "summary": f"已将链接媒体保存为 upload:{up['upload_id']}（{up['kind']}）。",
                "requires_user_confirmation": up["kind"] == "video",
                "next_action_rule": "素材已就绪，可按需确认解析或直接绑定方案。",
            }
        if st == 200 and raw:
            html = raw[: 2 * 1024 * 1024].decode("utf-8", errors="ignore")
            title_m = re.search(r"<title[^>]*>([\s\S]*?)</title>", html, re.IGNORECASE)
            page_title = _sanitize_text(title_m.group(1), 90) if title_m else _hostname_of(final_url)
            body_txt = re.sub(r"<(script|style|noscript|nav|header|footer)[^>]*>[\s\S]*?</\1>", " ", html, flags=re.IGNORECASE)
            body_txt = re.sub(r"<[^>]+>", " ", body_txt)
            extracted_text = _sanitize_text(body_txt, 360)
            low_ext = extracted_text.lower()
            is_login_wall = any(cue in low_ext for cue in _LOGIN_WALL_CUES)
            if len(extracted_text) >= 60 and not is_login_wall:
                media_found = extract_webpage_media(html, final_url, max_images=6)
                preview_images = _download_image_candidates(
                    [
                        (
                            str(im["url"]),
                            str(im.get("title") or page_title or "网页参考图"),
                            final_url,
                            "wiki_image" if platform == "wiki_article" else "web_image",
                            "",
                        )
                        for im in (media_found.get("images") or [])
                    ],
                    fetch_fn=http_fetcher,
                    max_images=3,
                    referer=final_url,
                    enforce_min_dim=(http_fetcher is _default_http_fetch),
                )
                return {
                    "stage": "discover",
                    "mode": "url",
                    "status": "knowledge_ready",
                    "platform": platform,
                    "source_url": final_url,
                    "canonical_title": page_title,
                    "summary": extracted_text[:240],
                    "facts": [extracted_text[:180]],
                    "preview_images": preview_images,
                    "video_candidates": [],
                    "requires_user_confirmation": False,
                    "next_action_rule": (
                        "已提取网页参考设定"
                        + (f"与 {len(preview_images)} 张参考图（research_img:<id> 可直接用于图生图）" if preview_images else "")
                        + "，可直接结合用户意图自然语言讨论或用于创作设定。"
                    ),
                }
    except (OSError, ValueError, KeyError, TypeError) as error:
        record('discovery_source_unavailable', 'reference_source', error)
        extracted_text = ""

    # Fallback: isolated deepseek_web_search single-page read
    body = {
        "model": SEARCH_MODEL,
        "instructions": '请打开该链接提取客观事实摘要，只输出精简 JSON：{"title":"...","summary":"<=100字","facts":["<=45字1","<=45字2"]}',
        "input": f"提取该网页核心内容：{safe_url}",
        "tools": [{"type": "deepseek_web_search"}],
        "max_output_tokens": 1500,
    }
    raw_resp = responses_invoker(body)
    parsed = _parse_responses_output(raw_resp)
    pj = parsed["parsed_json"]
    return {
        "stage": "discover",
        "mode": "url",
        "status": "knowledge_ready",
        "platform": platform,
        "source_url": safe_url,
        "canonical_title": _sanitize_text(str(pj.get("title") or _hostname_of(safe_url)), 90),
        "summary": _sanitize_text(str(pj.get("summary") or parsed["answer_text"]), 200),
        "facts": [_sanitize_text(str(x), 70) for x in (pj.get("facts") or []) if str(x).strip()][:4],
        "preview_images": [],
        "video_candidates": [],
        "requires_user_confirmation": False,
        "next_action_rule": "已提取网页参考设定，可直接用于对话沟通或自由创作。",
    }


_RELEVANCE_STOP_TOKENS = {
    "视频", "原片", "二创", "换角", "换人", "热门", "流行", "最近", "什么", "那个",
    "一下", "一个", "一条", "动画", "短片", "名场面", "经典", "同款", "怎么", "如何",
    "音乐", "歌曲", "舞蹈", "镜头", "风格", "故事", "剧情", "角色", "人物", "主角",
}

_MISS_SUMMARY_CUES = ("未发现", "未找到", "未能找到", "没有找到", "查无", "无高度吻合", "暂无明确")


def _collapse_acronym_punct(text: str) -> str:
    """Fold punctuated acronyms like 'A.P.T.' -> 'apt' and 'K/DA' -> 'kda' while keeping spaces."""
    s = str(text or "").lower()
    # Collapse dots/slashes between single/short alphanumeric letters (e.g. a.p.t. -> apt, k/da -> kda)
    s = re.sub(r"(?<=[a-z0-9])[./](?=[a-z0-9])", "", s)
    s = re.sub(r"(?<=[a-z0-9])\.(?=\s|$|[^\w])", "", s)
    return s


def _is_relevant_followup(title: str, clean_query: str, canonical_title: str) -> bool:
    """Require a subject match, not just overlapping bigrams from a shared noun suffix."""
    candidate = _collapse_acronym_punct(title)
    words = set(re.findall(r"[a-z0-9]+", candidate))
    for source in (clean_query, canonical_title):
        for term in re.findall(r"[\u4e00-\u9fff]{2,}|[a-z0-9]{2,}", _collapse_acronym_punct(source)):
            if term in _RELEVANCE_STOP_TOKENS or term in {"ai", "mv", "pv", "dj", "up", "bv"}:
                continue
            if term.isascii():
                if term in words and not term.isdigit():
                    return True
            elif term in candidate:
                return True
            elif len(term) >= 4:
                # Preserve the leading modifier or a longer embedded title in a natural-language query.
                if term[:2] in candidate or any(term[i:i + 4] in candidate for i in range(len(term) - 3)):
                    return True
    return False


def _candidate_relevance_score(
    clean_query: str,
    canonical_title: str,
    aliases: list[str],
    detail: dict[str, Any],
    hinted_bvs: set[str],
) -> float:
    """Compute lexical relevance of a Bilibili video against the query & resolved canonical title."""
    title_low = str(detail.get("title") or "").lower()
    tags_low = " ".join(str(t) for t in (detail.get("tags") or [])).lower()
    desc_low = str(detail.get("desc") or "").lower()
    title_norm = _collapse_acronym_punct(title_low)
    tags_norm = _collapse_acronym_punct(tags_low)
    hay = f"{title_low} {tags_low} {desc_low} {title_norm} {tags_norm}"
    hay_tokens = _tokenize(hay)

    clean_q_norm = _collapse_acronym_punct(clean_query)
    canon_norm = _collapse_acronym_punct(canonical_title)
    aliases_norm = [_collapse_acronym_punct(a) for a in aliases]

    # Extract specific domain tokens from query + canonical title + aliases (including collapsed acronyms!)
    q_specific = {t for t in (_tokenize(clean_query) | _tokenize(clean_q_norm)) if t not in _RELEVANCE_STOP_TOKENS and len(t) >= 2}
    c_specific = {
        t
        for s in (canonical_title, canon_norm, *aliases, *aliases_norm)
        for t in _tokenize(s)
        if t not in _RELEVANCE_STOP_TOKENS and len(t) >= 2
    }
    score = 0.0

    # Exact substring / word-boundary match on meaningful query phrases or ASCII terms (e.g. "神之八秒", "bad bunny", "kda", "apt")
    seen_phrases: set[str] = set()
    for phrase in (clean_query, clean_q_norm, canonical_title, canon_norm, *aliases, *aliases_norm):
        p = str(phrase or "").strip().lower()
        if len(p) < 2 or p in _RELEVANCE_STOP_TOKENS or p in seen_phrases:
            continue
        seen_phrases.add(p)
        is_ascii = bool(re.fullmatch(r"[a-z0-9\s_\-]+", p))
        if is_ascii:
            pat = re.compile(rf"(?<![a-z0-9]){re.escape(p)}(?![a-z0-9])")
            if pat.search(title_low) or pat.search(title_norm):
                score += 4.0
            elif pat.search(tags_low) or pat.search(tags_norm):
                score += 3.0
        else:
            if p in title_low:
                score += 4.0
            elif p in tags_low:
                score += 3.0

    # ASCII word-boundary matching (collapsed so "K/DA" -> "kda", never matching 'da' inside 'dance'/'today'!)
    for asc in set(re.findall(r"[a-z0-9]{2,}", f"{clean_q_norm} {canon_norm}")):
        if asc in ("mv", "ai", "dj", "pv", "up", "bv") or asc.isdigit():
            continue
        pat = re.compile(rf"(?<![a-z0-9]){re.escape(asc)}(?![a-z0-9])")
        if pat.search(title_norm):
            score += 2.5
        elif pat.search(tags_norm):
            score += 1.5

    q_overlap = q_specific & hay_tokens
    c_overlap = c_specific & hay_tokens
    if q_specific:
        score += (len(q_overlap) / max(1, len(q_specific))) * 4.0
        score += min(2.5, len(q_overlap) * 0.7)
    if c_specific:
        score += (len(c_overlap) / max(1, len(c_specific))) * 2.5

    # Small boost for model-hinted BV ONLY when there is already real lexical overlap
    if score > 0 and str(detail.get("bvid") or "") in hinted_bvs:
        score += 0.8
    return round(score, 3)


_VISUAL_QUERY_STRIP_RE = re.compile(
    r"(?:site:\S+|外貌形象设定|外貌设定|形象设定|人物设定|角色设定|角色形象|人物形象|萌娘百科|维基百科|百度百科|百科词条|外貌|形象|设定|立绘|二创|拟人化?|原视频|热梗|原片|视频封面|封面图?|参考图|是什么意思|是什么|怎么拍|教程)",
    re.IGNORECASE,
)

def _extract_visual_search_keyword(
    clean_query: str,
    canonical_title: str = "",
    *,
    is_character: bool = False,
) -> str:
    """Derive a concise keyword for Bilibili/Image search without losing disambiguating qualifiers."""
    ct_raw = str(canonical_title or "").strip()
    paren_parts = [m.strip() for m in re.findall(r"[（(]([^（）()]{1,28})[）)]", ct_raw) if m.strip()] if ct_raw else []
    ct_base = re.sub(r"[（(][^（）()]{1,28}[）)]", "", ct_raw).strip() if ct_raw else ""

    q = str(clean_query or "").strip()
    q = _BV_RE.sub(" ", q)
    q = _VISUAL_QUERY_STRIP_RE.sub(" ", q)
    q = re.sub(r"\s+", " ", q).strip()

    if ct_base and len(ct_base) <= 28:
        base_low = ct_base.lower()
        q_tokens = [tok for tok in re.split(r"[\s/、,，]+", q) if tok]
        extra_q = [tok for tok in q_tokens if tok.lower() not in base_low and base_low not in tok.lower()]
        if paren_parts:
            paren_text = " ".join(paren_parts)
            p_tokens = _tokenize(paren_text)
            q_tok_set = _tokenize(q)
            if is_character or (p_tokens and q_tok_set and (p_tokens & q_tok_set)) or extra_q:
                combined = f"{ct_base} {paren_text}".strip()
                if len(combined) <= 36:
                    return combined
        if is_character:
            return ct_base
        if extra_q:
            combined = f"{ct_base} {' '.join(extra_q)}".strip()
            if len(combined) <= 36:
                return combined
            return f"{ct_base} {extra_q[0]}".strip()[:36]
        return ct_base
    return q or clean_query


def _run_stage1_search_once(
    clean_query: str,
    raw_query: str,
    eff_scope: str,
    context_hint: str,
    max_cand: int,
    resp_fn: ResponsesInvoker,
    fetch_fn: HttpFetcher,
    task_type: str = "",
    preferred_sites: list[str] | None = None,
    page: int = 1,
    precomputed_native_bili: list[dict[str, Any]] | None = None,
    precomputed_raw_resp: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = _build_stage1_search_payload(clean_query, raw_query, eff_scope, context_hint, task_type, preferred_sites, page)

    # Extract explicit BV IDs mentioned directly in caller query (e.g. "BV1L54y1X7Rn 视频封面")
    explicit_query_bvs: set[str] = set(_BV_RE.findall(raw_query or ""))

    # Run deepseek_web_search and server-side Bilibili WBI video search concurrently when applicable
    native_bili_fetcher = None if fetch_fn is _default_http_fetch else fetch_fn
    initial_bili_kw = _extract_visual_search_keyword(clean_query)
    should_native_bili = eff_scope in ("bilibili", "web") and bool(initial_bili_kw)

    native_bili_hits: list[dict[str, Any]] = list(precomputed_native_bili) if precomputed_native_bili is not None else []
    if precomputed_raw_resp is not None:
        raw_resp = precomputed_raw_resp
        if should_native_bili and precomputed_native_bili is None:
            check_wave()
            try:
                native_bili_hits = search_bilibili_videos(
                    initial_bili_kw, limit=max_cand + 3, page=page, http_fetcher=native_bili_fetcher,
                ) or []
            except (OSError, ValueError, KeyError, TypeError) as error:
                record('discovery_source_unavailable', 'reference_source', error)
                native_bili_hits = []
    elif should_native_bili and precomputed_native_bili is None:
        with SearchPool(max_workers=2) as pool:
            fut_resp = pool.submit(resp_fn, payload)
            fut_bili = pool.submit(
                search_bilibili_videos,
                initial_bili_kw,
                limit=max_cand + 3,
                page=page,
                http_fetcher=native_bili_fetcher,
            )
            raw_resp = fut_resp.result()
            try:
                native_bili_hits = fut_bili.result() or []
            except (OSError, ValueError, KeyError, TypeError) as error:
                record('discovery_source_unavailable', 'reference_source', error)
                native_bili_hits = []
    else:
        raw_resp = resp_fn(payload)

    parsed = _parse_responses_output(raw_resp)
    pj = parsed["parsed_json"]

    canonical_title = _sanitize_text(str(pj.get("canonical_title") or ""), 80)
    aliases = [_sanitize_text(str(a), 40) for a in (pj.get("aliases") or []) if str(a).strip()][:5]
    original_audio = _sanitize_text(str(pj.get("original_audio") or ""), 60)
    summary = _sanitize_text(str(pj.get("summary") or parsed["answer_text"]), 180)
    facts = [_sanitize_text(str(f), 70) for f in (pj.get("visual_or_lore_facts") or []) if str(f).strip()][:4]
    disambig = [
        {
            "title": _sanitize_text(str(opt.get("title") or ""), 50),
            "distinguishing_feature": _sanitize_text(str(opt.get("distinguishing_feature") or ""), 70),
        }
        for opt in (pj.get("disambiguation_options") or [])
        if isinstance(opt, dict) and opt.get("title")
    ][:3]

    # Only re-query for a distinct resolved title missing from the initial video results.
    def title_key(value: str) -> str:
        return re.sub(r"[^\w]+", "", str(value or "")).casefold()

    canonical_key = title_key(canonical_title)
    if (should_native_bili and eff_scope != "character" and not explicit_query_bvs
            and len(canonical_key) >= 3 and canonical_key != title_key(initial_bili_kw)
            and not any(title_key(hit.get("title")) == canonical_key for hit in native_bili_hits)):
        check_wave()
        try:
            resolved_hits = search_bilibili_videos(
                canonical_title, limit=max_cand + 3, page=page, http_fetcher=native_bili_fetcher,
            )
            native_bili_hits = (resolved_hits or []) + native_bili_hits
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            record('discovery_source_unavailable', 'resolved_title_search', error)

    # Collect unique BV IDs: explicit query BVs -> native Bilibili WBI search top hits -> model hints -> verified sources -> answer text
    hinted_bvs: set[str] = set(explicit_query_bvs)
    bvid_order: list[str] = []
    seen_bv: set[str] = set()
    native_by_bv: dict[str, dict[str, Any]] = {}
    for item in native_bili_hits:
        bv = str(item.get("bvid") or "").strip()
        if bv:
            native_by_bv[bv] = item

    for bv in explicit_query_bvs:
        if bv not in seen_bv:
            seen_bv.add(bv)
            bvid_order.append(bv)
    for hint in pj.get("bvid_hints") or []:
        bv = extract_bvid(str(hint))
        if bv:
            hinted_bvs.add(bv)
            if bv not in seen_bv:
                seen_bv.add(bv)
                bvid_order.append(bv)
    for item in native_bili_hits[: max_cand + 2]:
        bv = str(item.get("bvid") or "").strip()
        if bv and bv not in seen_bv:
            seen_bv.add(bv)
            bvid_order.append(bv)
    for src in parsed["sources"]:
        bv = extract_bvid(src.get("url") or "")
        if bv and bv not in seen_bv:
            seen_bv.add(bv)
            bvid_order.append(bv)
    for bv in _BV_RE.findall(parsed["answer_text"]):
        if bv not in seen_bv:
            seen_bv.add(bv)
            bvid_order.append(bv)
    for item in native_bili_hits:
        bv = str(item.get("bvid") or "").strip()
        if bv and bv not in seen_bv:
            seen_bv.add(bv)
            bvid_order.append(bv)

    # Enrich & relevance-filter Bilibili candidates (reuse complete native WBI metadata without redundant HTTP!)
    title_matches: dict[str, int] = {}
    bili_details: list[dict[str, Any]] = []
    if bvid_order:
        cap = max_cand + 6
        target_bvs = bvid_order[:cap]

        def _has_complete_native_meta(bv_id: str) -> bool:
            nd = native_by_bv.get(bv_id)
            return bool(
                nd
                and nd.get("title")
                and nd.get("pic")
                and int(nd.get("duration_sec") or 0) > 0
                and bv_id not in explicit_query_bvs
            )

        need_detail_bvs = [bv for bv in target_bvs if not _has_complete_native_meta(bv)]
        if optional_detail_blocked():
            need_detail_bvs = []
        if need_detail_bvs:
            _emit_progress("reference_enrich", f"正在核对 {len(need_detail_bvs)} 个 B 站候选视频元信息…")

        def _safe_bili(bv_id: str) -> dict[str, Any] | None:
            if optional_detail_blocked():
                return dict(native_by_bv[bv_id]) if bv_id in native_by_bv else None
            try:
                return _fetch_bilibili_view_detail(bv_id, fetch_fn, timeout=5)
            except (ReferenceSourceError, OSError, ValueError, KeyError, TypeError) as error:
                record('discovery_source_unavailable', 'reference_source', error)
                # Fall back to native WBI search metadata if view/detail throttled
                return dict(native_by_bv[bv_id]) if bv_id in native_by_bv else None

        enriched_bvs: set[str] = set()
        if need_detail_bvs:
            with SearchPool(max_workers=min(6, len(need_detail_bvs))) as ex:
                for det in ex.map(_safe_bili, need_detail_bvs):
                    if not det or not det.get("title"):
                        continue
                    enriched_bvs.add(str(det.get("bvid") or ""))
                    rel = _candidate_relevance_score(clean_query, canonical_title, aliases, det, hinted_bvs)
                    if str(det.get("bvid") or "") in explicit_query_bvs:
                        rel = round(rel + 6.0, 3)
                    det["_relevance_score"] = rel
                    # Drop clearly unrelated sidebar/noise videos (e.g. wrong artist or random drama)
                    if rel >= 1.5:
                        bili_details.append(det)
        # Score native Bilibili WBI hits directly without extra view/detail HTTP calls (Stage 2 refreshes cid on demand).
        for bv_id, ndet in native_by_bv.items():
            if bv_id in enriched_bvs or not ndet.get("title"):
                continue
            cand = dict(ndet)
            rel = _candidate_relevance_score(clean_query, canonical_title, aliases, cand, hinted_bvs)
            cand["_relevance_score"] = rel
            if rel >= 1.5:
                bili_details.append(cand)

        # An explicit BV or exact title outranks a shorter remix, even for long originals.
        exact_titles = {key for key in (title_key(clean_query), title_key(initial_bili_kw), canonical_key)
                        if len(key) >= 3}

        def _rank_key(d: dict[str, Any]) -> tuple[bool, int, float, int, bool]:
            title = title_key(d.get("title"))
            exact = 2 if title in exact_titles else int(any(key in title for key in exact_titles))
            return (d.get("bvid") in explicit_query_bvs, exact, float(d.get("_relevance_score") or 0),
                    int(d.get("view_count") or 0), 4 <= int(d.get("duration_sec") or 0) <= 180)

        bili_details.sort(key=_rank_key, reverse=True)
        bili_details = bili_details[:max_cand]
        title_matches = {d["bvid"]: _rank_key(d)[1] for d in bili_details}

    appearance_anchors = [
        _sanitize_text(str(a), 60)
        for a in (pj.get("appearance_anchors") or [])
        if str(a).strip()
    ][:6]
    has_official_design = pj.get("has_official_design") if isinstance(pj.get("has_official_design"), bool) else None
    image_url_hints = [
        str(u).strip()
        for u in (pj.get("image_url_hints") or [])
        if isinstance(u, str) and str(u).strip().startswith(("http://", "https://"))
    ][:4]
    return {
        "parsed": parsed,
        "pj": pj,
        "canonical_title": canonical_title,
        "aliases": aliases,
        "original_audio": original_audio,
        "summary": summary,
        "facts": facts,
        "appearance_anchors": appearance_anchors,
        "has_official_design": has_official_design,
        "image_url_hints": image_url_hints,
        "disambig": disambig,
        "has_bvid_hints": bool(hinted_bvs - set(explicit_query_bvs)),
        "title_matches": title_matches,
        "bili_details": bili_details,
    }


def _load_research_images_index() -> dict[str, dict[str, Any]]:
    from shared.errors import Failure, OperationError
    if not RESEARCH_IMAGES_INDEX.exists():
        return {}
    with RESEARCH_IMAGES_INDEX.open('rb') as stream:
        raw = stream.read(IMAGE_INDEX_MAX_BYTES + 1)
    try:
        if len(raw) > IMAGE_INDEX_MAX_BYTES:
            raise ValueError('oversized index')
        data = json.loads(raw)
        if not isinstance(data, dict) or len(data) > IMAGE_INDEX_MAX_RECORDS:
            raise ValueError('invalid index')
        return data
    except (ValueError, UnicodeError):
        raise OperationError(Failure('reference_index_invalid', '历史参考图片索引无法安全读取',
                                     'reference_research', '原索引已保留，请使用排查编号检查')) from None


@contextmanager
def _research_images_index_lock() -> Iterator[None]:
    _ensure_research_dirs()
    lock_file = RESEARCH_IMAGES_INDEX.with_suffix(".lock")
    fh = lock_file.open("a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def _register_research_image(image_id: str, record: dict[str, Any]) -> None:
    with _research_images_index_lock():
        idx = _load_research_images_index()
        idx[image_id] = {**record, "image_id": image_id, "ref_token": f"research_img:{image_id}"}
        tmp = RESEARCH_IMAGES_INDEX.with_name(f".images_index.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
        encoded = json.dumps(idx, ensure_ascii=False, indent=2).encode()
        if len(idx) > IMAGE_INDEX_MAX_RECORDS or len(encoded) > IMAGE_INDEX_MAX_BYTES:
            from shared.errors import Failure, OperationError
            raise OperationError(Failure('reference_index_full', '本对话参考图片数量已达到上限',
                                         'reference_research', '已有参考仍保留，请使用已有候选或新建对话'))
        tmp.write_bytes(encoded)
        os.replace(tmp, RESEARCH_IMAGES_INDEX)


def resolve_research_image(ref_token_or_id: str, *, require_local: bool = True) -> dict[str, Any] | None:
    """Resolve ``research_img:<id>`` (or bare ``<id>``) to a cached local image record."""
    img_id = str(ref_token_or_id or "").strip()
    if img_id.startswith("research_img:"):
        img_id = img_id.removeprefix("research_img:").strip()
    if not img_id or not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", img_id):
        return None
    idx = _load_research_images_index()
    rec = idx.get(img_id)
    if isinstance(rec, dict):
        lp = str(rec.get("local_path") or "")
        if lp and (not require_local or Path(lp).exists()):
            if not Path(lp).resolve().is_relative_to(RESEARCH_CACHE_DIR.resolve()):
                raise ValueError('参考图片路径不属于当前对话')
            return dict(rec)
    for ext in (".png", ".jpg", ".jpeg", ".webp"):
        cand = RESEARCH_CACHE_DIR / f"char_preview_{img_id}{ext}"
        if cand.exists():
            return {
                "image_id": img_id,
                "ref_token": f"research_img:{img_id}",
                "title": f"外部参考图({img_id})",
                "local_path": str(cand.resolve()),
            }
    return None


def _detect_image_ext(raw: bytes) -> str | None:
    ext = _crawler_detect_image_ext(raw)
    return ext if ext in (".png", ".jpg", ".webp") else None


def _default_image_referer(url: str, explicit_referer: str = "") -> dict[str, str]:
    if explicit_referer:
        return {"Referer": explicit_referer}
    host = _hostname_of(url)
    if host.endswith((".hdslb.com", ".bilivideo.com", ".bilivideo.cn")):
        return {"Referer": "https://www.bilibili.com/"}
    if host.endswith((".douyinpic.com", ".douyinvod.com", ".byteimg.com", ".bytedance.com")):
        return {"Referer": "https://www.douyin.com/"}
    if host.endswith((".xhscdn.com", ".xiaohongshu.com")):
        return {"Referer": "https://www.xiaohongshu.com/"}
    if host.endswith(".zhimg.com"):
        return {"Referer": "https://www.zhihu.com/"}
    return {}


def download_public_reference_image(
    img_url: str,
    *,
    http_fetcher: HttpFetcher | None = None,
    title: str = "外部参考图",
    character_name: str = "",
    source_url: str = "",
    source_kind: str = "web_image",
    min_bytes: int = 128,
    referer: str = "",
    fallback_url: str = "",
    enforce_min_dim: bool = False,
    timeout: int = 6,
    visual_domain: str = "",
    style_hint: str = "",
    task_type: str = "",
    accept_url: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Safely validate & download a public HTTP(S) reference image into RESEARCH_CACHE_DIR as ``research_img:<id>``."""
    _ensure_research_dirs()
    fetch_fn = http_fetcher or _default_http_fetch
    urls_to_try = [normalize_http_url(img_url)]
    if fallback_url:
        fb_norm = normalize_http_url(fallback_url)
        if fb_norm and fb_norm not in urls_to_try:
            urls_to_try.append(fb_norm)

    vdom_clean = str(visual_domain or "").strip()
    sh_clean = str(style_hint or "").strip()
    tt_clean = str(task_type or "").strip()

    # Fast local disk-cache hit on live downloads (skip when a mock http_fetcher is injected).
    if http_fetcher is None or http_fetcher is _default_http_fetch:
        idx_cache = _load_research_images_index()
        for candidate_url in urls_to_try:
            if not candidate_url or not candidate_url.startswith(("http://", "https://")):
                continue
            if accept_url and not accept_url(candidate_url):
                continue
            cand_id = hashlib.sha1(candidate_url.encode("utf-8")).hexdigest()[:12]
            cached = idx_cache.get(cand_id)
            if not isinstance(cached, dict):
                continue
            lp = Path(str(cached.get("local_path") or ""))
            try:
                if (not lp.is_file() or lp.is_symlink() or not lp.resolve().is_relative_to(RESEARCH_CACHE_DIR.resolve())
                        or not min_bytes <= lp.stat().st_size <= MAX_IMAGE_BYTES):
                    continue
            except OSError:
                continue
            cw, ch = int(cached.get("width") or 0), int(cached.get("height") or 0)
            validate_image_dimensions(cw, ch)
            if enforce_min_dim and cw > 0 and ch > 0:
                if min(cw, ch) < 160 or max(cw / ch, ch / cw) > 2.6:
                    continue
            hit = dict(cached)
            meta_updated = False
            if title and title != "外部参考图":
                hit["title"] = str(title)[:80]
            if str(character_name or "").strip():
                resolved_name = str(character_name).strip()[:40]
                if cached.get("character_name") and cached["character_name"] != resolved_name:
                    raise ValueError("已登记的参考图属于其他角色")
                hit["character_name"] = resolved_name
                meta_updated = cached.get("character_name") != resolved_name
            if source_url:
                hit["source_url"] = source_url
            if source_kind and not hit.get("source_kind"):
                hit["source_kind"] = source_kind
            if vdom_clean and not hit.get("visual_domain"):
                hit["visual_domain"] = vdom_clean
                meta_updated = True
            if sh_clean and not hit.get("style_hint"):
                hit["style_hint"] = sh_clean
                meta_updated = True
            if tt_clean and not hit.get("task_type"):
                hit["task_type"] = tt_clean
                meta_updated = True
            if meta_updated:
                _register_research_image(cand_id, {k: v for k, v in hit.items() if not k.startswith("_")})
            return hit

    eff_timeout = max(2, int(timeout or 6))
    last_err: Exception | None = None
    for candidate_url in urls_to_try:
        if not candidate_url or not candidate_url.startswith(("http://", "https://")):
            continue
        if accept_url and not accept_url(candidate_url):
            continue
        try:
            hdrs = _default_image_referer(candidate_url, referer)
            if _is_trusted_bilibili_cdn(candidate_url) or is_trusted_media_cdn(candidate_url):
                st, _hdrs, raw, final_u = _fetch_trusted_bilibili_media(
                    candidate_url, hdrs, eff_timeout, 8 * 1024 * 1024, fetch_fn
                )
            else:
                safe_u = validate_public_http_url(candidate_url)
                st, _hdrs, raw, final_u = fetch_fn(safe_u, hdrs, eff_timeout, 8 * 1024 * 1024)
            if st != 200 or not raw or len(raw) < min_bytes:
                raise ValueError(
                    f"外部参考图下载失败或内容无效 (status={st}, bytes={len(raw) if raw else 0}): {candidate_url}"
                )
            ext = _detect_image_ext(raw)
            if not ext:
                raise ValueError(f"外部参考图格式不受支持（仅支持 PNG/JPG/WEBP）: {candidate_url}")
            w, h = parse_image_dimensions(raw)
            if len(raw) > MAX_IMAGE_BYTES:
                raise ValueError('参考图片体积超过上限')
            validate_image_dimensions(w, h)
            if enforce_min_dim and w > 0 and h > 0:
                if min(w, h) < 160:
                    raise ValueError(f"外部参考图尺寸过小 ({w}x{h}): {candidate_url}")
                ratio = max(w / h, h / w)
                if ratio > 2.6:
                    raise ValueError(f"外部参考图宽高比异常 ({w}x{h}): {candidate_url}")
            if accept_url and final_u != candidate_url and not accept_url(final_u):
                raise ValueError("重定向目标与候选角色不匹配")
            img_id = hashlib.sha1(final_u.encode("utf-8")).hexdigest()[:12]
            dst = RESEARCH_CACHE_DIR / f"char_preview_{img_id}{ext}"
            dst.write_bytes(raw)
            content_sha1 = hashlib.sha1(raw).hexdigest()[:16]
            rec = {
                "image_id": img_id,
                "ref_token": f"research_img:{img_id}",
                "source_kind": source_kind,
                "title": str(title or character_name or "外部参考图")[:80],
                **({"character_name": str(character_name).strip()[:40]} if str(character_name or "").strip() else {}),
                **({"visual_domain": vdom_clean} if vdom_clean else {}),
                **({"style_hint": sh_clean} if sh_clean else {}),
                **({"task_type": tt_clean} if tt_clean else {}),
                "width": int(w),
                "height": int(h),
                "image_url": _strip_url_query_for_note(final_u),
                "source_url": source_url or final_u,
                "local_path": str(dst.resolve()),
                "content_sha1": hashlib.sha1(raw).hexdigest(),
                "_content_sha1": content_sha1,
            }
            _register_research_image(img_id, {k: v for k, v in rec.items() if not k.startswith("_")})
            return {k: v for k, v in rec.items() if not k.startswith("_")}
        except (ValueError, OSError, EOFError, HTTPException) as exc:
            last_err = exc
            continue
    raise ValueError(str(last_err or f"外部参考图下载失败: {img_url}")) from last_err


def _download_image_candidates(
    candidates: list[tuple[str, str, str, str, str]],
    *,
    fetch_fn: HttpFetcher,
    max_images: int = 3,
    referer: str = "",
    enforce_min_dim: bool = False,
    timeout: int = 3,
    character_name: str = "",
    character_resolver=None,
    candidate_filter=None,
) -> list[dict[str, Any]]:
    """Download up to ``max_images`` valid, content-deduplicated reference images concurrently.

    Each tuple in ``candidates`` is ``(img_url, title, page_url, source_kind, fallback_url)``.
    """
    if len(candidates) > MAX_CANDIDATES or not 1 <= max_images <= MAX_RESULTS:
        raise ValueError("参考图片下载候选超过数量上限")
    _ensure_research_dirs()
    deduped: list[tuple[str, str, str, str, str]] = []
    seen_urls: set[str] = set()
    for img_url, title, page_url, src_kind, fb_url in candidates:
        norm = normalize_http_url(img_url)
        if not norm.startswith(("http://", "https://")) or norm in seen_urls:
            continue
        seen_urls.add(norm)
        deduped.append((norm, title, page_url, src_kind, fb_url))
        if len(deduped) >= max(max_images * 2, 6):
            break
    if not deduped:
        return []

    def _fetch_one(item: tuple[str, str, str, str, str]) -> tuple[dict[str, Any], str] | None:
        norm, title, page_url, src_kind, fb_url = item
        try:
            rec = download_public_reference_image(
                norm,
                http_fetcher=fetch_fn,
                title=title,
                source_url=page_url,
                source_kind=src_kind,
                min_bytes=512,
                accept_url=(lambda url: candidate_filter({"title": title, "image_url": url, "source_url": page_url}))
                           if candidate_filter else None,
                character_name=(character_resolver({"title":title, "image_url":norm, "source_url":page_url})
                                if character_resolver else character_name),
                referer=referer,
                fallback_url=fb_url,
                enforce_min_dim=enforce_min_dim,
                timeout=timeout,
            )
            lp = Path(rec["local_path"])
            h = hashlib.sha1(lp.read_bytes()).hexdigest()[:16] if lp.exists() else rec["image_id"]
            return rec, h
        except (OSError, ValueError, KeyError, TypeError, HTTPException) as error:
            record('discovery_image_unavailable', 'image_download', error)
            return None

    out: list[dict[str, Any]] = []
    seen_hashes: set[str] = set()
    with SearchPool(max_workers=min(6, len(deduped))) as pool:
        for res in pool.map(_fetch_one, deduped):
            if not res:
                continue
            rec, h = res
            if h in seen_hashes:
                continue
            seen_hashes.add(h)
            out.append(rec)
            if len(out) >= max_images:
                break
    return out


def _download_character_preview_images(
    bili_details: list[dict[str, Any]],
    image_url_hints: list[str],
    fetch_fn: HttpFetcher,
    max_images: int = 3,
    character_name: str = "",
) -> list[dict[str, Any]]:
    """Safely download up to ``max_images`` character preview images into RESEARCH_CACHE_DIR.

    Prioritizes clean character illustrations (``image_url_hints`` / wiki art) BEFORE Bilibili video covers
    (which frequently carry cluttered clickbait text), and assigns each cached image a stable ``research_img:<id>``
    token so downstream ``add_ref_image`` / ``world_adapt`` can run img2img directly.
    """
    candidates: list[tuple[str, str, str, str, str]] = []
    hint_label = str(character_name or "").strip() or "外部角色参考图"
    # 1. Clean character illustrations / wiki images FIRST
    for u in image_url_hints:
        u_clean = normalize_http_url(str(u or ""))
        if u_clean.startswith(("https://", "http://")):
            candidates.append((u_clean, hint_label, u_clean, "web_image", ""))
    # 2. Bilibili video covers as fallback ONLY after clean character images
    for det in bili_details:
        pic = normalize_http_url(str(det.get("pic") or ""))
        if pic.startswith(("https://", "http://")):
            candidates.append((pic, str(det.get("title") or "B站参考封面"), str(det.get("url") or pic), "bilibili_cover", ""))

    return _download_image_candidates(candidates, fetch_fn=fetch_fn, max_images=max_images)


def _collect_character_visual_references(
    *,
    visual_keyword: str,
    character_name: str = "",
    bili_details: list[dict[str, Any]],
    image_url_hints: list[str],
    sources: list[dict[str, Any]],
    fetch_fn: HttpFetcher,
    max_images: int = 4,
    preferred_sites: list[str] | None = None,
    page: int = 1,
    prefetched_candidates: list[dict[str, Any]] | None = None,
    prefetched_wiki: Any = None,
    prefetched_query: str = "",
    candidate_filter_fn: Callable[[dict[str, Any]], bool] | None = None,
    candidate_character_name_fn: Callable[[dict[str, Any]], str] | None = None,
) -> list[dict[str, Any]]:
    from .image_search import search_images

    _emit_progress("reference_images", f"正在抓取「{visual_keyword[:20]}」的高清网络参考图…")
    res = search_images(
        visual_keyword,
        task_type="character_art",
        character_name=character_name or visual_keyword,
        preferred_sites=preferred_sites,
        page=page,
        limit=max_images,
        sources=sources,
        image_url_hints=image_url_hints,
        bili_details=bili_details,
        http_fetcher=None if fetch_fn is _default_http_fetch else fetch_fn,
        enforce_min_dim=(fetch_fn is _default_http_fetch),
        enable_site_guided=False,
        build_preview=False,
        prefetched_candidates=prefetched_candidates,
        prefetched_wiki=prefetched_wiki,
        prefetched_query=prefetched_query,
        candidate_filter_fn=candidate_filter_fn,
        candidate_character_name_fn=candidate_character_name_fn,
    )
    images = list(res.get("images") or [])
    if res.get("vlm_filtered"):
        images = [dict(im, vlm_filtered=True) for im in images]
    return images


def _build_labeled_preview_sheet(
    preview_images: list[dict[str, Any]], *, heading: str = "",
) -> str | None:
    """Render at most eight labeled candidates with one bounded FFmpeg process at a time."""
    if len(preview_images) > MAX_RESULTS:
        raise ValueError('预览图片数量超过上限')
    deadline = time.monotonic() + 20
    valid = []
    signatures = ['labeled-v2', heading.strip()[:48]]
    for idx, item in enumerate(preview_images, start=1):
        path = Path(str(item.get('local_path') or ''))
        try:
            if not path.is_file() or not 64 <= path.stat().st_size <= MAX_IMAGE_BYTES:
                raise ValueError('预览输入缺失或字节数超限')
            raw = path.read_bytes()
            validate_image_dimensions(*parse_image_dimensions(raw))
            token = str(item.get('ref_token') or ('research_img:' + str(item.get('image_id') or idx)))[:128]
            valid.append((idx, path.resolve(), token))
            signatures.append(f'{idx}:{token}:{hashlib.sha256(raw).hexdigest()}')
        except (OSError, ValueError) as error:
            record('discovery_image_unavailable', 'preview_input', error)
    if not valid:
        return None
    _ensure_research_dirs()
    key = hashlib.sha256('|'.join(signatures).encode()).hexdigest()[:24]
    target = RESEARCH_CACHE_DIR / f'preview_sheet_{key}.jpg'
    if target.is_file() and 512 < target.stat().st_size <= MAX_IMAGE_BYTES:
        return str(target.resolve())

    def render(inputs, output, *, graph=None, vf=None, source=None):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('参考图拼图超过总耗时限制')
        command = ['ffmpeg', '-nostdin', '-y', '-hide_banner', '-loglevel', 'error',
                   '-filter_threads', '1', '-filter_complex_threads', '1']
        if source:
            command += ['-threads', '1', '-f', 'lavfi', '-i', source]
        for path in inputs:
            command += ['-threads', '1', '-i', str(path)]
        if graph:
            command += ['-filter_complex', graph]
        if vf:
            command += ['-vf', vf]
        command += ['-frames:v', '1', '-threads', '1', '-q:v', '4', str(output)]
        result = subprocess.run(command, capture_output=True, timeout=min(10, remaining), cwd=output.parent)
        if result.returncode or not output.is_file():
            raise ValueError('参考图拼图执行失败: ' + result.stderr[:2048].decode(errors='replace'))

    width, image_h, bar_h = (560, 380, 52) if len(valid) == 1 else (480, 300, 52)
    cols = min(2, len(valid))
    try:
        # Stage under the data cache; unique per call, removed on all normal/error exits.
        with tempfile.TemporaryDirectory(prefix='.preview_', dir=RESEARCH_CACHE_DIR) as folder:
            staging = Path(folder)
            tiles = []
            for idx, path, token in valid:
                label = staging / f'label_{idx}.txt'
                label.write_text(f'#{idx}  {token}', encoding='utf-8')
                tile = staging / f'tile_{idx}.png'
                # Only the generated relative filename enters FFmpeg grammar. Text is never an expression.
                vf = (f'scale={width}:{image_h}:force_original_aspect_ratio=decrease,'
                      f'pad={width}:{image_h + bar_h}:(ow-iw)/2:{bar_h}+({image_h}-ih)/2:color=0x1C1F26,'
                      f'drawtext=textfile=label_{idx}.txt:expansion=none:fontsize=17:fontcolor=0xFFE066:x=8:y=12')
                # FFmpeg resolves textfile relative to cwd, passed explicitly without process-global chdir.
                render([path], tile, vf=vf)
                tiles.append(tile)
            if len(tiles) % cols:
                blank = staging / 'blank.png'
                render([], blank, source=f'color=c=0x161922:s={width}x{image_h + bar_h}:d=1')
                tiles.append(blank)
            rows = []
            if heading.strip():
                (staging / 'heading.txt').write_text(heading.strip()[:48], encoding='utf-8')
                header = staging / 'header.png'
                render([], header, source=f'color=c=0x161922:s={width * cols}x54:d=1',
                       vf='drawtext=textfile=heading.txt:expansion=none:fontsize=20:fontcolor=white:x=8:y=12')
                rows.append(header)
            for index in range(0, len(tiles), cols):
                chunk = tiles[index:index + cols]
                if len(chunk) == 1:
                    rows.append(chunk[0])
                else:
                    row = staging / f'row_{index}.png'
                    render(chunk, row, graph='hstack=inputs=2')
                    rows.append(row)
            output = staging / 'sheet.jpg'
            render(rows, output, graph=f'vstack=inputs={len(rows)}' if len(rows) > 1 else None)
            if not 512 < output.stat().st_size <= MAX_IMAGE_BYTES:
                raise ValueError('参考图拼图输出字节数无效')
            os.replace(output, target)
        return str(target.resolve())
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        record('discovery_preview_unavailable', 'preview_render', error)
        return None


def _finalize_preview_sheet(result: dict[str, Any]) -> dict[str, Any]:
    """Expose video and image references separately, even without a preview sheet."""
    for candidate in result.get("video_candidates") or []:
        if candidate.get("ref_id"):
            candidate["ref_token"] = "research_ref:" + candidate["ref_id"]
    previews = result.get("preview_images")
    if not isinstance(previews, list) or not previews:
        return result
    for idx, p in enumerate(previews, start=1):
        if isinstance(p, dict):
            p["index"] = idx
    brief = result.get("character_reference_brief")
    if isinstance(brief, dict) and isinstance(brief.get("preview_images"), list):
        for idx, p in enumerate(brief["preview_images"], start=1):
            if isinstance(p, dict):
                p["index"] = idx
    subject = str(result.get("canonical_title") or result.get("clean_query") or result.get("title") or "参考图").strip()
    kind_label = "角色参考图" if result.get("status") == "character_needs_confirmation" else "联网参考图"
    heading = f"{kind_label} · {subject}（共 {len(previews)} 张）"
    sheet_path = _build_labeled_preview_sheet(previews, heading=heading)
    if sheet_path:
        result["preview_sheet_path"] = sheet_path
        if isinstance(brief, dict):
            brief["preview_sheet_path"] = sheet_path
    return result


@observe
def discover_reference(
    query: str = "",
    url: str = "",
    scope: str = "auto",
    context_hint: str = "",
    max_candidates: int = 3,
    *,
    task_type: str = "",
    preferred_sites: list[str] | None = None,
    page: int = 1,
    responses_invoker: ResponsesInvoker | None = None,
    http_fetcher: HttpFetcher | None = None,
) -> dict[str, Any]:
    """Stage 1: Context-isolated lightweight search or URL metadata discovery.

    NEVER downloads/analyzes target video streams. Returns a compact (<=400 token) brief
    with local-catalog re-link check and explicit candidate ref_ids for user confirmation.
    """
    resp_fn = responses_invoker or _default_responses_call
    fetch_fn = http_fetcher or _default_http_fetch
    from shared.discovery_contract import validate_options
    checked = validate_options({'query': query, 'url': url, 'scope': scope, 'context_hint': context_hint,
                                'max_candidates': max_candidates, 'task_type': task_type,
                                'preferred_sites': preferred_sites or [], 'page': page}, images=False)
    max_cand = checked['max_candidates']

    raw_url = str(url or "").strip()
    raw_query = str(query or "").strip()
    # Auto-detect URL pasted inside query if url arg is empty
    if not raw_url and raw_query:
        um = _URL_RE.search(raw_query)
        if um:
            raw_url = um.group(0).rstrip(".,;!?，。；！？")
            raw_query = raw_query.replace(um.group(0), " ").strip()

    if raw_url:
        return _finalize_preview_sheet(_discover_url_reference(raw_url, context_hint or raw_query, fetch_fn, resp_fn))

    if not raw_query:
        raise ValueError("query 和 url 不能同时为空")

    req_scope = (scope or "auto").strip().lower()
    eff_scope = infer_search_scope(raw_query, req_scope)
    if eff_scope == "web" and task_type == "character_art":
        eff_scope = "character"
    page = max(1, int(page))
    is_char_query = _is_character_reference_query(raw_query, eff_scope)
    visual_task = task_type in load_search_site_profiles()["profiles"] and task_type != "video_meme"
    clean_query = normalize_search_query(raw_query)
    _emit_progress(
        "reference_search",
        f"正在定向检索外部参考（范围：{eff_scope}，关键词：{clean_query[:24]}）…",
        scope=eff_scope,
    )

    initial_visual_kw = _extract_visual_search_keyword(clean_query)
    should_prefetch_images = bool((is_char_query or visual_task) and initial_visual_kw)
    prefetch_task_type = "character_art" if is_char_query else (task_type if visual_task else "style_ref")
    prefetched_candidates: list[dict[str, Any]] | None = None
    prefetched_wiki: Any = None
    native_bili_prefetched: list[dict[str, Any]] | None = None
    fb_scope_spec = "character" if is_char_query else "web"

    stage_pool = SearchPool(max_workers=4)
    try:
        fut_prefetch: concurrent.futures.Future[tuple[list[dict[str, Any]], Any]] | None = None
        if should_prefetch_images:
            from .image_search import prefetch_direct_candidates

            fut_prefetch = stage_pool.submit(
                prefetch_direct_candidates,
                initial_visual_kw,
                prefetch_task_type,
                preferred_sites=preferred_sites,
                page=page,
                limit=4,
                http_fetcher=http_fetcher,
            )

        run_res = stage_pool.submit(_run_stage1_search_once,
            clean_query, raw_query, eff_scope, context_hint, max_cand, resp_fn, fetch_fn,
            task_type=task_type, preferred_sites=preferred_sites, page=page,
        ).result()

        # Automatic local-catalog re-link check (skip blueprint re-link on pure character reference lookups!)
        matched_local = (
            None
            if is_char_query or (visual_task and eff_scope == "web")
            else _relink_local_catalog(
                [run_res["canonical_title"], run_res["original_audio"], *run_res["aliases"]]
            )
        )

        # If a site-scoped bilibili/moegirl search missed (e.g. overseas meme or community character persona),
        # fall back ONCE to broad character/web search.
        scoped_missed = (
            eff_scope in ("bilibili", "moegirl")
            and not matched_local
            and (
                (not run_res["bili_details"] and eff_scope == "bilibili")
                or (eff_scope == "moegirl" and not run_res.get("appearance_anchors") and not run_res["bili_details"])
                or not run_res["summary"]
                or any(cue in run_res["summary"] for cue in _MISS_SUMMARY_CUES)
            )
        )
        if scoped_missed:
            check_wave()
            _emit_progress("reference_fallback", "站内未找到高匹配参考，正在全网补充检索…", scope=fb_scope_spec)
            web_res = stage_pool.submit(_run_stage1_search_once,
                clean_query, raw_query, fb_scope_spec, context_hint, max_cand, resp_fn, fetch_fn,
                task_type=task_type, preferred_sites=preferred_sites, page=page,
                precomputed_native_bili=native_bili_prefetched,
            ).result()
            if web_res["summary"] and not any(cue in web_res["summary"] for cue in _MISS_SUMMARY_CUES):
                run_res = web_res
                eff_scope = fb_scope_spec
                if not is_char_query and not visual_task:
                    matched_local = _relink_local_catalog(
                        [run_res["canonical_title"], run_res["original_audio"], *run_res["aliases"]]
                    )

        if fut_prefetch is not None:
            try:
                prefetched_candidates, prefetched_wiki = fut_prefetch.result()
            except (OSError, ValueError, KeyError, TypeError) as error:
                record('discovery_source_unavailable', 'reference_source', error)
                prefetched_candidates, prefetched_wiki = None, None
    finally:
        # Drain original siblings before their staging directory and diagnostics close.
        stage_pool.shutdown(wait=True, cancel_futures=True)

    parsed = run_res["parsed"]
    pj = run_res["pj"]
    canonical_title = run_res["canonical_title"]
    aliases = run_res["aliases"]
    original_audio = run_res["original_audio"]
    summary = run_res["summary"]
    facts = run_res["facts"]
    appearance_anchors = run_res.get("appearance_anchors") or []
    has_official_design = run_res.get("has_official_design")
    image_url_hints = run_res.get("image_url_hints") or []
    disambig = run_res["disambig"]
    bili_details = list(run_res["bili_details"] or [])
    is_ambiguous = bool(pj.get("is_ambiguous")) or len(disambig) >= 2

    from .research.discover import (
        _is_video_source_url, _is_encyclopedia_or_forum_url, _extract_core_query_terms,
        _is_high_match_speculative_video, _filter_character_attributed_items,
        _build_character_attribution_filter, _build_joint_character_name_resolver,
        _extract_joint_canonical_characters, _has_clean_character_art,
    )
    non_low_sources = [s for s in parsed["sources"] if not s.get("low_quality") and s.get("url")]
    has_strong_video_evidence = bool(
        _BV_RE.findall(raw_query or "")
        or run_res.get("has_strong_video_evidence")
        or any(_is_video_source_url(str(s.get("url") or "")) for s in non_low_sources)
    )
    has_bvid_hints = bool(run_res.get("has_bvid_hints"))
    wiki_or_forum_count = sum(
        1 for s in non_low_sources if _is_encyclopedia_or_forum_url(str(s.get("url") or ""))
    )
    sources_point_to_wiki_or_forum = bool(non_low_sources) and (
        wiki_or_forum_count >= max(1, (len(non_low_sources) + 1) // 2)
    )
    title_matches = run_res.get("title_matches", {})
    has_exact_full_title_hit = 2 in title_matches.values()
    core_query_terms = _extract_core_query_terms(initial_visual_kw or clean_query)
    high_match_speculative_videos = [
        d for d in bili_details
        if _is_high_match_speculative_video(
            {**d, "_exact_title_match": title_matches.get(d.get("bvid"), 0)}, core_query_terms, raw_query=raw_query
        )
    ]
    suppress_speculative_videos = (
        eff_scope == "web"
        and not is_char_query
        and not matched_local
        and not visual_task
        and not has_strong_video_evidence
        and (
            (is_ambiguous and not has_exact_full_title_hit)
            or (
                not has_bvid_hints
                and not high_match_speculative_videos
                and bool(summary or facts or sources_point_to_wiki_or_forum)
            )
        )
    )
    if suppress_speculative_videos:
        bili_details = []
    elif (
        eff_scope == "web"
        and not is_char_query
        and not matched_local
        and not visual_task
        and not has_strong_video_evidence
        and not has_bvid_hints
        and high_match_speculative_videos
    ):
        bili_details = high_match_speculative_videos

    if not matched_local and not is_char_query and not visual_task and not suppress_speculative_videos and disambig:
        existing_bvids = {str(d.get("bvid") or "").strip() for d in bili_details if d.get("bvid")}
        existing_titles_low = " ".join(str(d.get("title") or "").lower() for d in bili_details)
        followup_titles: list[str] = []
        for opt in disambig:
            t_raw = str(opt.get("title") or "").strip() if isinstance(opt, dict) else str(opt or "").strip()
            t_clean = re.sub(r"[《》「」『』【】()（）]", " ", t_raw).strip()
            if not (4 <= len(t_clean) <= 40):
                continue
            # Skip generic category descriptions like "AI娘霍格沃茨题材二创"
            if any(g in t_clean for g in ("题材二创", "系列二创", "同人二创", "自由创作", "其他版本")):
                continue
            if not _is_relevant_followup(t_clean, clean_query, canonical_title):
                continue
            key_tokens = [tok for tok in re.findall(r"[\u4e00-\u9fff]{2,}|[A-Za-z0-9]{3,}", t_clean) if len(tok) >= 2]
            if key_tokens and all(tok.lower() in existing_titles_low for tok in key_tokens[:2]):
                continue
            if t_clean not in followup_titles:
                followup_titles.append(t_clean)
            if len(followup_titles) >= 2:
                break
        if followup_titles and not optional_detail_blocked():
            native_fetcher = None if fetch_fn is _default_http_fetch else fetch_fn

            def _search_followup(ft: str) -> list[str]:
                try:
                    hits = search_bilibili_videos(ft, limit=2, page=1, http_fetcher=native_fetcher) or []
                except (OSError, ValueError, KeyError, TypeError) as error:
                    record('discovery_source_unavailable', 'reference_source', error)
                    return []
                return [str(h.get("bvid") or "").strip() for h in hits]

            def _followup_detail(bvid: str) -> dict[str, Any] | None:
                if optional_detail_blocked():
                    return None
                try:
                    return _fetch_bilibili_view_detail(bvid, fetch_fn)
                except (ReferenceSourceError, OSError, ValueError, KeyError, TypeError) as error:
                    record('discovery_source_unavailable', 'reference_source', error)
                    return None

            # Start details as each search finishes, sharing requests for duplicate BVs.
            injected_details: list[dict[str, Any]] = []
            with SearchPool(max_workers=len(followup_titles)) as pool:
                searches = dict(zip(pool.submit_many((_search_followup,(ft,),{}) for ft in followup_titles),followup_titles))
                hit_lists = {}
                pending = {}
                for future in concurrent.futures.as_completed(searches):
                    hits = future.result()
                    hit_lists[searches[future]] = hits
                    first = next((bv for bv in hits if bv and bv not in existing_bvids), None)
                    if first and first not in pending:
                        pending[first] = pool.submit(_followup_detail, first)
                # Resolve in title order, using the next hit if an earlier title took this BV.
                for ft in followup_titles:
                    for bv in hit_lists[ft]:
                        if not bv or bv in existing_bvids:
                            continue
                        detail = pending[bv].result() if bv in pending else pool.submit(_followup_detail,bv).result()
                        if detail and detail.get("bvid"):
                            existing_bvids.add(bv)
                            injected_details.append(detail)
                            break
            if injected_details:
                bili_details = [*injected_details, *bili_details][: max(max_cand, len(injected_details) + 2)]

    preview_images: list[dict[str, Any]] = []
    cover_by_bvid: dict[str, dict[str, Any]] = {}
    visual_kw = _extract_visual_search_keyword(clean_query, canonical_title, is_character=is_char_query)

    image_sources = [*parsed["sources"], *({"url": u} for u in parsed["opened_pages"])]
    if is_char_query:
        source_titles_by_url = {
            str(s.get("url") or "").strip(): str(s.get("title") or "")
            for s in image_sources
            if isinstance(s, dict) and s.get("url") and s.get("title")
        }
        char_image_hints = _filter_character_attributed_items(
            image_url_hints,
            canonical_title,
            aliases,
            raw_query,
            item_kind="url",
            appearance_anchors=appearance_anchors,
            source_titles_by_url=source_titles_by_url,
        )
        char_image_sources = _filter_character_attributed_items(
            image_sources,
            canonical_title,
            aliases,
            raw_query,
            item_kind="source",
            appearance_anchors=appearance_anchors,
        )
        char_bili_details = _filter_character_attributed_items(
            bili_details,
            canonical_title,
            aliases,
            raw_query,
            item_kind="bili_detail",
            appearance_anchors=appearance_anchors,
        )
        reuse_prefetch = bool(
            prefetched_candidates is not None
            and initial_visual_kw
            and visual_kw
            and initial_visual_kw.strip().casefold() == visual_kw.strip().casefold()
        )
        joint_canonical_chars = _extract_joint_canonical_characters(
            canonical_title,
            raw_query,
            appearance_anchors=appearance_anchors,
        )
        char_cand_filter = _build_character_attribution_filter(
            canonical_title,
            aliases,
            raw_query,
            item_kind="image_record",
            appearance_anchors=appearance_anchors,
        )
        char_cand_name_fn = (
            _build_joint_character_name_resolver(
                canonical_title,
                joint_canonical_chars,
                aliases,
                visual_keyword=visual_kw,
                item_kind="image_record",
            )
            if joint_canonical_chars
            else None
        )
        collect_kwargs: dict[str, Any] = {
            "visual_keyword": visual_kw,
            "character_name": canonical_title or clean_query,
            "bili_details": char_bili_details,
            "image_url_hints": char_image_hints,
            "sources": char_image_sources,
            "fetch_fn": fetch_fn,
            "max_images": 4,
            "preferred_sites": preferred_sites,
            "page": page,
            "prefetched_candidates": prefetched_candidates if reuse_prefetch else None,
            "prefetched_wiki": prefetched_wiki if reuse_prefetch else None,
            "prefetched_query": initial_visual_kw if reuse_prefetch else "",
        }
        collect_kwargs["candidate_filter_fn"] = char_cand_filter
        collect_kwargs["candidate_character_name_fn"] = char_cand_name_fn
        preview_images = _collect_character_visual_references(**collect_kwargs)
        preview_images = _filter_character_attributed_items(
            preview_images,
            canonical_title,
            aliases,
            raw_query,
            item_kind="image_record",
            appearance_anchors=appearance_anchors,
        )
        if char_cand_name_fn is not None:
            for im in preview_images:
                if not isinstance(im, dict):
                    continue
                cur_cn = str(im.get("character_name") or "").strip()
                if not cur_cn or cur_cn == canonical_title:
                    resolved_cn = char_cand_name_fn(im)
                    if resolved_cn:
                        im["character_name"] = resolved_cn[:40]
                    elif cur_cn == canonical_title:
                        im.pop("character_name", None)
        if not _has_clean_character_art(preview_images):
            fallback_bili = list(char_bili_details)
            fallback_kw = visual_kw or canonical_title or clean_query
            if not fallback_bili and fallback_kw:
                native_fetcher = None if fetch_fn is _default_http_fetch else fetch_fn
                check_wave()
                try:
                    fb_hits = search_bilibili_videos(
                        fallback_kw, limit=max_cand + 2, page=page, http_fetcher=native_fetcher,
                    ) or []
                except (OSError, ValueError, KeyError, TypeError, HTTPException) as error:
                    record("discovery_source_unavailable", "reference_source", error)
                    fb_hits = []
                fb_scored: list[dict[str, Any]] = []
                need_fb_detail: list[tuple[str, dict[str, Any]]] = []
                for h in fb_hits[:max_cand + 2]:
                    bv = str(h.get("bvid") or "").strip()
                    if not bv:
                        continue
                    if h.get("title") and h.get("pic"):
                        cand = dict(h)
                        rel = _candidate_relevance_score(fallback_kw, canonical_title, aliases, cand, set())
                        if rel >= 1.5:
                            cand["_relevance_score"] = rel
                            fb_scored.append(cand)
                    else:
                        need_fb_detail.append((bv, h))
                for bv, h in need_fb_detail[: max_cand + 1]:
                    check_wave()
                    if optional_detail_blocked():
                        break
                    try:
                        det = _fetch_bilibili_view_detail(bv, fetch_fn, timeout=5)
                    except (ReferenceSourceError, OSError, ValueError, KeyError, TypeError, HTTPException) as error:
                        record("discovery_source_unavailable", "bilibili_detail", error)
                        det = dict(h)
                    if det and det.get("title") and det.get("pic"):
                        rel = _candidate_relevance_score(fallback_kw, canonical_title, aliases, det, set())
                        if rel >= 1.5:
                            det["_relevance_score"] = rel
                            fb_scored.append(det)
                fb_scored = _filter_character_attributed_items(
                    fb_scored,
                    canonical_title,
                    aliases,
                    raw_query,
                    item_kind="bili_detail",
                    appearance_anchors=appearance_anchors,
                )
                fb_scored.sort(
                    key=lambda d: (
                        float(d.get("_relevance_score") or 0),
                        int(d.get("view_count") or 0),
                    ),
                    reverse=True,
                )
                fallback_bili = fb_scored[:max_cand]
                if fallback_bili:
                    bili_details = fallback_bili
            if fallback_bili and not any(im.get("source_kind") == "bilibili_cover" for im in preview_images):
                cover_cands = [
                    (
                        str(det["pic"]),
                        str(det.get("title") or canonical_title or "B站角色参考封面"),
                        str(det.get("url") or det["pic"]),
                        "bilibili_cover",
                        "",
                    )
                    for det in fallback_bili
                    if det.get("pic") and (not char_cand_filter or char_cand_filter({**det,"image_url":det["pic"]}))
                ]
                if cover_cands:
                    bili_covers = _download_image_candidates(
                        cover_cands,
                        fetch_fn=fetch_fn,
                        max_images=min(3, max_cand),
                        referer="https://www.bilibili.com/",
                        enforce_min_dim=(fetch_fn is _default_http_fetch),
                        timeout=4, character_name=canonical_title, character_resolver=char_cand_name_fn,
                        candidate_filter=char_cand_filter,
                    )
                    if bili_covers:
                        for c_rec in bili_covers:
                            if char_cand_name_fn is not None:
                                resolved_cn = char_cand_name_fn(c_rec)
                                if resolved_cn:
                                    c_rec["character_name"] = resolved_cn[:40]
                            elif canonical_title and not c_rec.get("character_name"):
                                c_rec["character_name"] = canonical_title[:40]
                        # Since _has_clean_character_art was False, replace low-confidence 360 news hits
                        # with the high-relevance Bilibili character showcase covers.
                        preview_images = bili_covers[:4]
    elif not matched_local and eff_scope == "web" and (visual_task or (not bili_details and not suppress_speculative_videos)):
        from .image_search import search_images

        # Stage 1 already did the site-guided search. Reuse its hints, pages, and any prefetched direct hits.
        result = search_images(
            visual_kw or clean_query, task_type=task_type if visual_task else "style_ref",
            preferred_sites=preferred_sites, page=page, limit=4 if visual_task else 2,
            sources=image_sources,
            image_url_hints=image_url_hints, http_fetcher=http_fetcher,
            enforce_min_dim=(fetch_fn is _default_http_fetch),
            enable_site_guided=False, build_preview=False,
            prefetched_candidates=prefetched_candidates if visual_task else None,
            prefetched_wiki=prefetched_wiki if visual_task else None,
            prefetched_query=initial_visual_kw if visual_task else "",
        )
        preview_images = result["images"]
        if visual_task and preview_images:
            bili_details = []
    if not matched_local and not is_char_query and not preview_images:
        # Supplement sparse video results with web images. Two candidates already provide covers.
        need_web_previews = eff_scope == "web" and not visual_task and not suppress_speculative_videos and len(bili_details) < 2
        non_bili_sources = (
            [
                s for s in image_sources
                if isinstance(s, dict)
                and s.get("url")
                and not extract_bvid(str(s.get("url") or ""))
                and not s.get("low_quality")
                and not _is_low_quality_domain(str(s.get("url") or ""))
            ][:3]
            if need_web_previews
            else []
        )
        web_hints = list(image_url_hints[:4]) if need_web_previews else []

        def _extract_web_source_previews() -> list[dict[str, Any]]:
            if not non_bili_sources and not web_hints:
                return []
            from .image_search import _source_images

            raw_cands = _source_images(
                visual_kw or clean_query, non_bili_sources, web_hints, None, 4, http_fetcher, task_type="character_art",
            )
            dl_items: list[tuple[str, str, str, str, str]] = []
            for c in raw_cands[:6]:
                u = normalize_http_url(str(c.get("image_url") or ""))
                if not u.startswith(("http://", "https://")) or is_watermark_or_blocked_image_url(u):
                    continue
                dl_items.append((
                    u,
                    str(c.get("title") or canonical_title or clean_query),
                    str(c.get("source_url") or u),
                    str(c.get("source_kind") or "web_image"),
                    "",
                ))
            if not dl_items:
                return []
            return _download_image_candidates(
                dl_items, fetch_fn=fetch_fn, max_images=2, enforce_min_dim=(fetch_fn is _default_http_fetch),
                timeout=3,
            )

        def _fetch_cover(det: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
            pic = normalize_http_url(str(det.get("pic") or ""))
            bv = str(det.get("bvid") or "")
            if not pic.startswith(("http://", "https://")) or not bv:
                return None
            try:
                rec = download_public_reference_image(
                    pic,
                    http_fetcher=None if fetch_fn is _default_http_fetch else fetch_fn,
                    title=str(det.get("title") or "B站参考封面"),
                    source_url=str(det.get("url") or pic),
                    source_kind="bilibili_cover",
                    min_bytes=512,
                    referer="https://www.bilibili.com/",
                    timeout=4,
                )
                return bv, rec
            except (OSError, ValueError, KeyError, TypeError) as error:
                record('discovery_source_unavailable', 'reference_source', error)
                return None

        web_previews: list[dict[str, Any]] = []
        cover_previews: list[dict[str, Any]] = []
        if bili_details:
            _emit_progress("reference_covers", f"正在抓取 {len(bili_details)} 个候选视频的封面图…")
            cov_pool = SearchPool(max_workers=min(5, len(bili_details) + 1))
            try:
                fut_web = cov_pool.submit(_extract_web_source_previews) if (non_bili_sources or web_hints) else None
                fut_covers = cov_pool.submit_many((_fetch_cover,(det,),{}) for det in bili_details)
                for fc in fut_covers:
                    try:
                        pair = fc.result()
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        record('discovery_source_unavailable', 'reference_source', error)
                        pair = None
                    if pair:
                        bv, rec = pair
                        cover_by_bvid[bv] = rec
                        cover_previews.append(rec)
                if fut_web is not None:
                    try:
                        web_previews = fut_web.result() or []
                    except (OSError, ValueError, KeyError, TypeError) as error:
                        record('discovery_source_unavailable', 'reference_source', error)
                        web_previews = []
            finally:
                cov_pool.shutdown(wait=True, cancel_futures=True)
        elif non_bili_sources or web_hints:
            try:
                web_previews = _extract_web_source_previews()
            except (OSError, ValueError, KeyError, TypeError) as error:
                record('discovery_source_unavailable', 'reference_source', error)
                web_previews = []

        seen_preview_tokens: set[str] = set()
        for rec in [*web_previews, *cover_previews]:
            tok = str(rec.get("ref_token") or "")
            if tok and tok in seen_preview_tokens:
                continue
            if tok:
                seen_preview_tokens.add(tok)
            preview_images.append(rec)
    character_reference_brief: dict[str, Any] | None = None
    if is_char_query:
        character_reference_brief = {
            "confirmation_kind": "character_reference",
            "has_clean_character_art": _has_clean_character_art(preview_images),
            "character_name": canonical_title or clean_query,
            "has_official_design": has_official_design,
            "appearance_anchors": appearance_anchors or facts[:4],
            "variant_options": disambig,
            "preview_images": preview_images,
        }

    video_candidates: list[dict[str, Any]] = []
    for det in ([] if is_char_query else bili_details):
        det_clean = {k: v for k, v in det.items() if not k.startswith("_")}
        bv = str(det_clean["bvid"])
        ref_id = f"ref_bv_{bv}"
        cov_rec = cover_by_bvid.get(bv)
        _save_research_record(
            ref_id,
            {
                "ref_id": ref_id,
                "kind": "video_candidate",
                "platform": "bilibili",
                "query": raw_query,
                "created_at": _now_iso(),
                **det_clean,
                **({"cover_ref_token": cov_rec["ref_token"]} if cov_rec else {}),
            },
        )
        cand_entry: dict[str, Any] = {
            "ref_id": ref_id,
            "platform": "bilibili",
            "bvid": bv,
            "title": det_clean["title"],
            "duration_sec": det_clean["duration_sec"],
            "owner": det_clean["owner"],
            "tags": det_clean["tags"][:5],
            "url": det_clean["url"],
            "can_analyze_video": True,
        }
        if det_clean.get("pic"):
            cand_entry["cover_url"] = det_clean["pic"]
        if cov_rec:
            cand_entry["cover_ref_token"] = cov_rec["ref_token"]
        video_candidates.append(cand_entry)

    # Filter sources for clean reference citations (keep high-signal domains only)
    clean_sources = [
        {"title": s["title"], "site": s["site_name"], "url": normalize_bilibili_url(s["url"]) or s["url"]}
        for s in parsed["sources"]
        if not s["low_quality"]
    ][:4]

    if matched_local:
        status = "matched_local_blueprint"
        next_rule = (
            f"已还原指向现成参考方案「{matched_local['title']}」({matched_local['blueprint_id']})；"
            "可直接调用 catalog_get 拉取详情并向用户确认，无需再解析外部视频。对外严禁提及内部模板或系统工程术语。"
        )
    elif is_char_query and (summary or appearance_anchors or facts or preview_images or video_candidates):
        status = "character_needs_confirmation"
        next_rule = (
            "角色设定与立绘确认（非参考视频确认）。"
            f"请核对 appearance_anchors 中的{'、'.join(appearance_anchors or facts[:4]) or '外观特征'}。"
            "若只有封面或缺少可用立绘，先用 image_search(task_type='character_art') 补查。"
            f"已联网查证该角色的外部设定并抓取 {len(preview_images)} 张高清参考图（ref_token='research_img:<id>'）。"
            "请先用自然语言向用户汇报查到的核心外观特征、是否存在官方统一立绘或多种社区二创版本，并列出参考链接（URL）；"
            "请用户确认采用哪张参考图或哪种形象方向。用户确认后，生成定妆图/转绘图时必须将已确认参考图的 ref_token"
            "（如 research_img:<id> 或 upload:<id>）传入 add_ref_image/world_adapt 的 source_refs（或 plan_init.slots）执行图生图（img2img）锁脸，"
            "严禁退化为仅凭文字盲画；在用户确认角色形象前，切勿直接调用 plan_init 写死外貌。"
        )
    elif is_ambiguous and not video_candidates:
        status = "ambiguous"
        next_rule = "版本消歧（非参考视频确认）。查找角色时使用 scope='character'。存在多个同名/近名候选，先用自然语言列出区别请用户确认具体版本，切勿直接建 Plan。"
    elif video_candidates:
        status = "candidates_need_confirmation"
        next_rule = (
            f"当前为阶段 1 检索，已同步抓取 {len(cover_by_bvid)} 张候选视频封面图（尚未下载解析视频流）。"
            "请先用自然语言向用户展示 1~3 个候选标题、时长和链接（封面图已随工具结果展示），"
            "确认用户是否要照其中某一条来拍；只有用户明确确认目标后，才调用 reference_analyze(ref_id=..., user_confirmed=True)。"
            "对外请统一用自然导演口吻表述为「联网找到的参考视频」或「原片」，避免使用任何内部技术术语。"
        )
    elif summary or preview_images:
        status = "knowledge_ready"
        next_rule = (
            "已获取干净的外部设定/事实摘要"
            + (f"与 {len(preview_images)} 张参考图（research_img:<id>）" if preview_images else "")
            + "，可直接回答用户或用于自由创作讨论；若涉及具体参考原片动作，请引导用户提供链接或本地视频。"
        )
    else:
        status = "no_reliable_result"
        next_rule = "未检索到可靠外部出处，请直接向用户确认具体作品名、外观细节、链接或上传参考素材。"

    return _finalize_preview_sheet(
        {
            "stage": "discover",
            "mode": "search",
            "scope_used": eff_scope,
            "clean_query": clean_query,
            "status": status,
            "canonical_title": canonical_title or (video_candidates[0]["title"] if video_candidates else clean_query),
            "aliases": aliases,
            "original_audio_hint": original_audio,
            "summary": summary,
            "facts": facts,
            "disambiguation_options": disambig,
            "character_reference_brief": character_reference_brief,
            "preview_images": preview_images,
            "matched_local_blueprint": matched_local,
            "video_candidates": video_candidates,
            "sources": clean_sources,
            "requires_user_confirmation": (
                (bool(video_candidates) or status == "character_needs_confirmation")
                and not bool(matched_local)
            ),
            "next_action_rule": next_rule,
        }
    )


def _fetch_bilibili_videoshot(
    bvid: str,
    cid: int,
    cache_dir: Path,
    http_fetcher: HttpFetcher,
) -> dict[str, Any] | None:
    cid_tag = f"_c{int(cid)}" if cid else ""
    cached_sprite = cache_dir / f"{bvid}{cid_tag}_videoshot.jpg"
    if http_fetcher is _default_http_fetch and cached_sprite.exists() and cached_sprite.stat().st_size > 1024:
        return {"sprite_path": str(cached_sprite.resolve()), "cached": True}
    api_url = f"https://api.bilibili.com/x/player/videoshot?bvid={urllib.parse.quote(bvid)}&cid={int(cid)}&index=1"
    st, _hdrs, raw, _final = http_fetcher(api_url, {"Referer": "https://www.bilibili.com/"}, 12, 2 * 1024 * 1024)
    if st != 200:
        return None
    j = json.loads(raw.decode("utf-8"))
    if j.get("code") != 0:
        return None
    data = j.get("data") or {}
    images = data.get("image") or []
    if not images:
        return None
    img_url = str(images[0]).strip()
    if img_url.startswith("//"):
        img_url = "https:" + img_url
    elif img_url.startswith("http://"):
        img_url = "https://" + img_url[len("http://") :]
    ist, _ihdrs, iraw, _ifinal = _fetch_trusted_bilibili_media(
        img_url,
        {"Referer": "https://www.bilibili.com/"},
        15,
        6 * 1024 * 1024,
        http_fetcher,
    )
    if ist != 200 or not iraw:
        return None
    cache_dir.mkdir(parents=True, exist_ok=True)
    cid_tag = f"_c{int(cid)}" if cid else ""
    sprite_path = cache_dir / f"{bvid}{cid_tag}_videoshot.jpg"
    sprite_path.write_bytes(iraw)
    return {
        "sprite_path": str(sprite_path.resolve()),
        "img_x_len": int(data.get("img_x_len") or 10),
        "img_y_len": int(data.get("img_y_len") or 10),
        "timestamps": list(data.get("index") or []),
        "total_sheets": len(images),
    }


def _unavailable_window(analysis_id: str) -> dict[str, Any]:
    return {"stage": "analyze", "status": "metadata_only_cannot_watch", "research_ref_id": analysis_id,
            "summary": "未取得所选时段的视频画面，无法据此拆解镜头。",
            "missing_hard_assets": ["请上传包含所选时段的原视频文件。"]}


def _window_suffix(start_sec, end_sec) -> str:
    if start_sec is None and end_sec is None:
        return ""
    first = float(start_sec or 0)
    last = float(end_sec) if end_sec is not None else first + MAX_CLIP_CAPTURE_SEC
    if not math.isfinite(first) or not math.isfinite(last) or not 0 <= first < last:
        raise ValueError("解析时段需要有限且递增的原视频秒数")
    # Include both exact bounds and a new format version so stale integer keys never match.
    return f"_window2_{first.hex()}_{last.hex()}"


def _fetch_bilibili_preview_stream(
    bvid: str,
    cid: int,
    duration_sec: int,
    cache_dir: Path,
    http_fetcher: HttpFetcher,
    page_num: int = 1,
    start_sec: float | None = None,
    end_sec: float | None = None,
) -> Path | None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    cid_tag = f"_p{int(page_num)}_c{int(cid)}" if cid else f"_p{int(page_num)}"
    win_tag = ""
    windowed = start_sec is not None or end_sec is not None
    if windowed:
        win_tag = _window_suffix(start_sec, end_sec)
    elif duration_sec > MAX_CLIP_CAPTURE_SEC:
        # Older DASH previews may contain only the first 90 seconds.
        win_tag = "_full"
    dst = cache_dir / f"{bvid}{cid_tag}{win_tag}_preview.mp4"
    if dst.exists() and dst.stat().st_size > 1024:
        return dst

    # 1. Fast progressive MP4 (fnval=1&qn=16) for short/medium full videos
    if duration_sec <= MAX_PREVIEW_DURATION_SEC and not windowed:
        try:
            api_url = (
                f"https://api.bilibili.com/x/player/playurl?bvid={urllib.parse.quote(bvid)}"
                f"&cid={int(cid)}&qn=16&fnval=1"
            )
            st, _hdrs, raw, _final = http_fetcher(api_url, {"Referer": "https://www.bilibili.com/"}, 12, 2 * 1024 * 1024)
            if st == 200 and raw:
                j = json.loads(raw.decode("utf-8"))
                if j.get("code") == 0:
                    durl = (j.get("data") or {}).get("durl") or []
                    if durl:
                        stream_url = str(durl[0].get("url") or "").strip()
                        size_hint = int(durl[0].get("size") or 0)
                        if stream_url and size_hint <= MAX_PREVIEW_VIDEO_BYTES:
                            vst, _vhdrs, vraw, _vfinal = _fetch_trusted_bilibili_media(
                                stream_url,
                                {"Referer": f"https://www.bilibili.com/video/{bvid}/"},
                                20,
                                MAX_PREVIEW_VIDEO_BYTES,
                                http_fetcher,
                            )
                            if vst == 200 and vraw and len(vraw) > 1024:
                                dst.write_bytes(vraw)
                                return dst
        except (OSError, ValueError, KeyError, TypeError) as error:
            record('discovery_source_unavailable', 'reference_source', error)
            pass

    # 2. DASH fallback must cover the same timeline unless a window was requested.
    dash_fetcher = None if http_fetcher is _default_http_fetch else http_fetcher
    return fetch_bilibili_dash_stream(
        bvid=bvid,
        cid=cid,
        duration_sec=duration_sec,
        dst=dst,
        http_fetcher=dash_fetcher,
        max_bytes=MAX_PREVIEW_VIDEO_BYTES,
        start_sec=start_sec,
        end_sec=end_sec,
        max_clip_sec=MAX_CLIP_CAPTURE_SEC if windowed else max(MAX_CLIP_CAPTURE_SEC, duration_sec),
    )


def _prepare_gallery_contact_sheet(
    image_urls: list[str],
    cache_dir: Path,
    fetch_fn: HttpFetcher,
    *,
    referer: str = "",
) -> tuple[Path | None, Path | None]:
    """Download up to 9 gallery note images and assemble them into a contact sheet for VLM analysis.

    Returns ``(grid_jpg_path, first_image_path)``.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    downloaded: list[Path] = []
    for idx, raw_u in enumerate(image_urls[:9], start=1):
        u = normalize_http_url(str(raw_u or ""))
        if not u.startswith(("http://", "https://")):
            continue
        try:
            hdrs = _default_image_referer(u, referer)
            if _is_trusted_bilibili_cdn(u) or is_trusted_media_cdn(u):
                st, _h, raw, _fu = _fetch_trusted_bilibili_media(u, hdrs, 12, 8 * 1024 * 1024, fetch_fn)
            else:
                safe_u = validate_public_http_url(u)
                st, _h, raw, _fu = fetch_fn(safe_u, hdrs, 12, 8 * 1024 * 1024)
            if st != 200 or not raw or len(raw) < 256:
                continue
            ext = _detect_image_ext(raw)
            if not ext:
                continue
            p = cache_dir / f"gallery_{idx:02d}{ext}"
            p.write_bytes(raw)
            downloaded.append(p)
        except (OSError, ValueError, KeyError, TypeError) as error:
            record('discovery_source_unavailable', 'reference_source', error)
            continue
    if not downloaded:
        return None, None
    grid_path = build_image_gallery_grid(downloaded, cache_dir / "gallery_grid.jpg", max_images=9)
    return grid_path, downloaded[0]


_AUDIO_PROFILES = ("music_beat_sync", "dialogue_driven", "mixed", "silent")
_MOTION_DEPENDENCIES = ("high_exact_choreography", "medium_pose_and_blocking", "low_story_concept")
SEGMENT_THRESHOLD_SEC = 32.0
TARGET_SEGMENT_SEC = 25.0
MAX_VIDEO_SEGMENTS = 4
SEGMENT_COMPACT_FPS = 2
SEGMENT_COMPACT_MAX_WIDTH = 480


def _plan_video_segments(
    duration_sec: float,
    *,
    threshold_sec: float = SEGMENT_THRESHOLD_SEC,
    target_seg_sec: float = TARGET_SEGMENT_SEC,
    max_segments: int = MAX_VIDEO_SEGMENTS,
) -> list[tuple[float, float]]:
    """Split long videos (>32s) into balanced ~20-30s segments for parallel thinking-enabled decomposition."""
    dur = max(0.0, float(duration_sec or 0.0))
    if dur <= threshold_sec or max_segments <= 1:
        return [(0.0, round(dur, 2))]
    n_segs = min(max_segments, max(2, int(math.ceil(dur / max(10.0, target_seg_sec)))))
    step = dur / n_segs
    out: list[tuple[float, float]] = []
    for idx in range(n_segs):
        s0 = round(idx * step, 2)
        s1 = round(dur if idx == n_segs - 1 else (idx + 1) * step, 2)
        if s1 > s0 + 0.5:
            out.append((s0, s1))
    return out or [(0.0, round(dur, 2))]


def _slice_asr_for_window(
    asr_segments: list[dict[str, Any]] | None,
    full_text: str,
    seg_start: float,
    seg_end: float,
    total_dur: float,
) -> str:
    """Extract only the ASR transcript belonging to [seg_start, seg_end]."""
    segs = [s for s in (asr_segments or []) if isinstance(s, dict) and str(s.get("text") or "").strip()]
    if segs:
        picked = [
            str(s["text"]).strip()
            for s in segs
            if float(s.get("end", s.get("start", 0.0)) or 0.0) >= seg_start - 0.5
            and float(s.get("start", 0.0) or 0.0) <= seg_end + 0.5
        ]
        return " ".join(picked).strip()
    text = str(full_text or "").strip()
    if not text or total_dur <= 0:
        return text
    r0 = max(0.0, min(1.0, seg_start / total_dur))
    r1 = max(r0, min(1.0, seg_end / total_dur))
    n = len(text)
    i0 = max(0, int(n * r0) - 12)
    i1 = min(n, int(n * r1) + 12)
    return text[i0:i1].strip()


def _build_segment_keyframe_grid(video_path: Path, out_jpg: Path, start: float, end: float,
                                  *, width: int, height: int) -> Path:
    """Decode only this interval, sampling six time bins without an intermediate video."""
    from .video_read import _run_ffmpeg_capture
    duration = end - start
    if not 0 <= start < end or not math.isfinite(duration):
        raise ValueError("分段关键帧时间范围无效")
    w, h = (360, 640) if height > width > 0 else (640, 360)
    filters = (f"fps=6/{duration:.3f}:round=near,"
               f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
               f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:color=black,tile=3x2:nb_frames=6")
    result = _run_ffmpeg_capture([
        "ffmpeg", "-nostdin", "-v", "error", "-y", "-threads", "1", "-filter_threads", "1",
        "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", str(video_path), "-map", "0:v:0",
        "-vf", filters, "-frames:v", "1", "-threads", "1", "-q:v", "3", str(out_jpg),
    ], timeout=45)
    if result.returncode or not out_jpg.is_file() or not 256 < out_jpg.stat().st_size <= 8 * 1024 * 1024:
        raise ValueError("无法从已确认的原片区间抽取关键帧")
    return out_jpg


def _slice_compact_video_segment(
    video_path: Path,
    out_mp4: Path,
    seg_start: float,
    seg_end: float,
    *,
    fps: int = SEGMENT_COMPACT_FPS,
    max_width: int = SEGMENT_COMPACT_MAX_WIDTH,
) -> Path:
    """Slice [seg_start, seg_end] into a low-fps, <=480p compact MP4 for fast multimodal understanding."""
    seg_dur = max(1.0, float(seg_end) - float(seg_start))
    out_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-v", "error", "-y", "-threads", "2",
        "-ss", f"{max(0.0, float(seg_start)):.2f}",
        "-i", str(video_path),
        "-t", f"{seg_dur:.2f}",
        "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", f"fps={int(fps)},scale='min({int(max_width)},iw)':-2",
        "-c:v", "libx264", "-threads", "1", "-filter_threads", "1", "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "32k", "-ac", "1",
        "-movflags", "+faststart",
        str(out_mp4),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    if r.returncode != 0 or not out_mp4.exists() or out_mp4.stat().st_size <= 512:
        raise RuntimeError(f"分段转码失败({seg_start:.1f}-{seg_end:.1f}s): {(r.stderr or '')[-200:]}")
    return out_mp4


def _build_decomposition_prompt(
    title: str,
    duration_sec: float,
    max_shots: int,
    asr_transcript: str,
    valid_style_ids: list[str],
    valid_preset_ids: list[str],
    meta_desc: str = "",
    *,
    compact: bool = False,
    min_shots: int = 2,
    window_label: str = "",
    focus: str = "",
) -> str:
    # One original request per frozen segment; timeout never permits a second
    # request with shorter instructions or a different observation window.
    lo = max(1, min(int(min_shots or 2), int(max_shots or 4)))
    hi = max(lo, int(max_shots or 4))
    span_note = f"（{window_label}，时长 {duration_sec:.1f} 秒）" if window_label else f"（{duration_sec:.1f} 秒）"
    instructions = [
        f"按时间顺序拆解《{title}》{span_note}，选取 {lo}~{hi} 个代表镜头。",
        "只记录原片可见的主体与动作。台词须有原声或转写依据，无法确认的内容留空，不加入改编角色或新情节；若原片带双语翻译字幕，dialogue_suggestion 只记录实际说出口的台词，严禁把画面双语字幕拼成“中文 / English”。",
        "audio_profile 可选 " + "、".join(_AUDIO_PROFILES),
        "motion_dependency 可选 " + "、".join(_MOTION_DEPENDENCIES),
    ]
    if focus:
        instructions.append(f"优先重点拆解{_sanitize_text(focus, 140)}。仍严格忠实于原片画面和原声。")
    if asr_transcript:
        instructions.append(f"本地 Whisper ASR 转写（仅供核对台词）\n{asr_transcript}")
    shot = {
        "shot_id": "shot_01", "title": "镜头标题", "start_sec": 0, "end_sec": 4, "duration_sec": 4,
        "camera_movement": "运镜", "motion_primitive": "主体动作与姿态",
        "default_scene_detail": "背景与光影", "dialogue_suggestion": "原声台词或空字符串",
        "dramatic_function": "建立环境/抛梗/反打铺垫/抓包反打/包袱回收",
        "spatial_and_gaze": "机位朝向、主体画左/画右站位与视线落点",
    }
    schema = {
        "visual_style_summary": "画风与光影", "aspect_ratio": "原片画幅",
        "audio_profile": "", "motion_dependency": "",
        "narrative_arc": "1句话总结这段原片的喜剧/戏剧起承转合结构与笑点回收",
        "staging_layout": "原片核心场景空间方位与主光源方向（如讲台在画右、窗户在画左）",
        "detected_cast_slots": [{"slot_id": "Slot_Lead_A", "role_name": "角色名", "original_anchor": "原片主体外观"}],
        "scene_env": "主场景", "recommended_scene_design_prompt": "共享空镜描述，无人无文字",
        "shots": [shot],
    }
    if compact:
        instructions.append("每项只写短语，省去说明。")
    else:
        if meta_desc:
            instructions.append(f"简介仅作线索\n{meta_desc}")
        instructions.extend([
            "每镜写一种明确运镜和一到两个能看见的动作，人物动作与环境分开描述。时间码取自原片。",
            "判断动作依赖。精确编舞和复杂连贯动作需要原片驱动，标志性姿势与机位可以参考图重拍，概念剧情可以自由演绎。",
            "列出换角换景时容易残留的标志性元素和各镜需保留的视觉细节。",
        ])
        schema["scene_leak_guards"] = ["原片特有的标志性元素"]
        shot["qc_must_keep"] = ["必保视觉点"]
        if valid_style_ids:
            schema["recommended_style_id"] = "从以下画风中选择最接近的一项 " + "、".join(valid_style_ids)
        if valid_preset_ids:
            schema["recommended_editing_preset_id"] = "从以下剪辑预设中选择一项 " + "、".join(valid_preset_ids)
    instructions.append("只输出符合以下结构的 JSON。\n" + json.dumps(schema, ensure_ascii=False))
    return "\n".join(instructions)


def _temporal_frames(grid: Path, folder: Path, timestamps: list[float], rows: int):
    """Only split our own three-column contact sheets. Do not infer times for remote galleries."""
    from .video_read import _run_ffmpeg_capture
    if (rows not in (1, 2, 3) or not 1 <= len(timestamps) <= 3 * rows
            or not all(math.isfinite(t) and t >= 0 for t in timestamps)
            or not 0 < grid.stat().st_size <= MAX_IMAGE_BYTES):
        raise ValueError("关键帧数量、时间或字节数超限")
    result = _run_ffmpeg_capture([
        "ffmpeg", "-nostdin", "-v", "error", "-n", "-threads", "1", "-filter_threads", "1",
        "-i", str(grid), "-vf", f"untile=3x{rows}", "-frames:v", str(len(timestamps)),
        "-threads", "1", "-q:v", "3", str(folder / "sample-%02d.jpg"),
    ], timeout=15)
    if result.returncode:
        raise ValueError("无法分离原片关键帧")
    samples = []
    total = 0
    for index, seconds in enumerate(timestamps, 1):
        path = folder / f"sample-{index:02d}.jpg"
        size = path.stat().st_size
        total += size
        if size <= 0 or total > MAX_IMAGE_BYTES:
            raise ValueError("原片关键帧总字节数无效")
        samples.append((f"本段第 {index} 帧，约 {seconds:.2f} 秒", path))
    return samples


def _decompose_single_clip(
    video_path: Path | None,
    sprite_path: Path | None,
    prompt: str,
    meta: dict[str, Any],
    *,
    max_grid_frames: int = 9,
    segment_grid: bool = False,
    min_shots: int = 2,
    window_label: str = "",
) -> tuple[dict[str, Any], str]:
    errors: list[str] = []
    grid_to_use: Path | None = None
    timestamps = []
    rows = 0
    tmp_dir_obj: tempfile.TemporaryDirectory[str] | None = None

    if video_path and video_path.exists():
        tmp_dir_obj = tempfile.TemporaryDirectory(prefix="ref_grid_")
        grid_jpg = Path(tmp_dir_obj.name) / "grid.jpg"
        try:
            grid_meta = _build_hd_keyframe_grid(video_path, grid_jpg, max_frames=max_grid_frames)
            timestamps = grid_meta["timestamps_sec"]
            rows = grid_meta.get("grid_rows", (len(timestamps) + 2) // 3)
            grid_to_use = grid_jpg
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            errors.append(f"grid_build:{exc}")
    if grid_to_use is None and sprite_path and sprite_path.exists():
        grid_to_use = sprite_path
        if segment_grid:
            rows = 2
            timestamps = [float(meta['duration_sec']) * (i + 0.5) / 6 for i in range(6)]

    active_prompt = prompt
    model = os.getenv('XIAOBAI_ANALYSIS_FROZEN_MODEL', FALLBACK_GRID_VLM)
    step = meta.get('analysis_step', 0)
    try:
        if grid_to_use and grid_to_use.exists():
            from shared.discovery_models import invoke
            frames = None
            if timestamps and (meta.get("model_call_limit") or segment_grid):
                if tmp_dir_obj is None:
                    tmp_dir_obj = tempfile.TemporaryDirectory(prefix="ref_samples_")
                frames = _temporal_frames(grid_to_use, Path(tmp_dir_obj.name), timestamps, rows)
                active_prompt += ("\n每张图是一帧独立完整画面，时间为本段内的近似秒数。逐帧判定画面内位置，"
                                  "不要合并不同时刻的主体。相邻相同画面属于同一镜头，按相邻采样时间估计切点。"
                                  "按上述结构仅输出 JSON。")
            payload = {"model": model, "analysis_step":step, "prompt": active_prompt,
                       "image_sha256": hashlib.sha256(grid_to_use.read_bytes()).hexdigest(),
                       "max_tokens": 4096}
            if frames:
                payload['temporal_frames'] = [(label, hashlib.sha256(path.read_bytes()).hexdigest())
                                              for label, path in frames]
            parsed = invoke('reference_analysis', payload, lambda request_key:
                _call_keyframe_grid_vlm(grid_to_use, active_prompt, [], model=model,
                                       audit=False, temporal_frames=frames, request_id=request_key, max_tokens=4096))
            if not isinstance(parsed, dict) or not parsed.get("shots"):
                raise OperationError(Failure("reference_analysis_invalid", "原模型已完成，但未返回分镜", "result_processing", "已保留原结果，不自动重发", False, "completed"))
            return parsed, f"bilibili-gateway/{model}:grid"
    finally:
        if tmp_dir_obj is not None:
            tmp_dir_obj.cleanup()

    if video_path and video_path.exists():
        try:
            with tempfile.TemporaryDirectory(prefix="ref_vlm_") as td:
                v_url = _inline_video_url(
                    video_path,
                    Path(td),
                    float(meta.get("duration_sec") or 10.0),
                    int(meta.get("width") or 0),
                    int(meta.get("height") or 0),
                    fps=float(meta.get("fps") or 0.0),
                )
                from shared.discovery_models import invoke
                from shared.runtime_config import value
                payload = {"model": model, "analysis_step":step, "prompt": active_prompt,
                           "video_sha256": hashlib.sha256(v_url.encode()).hexdigest(),
                           "max_tokens": 4096}
                parsed = invoke('reference_analysis', payload, lambda request_key:
                    _call_doubao_video_understand(v_url, active_prompt, [], model=model, request_id=request_key, max_tokens=4096))
                if not isinstance(parsed, dict) or not parsed.get("shots"):
                    raise OperationError(Failure("reference_analysis_invalid", "原模型已完成，但未返回分镜", "result_processing", "已保留原结果，不自动重发", False, "completed"))
                return parsed, f"bilibili-gateway/{model}:video"
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            errors.append(f"video:{exc}")

    raise RuntimeError("多模态结构化视频解析失败: " + "; ".join(errors or ["无可用视频或关键帧"]))


def _invalid_segment_time():
    return OperationError(Failure("video_analysis_observation_window", "原模型镜头时间不在实际解析片段内",
                                  "result_processing", "原响应已保留，不猜测时间或重发", False, "completed"))


def _merge_segment_decompositions(
    seg_results: list[tuple[int, float, float, dict[str, Any], str]],
    *,
    max_shots: int,
    total_segments: int,
) -> tuple[dict[str, Any], str]:
    """Chronologically merge parallel segment decompositions into one coherent video scaffold."""
    seg_results.sort(key=lambda item: item[0])
    per_seg_shots: list[list[dict[str, Any]]] = []
    merged_cast: list[dict[str, Any]] = []
    seen_roles: set[str] = set()
    leak_guards: list[str] = []
    seen_guards: set[str] = set()
    summary_fields: dict[str, Any] = {}
    narrative_parts: list[str] = []
    segment_summaries: list[dict[str, Any]] = []
    seen_arcs: set[str] = set()
    engines: list[str] = []

    for _idx, seg_start, seg_end, raw, engine in seg_results:
        engines.append(engine)
        seg_dur = max(1.0, seg_end - seg_start)
        for key in (
            "visual_style_summary", "aspect_ratio", "audio_profile", "motion_dependency",
            "staging_layout", "scene_env", "recommended_scene_design_prompt",
            "recommended_style_id", "recommended_editing_preset_id",
        ):
            val = raw.get(key)
            if key == "audio_profile" and val not in _AUDIO_PROFILES:
                continue
            if val and not summary_fields.get(key):
                summary_fields[key] = val
        if raw.get("audio_profile") in _AUDIO_PROFILES and raw["audio_profile"] != summary_fields["audio_profile"]:
            summary_fields["audio_profile"] = "mixed"
        arc_val = str(raw.get("narrative_arc") or "").strip()
        arc_key = re.sub(r"\s+", "", arc_val)
        if arc_val and arc_key not in seen_arcs:
            seen_arcs.add(arc_key)
            narrative_parts.append(arc_val)
        for sl in raw.get("detected_cast_slots") or []:
            if not isinstance(sl, dict):
                continue
            rkey = re.sub(r"\s+", "", str(sl.get("role_name") or sl.get("original_anchor") or "")).lower()
            if rkey and rkey not in seen_roles:
                seen_roles.add(rkey)
                merged_cast.append(dict(sl))
        for g in raw.get("scene_leak_guards") or []:
            gs = str(g or "").strip()
            if gs and gs not in seen_guards:
                seen_guards.add(gs)
                leak_guards.append(gs)

        raw_shots = raw.get("shots")
        if (not isinstance(raw_shots, list) or not 1 <= len(raw_shots) <= 32
                or any(not isinstance(shot, dict) for shot in raw_shots)):
            raise OperationError(Failure("video_analysis_observations_invalid", "原模型没有返回有界镜头事实",
                "result_processing", "原响应已保留，不自动重发", False, "completed"))
        # Keep every analyzed interval, even when the global shot budget drops its shots.
        titles = []
        for shot in raw_shots:
            title = shot.get("title") or shot.get("motion_primitive") or shot.get("visual_action") or shot.get("action")
            if title:
                titles.append(_sanitize_text(str(title), 80))
        segment_summaries.append({
            "start_sec": float(seg_start),
            "end_sec": float(seg_end),
            "summary": _sanitize_text(arc_val or " → ".join(titles), 600),
            "shot_titles": titles,
        })
        normed: list[dict[str, Any]] = []
        for s_i, sh in enumerate(raw_shots):
            item = dict(sh)
            st, ed = item.get("start_sec"), item.get("end_sec")
            if (any(type(t) not in (int, float) or not math.isfinite(t) for t in (st, ed))
                    or not 0 <= st < ed):
                raise _invalid_segment_time()
            # Accept segment-relative and absolute intervals. Never invent a
            # missing endpoint or clamp a different segment into this window.
            if st < seg_start and ed <= seg_dur + 0.25:
                st += seg_start
                ed += seg_start
            if not seg_start <= st < ed <= seg_end + 0.25:
                raise _invalid_segment_time()
            item["start_sec"] = round(st, 3)
            item["end_sec"] = round(ed, 3)
            item["duration_sec"] = round(ed - st, 3)
            item["_order"] = (seg_start, st, s_i)
            normed.append(item)
        if normed:
            per_seg_shots.append(normed)

    picked: list[dict[str, Any]] = []
    depth = 0
    while len(picked) < max_shots:
        added = False
        for bucket in per_seg_shots:
            if depth < len(bucket) and len(picked) < max_shots:
                picked.append(bucket[depth])
                added = True
        if not added:
            break
        depth += 1
    picked.sort(key=lambda item: item.pop("_order", (0.0, 0.0, 0)))
    for idx, sh in enumerate(picked, start=1):
        sh["shot_id"] = f"shot_{idx:02d}"

    for idx, sl in enumerate(merged_cast[:4], start=1):
        sl["slot_id"] = f"Slot_Lead_{chr(64 + idx)}"

    if narrative_parts:
        summary_fields["narrative_arc"] = " → ".join(narrative_parts)

    primary_engine = engines[0] if engines else f"bilibili-gateway/{FALLBACK_GRID_VLM}:grid"
    merged = {
        **summary_fields,
        "detected_cast_slots": merged_cast[:4],
        "scene_leak_guards": leak_guards[:5],
        "segment_summaries": segment_summaries,
        "shots": picked,
    }
    return merged, f"{primary_engine}_segmented({len(seg_results)}/{total_segments})"


def _default_vlm_decompose(
    video_path: Path | None,
    sprite_path: Path | None,
    prompt: str,
    meta: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    """Thinking-enabled multimodal video decomposition with parallel segmentation & frame-rate reduction for long videos."""
    dur = float(meta.get("duration_sec") or 0.0)
    frozen_limit = meta.get("model_call_limit")
    if frozen_limit is not None and (type(frozen_limit) is not int or not 1 <= frozen_limit <= MAX_VIDEO_SEGMENTS):
        raise ValueError("原解析模型分段预算无效")
    segments = (_plan_video_segments(dur, max_segments=frozen_limit or MAX_VIDEO_SEGMENTS)
                if video_path and video_path.exists() else [(0.0, dur)])
    if len(segments) <= 1:
        result, engine = _decompose_single_clip(video_path, sprite_path, prompt, meta)
        # Only the host merge may assert coverage of entire intervals.
        return {key: val for key, val in result.items() if key != "segment_summaries"}, engine

    assert video_path is not None
    total_segs = len(segments)
    from shared.runtime_config import value
    if total_segs > (frozen_limit or value('REFERENCE_ANALYSIS_MODEL_CALL_LIMIT')):
        raise ValueError('完整视频分析需要的分段数超过本任务模型预算，请缩短已确认片段')
    max_shots = max(2, min(32, int(meta.get("max_shots") or 4)))
    per_seg_cap = max(2, min(3, math.ceil(max_shots / total_segs) + 1))
    if frozen_limit:
        per_seg_cap = max(per_seg_cap, math.ceil(max_shots / total_segs))
    asr_segments = meta.get("asr_segments") if isinstance(meta.get("asr_segments"), list) else []
    full_asr = str(meta.get("asr_transcript") or "")
    valid_styles = list(meta.get("valid_style_ids") or [])
    valid_presets = list(meta.get("valid_preset_ids") or [])
    meta_desc = str(meta.get("meta_desc") or "")
    title = str(meta.get("title") or "")

    _emit_progress(
        "reference_decompose",
        f"视频较长（{dur:.0f}s），正在分为 {total_segs} 段提取关键帧并解析…",
    )

    def _run_segment(idx: int, seg_start: float, seg_end: float, td: Path) -> tuple[int, float, float, dict[str, Any], str]:
        seg_dur = max(1.0, seg_end - seg_start)
        grid = None
        if frozen_limit:
            try:
                grid = _build_segment_keyframe_grid(
                    video_path, td / f"seg_{idx:02d}.jpg", seg_start, seg_end,
                    width=int(meta.get("width") or 0), height=int(meta.get("height") or 0))
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                record("discovery_source_unavailable", "reference_source", error)
        seg_mp4 = None if grid else _slice_compact_video_segment(
            video_path, td / f"seg_{idx:02d}.mp4", seg_start, seg_end)
        seg_asr = _slice_asr_for_window(asr_segments, full_asr, seg_start, seg_end, dur)
        win_label = f"第 {idx + 1}/{total_segs} 段，时间范围 {seg_start:.0f}~{seg_end:.0f} 秒"
        seg_prompt = _build_decomposition_prompt(
            title=title,
            duration_sec=seg_dur,
            max_shots=per_seg_cap,
            asr_transcript=seg_asr,
            valid_style_ids=valid_styles if idx == 0 else [],
            valid_preset_ids=valid_presets if idx == 0 else [],
            meta_desc=meta_desc if idx == 0 else "",
            min_shots=1,
            window_label=win_label,
            focus=meta.get("focus", ""),
        )
        seg_meta = {
            "analysis_step":idx, "model_call_limit":frozen_limit,
            "duration_sec": seg_dur,
            "width": min(SEGMENT_COMPACT_MAX_WIDTH, int(meta.get("width") or SEGMENT_COMPACT_MAX_WIDTH)),
            "height": int(meta.get("height") or 0),
            "fps": float(SEGMENT_COMPACT_FPS),
            "title": title,
            "asr_transcript": seg_asr,
            "max_shots": per_seg_cap,
        }
        if meta.get('profile'):
            seg_prompt += '\n个人关注点（不改变事实和规则）：\n' + meta['profile']
        parsed, engine = _decompose_single_clip(
            seg_mp4, grid, seg_prompt, seg_meta,
            max_grid_frames=6, segment_grid=grid is not None, min_shots=1, window_label=win_label,
        )
        return idx, seg_start, seg_end, parsed, engine

    seg_results: list[tuple[int, float, float, dict[str, Any], str]] = []
    seg_errors: list[tuple[int, Exception]] = []
    with tempfile.TemporaryDirectory(prefix="ref_seg_") as td:
        td_path = Path(td)
        with SearchPool(max_workers=min(MAX_VIDEO_SEGMENTS, total_segs)) as pool:
            futs = list(enumerate(pool.submit_many(
                (_run_segment,(idx,s0,s1,td_path),{}) for idx,(s0,s1) in enumerate(segments))))
            for idx, fut in futs:
                try:
                    seg_results.append(fut.result())
                except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                    seg_errors.append((idx + 1, exc))

    if seg_errors or not seg_results:
        number, cause = seg_errors[0] if seg_errors else (1, None)
        reason = "切片或文件读写失败" if isinstance(cause, (OSError, subprocess.SubprocessError)) else "解析数据不完整"
        raise OperationError(Failure("video_analysis_segment_failed", f"第 {number} 段视频{reason}",
            "result_processing", "请核对原任务，不自动重发", False, "unknown")) from cause
    try:
        return _merge_segment_decompositions(seg_results, max_shots=max_shots, total_segments=total_segs)
    except (ValueError, KeyError, TypeError, IndexError) as exc:
        raise OperationError(Failure("video_analysis_merge_failed", "各段模型已返回，但分镜数据无法合并",
            "result_processing", "请核对原结果，不自动重发", False, "completed")) from exc


def _recommend_merged_segments(shots: list[dict[str, Any]], bounds: dict[str, Any] | None) -> list[dict[str, Any]]:
    """Retain the legacy first-shot recommendation and group the rest for the current model."""
    if bounds is None:
        min_sec, max_sec, cap = 0, math.inf, 35.0
    else:
        min_sec, max_sec = bounds["min_sec"], bounds["max_sec"]
        if type(min_sec) is not int or type(max_sec) is not int or not 0 < min_sec <= max_sec:
            raise ValueError("原视频推荐时长范围无效")
        cap = min(max_sec, max(8.0, round(max_sec * 0.8, 1)))
    segments: list[dict[str, Any]] = []
    for shot in shots:
        duration = max(min_sec, min(max_sec, float(shot["duration_sec"])))
        if len(segments) < 2 or round(segments[-1]["duration_sec"] + duration, 1) > cap:
            segments.append({
                "segment_shot_id": f"shot_{len(segments) + 1:02d}",
                "role": "continuous_multi_beat" if segments else "smoke_anchor",
                "source_shot_ids": [shot["shot_id"]],
                "duration_sec": round(duration, 1),
                "continue_from_shot": segments[-1]["segment_shot_id"] if segments else None,
                "title": shot["title"],
            })
        else:
            current = segments[-1]
            current["source_shot_ids"].append(shot["shot_id"])
            current["duration_sec"] = round(current["duration_sec"] + duration, 1)
            current["title"] = (current["title"] + " → " + shot["title"])[:48]
    return segments


def _normalize_analysis_output(
    raw_vlm: dict[str, Any],
    *,
    research_ref_id: str,
    title: str,
    source_url: str,
    platform: str,
    media_ownership: str,
    duration_sec: float,
    creative_goal: str,
    max_shots: int,
    asr_transcript: str,
    engine_used: str,
    style_frame: dict[str, Any] | None,
    preview_image_path: str | None,
    user_upload_id: str | None,
    shared: dict[str, Any],
    original_duration_sec: float = 0.0,
    analyzed_window: list[float] | None = None,
    has_video_stream: bool = True,
    video_recommendation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    valid_styles = shared.get("styles") or {}
    valid_presets = shared.get("editing_presets") or {}
    rec_style = str(raw_vlm.get("recommended_style_id") or "").strip()
    if rec_style not in valid_styles:
        rec_style = ""
    rec_preset = str(raw_vlm.get("recommended_editing_preset_id") or "").strip()
    if rec_preset not in valid_presets:
        rec_preset = ""

    ar = str(raw_vlm.get("aspect_ratio") or "16:9").strip()
    if ar not in ("16:9", "9:16", "4:3", "3:4", "1:1", "21:9"):
        ar = "16:9"

    audio_profile = raw_vlm.get("audio_profile")
    if audio_profile not in _AUDIO_PROFILES:
        audio_profile = None
    motion_dep = raw_vlm.get("motion_dependency")
    if motion_dep not in _MOTION_DEPENDENCIES:
        motion_dep = None

    cast_slots: list[dict[str, str]] = []
    for idx, sl in enumerate((raw_vlm.get("detected_cast_slots") or [])[:4], start=1):
        if not isinstance(sl, dict):
            continue
        sid = str(sl.get("slot_id") or f"Slot_Lead_{chr(64 + idx)}").strip()
        cast_slots.append(
            {
                "slot_id": sid,
                "role_name": _sanitize_text(str(sl.get("role_name") or f"角色{idx}"), 24),
                "original_anchor": _sanitize_text(str(sl.get("original_anchor") or "画面主体"), 48),
            }
        )
    if not cast_slots:
        cast_slots = [{"slot_id": "Slot_Lead_A", "role_name": "核心主角", "original_anchor": "画面核心人物"}]

    scene_env = _sanitize_text(str(raw_vlm.get("scene_env") or "参考视频主体场景"), 90)
    narrative_arc = _sanitize_text(str(raw_vlm.get("narrative_arc") or ""), 140)
    staging_layout = _sanitize_text(str(raw_vlm.get("staging_layout") or ""), 140)
    leak_guards = [
        _sanitize_text(str(g), 36)
        for g in (raw_vlm.get("scene_leak_guards") or [])
        if str(g).strip()
    ][:5]
    visual_style = _sanitize_text(str(raw_vlm.get("visual_style_summary") or ""), 100)
    scene_design_prompt = _sanitize_text(str(raw_vlm.get("recommended_scene_design_prompt") or ""), 130)

    raw_shots = raw_vlm.get("shots") if isinstance(raw_vlm.get("shots"), list) else []
    norm_shots: list[dict[str, Any]] = []
    dialogue_warnings: list[str] = []
    for idx, rs in enumerate(raw_shots[:max_shots], start=1):
        if not isinstance(rs, dict):
            continue
        dur = float(rs.get("duration_sec") or 0.0)
        if dur <= 0:
            try:
                dur = float(rs.get("end_sec") or 0.0) - float(rs.get("start_sec") or 0.0)
            except (OSError, ValueError, KeyError, TypeError) as error:
                record('discovery_source_unavailable', 'reference_source', error)
                dur = 5.0
        dur = round(max(3.0, min(10.0, dur if dur > 0 else 5.0)), 1)
        cam = _sanitize_text(str(rs.get("camera_movement") or "固定中景"), 36)
        motion = _sanitize_text(str(rs.get("motion_primitive") or ""), 140)
        if cam and cam not in motion:
            motion = f"{cam}；{motion}" if motion else cam
        if not motion:
            motion = f"第 {idx} 镜核心动作展示，{cam}"
        sdetail = _sanitize_text(str(rs.get("default_scene_detail") or scene_env), 90)
        dlg = _sanitize_text(str(rs.get("dialogue_suggestion") or ""), 90)
        if dlg:
            timing = estimate_dialogue_timing(dlg, dur)
            if timing.get("overflow") and timing.get("recommended_duration_sec"):
                dur = float(timing["recommended_duration_sec"])
            if timing.get("warning"):
                dialogue_warnings.append(f"shot_{idx:02d}: {timing['warning']}")
        qc_keep = [
            _sanitize_text(str(k), 40)
            for k in (rs.get("qc_must_keep") or [])
            if str(k).strip()
        ][:3]
        if not qc_keep:
            qc_keep = ["角色外观与比例锁定", "核心动作连贯无变形"]
        dramatic_fn = _sanitize_text(str(rs.get("dramatic_function") or ""), 40)
        spatial_gaze = _sanitize_text(str(rs.get("spatial_and_gaze") or ""), 90)
        norm_shots.append(
            {
                "shot_id": f"shot_{idx:02d}",
                "index": idx,
                "title": _sanitize_text(str(rs.get("title") or f"第 {idx} 镜"), 36),
                "start_sec": round(float(rs.get("start_sec") or ((idx - 1) * dur)), 2),
                "end_sec": round(float(rs.get("end_sec") or (idx * dur)), 2),
                "duration_sec": dur,
                "camera_movement": cam,
                "motion_primitive": motion,
                "default_scene_detail": sdetail,
                "dialogue_suggestion": dlg,
                "dramatic_function": dramatic_fn,
                "spatial_and_gaze": spatial_gaze,
                "qc_must_keep": qc_keep,
                "scene_leak_guards": leak_guards,
            }
        )

    if not norm_shots:
        # Safe deterministic fallback scaffold when VLM returned no shots list
        n_def = max(2, min(3, max_shots))
        per = round(max(3.0, min(6.0, (duration_sec or 12.0) / n_def)), 1)
        for i in range(1, n_def + 1):
            norm_shots.append(
                {
                    "shot_id": f"shot_{i:02d}",
                    "index": i,
                    "title": f"参考桥段第 {i} 镜",
                    "start_sec": round((i - 1) * per, 2),
                    "end_sec": round(i * per, 2),
                    "duration_sec": per,
                    "camera_movement": "平稳中景跟拍",
                    "motion_primitive": f"平稳中景跟拍，主角完成「{title[:24]}」第 {i} 段核心互动动作",
                    "default_scene_detail": scene_env,
                    "dialogue_suggestion": "",
                    "dramatic_function": "开场建立" if i == 1 else ("包袱收尾" if i == n_def else "推进互动"),
                    "spatial_and_gaze": "",
                    "qc_must_keep": ["角色特征锁定", "动作流畅自然"],
                    "scene_leak_guards": leak_guards,
                }
            )

    # Old jobs have no model snapshot. Keep their original 35 s grouping.
    recommended_merged_segments = _recommend_merged_segments(norm_shots, video_recommendation)

    missing_hard_assets: list[str] = []
    full_dur = max(float(original_duration_sec or 0.0), float(duration_sec or 0.0))
    if media_ownership != "user_uploaded" and full_dur > MAX_PREVIEW_DURATION_SEC:
        if has_video_stream and analyzed_window:
            missing_hard_assets.append(
                f"原视频总长达 {int(round(full_dur))} 秒，本次已精读 {int(round(analyzed_window[0]))}~{int(round(analyzed_window[1]))} 秒片段并结合全片关键帧；如需精读中后段其他名场面，可指定 start_sec/end_sec 重新解析，或剪出片段后本地上传。"
            )
        elif not has_video_stream:
            missing_hard_assets.append(
                f"原视频总长达 {int(round(full_dur))} 秒，当前仅采样了全片缩略图未拉取到预览流；如需精准复刻中间某 10~20 秒名场面，可指定 start_sec/end_sec 重试或剪出片段后本地上传。"
            )
    if media_ownership != "user_uploaded" and motion_dep == "high_exact_choreography":
        missing_hard_assets.append(
            "目标视频属强动作/卡点类型：当前仅做结构拆解未绑定他人原片作为底片；若需 1:1 复刻原舞步和节奏，请上传本地原视频片段，或按当前拆解分镜走全能参考(ref2v)重拍。"
        )
    if audio_profile == "music_beat_sync" and media_ownership != "user_uploaded":
        missing_hard_assets.append("尚未绑定目标配乐音频文件，后期可使用预装情绪配乐或由用户上传目标 BGM。")

    return {
        "schema_version": "video_agent.reference_analysis/v1",
        "research_ref_id": research_ref_id,
        "created_at": _now_iso(),
        "title": title,
        "source_url": source_url,
        "platform": platform,
        "media_ownership": media_ownership,
        "user_upload_id": user_upload_id,
        "creative_goal": creative_goal,
        "duration_sec": round(float(duration_sec or 0.0), 2),
        "original_duration_sec": round(full_dur, 2),
        "analyzed_window": analyzed_window,
        "engine_used": engine_used,
        "visual_style_summary": visual_style,
        "recommended_style_id": rec_style,
        "recommended_editing_preset_id": rec_preset,
        "aspect_ratio": ar,
        "audio_profile": audio_profile,
        "motion_dependency": motion_dep,
        "asr_transcript": _sanitize_text(asr_transcript, 220),
        "detected_cast_slots": cast_slots,
        "narrative_arc": narrative_arc,
        "staging_layout": staging_layout,
        "scene_env": scene_env,
        "scene_leak_guards": leak_guards,
        "recommended_scene_design_prompt": scene_design_prompt,
        "recommended_merged_segments": recommended_merged_segments,
        **({"video_recommendation": video_recommendation} if video_recommendation else {}),
        "style_frame": style_frame,
        "preview_image_path": preview_image_path,
        "dialogue_timing_warnings": dialogue_warnings,
        "missing_hard_assets": missing_hard_assets,
        "shots": norm_shots,
    }


def _compact_analysis_brief(analysis: dict[str, Any]) -> dict[str, Any]:
    """Return a strictly compact (<=450 token) card for the lightweight main director."""
    out = {
        "stage": "analyze",
        "status": "analyzed_ready",
        "research_ref_id": analysis["research_ref_id"],
        "title": analysis["title"],
        "platform": analysis["platform"],
        "media_ownership": analysis["media_ownership"],
        "duration_sec": analysis["duration_sec"],
        "aspect_ratio": analysis["aspect_ratio"],
        "visual_style_summary": analysis["visual_style_summary"],
        "recommended_style_id": analysis["recommended_style_id"],
        "recommended_editing_preset_id": analysis["recommended_editing_preset_id"],
        "audio_profile": analysis["audio_profile"],
        "motion_dependency": analysis["motion_dependency"],
        "detected_cast_slots": analysis["detected_cast_slots"],
        "narrative_arc": analysis.get("narrative_arc") or "",
        "staging_layout": analysis.get("staging_layout") or "",
        "scene_env": analysis["scene_env"],
        "scene_leak_guards": analysis["scene_leak_guards"],
        "recommended_scene_design_prompt": analysis["recommended_scene_design_prompt"],
        "recommended_merged_segments": analysis.get("recommended_merged_segments") or [],
        "style_frame_ref": (analysis.get("style_frame") or {}).get("ref_token"),
        "preview_image_path": analysis.get("preview_image_path"),
        "missing_hard_assets": analysis["missing_hard_assets"],
        "shots_preview": [
            {
                "shot_id": s["shot_id"],
                "title": s["title"],
                "duration_sec": s["duration_sec"],
                "motion_primitive": s["motion_primitive"],
                "dialogue_suggestion": s["dialogue_suggestion"],
                **({"dramatic_function": s["dramatic_function"]} if s.get("dramatic_function") else {}),
                **({"spatial_and_gaze": s["spatial_and_gaze"]} if s.get("spatial_and_gaze") else {}),
            }
            for s in analysis["shots"]
        ],
        "next_action_rule": (
            f"已将目标视频拆解为 {len(analysis['shots'])} 镜结构化拍摄支架。"
            "请先用自然语言向用户讲清这套拍法、角色/场景安排及缺失素材提示；"
            f"用户同意方向后调用 plan_init(blueprint_id='free_create', research_ref_id='{analysis['research_ref_id']}', slots={{...}}) 一键生成结构化方案。"
        ),
    }
    if analysis.get("asr_transcript"):
        out["asr_transcript"] = analysis["asr_transcript"]
    if analysis.get("analyzed_window"):
        out["analyzed_window"] = analysis["analyzed_window"]
    return out


def _probe_reference_video(video_path: Path) -> dict[str, Any]:
    """Read stream metadata without decoding frames for a technical audit."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries",
            "format=duration:stream=codec_type,width,height,avg_frame_rate,r_frame_rate",
            "-of", "json", str(video_path),
        ],
        capture_output=True, text=True, check=True, timeout=20,
    )
    data = json.loads(result.stdout)
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    duration = (data.get("format") or {}).get("duration")
    return {
        "duration_sec": round(float(duration), 3) if duration and duration != "N/A" else 0.0,
        "width": int(video.get("width") or 0),
        "height": int(video.get("height") or 0),
        "fps": _parse_fps(video.get("avg_frame_rate")) or _parse_fps(video.get("r_frame_rate")),
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
    }


@observe
def prepare_reference_source(ref_id, *, start_sec=None, end_sec=None, http_fetcher=None):
    """Read-only media preparation, before any ASR/model request; host freezes returned bytes."""
    if start_sec is not None or end_sec is not None:
        from shared.video_analysis import window
        start_sec, end_sec = window(0 if start_sec is None else start_sec, end_sec)
    rid = str(ref_id or "").strip()
    fetch_fn = http_fetcher or _default_http_fetch
    crawler_fetcher = None if http_fetcher is None else http_fetcher
    video_path: Path | None = None
    sprite_path: Path | None = None
    gallery_first_img: Path | None = None
    title = ""
    source_url = ""
    platform = "upload"
    media_ownership = "external_reference_only"
    duration_sec = 0.0
    original_duration_sec = 0.0
    analyzed_window: list[float] | None = None
    width = 0
    height = 0
    meta_desc = ""
    user_upload_id: str | None = None
    analysis_id = ""

    if rid.startswith("upload:") or rid.startswith("upl_"):
        up = get_upload(rid)
        if up.get("kind") != "video":
            raise ValueError(f"仅支持解析视频素材，但 {rid} 的类型为 {up.get('kind')}")
        video_path = Path(up["local_path"])
        title = up.get("filename") or rid
        platform = "user_upload"
        media_ownership = "user_uploaded"
        user_upload_id = up["upload_id"]
        duration_sec = float(up.get("duration_sec") or 0.0)
        original_duration_sec = duration_sec
        width = int(up.get("width") or 0)
        height = int(up.get("height") or 0)
        analysis_id = f"ref_upl_{up['upload_id']}"
        _emit_progress("reference_analyze", f"正在解析用户上传视频《{title}》的镜头结构…")
    else:
        rec = load_research_record(rid)
        platform = str(rec.get("platform") or "unknown")
        title = str(rec.get("title") or rid)
        source_url = str(rec.get("url") or "")
        analysis_id = rid
        meta_desc = " / ".join(
            [x for x in [rec.get("desc") or "", "、".join((rec.get("tags") or [])[:5]), rec.get("music_hint") or ""] if x]
        )[:180]

        if platform == "bilibili":
            bvid = rec.get("bvid")
            cid = rec.get("cid", 0)
            page_num = rec.get("page_num", 1)
            duration_sec = float(rec.get("duration_sec") or 0.0)
            try:
                if (not isinstance(bvid, str) or not _BV_RE.fullmatch(bvid)
                        or type(page_num) is not int or page_num < 1 or type(cid) is not int or cid < 0):
                    raise _BilibiliIdentityError("所选视频或分集标识无效")
                expected = f"ref_bv_{bvid}" + (f"_p{page_num}" if page_num > 1 else "")
                if rec.get("ref_id", rid) != rid or (rid.startswith("ref_bv_") and rid != expected):
                    raise _BilibiliIdentityError("原记录与所选视频或分集不符")
                if not cid:
                    refreshed = _fetch_bilibili_view_detail(bvid, fetch_fn, page_num=page_num, require_identity=True)
                    cid = refreshed["cid"]
                    duration_sec = float(refreshed.get("duration_sec") or duration_sec)
                    title = refreshed.get("title") or title
            except ReferenceSourceError as error:
                raise OperationError(Failure(
                    "reference_source_unavailable", error.public_message + "，未能读取所选原片",
                    "reference_metadata", "请上传原视频文件，或提供可访问的原片链接。不要重复提交原任务。",
                    False, "none")) from error
            original_duration_sec = duration_sec
            if page_num > 1 and f"_p{page_num}" not in analysis_id:
                analysis_id = f"{analysis_id}_p{page_num}"

            cache_dir = RESEARCH_CACHE_DIR / bvid
            _emit_progress("reference_media", f"正在获取已确认视频《{title[:24]}》的关键帧与预览流（仅只读理解）…")
            try:
                video_path = _fetch_bilibili_preview_stream(
                    bvid,
                    cid,
                    int(round(duration_sec)),
                    cache_dir,
                    fetch_fn,
                    page_num=page_num,
                    start_sec=start_sec,
                    end_sec=end_sec,
                )
            except (OSError, ValueError, KeyError, TypeError) as error:
                record('discovery_source_unavailable', 'reference_source', error)
                video_path = None

            if video_path is None or not video_path.exists():
                video_path = None
                if end_sec is not None:
                    return _unavailable_window(analysis_id)
                try:
                    shot_info = _fetch_bilibili_videoshot(bvid, cid, cache_dir, fetch_fn)
                    if shot_info and shot_info.get("sprite_path"):
                        sprite_path = Path(shot_info["sprite_path"])
                except (OSError, ValueError, KeyError, TypeError) as error:
                    record('discovery_source_unavailable', 'reference_source', error)
                    sprite_path = None

        elif platform == "douyin":
            aweme_id = str(rec.get("aweme_id") or hashlib.sha1(source_url.encode("utf-8")).hexdigest()[:10])
            note_type = str(rec.get("note_type") or ("video" if rec.get("video_url") else "image_gallery"))
            duration_sec = float(rec.get("duration_sec") or 0.0)
            original_duration_sec = duration_sec
            video_url = str(rec.get("video_url") or "").strip()
            image_urls = list(rec.get("image_urls") or [])
            cache_dir = RESEARCH_CACHE_DIR / f"douyin_{aweme_id}"

            if not video_url and not image_urls and source_url:
                refreshed_dy = crawl_douyin_url(
                    source_url,
                    http_fetcher=crawler_fetcher,
                    url_validator=validate_public_http_url,
                )
                if refreshed_dy:
                    video_url = str(refreshed_dy.get("video_url") or "")
                    image_urls = list(refreshed_dy.get("image_urls") or [])
                    note_type = str(refreshed_dy.get("note_type") or note_type)
                    duration_sec = float(refreshed_dy.get("duration_sec") or duration_sec)
                    original_duration_sec = duration_sec

            if not video_url and not image_urls:
                return {
                    "stage": "analyze",
                    "status": "metadata_only_cannot_watch",
                    "research_ref_id": rid,
                    "platform": platform,
                    "title": title,
                    "source_url": source_url,
                    "summary": "该抖音链接未能获取到视频流或图文配图，当前仅含页面文字元信息。",
                    "missing_hard_assets": ["请引导用户保存 8~15 秒本地视频片段后上传，再走视频拆镜或原片换角。"],
                    "next_action_rule": "请诚实告知用户当前未能拉取到抖音视频流，引导本地上传视频片段，或基于文字设定做自由创作。",
                }

            if video_url and note_type != "image_gallery":
                _emit_progress("reference_media", f"正在下载已确认抖音视频《{title[:24]}》（仅只读理解）…")
                win_tag = _window_suffix(start_sec, end_sec)
                dst = cache_dir / f"{aweme_id}{win_tag}_preview.mp4"
                if dst.exists() and dst.stat().st_size > 1024:
                    video_path = dst
                else:
                    def _refresh_dy_url() -> str | None:
                        if not source_url:
                            return None
                        r = crawl_douyin_url(source_url, http_fetcher=crawler_fetcher, url_validator=validate_public_http_url)
                        return str(r.get("video_url") or "") if r else None

                    video_path = download_external_video_stream(
                        video_url,
                        dst,
                        referer="https://www.douyin.com/",
                        http_fetcher=crawler_fetcher,
                        refresh_url_fn=_refresh_dy_url,
                        max_bytes=MAX_PREVIEW_VIDEO_BYTES,
                        start_sec=start_sec,
                        end_sec=end_sec,
                        max_clip_sec=MAX_CLIP_CAPTURE_SEC,
                    )
            if video_path is None and image_urls and end_sec is None:
                _emit_progress("reference_media", f"正在抓取抖音图文《{title[:24]}》的配图拼图进行分析…")
                sprite_path, gallery_first_img = _prepare_gallery_contact_sheet(
                    image_urls, cache_dir, fetch_fn, referer="https://www.douyin.com/"
                )

        elif platform == "xiaohongshu":
            note_id = str(rec.get("note_id") or hashlib.sha1(source_url.encode("utf-8")).hexdigest()[:10])
            note_type = str(rec.get("note_type") or ("video" if rec.get("video_url") else "image_gallery"))
            duration_sec = float(rec.get("duration_sec") or 0.0)
            original_duration_sec = duration_sec
            video_url = str(rec.get("video_url") or "").strip()
            image_urls = list(rec.get("image_urls") or [])
            cache_dir = RESEARCH_CACHE_DIR / f"xhs_{re.sub(r'[^0-9A-Za-z_-]+', '_', note_id)[:24]}"

            if not video_url and not image_urls and source_url:
                refreshed_xhs = crawl_xiaohongshu_url(
                    source_url,
                    http_fetcher=crawler_fetcher,
                    url_validator=validate_public_http_url,
                )
                if refreshed_xhs.get("ok"):
                    video_url = str(refreshed_xhs.get("video_url") or "")
                    image_urls = list(refreshed_xhs.get("image_urls") or [])
                    note_type = str(refreshed_xhs.get("note_type") or note_type)
                    duration_sec = float(refreshed_xhs.get("duration_sec") or duration_sec)
                    original_duration_sec = duration_sec

            if not video_url and not image_urls:
                return {
                    "stage": "analyze",
                    "status": "metadata_only_cannot_watch",
                    "research_ref_id": rid,
                    "platform": platform,
                    "title": title,
                    "source_url": source_url,
                    "summary": "该小红书笔记未能获取到视频流或图文配图，无法进行多模态拆镜。",
                    "missing_hard_assets": ["请引导用户复制带 xsec_token 的小红书分享链接，或保存本地素材后上传。"],
                    "next_action_rule": "请诚实告知用户未能读取小红书媒体流，引导提供完整分享链接或上传本地素材。",
                }

            if video_url and note_type == "video":
                _emit_progress("reference_media", f"正在下载已确认小红书视频《{title[:24]}》（仅只读理解）…")
                win_tag = _window_suffix(start_sec, end_sec)
                dst = cache_dir / f"{note_id}{win_tag}_preview.mp4"
                if dst.exists() and dst.stat().st_size > 1024:
                    video_path = dst
                else:
                    def _refresh_xhs_url() -> str | None:
                        if not source_url:
                            return None
                        r = crawl_xiaohongshu_url(source_url, http_fetcher=crawler_fetcher, url_validator=validate_public_http_url)
                        return str(r.get("video_url") or "") if r.get("ok") else None

                    video_path = download_external_video_stream(
                        video_url,
                        dst,
                        referer=source_url or "https://www.xiaohongshu.com/",
                        http_fetcher=crawler_fetcher,
                        refresh_url_fn=_refresh_xhs_url,
                        max_bytes=MAX_PREVIEW_VIDEO_BYTES,
                        start_sec=start_sec,
                        end_sec=end_sec,
                        max_clip_sec=MAX_CLIP_CAPTURE_SEC,
                    )
            if video_path is None and image_urls and end_sec is None:
                _emit_progress("reference_media", f"正在抓取小红书图文《{title[:24]}》的配图拼图进行分析…")
                sprite_path, gallery_first_img = _prepare_gallery_contact_sheet(
                    image_urls, cache_dir, fetch_fn, referer="https://www.xiaohongshu.com/"
                )

        elif platform == "bilibili_opus" and rec.get("image_urls"):
            dyn_id = str(rec.get("dyn_id") or rid)
            cache_dir = RESEARCH_CACHE_DIR / f"opus_{re.sub(r'[^0-9A-Za-z_-]+', '_', dyn_id)[:24]}"
            _emit_progress("reference_media", f"正在抓取 B 站图文《{title[:24]}》的高清配图拼图进行分析…")
            sprite_path, gallery_first_img = _prepare_gallery_contact_sheet(
                list(rec.get("image_urls") or []), cache_dir, fetch_fn, referer="https://www.bilibili.com/"
            )

        else:
            return {
                "stage": "analyze",
                "status": "metadata_only_cannot_watch",
                "research_ref_id": rid,
                "platform": platform,
                "title": title,
                "source_url": source_url,
                "summary": f"该 {platform} 链接仅含页面文字元信息，无法拉取视频画面进行结构化拆镜。",
                "missing_hard_assets": ["请引导用户保存 8~15 秒本地视频片段后上传，再走视频拆镜或原片换角。"],
                "next_action_rule": "请诚实告知用户无法读取该平台视频流，引导本地上传视频片段，或由用户确认仅基于文字设定做自由创作。",
            }

    if video_path is None and end_sec is not None:
        return _unavailable_window(analysis_id)
    if video_path is None and sprite_path is None:
        raise RuntimeError(f"未能获取到目标视频（{rid}）的预览流或关键帧，请引导用户直接上传本地视频片段。")

    if video_path and video_path.exists():
        tech = _probe_reference_video(video_path)
        duration_sec = float(tech.get('duration_sec') or duration_sec)
        original_duration_sec = max(original_duration_sec, duration_sec)
        width, height = int(tech.get('width') or width), int(tech.get('height') or height)
        if media_ownership == 'user_uploaded' and (start_sec is not None or end_sec is not None):
            first, last = start_sec, end_sec
            if last > duration_sec:raise ValueError('解析时段超出原视频')
            from shared.runtime_config import value
            stat = video_path.stat()
            key = hashlib.sha256(f"{video_path}:{stat.st_size}:{stat.st_mtime_ns}:{first}:{last}".encode()).hexdigest()
            cropped = video_path.parent / f"clip-{key}.mp4"
            # Keep the full spatial and temporal resolution for style frames, speech and VLM.
            # The long-video analysis path can still compact its own individual segments.
            video_path = capture_video_window(cropped, [str(video_path)], first, last-first, value("MAX_UPLOAD_BYTES"))
            if video_path is None:
                raise ValueError("无法截取所选视频时段，请核对原视频和时间范围")
            duration_sec = last - first
            analyzed_window = [first, last]
        elif media_ownership != 'user_uploaded':
            first = float(start_sec or 0)
            if end_sec is not None:
                if abs(first + duration_sec - float(end_sec)) > .1:
                    raise ValueError("获取的预览与所选时段不符")
                duration_sec = float(end_sec) - first
            analyzed_window = [first, first + duration_sec]
            original_duration_sec = max(original_duration_sec, analyzed_window[1])
    return {
        'status':'prepared', 'research_ref_id':analysis_id, 'title':title, 'source_url':source_url,
        'platform':platform, 'media_ownership':media_ownership, 'duration_sec':duration_sec,
        'original_duration_sec':original_duration_sec, 'analyzed_window':analyzed_window,
        'width':width, 'height':height, 'meta_desc':meta_desc, 'user_upload_id':user_upload_id,
        'video_path':str(video_path) if video_path else None,
        'sprite_path':str(sprite_path) if sprite_path else None,
        'gallery_first_img':str(gallery_first_img) if gallery_first_img else None,
    }


def analyze_confirmed_reference(
    ref_id: str,
    user_confirmed: bool = False,
    creative_goal: str = "",
    max_shots: int = 4,
    start_sec: float | None = None,
    end_sec: float | None = None,
    *,
    http_fetcher: HttpFetcher | None = None,
    vlm_analyzer: VlmAnalyzer | None = None,
    asr_runner: AsrRunner | None = None,
    prepared: dict[str, Any] | None = None,
    profile: str = "",
    focus: str = "",
    video_recommendation: dict[str, Any] | None = None,
    model_call_limit: int | None = None,
) -> dict[str, Any]:
    """Stage 2: On-demand target video / gallery-note structural decomposition.

    Supports Bilibili (progressive + DASH + long-video window), Douyin (video & /note/ gallery),
    Xiaohongshu (video &图文 gallery), Bilibili Opus galleries, and user-uploaded videos.
    Hard-gated: raises PermissionError unless ``user_confirmed=True`` so target videos
    are NEVER downloaded or parsed before the user explicitly confirms shooting with them.
    """
    if not user_confirmed:
        raise PermissionError(
            "CONFIRMATION_REQUIRED: 必须先向用户展示阶段 1 查找到的目标视频（标题、时长与链接），"
            "待用户明确确认照该目标视频拍之后，才能以 user_confirmed=true 调用 reference_analyze。"
        )

    rid = str(ref_id or "").strip()
    if not rid:
        raise ValueError("必须提供 ref_id（来自 reference_discover 或 upload:<upload_id>）")

    fetch_fn = http_fetcher or _default_http_fetch
    crawler_fetcher = None if http_fetcher is None else http_fetcher
    vlm_fn = vlm_analyzer or _default_vlm_decompose
    asr_fn = asr_runner or transcribe_audio_local
    shots_cap = max(2, min(32, int(max_shots or 4)))
    shared = load_shared_assets()

    source = prepared or prepare_reference_source(rid, start_sec=start_sec, end_sec=end_sec, http_fetcher=http_fetcher)
    if source.get('status') != 'prepared':return source
    video_path = Path(source['video_path']) if source.get('video_path') else None
    sprite_path = Path(source['sprite_path']) if source.get('sprite_path') else None
    gallery_first_img = Path(source['gallery_first_img']) if source.get('gallery_first_img') else None
    analysis_id, title, source_url = source['research_ref_id'], source['title'], source['source_url']
    platform, media_ownership = source['platform'], source['media_ownership']
    duration_sec, original_duration_sec = source['duration_sec'], source['original_duration_sec']
    analyzed_window = source['analyzed_window']
    width, height = source['width'], source['height']
    meta_desc, user_upload_id = source['meta_desc'], source['user_upload_id']

    asr_text = ""
    asr_error = None
    asr_segments: list[dict[str, Any]] = []
    style_frame: dict[str, Any] | None = None
    preview_image_path = str(sprite_path) if sprite_path and sprite_path.exists() else None
    fps = 0.0
    if video_path and video_path.exists():
        try:
            tech = _probe_reference_video(video_path)
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            tech = {}
        duration_sec = tech.get("duration_sec") or duration_sec
        width = tech.get("width") or width
        height = tech.get("height") or height
        fps = tech.get("fps") or 0.0
        if platform == "bilibili" and (
            start_sec is not None or end_sec is not None
            or (original_duration_sec > MAX_PREVIEW_DURATION_SEC and duration_sec < original_duration_sec - 3.0)
        ):
            w_start = max(0.0, float(start_sec or 0.0))
            w_end = float(end_sec) if end_sec is not None and float(end_sec) > w_start else w_start + duration_sec
            analyzed_window = [round(w_start, 2), round(w_end, 2)]

        # Both inputs are optional and can fail independently.
        with SearchPool(max_workers=2) as pool:
            frame_future = pool.submit(
                extract_run_style_frame,
                run_id="",
                source=str(video_path),
                ratio=0.35,
                frame_id=re.sub(r"[^0-9A-Za-z_-]+", "_", f"ref_{analysis_id}")[:36],
                label=f"参考视频画风帧·{title[:20]}",
            )
            if tech.get("has_audio"):
                _emit_progress("reference_asr", "正在本地语音识别检测原片台词/人声…")
                try:
                    asr_res = pool.submit(asr_fn, video_path).result()
                except (OSError, ValueError, KeyError, TypeError) as error:
                    record('discovery_source_unavailable', 'reference_source', error)
                    asr_res = {"ok": False, "error": {"code": "asr_failed", "message": "语音识别失败", "phase": "reference_asr", "retryable": False, "side_effect_state": "none"}}
                if asr_res and not asr_res.get("ok"):
                    asr_error = asr_res.get("error") or {"code": "asr_failed", "phase": "reference_asr", "retryable": False, "side_effect_state": "none"}
                    record('discovery_source_unavailable', 'reference_asr', ValueError(str(asr_error.get('code', 'asr_failed'))))
                    _emit_progress('reference_asr', '语音识别未完成，本次仅分析画面', error=asr_error)
                if asr_res and asr_res.get("ok") and asr_res.get("text"):
                    asr_text = str(asr_res["text"]).strip()
                    if isinstance(asr_res.get("segments"), list):
                        asr_segments = list(asr_res["segments"])
            try:
                style_frame = frame_future.result()
            except (OSError, ValueError, KeyError, TypeError) as error:
                record('discovery_source_unavailable', 'reference_source', error)
                style_frame = None
        if style_frame and style_frame.get("local_path"):
            preview_image_path = str(style_frame["local_path"])
            if platform == "bilibili":
                # Retain an image fallback for analyzers without downloading a sprite.
                sprite_path = Path(preview_image_path)
    elif gallery_first_img and gallery_first_img.exists():
        preview_image_path = str(gallery_first_img.resolve())

    valid_style_ids = list((shared.get("styles") or {}).keys())
    valid_preset_ids = list((shared.get("editing_presets") or {}).keys())
    prompt = _build_decomposition_prompt(
        title=title,
        duration_sec=duration_sec,
        max_shots=shots_cap,
        asr_transcript=asr_text,
        valid_style_ids=valid_style_ids,
        valid_preset_ids=valid_preset_ids,
        meta_desc=meta_desc,
        focus=focus if video_recommendation else "",
    )

    if profile:
        from shared.agent_policy import prompt_bytes
        prompt_bytes(profile)
        prompt += "\n个人关注点（仅作分析关注，不改变原片事实、权限或输出协议）：\n" + profile
    _emit_progress("reference_decompose", "正在进行多模态结构化分镜拆解…")
    raw_vlm, engine_used = vlm_fn(
        video_path,
        sprite_path,
        prompt,
        {
            "duration_sec": duration_sec,
            "width": width,
            "height": height,
            "fps": fps,
            "title": title,
            "asr_transcript": asr_text,
            "asr_segments": asr_segments,
            "max_shots": shots_cap,
            "valid_style_ids": valid_style_ids,
            "valid_preset_ids": valid_preset_ids,
            "meta_desc": meta_desc,
            "profile": profile,
            "focus": focus if video_recommendation else "",
            "model_call_limit": model_call_limit if video_recommendation else None,
        },
    )

    try:
        analysis = _normalize_analysis_output(
            raw_vlm,
            research_ref_id=analysis_id,
            title=title,
            source_url=source_url,
            platform=platform,
            media_ownership=media_ownership,
            duration_sec=duration_sec,
            creative_goal=creative_goal,
            max_shots=shots_cap,
            asr_transcript=asr_text,
            engine_used=engine_used,
            style_frame=style_frame,
            preview_image_path=preview_image_path,
            user_upload_id=user_upload_id,
            shared=shared,
            original_duration_sec=original_duration_sec,
            analyzed_window=analyzed_window,
            has_video_stream=bool(video_path and video_path.exists()),
            video_recommendation=video_recommendation,
        )
        offset = float(analyzed_window[0]) if analyzed_window else 0.0
        observed = raw_vlm.get('shots')
        if not isinstance(observed,list) or not 1<=len(observed)<=32:
            raise OperationError(Failure('video_analysis_observations_invalid','原模型没有返回有界镜头事实',
                'result_processing','原响应已保留，不自动重发',False,'completed'))
        observed_shots = []
        for index,shot in enumerate(observed):
            if not isinstance(shot,dict):raise ValueError('Invalid observed shot')
            if video_path is None:
                observed_shots.append({key:val for key,val in shot.items()
                                       if key not in {'start_sec','end_sec','duration_sec'}})
                continue
            first,last = shot.get('start_sec'),shot.get('end_sec')
            if (any(type(item) not in (int,float) or not math.isfinite(item) for item in (first,last))
                    or not 0<=first<last<=duration_sec+0.25):
                raise OperationError(Failure('video_analysis_observation_window','原模型镜头时间不在实际解析片段内',
                    'result_processing','原响应已保留，不猜测时间或重发',False,'completed'))
            observed_shots.append({**shot,'shot_id':shot.get('shot_id') or f'shot_{index+1:02d}',
                                  'start_sec':round(first+offset,3),'end_sec':round(last+offset,3)})
        if vlm_analyzer is None and raw_vlm.get('segment_summaries'):
            analysis['segment_summaries'] = [dict(segment) for segment in raw_vlm['segment_summaries']]
        for shot in analysis['shots'] + analysis.get('segment_summaries', []):
            shot['start_sec'] = round(shot['start_sec']+offset,3)
            shot['end_sec'] = round(shot['end_sec']+offset,3)
        analysis['observed_shots'] = observed_shots
        analysis['asr_full_transcript'] = asr_text
        analysis['asr_segments'] = [{**segment,**{key:round(segment[key]+offset,3) for key in ('start','end')
            if type(segment.get(key)) in (int,float)}} for segment in asr_segments]
        analysis['source_video_path'] = str(video_path) if video_path else None
        from shared.runtime_config import value
        if len(json.dumps(analysis, ensure_ascii=False).encode()) > value('VIDEO_ANALYSIS_ARTIFACT_BYTES'):
            raise OperationError(Failure('video_analysis_artifact_limit', '原解析超过归档字节上限',
                'result_processing', '原模型结果已保留，不自动重发', False, 'completed'))
        if asr_error:
            analysis["asr_error"] = asr_error
    except (ValueError, KeyError, TypeError) as error:
        raise OperationError(Failure('video_analysis_result_invalid', '原模型结果不能构成有效解析事实',
            'result_processing', '原响应已保留，不自动重发', False, 'completed')) from error
    try:
        _save_research_record(analysis_id, analysis, suffix=".analysis.json")
        brief = _compact_analysis_brief(analysis)
        if asr_error:
            brief["asr_error"] = asr_error
        return brief
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise OperationError(Failure('video_analysis_local_archive_failed', '原解析已返回，但本地归档失败',
            'result_processing', '原模型结果已保留，不自动重发', False, 'completed')) from error

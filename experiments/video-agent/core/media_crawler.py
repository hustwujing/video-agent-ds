"""Server-ready pure-HTTP platform crawlers & visual reference retrieval (zero local browser, stdlib-only).

Supports:
- Bilibili:
  * WBI-signed native video search (`search_type=video`) & article/opus search (`search_type=article`)
  * Opus / dynamic / article crawling (`/opus/<id>`, `t.bilibili.com/<id>`, `/read/cv<id>`) -> text + HD images
  * Progressive MP4 + DASH (`fnval=4048`) stream download & bounded segment capture for long videos
- Douyin (reusing proven `ai-tool` promotion crawler protocol):
  * Short-link resolution (`v.douyin.com`), device-pool rotation (`data/douyin_devices.json`),
    X-Gorgon signature request + `aweme.snssdk.com/aweme/v1/aweme/detail/`
  * Mobile share-page (`iesdouyin.com/share/video/...` `_ROUTER_DATA`) fallback
  * Video cover, stream URLs, music metadata, tags, and `/note/` image galleries
- Xiaohongshu (reusing proven `ai-tool` promotion crawler protocol):
  * Short-link resolution (`xhslink.com`) with browser navigation headers
  * `window.__INITIAL_STATE__` extraction -> metadata, `imageList` cover/gallery images, `video.media.stream`
- Web / Character Visual Search & Webpage Media Extraction:
  * Pure-HTTP Bing CN Image Search (`cn.bing.com/images/async`) & 360 Image Search (`image.so.com/j`)
  * Pure-stdlib HTML `og:image` / `twitter:image` / content `<img>` & `<video>` extractor
  * Zero-dependency PNG/JPEG/WEBP/GIF header dimension parser & FFmpeg gallery contact-sheet builder

All network requests accept injectable ``http_fetcher`` / ``post_fetcher`` callables for deterministic
offline unit tests and support optional server-side egress proxy via ``VIDEO_AGENT_CRAWLER_PROXY`` or
``PROMOTION_CRAWLER_PROXY``.
"""

from __future__ import annotations

import gzip
from itertools import islice
from .search_runtime import check_wave
import hashlib
import html as html_lib
import json
import math
import os
import random
import re
import secrets
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from shared.discovery_diagnostics import ReferenceSourceError, bilibili_search_blocked, record
from shared.reference_response import ResponseDiagnostic
from shared.http_read import decode_body, read_body
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

HttpFetcher = Callable[[str, dict[str, str], int, int], tuple[int, dict[str, str], bytes, str]]
HttpPoster = Callable[[str, dict[str, str], dict[str, str], int], tuple[int, bytes]]
UrlValidator = Callable[[str], str]

DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
MOBILE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
)
DOUYIN_ANDROID_UA = (
    "com.ss.android.ugc.aweme/990 (Linux; U; Android 10; zh_CN; "
    "MI 8; Build/QKQ1.190828.002; Cronet/77.0.3844.0)"
)

XHS_NAV_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,"
        "image/avif,image/webp,*/*;q=0.8"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Upgrade-Insecure-Requests": "1",
}

BILIBILI_API_HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.bilibili.com/",
    "User-Agent": DESKTOP_UA,
}

_OPUS_DETAIL_FEATURES = (
    "onlyfansVote,onlyfansAssetsV2,decorationCard,htmlNewStyle,ugcDelete,"
    "editable,opusPrivateVisible,tribeeEdit,avatarAutoTheme,avatarTypeOpus"
)

_WBI_MIXIN_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
]

_FALLBACK_DOUYIN_DEVICES: tuple[dict[str, str], ...] = (
    {"device_id": "4246744890643467", "install_id": "4246744890647563"},
    {"device_id": "24622328989140", "install_id": "24622328993236"},
    {"device_id": "3631020467325147", "install_id": "3631020467329243"},
    {"device_id": "3754165770427050", "install_id": "3754165770431146"},
    {"device_id": "3613428281804971", "install_id": "3613428281809067"},
    {"device_id": "763494142601882", "install_id": "763494142605978"},
    {"device_id": "411650421966394", "install_id": "411650421970490"},
    {"device_id": "3930087630388131", "install_id": "3930087630392227"},
    {"device_id": "4018048561582891", "install_id": "4018048561586987"},
    {"device_id": "2153276841402585", "install_id": "2153276841406681"},
)

_DOUYIN_DEVICE_POOL_PATH = Path(__file__).resolve().parent / "data" / "douyin_devices.json"
_DEFAULT_XGORGON_URL = "http://212.64.20.60:10002/dy/xgorgon"
_DEFAULT_XGORGON_KEY = "41b07494-49d5-4fa5-8d4c-54563e8772ea"

_TRUSTED_MEDIA_CDN_SUFFIXES = (
    ".bilivideo.com",
    ".bilivideo.cn",
    ".hdslb.com",
    ".biliapi.net",
    ".douyinvod.com",
    ".douyinpic.com",
    ".douyin.com",
    ".iesdouyin.com",
    ".bytedance.com",
    ".byteimg.com",
    ".ibytedtos.com",
    ".zjcdn.com",
    ".xhscdn.com",
    ".xiaohongshu.com",
)

_IMG_NOISE_PATTERNS = (
    "favicon",
    "sprite",
    "avatar",
    "face/",
    "bfs/face/",
    "bfs/garb/",
    "bfs/sycp/",
    "bfs/activity-plat/",
    "bfs/new_dyn/banner/",
    "logo",
    "qrcode",
    "qr_code",
    "emoji",
    "badge",
    "placeholder",
    "loading",
    "spinner",
    "pixel.gif",
    "1x1",
    "blank.png",
    "spacer",
    "doubleclick",
    "googlesyndication",
)

_WBI_CACHE_LOCK = threading.Lock()
_WBI_CACHE: dict[str, Any] = {"ts": 0.0, "buvid3": "", "img_key": "", "sub_key": ""}
_WBI_CACHE_TTL_SEC = 1800.0
from .loader import RUNS_ROOT
_WBI_CACHE_PATH = RUNS_ROOT / "_research" / "cache" / "wbi_context.json"


def _load_disk_wbi_cache(now: float) -> tuple[str, str, str] | None:
    try:
        if not _WBI_CACHE_PATH.is_file() or _WBI_CACHE_PATH.is_symlink() or _WBI_CACHE_PATH.stat().st_size > 4096:
            return None
        data = json.loads(_WBI_CACHE_PATH.read_text(encoding="utf-8"))
        ts = float(data.get("ts") or 0.0)
        img_key = str(data.get("img_key") or "").strip()
        sub_key = str(data.get("sub_key") or "").strip()
        buvid3 = str(data.get("buvid3") or "").strip()
        if (re.fullmatch(r"[A-Za-z0-9]{1,128}", img_key) and re.fullmatch(r"[A-Za-z0-9]{1,128}", sub_key)
                and len(buvid3) <= 128 and 0 <= now - ts < _WBI_CACHE_TTL_SEC):
            return buvid3, img_key, sub_key
    except Exception:
        return None
    return None


def _save_disk_wbi_cache(ts: float, buvid3: str, img_key: str, sub_key: str) -> None:
    tmp = None
    try:
        _WBI_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = _WBI_CACHE_PATH.with_name(f".wbi_context.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
        tmp.write_text(
            json.dumps({"ts": ts, "buvid3": buvid3, "img_key": img_key, "sub_key": sub_key}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, _WBI_CACHE_PATH)
    except (OSError, ValueError, TypeError):
        pass
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)

_RETRYABLE_HTTP_STATUSES = {403, 408, 429, 500, 502, 503, 504}


# ---------------------------------------------------------------------------
# Configuration & URL helpers
# ---------------------------------------------------------------------------


def get_crawler_proxy() -> str:
    return (
        os.environ.get("VIDEO_AGENT_CRAWLER_PROXY")
        or os.environ.get("PROMOTION_CRAWLER_PROXY")
        or ""
    ).strip()


def get_bilibili_cookie() -> str:
    return (
        os.environ.get("BILIBILI_CRAWLER_COOKIE")
        or os.environ.get("XIAOZHAN_INCENTIVE_BILIBILI_COOKIE")
        or ""
    ).strip()


def get_douyin_xgorgon_config() -> tuple[str, str]:
    if os.environ.get("DOUYIN_XGORGON_DISABLED", "").strip().lower() in ("1", "true", "yes"):
        return "", ""
    url = (os.environ.get("DOUYIN_XGORGON_URL") or _DEFAULT_XGORGON_URL).strip()
    key = (os.environ.get("DOUYIN_XGORGON_KEY") or _DEFAULT_XGORGON_KEY).strip()
    return url, key


def normalize_http_url(url: str) -> str:
    s = str(url or "").replace("\\u0026", "&").replace("\\/", "/").strip()
    if not s:
        return ""
    if s.startswith("//"):
        return "https:" + s
    if s.startswith("http://"):
        # Upgrade known HTTPS-capable media CDNs to https
        host = (urllib.parse.urlparse(s).hostname or "").lower()
        if any(host.endswith(suf) for suf in (".hdslb.com", ".xhscdn.com", ".douyinpic.com", ".zhimg.com")):
            return "https://" + s[len("http://") :]
    return s


def is_trusted_media_cdn(url: str) -> bool:
    try:
        p = urllib.parse.urlparse(str(url or "").strip())
    except Exception:
        return False
    if p.scheme not in ("http", "https"):
        return False
    host = (p.hostname or "").lower()
    return any(host == suf.lstrip(".") or host.endswith(suf) for suf in _TRUSTED_MEDIA_CDN_SUFFIXES)


def _strip_html_tags(text: str) -> str:
    s = html_lib.unescape(str(text or ""))
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", s).strip()


def _parse_count(value: Any) -> int:
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return max(0, int(value))
    s = str(value).strip().replace(",", "")
    if not s:
        return 0
    mult = 1
    if s.endswith("万"):
        mult, s = 10_000, s[:-1]
    elif s.endswith("亿"):
        mult, s = 100_000_000, s[:-1]
    try:
        val = float(s)
        return max(0, int(val * mult)) if math.isfinite(val) else 0
    except ValueError:
        return 0


def _duration_seconds(*values: Any) -> int:
    for v in values:
        if v is None or isinstance(v, bool):
            continue
        if isinstance(v, str):
            s = v.strip()
            if not s:
                continue
            if ":" in s:
                parts = s.split(":")
                try:
                    nums = [int(float(p)) for p in parts]
                    if len(nums) == 2:
                        return max(0, nums[0] * 60 + nums[1])
                    if len(nums) == 3:
                        return max(0, nums[0] * 3600 + nums[1] * 60 + nums[2])
                except ValueError:
                    continue
            try:
                num = float(s)
            except ValueError:
                continue
        elif isinstance(v, (int, float)):
            num = float(v)
        else:
            continue
        if not math.isfinite(num) or num <= 0:
            continue
        if num >= 1000:
            num = num / 1000.0
        return max(0, int(math.ceil(num)))
    return 0


# ---------------------------------------------------------------------------
# Zero-dependency image format & pixel dimension parser
# ---------------------------------------------------------------------------


def detect_image_ext(raw: bytes) -> str | None:
    if not raw or len(raw) < 12:
        return None
    sig = raw[:12]
    if sig.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if sig.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if sig.startswith(b"RIFF") and sig[8:12] == b"WEBP":
        return ".webp"
    if sig.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    return None


def parse_image_dimensions(raw: bytes) -> tuple[int, int]:
    """Parse (width, height) from PNG / JPEG / WEBP / GIF headers using Python stdlib only."""
    if not raw or len(raw) < 16:
        return (0, 0)
    # PNG
    if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) >= 24:
        try:
            w, h = struct.unpack(">II", raw[16:24])
            return (int(w), int(h))
        except struct.error:
            return (0, 0)
    # GIF
    if raw.startswith((b"GIF87a", b"GIF89a")) and len(raw) >= 10:
        try:
            w, h = struct.unpack("<HH", raw[6:10])
            return (int(w), int(h))
        except struct.error:
            return (0, 0)
    # WEBP
    if raw.startswith(b"RIFF") and raw[8:12] == b"WEBP" and len(raw) >= 30:
        chunk = raw[12:16]
        try:
            if chunk == b"VP8 " and len(raw) >= 30:
                w = struct.unpack("<H", raw[26:28])[0] & 0x3FFF
                h = struct.unpack("<H", raw[28:30])[0] & 0x3FFF
                return (int(w), int(h))
            if chunk == b"VP8L" and len(raw) >= 25:
                bits = struct.unpack("<I", raw[21:25])[0]
                w = (bits & 0x3FFF) + 1
                h = ((bits >> 14) & 0x3FFF) + 1
                return (int(w), int(h))
            if chunk == b"VP8X" and len(raw) >= 30:
                w = 1 + int.from_bytes(raw[24:27], "little")
                h = 1 + int.from_bytes(raw[27:30], "little")
                return (int(w), int(h))
        except struct.error:
            return (0, 0)
    # JPEG
    if raw.startswith(b"\xff\xd8"):
        i = 2
        n = len(raw)
        while i + 4 <= n:
            if raw[i] != 0xFF:
                i += 1
                continue
            while i < n and raw[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = raw[i]
            i += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", raw[i : i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            # SOF0..SOF3, SOF5..SOF7, SOF9..SOF11, SOF13..SOF15
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if i + 7 <= n:
                    h, w = struct.unpack(">HH", raw[i + 3 : i + 7])
                    return (int(w), int(h))
                break
            i += seg_len
    return (0, 0)


# ---------------------------------------------------------------------------
# Pure-stdlib HTTP helpers with gzip & optional proxy
# ---------------------------------------------------------------------------


def _build_urllib_opener(
    *,
    url_validator: UrlValidator | None = None,
    allow_trusted_cdn: bool = False,
    use_proxy: bool = True,
) -> urllib.request.OpenerDirector:
    handlers: list[Any] = []
    if use_proxy:
        proxy = get_crawler_proxy()
        if proxy:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))

    if url_validator is not None:

        class _RedirectGuard(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
                abs_url = urllib.parse.urljoin(req.full_url, newurl)
                if not (allow_trusted_cdn and is_trusted_media_cdn(abs_url)):
                    url_validator(abs_url)
                return super().redirect_request(req, fp, code, msg, headers, abs_url)

        handlers.append(_RedirectGuard())

    return urllib.request.build_opener(*handlers)


def http_get_bytes(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = 12,
    max_bytes: int = 4 * 1024 * 1024,
    *,
    url_validator: UrlValidator | None = None,
    allow_trusted_cdn: bool = False,
    use_proxy: bool = True,
) -> tuple[int, dict[str, str], bytes, str]:
    target = str(url or "").strip()
    if url_validator is not None and not (allow_trusted_cdn and is_trusted_media_cdn(target)):
        target = url_validator(target)
    hdrs = {"User-Agent": DESKTOP_UA, "Accept-Encoding": "gzip", **(headers or {})}
    req = urllib.request.Request(target, headers=hdrs, method="GET")
    opener = _build_urllib_opener(
        url_validator=url_validator,
        allow_trusted_cdn=allow_trusted_cdn,
        use_proxy=use_proxy,
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            if url_validator is not None and not (allow_trusted_cdn and is_trusted_media_cdn(final_url)):
                url_validator(final_url)
            raw = decode_body(read_body(resp, max_bytes, timeout), max_bytes)
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return int(resp.status), resp_headers, raw, final_url
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else [])}
        return int(exc.code), resp_headers, b"", target


def http_post_form(
    url: str,
    form_data: dict[str, str],
    headers: dict[str, str] | None = None,
    timeout: int = 10,
) -> tuple[int, bytes]:
    """POST application/x-www-form-urlencoded without crawler proxy (used for internal signing services)."""
    encoded = urllib.parse.urlencode(form_data).encode("utf-8")
    hdrs = {
        "User-Agent": DESKTOP_UA,
        "Content-Type": "application/x-www-form-urlencoded",
        **(headers or {}),
    }
    req = urllib.request.Request(url, data=encoded, headers=hdrs, method="POST")
    # Explicitly bypass system/crawler proxies for direct signing endpoint
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read() if exc.fp else b""


def _maybe_gunzip(raw: bytes) -> bytes:
    return decode_body(raw, 4 * 1024 * 1024)


# ---------------------------------------------------------------------------
# Bilibili WBI Search + Opus/Article + DASH Stream Crawler
# ---------------------------------------------------------------------------


def sign_bilibili_wbi(params: dict[str, Any], img_key: str, sub_key: str, *, wts: int | None = None) -> str:
    orig = (img_key or "") + (sub_key or "")
    if len(orig) < 64:
        return urllib.parse.urlencode(params)
    mixin_key = "".join(orig[i] for i in _WBI_MIXIN_TAB)[:32]
    signed: dict[str, str] = {}
    merged = {**params, "wts": int(wts if wts is not None else round(time.time()))}
    for k in sorted(merged.keys()):
        v = re.sub(r"[!'()*]", "", str(merged[k]))
        signed[str(k)] = v
    query = urllib.parse.urlencode(signed)
    w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    signed["w_rid"] = w_rid
    return urllib.parse.urlencode(signed)


def _bilibili_source_failure(stage, reason, *, status=None, api_code=None, diagnostic=None, cause=None):
    """Preserve a bounded source failure, without URLs, queries or response text."""
    import logging
    from shared import telemetry
    error = ReferenceSourceError(stage, reason, status=status, api_code=api_code,
                                 diagnostic=diagnostic.snapshot(cause) if diagnostic else None)
    record('discovery_source_unavailable', 'bilibili_' + stage, error)
    telemetry.event('reference.search_outcome', level=logging.ERROR, stage=stage,
                    reason=reason, outcome='unavailable', error_code='reference_source_unavailable',
                    error_phase='reference_metadata', side_effect_state='none', retry_limit=0,
                    response_diagnostic=error.diagnostic, **error.data)


def _bilibili_search_json(fetch, url, headers, stage, *, router=False):
    from shared.bili_search import DiscoveryError, bvid
    diagnostic = ResponseDiagnostic()
    try:
        status, _headers, raw, _url = fetch(url, headers, 6, 2 * 1024 * 1024)
        diagnostic.received(status, _headers, raw)
        if status != 200:
            _bilibili_source_failure(stage, 'http_non200', status=status, diagnostic=diagnostic)
            return []
        data = diagnostic.decode(raw)
        code = data.get('code')
        diagnostic.phase('api_code')
        if type(code) is not int:
            raise ValueError('Invalid API result code')
        if code != 0:
            _bilibili_source_failure(stage, 'api_rejected', api_code=code, diagnostic=diagnostic)
            return []
        diagnostic.phase('result')
        payload = data.get('data')
        if (isinstance(payload, dict) and len(payload) == 1
                and isinstance(payload.get('v_voucher'), str) and payload['v_voucher'].strip()):
            # A verification challenge is neither an empty page nor a retry grant.
            _bilibili_source_failure(stage, 'verification_required', diagnostic=diagnostic)
            return []
        items = data['result'] if router else data['data']['result']
        if not isinstance(items, list):
            raise ValueError('Invalid API result list')
        if router:
            for item in items:
                if not isinstance(item, dict) or item.get('type') != stage.removesuffix('_search'):
                    raise ValueError('Unexpected Bilibili search hit')
                if stage == 'video_search':
                    item['bvid'] = bvid(item['aid'])
                elif not str(item.get('id', '')).isdigit():
                    raise ValueError('Missing article id')
            from shared import telemetry
            telemetry.event('reference.pre_search', stage=stage, hits=len(items))
        return items
    except DiscoveryError as error:
        _bilibili_source_failure(stage, 'discovery_unavailable', diagnostic=diagnostic, cause=error)
    except (OSError, EOFError, zlib.error, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        reason = 'transport_error' if isinstance(error, OSError) and diagnostic.fields['parse_phase'] == 'transport' else 'invalid_response'
        _bilibili_source_failure(stage, reason, diagnostic=diagnostic, cause=error)
    return []


def _get_bilibili_wbi_context(
    http_fetcher: HttpFetcher | None = None,
    *,
    use_cache: bool = True,
) -> tuple[str, str, str]:
    """Return (buvid3, img_key, sub_key) for Bilibili WBI search APIs."""
    now = time.time()
    if use_cache and http_fetcher is None:
        with _WBI_CACHE_LOCK:
            if (
                _WBI_CACHE["img_key"]
                and _WBI_CACHE["sub_key"]
                and (now - float(_WBI_CACHE["ts"])) < _WBI_CACHE_TTL_SEC
            ):
                return (
                    str(_WBI_CACHE["buvid3"]),
                    str(_WBI_CACHE["img_key"]),
                    str(_WBI_CACHE["sub_key"]),
                )
            disk_hit = _load_disk_wbi_cache(now)
            if disk_hit:
                d_buvid3, d_img, d_sub = disk_hit
                _WBI_CACHE.update({"ts": now, "buvid3": d_buvid3, "img_key": d_img, "sub_key": d_sub})
                return d_buvid3, d_img, d_sub

    fetch = http_fetcher or (lambda u, h, t, m: http_get_bytes(u, h, t, m, allow_trusted_cdn=True))
    buvid3 = ""
    img_key = ""
    sub_key = ""
    cookie_env = get_bilibili_cookie()

    diagnostic = ResponseDiagnostic()
    try:
        st, _h, raw, _u = fetch(
            "https://api.bilibili.com/x/frontend/finger/spi",
            {"Referer": "https://www.bilibili.com/"},
            5,
            512 * 1024,
        )
        diagnostic.received(st, _h, raw)
        if st == 200:
            j = diagnostic.decode(raw)
            diagnostic.phase('bootstrap_data')
            buvid3 = str(((j.get("data") or {}).get("b_3")) or "").strip()
            diagnostic.phase('bootstrap_id')
            if not buvid3:
                _bilibili_source_failure('bootstrap', 'invalid_response', diagnostic=diagnostic)
        else:
            _bilibili_source_failure('bootstrap', 'http_non200' if st != 200 else 'invalid_response',
                                     status=st if st != 200 else None, diagnostic=diagnostic)
    except (OSError, EOFError, zlib.error, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        reason = 'transport_error' if isinstance(error, OSError) and diagnostic.fields['parse_phase'] == 'transport' else 'invalid_response'
        _bilibili_source_failure('bootstrap', reason, diagnostic=diagnostic, cause=error)
    if not buvid3:
        buvid3 = f"{uuid.uuid4().hex}infoc"

    cookie_hdr = cookie_env
    if "buvid3=" not in cookie_hdr:
        cookie_hdr = f"{cookie_hdr}; buvid3={buvid3}" if cookie_hdr else f"buvid3={buvid3}"

    diagnostic = ResponseDiagnostic()
    try:
        st, _h, raw, _u = fetch(
            "https://api.bilibili.com/x/web-interface/nav",
            {"Referer": "https://www.bilibili.com/", "Cookie": cookie_hdr},
            5,
            512 * 1024,
        )
        diagnostic.received(st, _h, raw)
        if st == 200:
            j = diagnostic.decode(raw)
            diagnostic.phase('nav_data')
            wbi = ((j.get("data") or {}).get("wbi_img")) or {}
            diagnostic.phase('nav_keys')
            img_u = str(wbi.get("img_url") or "")
            sub_u = str(wbi.get("sub_url") or "")
            if img_u and sub_u:
                img_key = img_u.rsplit("/", 1)[-1].split(".", 1)[0]
                sub_key = sub_u.rsplit("/", 1)[-1].split(".", 1)[0]
            if not img_key or not sub_key:
                code = j.get('code')
                if type(code) is int and code != 0:
                    _bilibili_source_failure('nav', 'api_rejected', api_code=code, diagnostic=diagnostic)
                else:
                    _bilibili_source_failure('nav', 'missing_keys', diagnostic=diagnostic)
        else:
            _bilibili_source_failure('nav', 'http_non200' if st != 200 else 'invalid_response',
                                     status=st if st != 200 else None, diagnostic=diagnostic)
    except (OSError, EOFError, zlib.error, ValueError, KeyError, TypeError, AttributeError, RecursionError) as error:
        reason = 'transport_error' if isinstance(error, OSError) and diagnostic.fields['parse_phase'] == 'transport' else 'invalid_response'
        _bilibili_source_failure('nav', reason, diagnostic=diagnostic, cause=error)
        img_key, sub_key = "", ""

    if use_cache and http_fetcher is None and img_key and sub_key:
        with _WBI_CACHE_LOCK:
            _WBI_CACHE.update({"ts": now, "buvid3": buvid3, "img_key": img_key, "sub_key": sub_key})
        _save_disk_wbi_cache(now, buvid3, img_key, sub_key)
    return buvid3, img_key, sub_key


def _bilibili_cookie_header(buvid3: str) -> str:
    cookie_env = get_bilibili_cookie()
    if "buvid3=" in cookie_env:
        return cookie_env
    return f"{cookie_env}; buvid3={buvid3}" if cookie_env else f"buvid3={buvid3}"


def _search_hits(kind, kw, page, limit, http_fetcher):
    from shared import bili_search
    stage = kind + '_search'
    size = 12 if kind == 'video' else 10
    if bili_search.environment():
        def fetch_router(*_):
            return bili_search.fetch(kind, kw, page, min(size, limit))
        return _bilibili_search_json(fetch_router, '', {}, stage, router=True)
    fetch = http_fetcher or (lambda u, h, t, m: http_get_bytes(u, h, t, m, allow_trusted_cdn=True))
    buvid3, img_key, sub_key = _get_bilibili_wbi_context(http_fetcher=http_fetcher, use_cache=(http_fetcher is None))
    if not img_key or not sub_key:
        return []
    qs = sign_bilibili_wbi(
        {"search_type": kind, "keyword": kw, "page": max(1, int(page)), "page_size": max(3, min(size, limit))},
        img_key,
        sub_key,
    )
    api_url = f"https://api.bilibili.com/x/web-interface/wbi/search/type?{qs}"
    return _bilibili_search_json(fetch, api_url, {
        "Referer": "https://search.bilibili.com/", "Origin": "https://search.bilibili.com",
        "Cookie": _bilibili_cookie_header(buvid3),
    }, stage)


def search_bilibili_videos(
    keyword: str,
    *,
    limit: int = 6,
    page: int = 1,
    http_fetcher: HttpFetcher | None = None,
) -> list[dict[str, Any]]:
    """Server-side pure-HTTP Bilibili video search via WBI API (returns real BVs + covers)."""
    from shared.discovery_contract import integer, MAX_PAGE
    limit = integer(limit, 'limit', 1, 16)
    page = integer(page, 'page', 1, MAX_PAGE)

    kw = str(keyword or "").strip()
    if not kw or bilibili_search_blocked():
        return []
    items = _search_hits('video', kw, page, limit, http_fetcher)
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        bvid = str(it.get("bvid") or "").strip()
        if not bvid or bvid in seen:
            continue
        seen.add(bvid)
        title = _strip_html_tags(it.get("title") or "")
        desc = _strip_html_tags(it.get("description") or "")
        pic = normalize_http_url(str(it.get("pic") or ""))
        tags_raw = str(it.get("tag") or "")
        tags = [t.strip() for t in tags_raw.split(",") if t.strip()][:8]
        out.append(
            {
                "bvid": bvid,
                "cid": 0,
                "page_num": 1,
                "part_title": "",
                "title": title[:120],
                "duration_sec": _duration_seconds(it.get("duration")),
                "owner": str(it.get("author") or "").strip(),
                "tname": str(it.get("typename") or "").strip(),
                "desc": desc[:180],
                "tags": tags,
                "pic": pic,
                "pages_count": 1,
                "view_count": _parse_count(it.get("play")),
                "like_count": _parse_count(it.get("like")),
                "url": f"https://www.bilibili.com/video/{bvid}/",
            }
        )
        if len(out) >= limit:
            break
    return out


def search_bilibili_articles(
    keyword: str,
    *,
    limit: int = 5,
    page: int = 1,
    http_fetcher: HttpFetcher | None = None,
) -> list[dict[str, Any]]:
    """Search Bilibili articles/opus posts (often containing clean 1024x1024 character art sheets)."""
    from shared.discovery_contract import integer, MAX_PAGE
    limit = integer(limit, 'limit', 1, 16)
    page = integer(page, 'page', 1, MAX_PAGE)

    kw = str(keyword or "").strip()
    if not kw or bilibili_search_blocked():
        return []
    items = _search_hits('article', kw, page, limit, http_fetcher)
    out: list[dict[str, Any]] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        cv_id = str(it.get("id") or "").strip()
        if not cv_id:
            continue
        title = _strip_html_tags(it.get("title") or "")
        desc = _strip_html_tags(it.get("desc") or "")
        imgs = [
            normalize_http_url(u)
            for u in (it.get("image_urls") or [])
            if isinstance(u, str)
            and normalize_http_url(u).startswith("http")
            and "bfs/new_dyn/banner/" not in normalize_http_url(u).lower()
        ]
        out.append(
            {
                "cv_id": cv_id,
                "title": title[:120],
                "desc": desc[:180],
                "image_urls": imgs,
                "view_count": _parse_count(it.get("view")),
                "like_count": _parse_count(it.get("like")),
                "url": f"https://www.bilibili.com/read/cv{cv_id}",
            }
        )
        if len(out) >= limit:
            break
    return out


def extract_bilibili_opus_or_cv_id(url: str) -> tuple[str, str]:
    """Return ('opus', dyn_id) or ('cv', cv_id) if URL is a Bilibili opus/dynamic/article link."""
    s = str(url or "").strip()
    m = re.search(r"bilibili\.com/opus/(\d+)", s)
    if m:
        return ("opus", m.group(1))
    m = re.search(r"t\.bilibili\.com/(\d+)", s)
    if m:
        return ("opus", m.group(1))
    m = re.search(r"bilibili\.com/read/cv(\d+)", s, re.IGNORECASE)
    if m:
        return ("cv", m.group(1))
    return ("", "")


def _parse_opus_modules(item: dict[str, Any]) -> dict[str, Any]:
    basic = item.get("basic") if isinstance(item.get("basic"), dict) else {}
    modules = item.get("modules")
    title = str(basic.get("title") or "").strip()
    author_name = ""
    text_lines: list[str] = []
    images: list[dict[str, Any]] = []
    seen_img: set[str] = set()
    embedded_bvid = ""

    def _add_img(url_raw: Any, width: Any = 0, height: Any = 0) -> None:
        u = normalize_http_url(str(url_raw or ""))
        if not u.startswith(("http://", "https://")) or u in seen_img:
            return
        if any(pat in u.lower() for pat in _IMG_NOISE_PATTERNS):
            return
        seen_img.add(u)
        images.append({"url": u, "width": int(width or 0), "height": int(height or 0)})

    if isinstance(modules, list):
        for mod in modules:
            if not isinstance(mod, dict):
                continue
            m_title = mod.get("module_title")
            if isinstance(m_title, dict) and m_title.get("text"):
                title = str(m_title["text"]).strip()
            m_author = mod.get("module_author")
            if isinstance(m_author, dict) and m_author.get("name"):
                author_name = str(m_author["name"]).strip()
            m_top = mod.get("module_top")
            if isinstance(m_top, dict):
                album = (m_top.get("display") or {}).get("album") or {}
                for pic in album.get("pics") or []:
                    if isinstance(pic, dict):
                        _add_img(pic.get("url"), pic.get("width"), pic.get("height"))
            m_content = mod.get("module_content")
            if isinstance(m_content, dict):
                for para in m_content.get("paragraphs") or []:
                    if not isinstance(para, dict):
                        continue
                    pic_block = para.get("pic")
                    if isinstance(pic_block, dict):
                        for pic in pic_block.get("pics") or []:
                            if isinstance(pic, dict):
                                _add_img(pic.get("url"), pic.get("width"), pic.get("height"))
                    txt_block = para.get("text")
                    if isinstance(txt_block, dict):
                        frags: list[str] = []
                        for node in txt_block.get("nodes") or []:
                            if not isinstance(node, dict):
                                continue
                            word = node.get("word") if isinstance(node.get("word"), dict) else {}
                            rich = node.get("rich") if isinstance(node.get("rich"), dict) else {}
                            frags.append(str(word.get("words") or rich.get("text") or ""))
                        line = "".join(frags).strip()
                        if line:
                            text_lines.append(line)
    elif isinstance(modules, dict):
        m_author = modules.get("module_author") if isinstance(modules.get("module_author"), dict) else {}
        author_name = str(m_author.get("name") or "").strip()
        m_dyn = modules.get("module_dynamic") if isinstance(modules.get("module_dynamic"), dict) else {}
        desc = m_dyn.get("desc") if isinstance(m_dyn.get("desc"), dict) else {}
        if desc.get("text"):
            text_lines.append(str(desc["text"]).strip())
        major = m_dyn.get("major") if isinstance(m_dyn.get("major"), dict) else {}
        draw = major.get("draw") if isinstance(major.get("draw"), dict) else {}
        for it in draw.get("items") or []:
            if isinstance(it, dict):
                _add_img(it.get("src"), it.get("width"), it.get("height"))
        opus_m = major.get("opus") if isinstance(major.get("opus"), dict) else {}
        if opus_m.get("title"):
            title = str(opus_m["title"]).strip()
        if (opus_m.get("summary") or {}).get("text"):
            text_lines.append(str(opus_m["summary"]["text"]).strip())
        for it in opus_m.get("pics") or []:
            if isinstance(it, dict):
                _add_img(it.get("url"), it.get("width"), it.get("height"))
        arch = major.get("archive") if isinstance(major.get("archive"), dict) else {}
        if arch.get("bvid"):
            embedded_bvid = str(arch["bvid"]).strip()
            if arch.get("cover"):
                _add_img(arch.get("cover"))

    title = re.sub(r"\s*[-–—]\s*哔哩哔哩$", "", title).strip()
    return {
        "title": title,
        "author_name": author_name,
        "content_text": "\n".join(text_lines).strip(),
        "images": images,
        "embedded_bvid": embedded_bvid,
    }


def _find_opus_item_in_state(value: Any, depth: int = 0) -> dict[str, Any]:
    if depth > 8:
        return {}
    if isinstance(value, list):
        for it in value:
            found = _find_opus_item_in_state(it, depth + 1)
            if found:
                return found
        return {}
    if not isinstance(value, dict):
        return {}
    mods = value.get("modules")
    if isinstance(mods, list) and any(
        isinstance(m, dict) and (m.get("module_content") or m.get("module_top")) for m in mods
    ):
        return value
    for key in ("detail", "item", "opus", "article", "data"):
        if key in value:
            found = _find_opus_item_in_state(value.get(key), depth + 1)
            if found:
                return found
    return {}


def crawl_bilibili_opus(
    url_or_id: str,
    *,
    http_fetcher: HttpFetcher | None = None,
) -> dict[str, Any] | None:
    """Crawl a Bilibili Opus / Dynamic / Read CV post -> title, text, and high-res image URLs."""
    fetch = http_fetcher or (lambda u, h, t, m: http_get_bytes(u, h, t, m, allow_trusted_cdn=True))
    kind, ident = extract_bilibili_opus_or_cv_id(url_or_id)
    if not ident and str(url_or_id).strip().isdigit():
        kind, ident = "opus", str(url_or_id).strip()
    if not ident:
        return None

    buvid3, _, _ = _get_bilibili_wbi_context(http_fetcher=http_fetcher, use_cache=(http_fetcher is None))
    cookie_hdr = _bilibili_cookie_header(buvid3)
    dyn_id = ident if kind == "opus" else ""
    canonical_url = (
        f"https://www.bilibili.com/opus/{dyn_id}" if dyn_id else f"https://www.bilibili.com/read/cv{ident}"
    )

    # Resolve /read/cv<id> -> /opus/<dyn_id> via HTTP redirect
    html_fallback = ""
    if kind == "cv":
        try:
            st, _h, raw, final_u = fetch(
                canonical_url,
                {
                    "Referer": "https://www.bilibili.com/",
                    "Cookie": cookie_hdr,
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                },
                10,
                3 * 1024 * 1024,
            )
            k2, id2 = extract_bilibili_opus_or_cv_id(final_u)
            if k2 == "opus" and id2:
                dyn_id = id2
                canonical_url = f"https://www.bilibili.com/opus/{dyn_id}"
            if st == 200 and raw:
                html_fallback = _maybe_gunzip(raw).decode("utf-8", errors="ignore")
        except Exception:
            pass

    parsed: dict[str, Any] | None = None

    # 1. Primary: opus/detail JSON API (from ai-tool xiaozhan_crawler.py)
    if dyn_id:
        try:
            api_url = (
                "https://api.bilibili.com/x/polymer/web-dynamic/v1/opus/detail"
                f"?id={urllib.parse.quote(dyn_id)}&timezone_offset=-480"
                f"&features={urllib.parse.quote(_OPUS_DETAIL_FEATURES)}"
            )
            st, _h, raw, _u = fetch(
                api_url,
                {
                    "Referer": f"https://www.bilibili.com/opus/{dyn_id}",
                    "Origin": "https://www.bilibili.com",
                    "Cookie": cookie_hdr,
                },
                10,
                2 * 1024 * 1024,
            )
            if st == 200 and raw:
                body = json.loads(_maybe_gunzip(raw).decode("utf-8", errors="ignore"))
                item = (body.get("data") or {}).get("item")
                if body.get("code") == 0 and isinstance(item, dict) and item:
                    parsed = _parse_opus_modules(item)
        except Exception:
            parsed = None

    # 2. Fallback: dynamic detail API
    if (not parsed or (not parsed["images"] and not parsed["content_text"])) and dyn_id:
        try:
            api_url = f"https://api.bilibili.com/x/polymer/web-dynamic/v1/detail?id={urllib.parse.quote(dyn_id)}"
            st, _h, raw, _u = fetch(
                api_url,
                {"Referer": f"https://www.bilibili.com/opus/{dyn_id}", "Cookie": cookie_hdr},
                10,
                2 * 1024 * 1024,
            )
            if st == 200 and raw:
                body = json.loads(_maybe_gunzip(raw).decode("utf-8", errors="ignore"))
                item = (body.get("data") or {}).get("item")
                if body.get("code") == 0 and isinstance(item, dict) and item:
                    p2 = _parse_opus_modules(item)
                    if p2["images"] or p2["content_text"]:
                        parsed = p2
        except Exception:
            pass

    # 3. Fallback: Opus/Article page HTML __INITIAL_STATE__ + hdslb image extraction
    if not parsed or (not parsed["images"] and not parsed["content_text"]):
        html_txt = html_fallback
        if not html_txt:
            try:
                st, _h, raw, _u = fetch(
                    canonical_url,
                    {
                        "Referer": "https://www.bilibili.com/",
                        "Cookie": cookie_hdr,
                        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    },
                    10,
                    3 * 1024 * 1024,
                )
                if st == 200 and raw:
                    html_txt = _maybe_gunzip(raw).decode("utf-8", errors="ignore")
            except Exception:
                html_txt = ""
        if html_txt:
            m = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html_txt)
            if m:
                try:
                    state, _ = json.JSONDecoder().raw_decode(html_txt[m.end() :].lstrip())
                    item = _find_opus_item_in_state(state)
                    if item:
                        p3 = _parse_opus_modules(item)
                        if p3["images"] or p3["content_text"]:
                            parsed = p3
                except Exception:
                    pass
            if not parsed or not parsed["images"]:
                hdslb_urls = re.findall(
                    r"(?:https?:)?\\?/\\?/i\d\.hdslb\.com\\?/bfs\\?/(?:new_dyn|article|opus)\\?/[0-9a-zA-Z_/-]+\.(?:png|jpg|jpeg|webp)",
                    html_txt,
                )
                imgs = []
                seen: set[str] = set()
                for u_raw in hdslb_urls:
                    u = normalize_http_url(u_raw)
                    if u and u not in seen and not any(p in u.lower() for p in _IMG_NOISE_PATTERNS):
                        seen.add(u)
                        imgs.append({"url": u, "width": 0, "height": 0})
                if imgs:
                    title_m = re.search(r"<title[^>]*>([\s\S]*?)</title>", html_txt, re.IGNORECASE)
                    pg_title = _strip_html_tags(title_m.group(1)) if title_m else ""
                    pg_title = re.sub(r"\s*[-–—]\s*哔哩哔哩$", "", pg_title).strip()
                    parsed = parsed or {"title": pg_title, "author_name": "", "content_text": "", "images": [], "embedded_bvid": ""}
                    if not parsed["title"]:
                        parsed["title"] = pg_title
                    parsed["images"] = imgs

    if not parsed:
        return None
    return {
        "platform": "bilibili_opus",
        "dyn_id": dyn_id or f"cv{ident}",
        "url": canonical_url,
        **parsed,
    }


def capture_video_window(dst: Path, sources: list[str], start: float, duration: float,
                    max_bytes: int, *, headers: str = "") -> Path | None:
    """Decode across the seek keyframe. A failed slice must never become a full-file hit."""
    if not math.isfinite(start) or not math.isfinite(duration) or start < 0 or duration <= 0:
        raise ValueError("Invalid video window")
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-filter_threads", "1"]
    for source in sources:
        if headers:
            if urllib.parse.urlsplit(source).scheme not in {"http", "https"}:
                return None
            cmd += ["-rw_timeout", "15000000", "-headers", headers, "-protocol_whitelist", "http,https,tcp,tls"]
        else:
            cmd += ["-protocol_whitelist", "file"]
        cmd += ["-threads", "2", "-ss", f"{start:.6f}", "-i", source]
    cmd += ["-t", f"{duration:.6f}", "-map", "0:v:0", "-map", "1:a:0" if len(sources) == 2 else "0:a:0?",
            "-c:v", "libx264", "-threads", "1", "-preset", "veryfast", "-crf", "21", "-c:a", "aac",
            "-movflags", "+faststart", "-fs", str(max_bytes)]
    with tempfile.TemporaryDirectory(dir=dst.parent, prefix=".capture-") as folder:
        stage = Path(folder) / "window.mp4"
        try:
            result = subprocess.run([*cmd, str(stage)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    timeout=75)
            if result.returncode or not stage.exists() or not 1024 < stage.stat().st_size <= max_bytes:
                return None
            probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                    "stream=duration", "-of", "csv=p=0", str(stage)], capture_output=True,
                                   text=True, timeout=10, check=True)
            measured = float(probe.stdout.strip())
            if not math.isfinite(measured) or abs(measured - duration) > .1:
                return None
            stage.replace(dst)
            return dst
        except (OSError, ValueError, subprocess.SubprocessError):
            return None


def fetch_bilibili_dash_stream(
    bvid: str,
    cid: int,
    duration_sec: int,
    dst: Path,
    *,
    http_fetcher: HttpFetcher | None = None,
    max_bytes: int = 24 * 1024 * 1024,
    start_sec: float | None = None,
    end_sec: float | None = None,
    max_clip_sec: float = 90.0,
) -> Path | None:
    """Fetch a Bilibili DASH preview MP4 (video + audio) via fnval=4048, supporting long videos & time slices."""
    if not bvid or not cid:
        return None
    fetch = http_fetcher or (lambda u, h, t, m: http_get_bytes(u, h, t, m, allow_trusted_cdn=True))
    api_url = (
        f"https://api.bilibili.com/x/player/playurl?bvid={urllib.parse.quote(bvid)}"
        f"&cid={int(cid)}&fnval=4048&fnver=0&fourk=1"
    )
    st, _h, raw, _u = fetch(api_url, {"Referer": "https://www.bilibili.com/"}, 12, 2 * 1024 * 1024)
    if st != 200 or not raw:
        return None
    try:
        body = json.loads(_maybe_gunzip(raw).decode("utf-8", errors="ignore"))
    except Exception:
        return None
    if body.get("code") != 0:
        return None
    dash = (body.get("data") or {}).get("dash") or {}
    videos = [v for v in (dash.get("video") or []) if isinstance(v, dict)]
    audios = [a for a in (dash.get("audio") or []) if isinstance(a, dict)]
    if not videos:
        return None

    # Prefer analysis-efficient H.264 (codecid=7) stream around 360p-480p (fast, tiny, clean)
    def _vid_sort_key(v: dict[str, Any]) -> tuple[int, int, int]:
        codecid = int(v.get("codecid") or 0)
        is_h264 = 0 if codecid == 7 else 1
        height = int(v.get("height") or 0)
        # Prefer >= 240p and <= 720p, smallest bandwidth first
        good_res = 0 if (240 <= height <= 720) else 1
        return (is_h264, good_res, int(v.get("bandwidth") or 10**9))

    videos.sort(key=_vid_sort_key)
    v_stream = videos[0]
    v_url = str(v_stream.get("baseUrl") or v_stream.get("base_url") or "").strip()
    if not v_url:
        return None

    a_url = ""
    if audios:
        audios.sort(key=lambda a: int(a.get("bandwidth") or 10**9))
        a_url = str(audios[0].get("baseUrl") or audios[0].get("base_url") or "").strip()

    dst.parent.mkdir(parents=True, exist_ok=True)
    clip_start = max(0.0, float(start_sec)) if start_sec is not None else 0.0
    if end_sec is not None and float(end_sec) > clip_start:
        clip_dur = float(end_sec) - clip_start
    elif duration_sec > 0 and duration_sec <= max_clip_sec and clip_start == 0.0:
        clip_dur = 0.0  # full video
    elif duration_sec > max_clip_sec:
        clip_dur = max_clip_sec
    else:
        clip_dur = 0.0

    # Estimate full DASH size; if small & no explicit slice (or custom mock http_fetcher), download via http_fetcher + local mux
    v_bw = int(v_stream.get("bandwidth") or 0)
    a_bw = int(audios[0].get("bandwidth") or 0) if audios else 0
    est_bytes = int(((v_bw + a_bw) / 8.0) * max(1, duration_sec or 60)) if v_bw > 0 else 0
    use_direct_download = (http_fetcher is not None) or (
        clip_start == 0.0 and est_bytes > 0 and est_bytes <= max_bytes and duration_sec <= 360
    )

    if use_direct_download:
        try:
            ref_hdr = {"Referer": f"https://www.bilibili.com/video/{bvid}/"}
            vst, _vh, vraw, _vu = fetch(v_url, ref_hdr, 25, max_bytes)
            if vst != 200 or not vraw:
                return None
            araw = b""
            if a_url:
                try:
                    ast, _ah, a_bytes, _au = fetch(a_url, ref_hdr, 20, max_bytes // 2)
                    if ast == 200 and a_bytes:
                        araw = a_bytes
                except Exception:
                    araw = b""
            with tempfile.TemporaryDirectory(prefix="bili_dash_", dir=dst.parent) as td:
                vp = Path(td) / "video.m4s"
                vp.write_bytes(vraw)
                if end_sec is not None:
                    sources = [str(vp)]
                    if araw:
                        ap = Path(td) / "audio.m4s"
                        ap.write_bytes(araw)
                        sources.append(str(ap))
                    return capture_video_window(dst, sources, clip_start, clip_dur, max_bytes)
                cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
                if clip_start > 0:
                    cmd.extend(["-ss", f"{clip_start:.2f}"])
                cmd.extend(["-i", str(vp)])
                if araw:
                    ap = Path(td) / "audio.m4s"
                    ap.write_bytes(araw)
                    if clip_start > 0:
                        cmd.extend(["-ss", f"{clip_start:.2f}"])
                    cmd.extend(["-i", str(ap)])
                if clip_dur > 0:
                    cmd.extend(["-t", f"{clip_dur:.2f}"])
                cmd.extend(["-c", "copy", "-movflags", "+faststart", str(dst)])
                r = subprocess.run(cmd, capture_output=True, timeout=60)
                if r.returncode == 0 and dst.exists() and dst.stat().st_size > 1024:
                    return dst
        except Exception:
            dst.unlink(missing_ok=True)
            return None

    # Live streaming slice via FFmpeg (handles long 5-30 min videos without downloading entire file!)
    if shutil.which("ffmpeg") is None:
        return None
    ffmpeg_hdrs = f"Referer: https://www.bilibili.com/video/{bvid}/\r\nUser-Agent: {DESKTOP_UA}\r\n"
    if end_sec is not None:
        sources = [v_url, a_url] if a_url else [v_url]
        return capture_video_window(dst, sources, clip_start, clip_dur, max_bytes, headers=ffmpeg_hdrs)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-rw_timeout", "15000000",
        "-headers", ffmpeg_hdrs,
    ]
    if clip_start > 0:
        cmd.extend(["-ss", f"{clip_start:.2f}"])
    cmd.extend(["-i", v_url])
    if a_url:
        cmd.extend(["-rw_timeout", "15000000", "-headers", ffmpeg_hdrs])
        if clip_start > 0:
            cmd.extend(["-ss", f"{clip_start:.2f}"])
        cmd.extend(["-i", a_url])
    if clip_dur > 0:
        cmd.extend(["-t", f"{clip_dur:.2f}"])
    cmd.extend(["-c", "copy", "-movflags", "+faststart", str(dst)])
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=75)
        if r.returncode == 0 and dst.exists() and dst.stat().st_size > 1024:
            return dst
    except Exception:
        pass
    dst.unlink(missing_ok=True)
    return None


# ---------------------------------------------------------------------------
# Douyin Crawler (reusing ai-tool promotion_workers/crawlers/douyin.py)
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def _load_douyin_device_pool() -> tuple[dict[str, str], ...]:
    try:
        raw = json.loads(_DOUYIN_DEVICE_POOL_PATH.read_text(encoding="utf-8"))
        out: list[dict[str, str]] = []
        seen: set[tuple[str, str]] = set()
        if isinstance(raw, list):
            for it in raw:
                if not isinstance(it, dict):
                    continue
                did = str(it.get("device_id") or "").strip()
                iid = str(it.get("install_id") or "").strip()
                if did and iid and (did, iid) not in seen:
                    seen.add((did, iid))
                    out.append({"device_id": did, "install_id": iid})
        if out:
            return tuple(out)
    except Exception:
        pass
    return _FALLBACK_DOUYIN_DEVICES


def extract_douyin_id(url: str) -> str | None:
    s = str(url or "").strip()
    if "douyin.com" not in s and "iesdouyin.com" not in s:
        return None
    m = re.search(r"/(?:share/)?(?:video|note|slides)/(\d{8,24})", s)
    if m:
        return m.group(1)
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(s).query)
        for key in ("modal_id", "aweme_id", "item_ids"):
            vals = qs.get(key) or []
            if vals and str(vals[0]).strip().isdigit():
                return str(vals[0]).strip()
    except Exception:
        pass
    return None


def _append_url_candidates(candidates: list[str], value: Any) -> None:
    if isinstance(value, str):
        u = normalize_http_url(value)
        if u.startswith(("http://", "https://")) and u not in candidates:
            candidates.append(u)
        return
    if isinstance(value, dict):
        for child in value.values():
            _append_url_candidates(candidates, child)
        return
    if isinstance(value, list):
        for child in value:
            _append_url_candidates(candidates, child)


def _pick_preferred_video_url(candidates: list[str]) -> str:
    if not candidates:
        return ""
    for marker in ("douyinvod.com", "xhscdn.com", ".mp4"):
        for u in candidates:
            if marker in u:
                return u
    return candidates[0]


def _extract_douyin_video_urls(video: dict[str, Any]) -> list[str]:
    candidates: list[str] = []

    def _add_addr(addr: Any) -> None:
        if not isinstance(addr, dict):
            return
        _append_url_candidates(candidates, addr.get("url_list"))
        _append_url_candidates(candidates, addr.get("url"))

    for key in ("play_addr_h264", "play_addr", "play_addr_lowbr"):
        _add_addr(video.get(key))

    bit_rates = [it for it in (video.get("bit_rate") or []) if isinstance(it, dict)]
    bit_rates.sort(key=lambda it: int(it.get("bit_rate") or 0), reverse=True)
    for it in bit_rates:
        _add_addr(it.get("play_addr"))

    for key in ("download_addr", "download_suffix_logo_addr"):
        _add_addr(video.get(key))

    misc = video.get("misc_download_addrs")
    if isinstance(misc, str) and misc.strip():
        try:
            _append_url_candidates(candidates, json.loads(misc))
        except Exception:
            pass
    elif isinstance(misc, dict):
        _append_url_candidates(candidates, misc)

    # Prefer watermark-free play path when possible
    cleaned: list[str] = []
    for u in candidates:
        u2 = u.replace("/playwm/", "/play/")
        if u2 not in cleaned:
            cleaned.append(u2)
    return cleaned


def _extract_douyin_cover_urls(video: dict[str, Any]) -> list[str]:
    covers: list[str] = []
    for key in ("origin_cover", "cover", "dynamic_cover", "ai_dynamic_cover"):
        obj = video.get(key)
        if isinstance(obj, dict):
            _append_url_candidates(covers, obj.get("url_list"))
    return covers


def _extract_douyin_gallery_images(aweme: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for img in aweme.get("images") or []:
        if not isinstance(img, dict):
            continue
        urls = [normalize_http_url(u) for u in (img.get("url_list") or []) if isinstance(u, str)]
        urls = [u for u in urls if u.startswith(("http://", "https://"))]
        if not urls:
            continue
        # Prefer jpg/png/webp over heic
        preferred = next((u for u in urls if not u.lower().endswith(".heic") and "heic" not in u.lower()), urls[0])
        if preferred not in out:
            out.append(preferred)
    return out


def _parse_douyin_aweme_detail(aweme: dict[str, Any], canonical_url: str, aweme_id: str) -> dict[str, Any]:
    author = aweme.get("author") if isinstance(aweme.get("author"), dict) else {}
    stats = aweme.get("statistics") if isinstance(aweme.get("statistics"), dict) else {}
    video = aweme.get("video") if isinstance(aweme.get("video"), dict) else {}
    music = aweme.get("music") if isinstance(aweme.get("music"), dict) else {}

    video_urls = _extract_douyin_video_urls(video)
    video_url = _pick_preferred_video_url(video_urls)
    cover_urls = _extract_douyin_cover_urls(video)
    gallery_images = _extract_douyin_gallery_images(aweme)
    if not cover_urls and gallery_images:
        cover_urls = [gallery_images[0]]

    text_extra = aweme.get("text_extra") or []
    tags = [
        str(it.get("hashtag_name") or "").strip()
        for it in text_extra
        if isinstance(it, dict) and it.get("hashtag_name")
    ][:10]

    music_title = str(music.get("title") or "").strip()
    music_author = str(music.get("author") or "").strip()
    music_hint = f"{music_author} - {music_title}".strip(" -") if (music_title or music_author) else ""
    duration_sec = _duration_seconds(video.get("duration"), aweme.get("duration"))
    is_gallery = bool(gallery_images) and (not video_url or int(aweme.get("aweme_type") or 0) in (68, 150))

    return {
        "platform": "douyin",
        "aweme_id": str(aweme.get("aweme_id") or aweme_id),
        "url": canonical_url,
        "title": str(aweme.get("desc") or "").strip()[:160],
        "desc": str(aweme.get("desc") or "").strip()[:240],
        "owner": str(author.get("nickname") or "").strip(),
        "author_id": str(author.get("uid") or "").strip(),
        "duration_sec": duration_sec,
        "view_count": _parse_count(stats.get("play_count") or stats.get("view_count")),
        "like_count": _parse_count(stats.get("digg_count")),
        "collect_count": _parse_count(stats.get("collect_count")),
        "comment_count": _parse_count(stats.get("comment_count")),
        "tags": tags,
        "music_hint": music_hint,
        "cover_url": cover_urls[0] if cover_urls else "",
        "cover_urls": cover_urls[:4],
        "video_url": "" if is_gallery else video_url,
        "video_urls": [] if is_gallery else video_urls[:4],
        "image_urls": gallery_images[:9],
        "note_type": "image_gallery" if is_gallery else "video",
    }


def _crawl_douyin_share_fallback(
    aweme_id: str,
    canonical_url: str,
    fetch: HttpFetcher,
) -> dict[str, Any] | None:
    """Pure-HTTP fallback: parse `window._ROUTER_DATA` on iesdouyin mobile share page."""
    share_url = f"https://www.iesdouyin.com/share/video/{aweme_id}/"
    try:
        st, _h, raw, _u = fetch(
            share_url,
            {
                "User-Agent": MOBILE_UA,
                "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
            },
            12,
            3 * 1024 * 1024,
        )
        if st != 200 or not raw:
            return None
        html_txt = _maybe_gunzip(raw).decode("utf-8", errors="ignore")
        m = re.search(r"window\._ROUTER_DATA\s*=\s*", html_txt)
        if not m:
            return None
        data, _ = json.JSONDecoder().raw_decode(html_txt[m.end() :].lstrip())
        loader = data.get("loaderData") if isinstance(data, dict) else None
        if not isinstance(loader, dict):
            return None
        for val in loader.values():
            if not isinstance(val, dict):
                continue
            info = val.get("videoInfoRes") or val.get("awemeDetail")
            if isinstance(info, dict):
                items = info.get("item_list") or ([info] if info.get("aweme_id") else [])
                for it in items:
                    if isinstance(it, dict) and (it.get("video") or it.get("images") or it.get("desc")):
                        return _parse_douyin_aweme_detail(it, canonical_url, aweme_id)
    except Exception:
        return None
    return None


def crawl_douyin_url(
    url: str,
    *,
    http_fetcher: HttpFetcher | None = None,
    post_fetcher: HttpPoster | None = None,
    url_validator: UrlValidator | None = None,
    max_attempts: int = 3,
) -> dict[str, Any] | None:
    """Server-side pure-HTTP Douyin crawler (short links, video + cover + gallery images)."""
    fetch = http_fetcher or (
        lambda u, h, t, m: http_get_bytes(u, h, t, m, url_validator=url_validator, allow_trusted_cdn=True)
    )
    post = post_fetcher or http_post_form

    real_url = str(url or "").strip()
    if "v.douyin.com" in real_url or not extract_douyin_id(real_url):
        try:
            _st, _h, _raw, final_u = fetch(real_url, {"User-Agent": MOBILE_UA}, 12, 512 * 1024)
            if final_u:
                real_url = final_u
        except Exception:
            pass

    aweme_id = extract_douyin_id(real_url)
    if not aweme_id:
        return None
    canonical_url = (
        f"https://www.douyin.com/note/{aweme_id}"
        if "/note/" in real_url
        else f"https://www.douyin.com/video/{aweme_id}"
    )

    xg_url, xg_key = get_douyin_xgorgon_config()
    # Avoid touching live X-Gorgon server during offline unit tests where http_fetcher is mocked without post_fetcher
    can_call_xgorgon = bool(xg_url and xg_key) and (http_fetcher is None or post_fetcher is not None)
    if can_call_xgorgon:
        pool = _load_douyin_device_pool()
        attempted: set[tuple[str, str]] = set()
        for _ in range(max(1, min(3, max_attempts))):
            avail = [d for d in pool if (d["device_id"], d["install_id"]) not in attempted]
            device = random.choice(avail or list(pool))
            attempted.add((device["device_id"], device["install_id"]))
            path = (
                f"/aweme/v1/aweme/detail/?"
                f"aweme_id={aweme_id}"
                f"&origin_type=web"
                f"&manifest_version_code=990"
                f"&_rticket={round(time.time() * 1000)}"
                f"&app_type=normal"
                f"&iid={device['install_id']}"
                f"&channel=huawei_1"
                f"&device_type=22021211RC"
                f"&language=zh"
                f"&resolution=1080*2029"
                f"&openudid="
                f"&update_version_code=9902"
                f"&cdid={uuid.uuid4()}"
                f"&os_api=29"
                f"&dpi=480"
                f"&ac=wifi"
                f"&device_id={device['device_id']}"
                f"&os_version=10"
                f"&version_code=990"
                f"&app_name=aweme"
                f"&version_name=9.9.0"
                f"&device_brand=Redmi"
                f"&ssmix=a"
                f"&device_platform=android"
                f"&aid=1128"
                f"&ts={int(time.time())}"
            )
            detail_url = "https://aweme.snssdk.com" + path
            ttreq = "".join(
                secrets.choice("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
                for _ in range(40)
            )
            odin_tt = "".join(secrets.choice("1234567890abcde") for _ in range(160))
            cookies = (
                f"store-region=cn-js; store-region-src=did; "
                f"install_id={device['install_id']}; ttreq=1${ttreq}; odin_tt={odin_tt}"
            )
            try:
                sst, sraw = post(
                    xg_url,
                    {
                        "key": xg_key,
                        "params": detail_url.split("?", 1)[1],
                        "body": "",
                        "cookie": cookies,
                    },
                    {},
                    10,
                )
                if sst != 200 or not sraw:
                    continue
                sig = json.loads(sraw.decode("utf-8", errors="ignore"))
                if not sig.get("X-Gorgon") or not sig.get("X-Khronos"):
                    continue
                dst, _dh, draw, _du = fetch(
                    detail_url,
                    {
                        "X-Gorgon": str(sig["X-Gorgon"]),
                        "X-Khronos": str(sig["X-Khronos"]),
                        "sdk-version": "1",
                        "User-Agent": DOUYIN_ANDROID_UA,
                        "Cookie": cookies,
                        "Host": "aweme.snssdk.com",
                    },
                    15,
                    3 * 1024 * 1024,
                )
                if dst != 200 or not draw:
                    continue
                payload = json.loads(_maybe_gunzip(draw).decode("utf-8", errors="ignore"))
                aweme = payload.get("aweme_detail") if isinstance(payload, dict) else None
                if isinstance(aweme, dict) and aweme:
                    return _parse_douyin_aweme_detail(aweme, canonical_url, aweme_id)
            except Exception:
                continue

    # Secondary fallback: iesdouyin share page HTML
    return _crawl_douyin_share_fallback(aweme_id, canonical_url, fetch)


# ---------------------------------------------------------------------------
# Xiaohongshu Crawler (reusing ai-tool promotion_workers/crawlers/xiaohongshu.py)
# ---------------------------------------------------------------------------


def _extract_xhs_video_urls(media: dict[str, Any]) -> list[str]:
    stream = media.get("stream") if isinstance(media.get("stream"), dict) else {}
    candidates: list[str] = []
    for codec in ("h264", "h265", "av1", "h266"):
        items = [it for it in (stream.get(codec) or []) if isinstance(it, dict)]
        items.sort(key=lambda it: int(it.get("videoBitrate") or 0), reverse=True)
        for it in items:
            _append_url_candidates(candidates, it.get("masterUrl"))
            _append_url_candidates(candidates, it.get("backupUrls"))
            _append_url_candidates(candidates, it.get("backupUrl"))
            _append_url_candidates(candidates, it.get("url"))
    return candidates


def _extract_xhs_images(note: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for item in note.get("imageList") or []:
        if not isinstance(item, dict):
            continue
        cand: list[str] = []
        for k in ("urlDefault", "urlPre", "url"):
            if item.get(k):
                cand.append(str(item[k]))
        for info in item.get("infoList") or []:
            if isinstance(info, dict) and info.get("url"):
                if info.get("imageScene") in ("WB_DFT", "CRD_WM_WEBP"):
                    cand.insert(0, str(info["url"]))
                else:
                    cand.append(str(info["url"]))
        for raw_u in cand:
            u = normalize_http_url(raw_u)
            if u.startswith(("http://", "https://")):
                if u not in out:
                    out.append(u)
                break
    return out


def _first_xhs_stream_duration(media: dict[str, Any]) -> Any:
    stream = media.get("stream") if isinstance(media.get("stream"), dict) else {}
    for codec in ("h264", "h265", "av1", "h266"):
        for it in stream.get(codec) or []:
            if isinstance(it, dict):
                val = it.get("videoDuration") or it.get("duration") or it.get("audioDuration")
                if val:
                    return val
    return None


def parse_xhs_initial_state(html_text: str) -> dict[str, Any] | None:
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html_text)
    if not m:
        return None
    tail = html_text[m.end() :]
    end_script = re.search(r"</script>", tail, re.IGNORECASE)
    blob = tail[: end_script.start()].strip() if end_script else tail[: 500_000].strip()
    if blob.endswith(";"):
        blob = blob[:-1].strip()
    # Replace JS `undefined` values with JSON `null`
    cleaned = re.sub(r":\s*undefined\b", ": null", blob)
    cleaned = re.sub(r"\bundefined\b", "null", cleaned)
    try:
        obj, _ = json.JSONDecoder().raw_decode(cleaned)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def crawl_xiaohongshu_url(
    url: str,
    *,
    http_fetcher: HttpFetcher | None = None,
    url_validator: UrlValidator | None = None,
) -> dict[str, Any]:
    """Server-side pure-HTTP Xiaohongshu crawler (returns video + cover + gallery images, or needs_share_link)."""
    fetch = http_fetcher or (
        lambda u, h, t, m: http_get_bytes(u, h, t, m, url_validator=url_validator, allow_trusted_cdn=True)
    )
    target = str(url or "").strip()

    # Resolve xhslink.com short link (up to 2 attempts)
    if "xhslink.com" in target:
        for _ in range(2):
            try:
                _st, _h, _raw, final_u = fetch(target, dict(XHS_NAV_HEADERS), 12, 2 * 1024 * 1024)
                if final_u and final_u != target:
                    target = final_u
                    break
            except Exception:
                continue

    try:
        st, _h, raw, final_u = fetch(target, dict(XHS_NAV_HEADERS), 15, 4 * 1024 * 1024)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {
            "ok": False,
            "platform": "xiaohongshu",
            "url": target,
            "needs_share_link": True,
            "error": str(exc)[:120],
        }

    final_url = final_u or target
    html_txt = _maybe_gunzip(raw).decode("utf-8", errors="ignore") if raw else ""
    if st != 200 or not html_txt or "/404" in final_url or "/login" in final_url:
        return {
            "ok": False,
            "platform": "xiaohongshu",
            "url": final_url,
            "needs_share_link": True,
            "error": "页面跳转到 404/登录页（通常因缺少分享参数 xsec_token 或触发风控）",
        }

    state = parse_xhs_initial_state(html_txt)
    if not state:
        return {
            "ok": False,
            "platform": "xiaohongshu",
            "url": final_url,
            "needs_share_link": True,
            "error": "未解析到小红书页面数据（可能需要带 xsec_token 的分享链接）",
        }

    detail_map = ((state.get("note") or {}).get("noteDetailMap")) or {}
    for note_id, entry in detail_map.items():
        note = (entry or {}).get("note") if isinstance(entry, dict) else None
        if not isinstance(note, dict):
            continue
        interact = note.get("interactInfo") if isinstance(note.get("interactInfo"), dict) else {}
        if not interact and not note.get("title") and not note.get("imageList") and not note.get("video"):
            continue
        user = note.get("user") if isinstance(note.get("user"), dict) else {}
        video = note.get("video") if isinstance(note.get("video"), dict) else {}
        media = video.get("media") if isinstance(video.get("media"), dict) else {}
        video_urls = _extract_xhs_video_urls(media)
        video_url = _pick_preferred_video_url(video_urls)
        image_urls = _extract_xhs_images(note)
        duration_sec = _duration_seconds(
            (media.get("video") or {}).get("duration"),
            (video.get("capa") or {}).get("duration"),
            _first_xhs_stream_duration(media),
        )
        tags = [
            str(it.get("name") or "").strip()
            for it in (note.get("tagList") or [])
            if isinstance(it, dict) and it.get("name")
        ][:10]
        raw_type = str(note.get("type") or "").strip().lower()
        note_type = "video" if (video_url or raw_type == "video") else "image_gallery"
        return {
            "ok": True,
            "platform": "xiaohongshu",
            "note_id": str(note_id),
            "url": final_url,
            "title": str(note.get("title") or "").strip()[:140],
            "desc": str(note.get("desc") or "").strip()[:240],
            "owner": str(user.get("nickname") or "").strip(),
            "author_id": str(user.get("userId") or "").strip(),
            "duration_sec": duration_sec,
            "like_count": _parse_count(interact.get("likedCount")),
            "collect_count": _parse_count(interact.get("collectedCount")),
            "comment_count": _parse_count(interact.get("commentCount")),
            "tags": tags,
            "cover_url": image_urls[0] if image_urls else "",
            "image_urls": image_urls[:9],
            "video_url": video_url,
            "video_urls": video_urls[:4],
            "note_type": note_type,
        }

    return {
        "ok": False,
        "platform": "xiaohongshu",
        "url": final_url,
        "needs_share_link": True,
        "error": "小红书笔记详情为空（可能缺少有效 xsec_token 或笔记已删除）",
    }


# ---------------------------------------------------------------------------
# Generic External Video Stream Downloader (Douyin / Xiaohongshu / Direct)
# ---------------------------------------------------------------------------


def download_external_video_stream(
    video_url: str,
    dst: Path,
    *,
    referer: str = "",
    http_fetcher: HttpFetcher | None = None,
    refresh_url_fn: Callable[[], str | None] | None = None,
    max_bytes: int = 24 * 1024 * 1024,
    start_sec: float | None = None,
    end_sec: float | None = None,
    max_clip_sec: float = 90.0,
) -> Path | None:
    """Download an external video stream with transient retry, URL refresh on 403, and optional time slicing."""
    cur_url = str(video_url or "").strip()
    if not cur_url:
        return None
    dst.parent.mkdir(parents=True, exist_ok=True)
    fetch = http_fetcher or (lambda u, h, t, m: http_get_bytes(u, h, t, m, allow_trusted_cdn=True))
    hdrs: dict[str, str] = {"User-Agent": DESKTOP_UA}
    if referer:
        hdrs["Referer"] = referer

    windowed = start_sec is not None or end_sec is not None
    if windowed:
        clip_start = float(start_sec or 0.0)
        clip_dur = float(end_sec) - clip_start if end_sec is not None else max_clip_sec
        if http_fetcher is None:
            ff_hdrs = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
            if capture_video_window(dst, [cur_url], clip_start, clip_dur, max_bytes, headers=ff_hdrs):
                return dst

    for attempt in range(1, 4):
        try:
            st, _rh, raw, _fu = fetch(cur_url, hdrs, 25, max_bytes)
            if st == 200 and raw and len(raw) > 1024:
                # Reject HTML error pages disguised as 200
                head = raw[:128].lstrip().lower()
                if head.startswith((b"<!doctype html", b"<html", b"<?xml")):
                    return None
                if windowed:
                    if len(raw) > max_bytes:
                        return None
                    with tempfile.TemporaryDirectory(dir=dst.parent, prefix=".source-") as folder:
                        local = Path(folder) / "original.mp4"
                        local.write_bytes(raw)
                        return capture_video_window(dst, [str(local)], clip_start, clip_dur, max_bytes)
                dst.write_bytes(raw)
                return dst
            if st in _RETRYABLE_HTTP_STATUSES and attempt < 3:
                if st == 403 and refresh_url_fn is not None:
                    refreshed = refresh_url_fn()
                    if refreshed:
                        cur_url = refreshed
                time.sleep(min(2.0, 0.6 * attempt))
                continue
            break
        except ValueError:
            if windowed:
                return None
            # Exceeded max_bytes -> fall back to bounded FFmpeg capture on live HTTP!
            if http_fetcher is None and shutil.which("ffmpeg"):
                ff_hdrs = "".join(f"{k}: {v}\r\n" for k, v in hdrs.items())
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-rw_timeout", "15000000", "-headers", ff_hdrs,
                    "-i", cur_url, "-t", f"{max_clip_sec:.2f}",
                    "-c", "copy", "-movflags", "+faststart", str(dst),
                ]
                try:
                    r = subprocess.run(cmd, capture_output=True, timeout=75)
                    if r.returncode == 0 and dst.exists() and dst.stat().st_size > 1024:
                        return dst
                except Exception:
                    pass
                dst.unlink(missing_ok=True)
            return None
        except Exception:
            if attempt < 3:
                time.sleep(min(2.0, 0.6 * attempt))
                continue
            break
    return None


# ---------------------------------------------------------------------------
# Pure-HTTP Web Image Search (Bing CN + 360 + Bilibili Art) & Webpage Images
# ---------------------------------------------------------------------------


@lru_cache(maxsize=1)
def load_search_site_profiles() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[1] / "overlays" / "search_site_profiles.json"
    profiles = json.loads(path.read_text(encoding="utf-8"))
    if profiles.get("schema_version") != "video_agent.search_site_profiles/v1":
        raise ValueError(f"Unsupported search site profiles: {path}")
    return profiles


def is_watermark_or_blocked_image_url(url: str, profiles: dict[str, Any] | None = None) -> bool:
    profiles = profiles or load_search_site_profiles()
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").rstrip(".")
    except ValueError:
        return True
    return any(
        host == domain or host.endswith("." + domain)
        for key in ("watermark_blocklist", "blocked_image_domains")
        for domain in profiles.get(key, [])
    )


def _is_low_quality_image_url(url: str) -> bool:
    u_low = str(url or "").lower()
    return (
        any(pat in u_low for pat in _IMG_NOISE_PATTERNS)
        or u_low.endswith((".svg", ".ico"))
        or is_watermark_or_blocked_image_url(u_low)
    )


_MOEGIRL_ARTICLE_HOSTS = {"zh.moegirl.org.cn", "mzh.moegirl.org.cn", "moegirl.org.cn", "moegirl.uk"}
_MOEGIRL_NON_ARTICLE_PREFIXES = (
    "file:", "文件:", "special:", "特殊:", "category:", "分类:", "template:", "模板:",
    "help:", "帮助:", "user:", "用户:", "talk:", "讨论:", "moegirl:", "萌娘百科:",
)
_MOEGIRL_IMAGE_NOISE_WORDS = (
    "icon", "charaicon", "bg.png", "btn", "frame", "border", "list-bg", "skill bg",
    "commons-logo", "moegirl logo", "disambig", "stub", "wikipe-tan", "badge", "flag of ",
)
_MOEGIRL_IMAGE_NOISE_PHRASE_RE = re.compile(
    r"(?:^|[^a-z])(?:flag[\s_-]of[\s_-]|moegirl[\s_-]logo)"
)
_MOEGIRL_GALLERY_NOISE_CJK = (
    "四格", "漫画", "条漫", "表情包", "表情", "梗", "信息图", "图表", "对比",
    "合影", "合照", "全家福", "群像", "多人", "截图", "录屏", "流程图", "关系图",
    "海报", "宣传", "横幅", "封面",
)
_MOEGIRL_GALLERY_NOISE_ASCII_RE = re.compile(
    r"(?<![a-z])(?:comic|manga|4koma|meme|screenshot|flowchart|infographic|collage|banner|poster|promo|cover|chart|diagram)s?(?![a-z])"
)
_MOEGIRL_GENERIC_QUERY_TERMS = {
    "立绘", "人设", "设定", "设定图", "概念设定图", "拟人", "拟人化", "娘化", "二创", "插画", "图片",
    "参考图", "高清", "动漫", "萌娘百科", "百科", "场景", "背景", "无人物", "表情包", "梗图",
    "原图", "头像", "封面", "三视图", "角色", "角色设定", "人物", "全身", "半身", "特写", "风格", "画风",
    "二次元", "美少女", "少女", "同人", "原创角色", "吉祥物", "形象", "外貌",
    "anime", "portrait", "landscape", "photo", "art", "character", "girl", "boy", "full", "body",
}
_MOEGIRL_SHORT_LATIN_STOP = {
    "ai", "2d", "3d", "4k", "8k", "hd", "cg", "oc", "pv", "mv", "vs",
    "ip", "ui", "ux", "qa", "it", "pc", "vr", "ar", "bg", "tv", "cn",
}
_MOEGIRL_PERSONIFY_CUES = ("娘化", "拟人", "拟人化", "萌娘", "美少女", "少女", "看板娘", "吉祥物")


def extract_moegirl_title_from_url(url: str) -> str:
    """Extract an article title from a Moegirl Wiki page URL (excluding direct image CDNs)."""
    try:
        parsed = urllib.parse.urlsplit(url if "://" in url or url.startswith("//") else "//" + url)
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    if host not in _MOEGIRL_ARTICLE_HOSTS:
        return ""
    path = parsed.path or ""
    low_path = path.lower()
    if low_path.endswith("/api.php"):
        return ""
    raw_title = ""
    if low_path.endswith("/index.php"):
        raw_title = (urllib.parse.parse_qs(parsed.query).get("title") or [""])[0]
    else:
        seg = path.lstrip("/")
        seg = re.sub(r"^zh-(?:hans|hant|cn|tw|hk|sg|mo)/", "", seg, flags=re.IGNORECASE)
        raw_title = seg
    title = urllib.parse.unquote(raw_title).replace("_", " ").strip().strip("/")
    if not title or "/" in title and title.lower().startswith("moegirl/commons"):
        return ""
    if title.lower().startswith(_MOEGIRL_NON_ARTICLE_PREFIXES):
        return ""
    return title


def _is_moegirl_noise_image(title: str, url: str, *, is_pageimage: bool = False) -> bool:
    if not url.startswith(("http://", "https://")) or _is_low_quality_image_url(url):
        return True
    raw_name = (title + " " + urllib.parse.unquote(url.split("?")[0].rsplit("/", 1)[-1])).lower()
    name = raw_name.replace("_", " ")
    if _MOEGIRL_IMAGE_NOISE_PHRASE_RE.search(raw_name) or any(word in name for word in _MOEGIRL_IMAGE_NOISE_WORDS):
        return True
    if is_pageimage:
        return False
    if _MOEGIRL_GALLERY_NOISE_ASCII_RE.search(name):
        return True
    for word in _MOEGIRL_GALLERY_NOISE_CJK:
        if word == "表情" and "表情差分" in name:
            continue
        if word in name:
            return True
    return False


def fetch_moegirl_page_images(
    titles: str | list[str],
    *,
    limit: int = 6,
    page: int = 1,
    http_fetcher: HttpFetcher | None = None,
) -> list[dict[str, Any]]:
    """Fetch watermark-free original images from Moegirl's official MediaWiki API (zh.moegirl.org.cn/api.php)."""
    from shared.discovery_contract import MAX_PAGE, MAX_CANDIDATES
    if not 1 <= page <= MAX_PAGE or limit > MAX_CANDIDATES:
        raise ValueError("百科图片分页或候选数超过上限")
    title_list = [titles] if isinstance(titles, str) else (titles or [])[:4]
    cleaned_titles = [t.strip()[:160] for t in dict.fromkeys(title_list) if str(t or "").strip()][:4]
    if not cleaned_titles or limit < 1:
        return []
    page = max(1, int(page))
    needed = limit * page
    api_base = "https://zh.moegirl.org.cn/api.php"
    get_bytes = http_get_bytes
    fetch = http_fetcher or get_bytes

    def _api_json(query_params: dict[str, Any], timeout: int = 5) -> dict[str, Any]:
        qs = urllib.parse.urlencode(query_params, quote_via=urllib.parse.quote)
        check_wave()
        try:
            st, _, raw, _ = fetch(
                f"{api_base}?{qs}",
                {"Referer": "https://zh.moegirl.org.cn/", "Accept": "application/json"},
                timeout,
                2 * 1024 * 1024,
            )
            if st != 200 or not raw:
                raise ValueError(f"HTTP {st} empty={not raw}")
            data = json.loads(_maybe_gunzip(raw).decode("utf-8", errors="ignore"))
            if not isinstance(data, dict) or not isinstance(data.get("query"), dict):
                raise ValueError("百科响应结构无效")
            result = data["query"]
            if not isinstance(result.get("pages", {}), dict):
                raise ValueError("百科页面结构无效")
            for key in ("redirects", "normalized"):
                rows = result.get(key, [])
                if not isinstance(rows, list) or any(
                    not isinstance(row, dict) or not isinstance(row.get("from"), str)
                    or not isinstance(row.get("to"), str) for row in rows[:12]
                ):
                    raise ValueError("百科重定向结构无效")
            return data
        except (OSError, ValueError, TypeError, RecursionError) as error:
            record("discovery_source_unavailable", "moegirl_images", error)
            return {}

    first_data = _api_json(
        {
            "action": "query",
            "titles": "|".join(cleaned_titles),
            "redirects": 1,
            "prop": "pageimages",
            "piprop": "original",
            "format": "json",
        }
    )
    query_obj = first_data.get("query") or {}
    pages_obj = query_obj.get("pages") or {}
    if not isinstance(pages_obj, dict) or not pages_obj:
        return []

    # Resolve redirect/normalization chain so caller-ordered title priority is preserved.
    norm_map = {n.get("from"): n.get("to") for n in (query_obj.get("normalized") or [])[:12] if isinstance(n, dict)}
    redir_map = {r.get("from"): r.get("to") for r in (query_obj.get("redirects") or [])[:12] if isinstance(r, dict)}

    def _resolve_target(t: str) -> str:
        cur = norm_map.get(t, t)
        for _ in range(3):
            nxt = redir_map.get(cur)
            if not nxt or nxt == cur:
                break
            cur = nxt
        return cur

    preferred_order = {
        _resolve_target(t).casefold(): idx for idx, t in enumerate(cleaned_titles)
    }

    valid_pages: list[tuple[int, str, dict[str, Any]]] = []
    for item in islice(pages_obj.values(), 4):
        if not isinstance(item, dict) or "missing" in item:
            continue
        pageid = item.get("pageid")
        if not isinstance(pageid, int) or pageid <= 0:
            continue
        p_title = str(item.get("title") or "").strip()
        if not p_title or p_title.lower().startswith(_MOEGIRL_NON_ARTICLE_PREFIXES):
            continue
        order_idx = preferred_order.get(p_title.casefold(), len(cleaned_titles))
        valid_pages.append((order_idx, p_title, item))
    if not valid_pages:
        return []
    valid_pages.sort(key=lambda row: (row[0], 0 if row[2].get("original") else 1))
    # Use the highest-priority matched page (preferring one with an infobox original image)
    # so a fallback homonym/disambiguation title in the batch never mixes unrelated characters in.
    chosen = next((row for row in valid_pages if isinstance(row[2].get("original"), dict) and row[2]["original"].get("source")), valid_pages[0])
    _, top_title, top_item = chosen

    out: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    def _append(
        url: str,
        title: str,
        page_title: str,
        w: int,
        h: int,
        *,
        is_pageimage: bool,
        file_title: str = "",
    ) -> None:
        norm = normalize_http_url(url)
        check_title = file_title if not is_pageimage else title
        if not norm or norm in seen_urls or _is_moegirl_noise_image(check_title, norm, is_pageimage=is_pageimage):
            return
        if w > 0 and h > 0 and min(w, h) < 200:
            return
        seen_urls.add(norm)
        out.append(
            {
                "image_url": norm,
                "fallback_url": "",
                "source_url": f"https://zh.moegirl.org.cn/{urllib.parse.quote(page_title)}",
                "title": title or page_title,
                "page_title": page_title,
                "file_title": file_title,
                "width": w,
                "height": h,
                "source_kind": "moegirl_main" if is_pageimage else "moegirl_gallery",
                "is_pageimage": is_pageimage,
                "engine": "moegirl",
                "domain": urllib.parse.urlsplit(norm).hostname,
            }
        )

    orig = top_item.get("original") or {}
    if isinstance(orig, dict) and orig.get("source"):
        orig_src = str(orig["source"])
        raw_pageimg = str(top_item.get("pageimage") or "").strip()
        if raw_pageimg:
            orig_file_title = raw_pageimg if raw_pageimg.lower().startswith(("file:", "文件:")) else f"File:{raw_pageimg}"
        else:
            orig_base = urllib.parse.unquote(orig_src.split("?", 1)[0].rsplit("/", 1)[-1]).strip()
            orig_file_title = f"File:{orig_base}" if orig_base else ""
        _append(
            orig_src,
            top_title,
            top_title,
            _parse_count(orig.get("width")),
            _parse_count(orig.get("height")),
            is_pageimage=True,
            file_title=orig_file_title,
        )

    # Pull additional article gallery originals from the chosen page when more candidates are needed.
    if len(out) < needed:
        gal_data = _api_json(
            {
                "action": "query",
                "titles": top_title,
                "redirects": 1,
                "generator": "images",
                "gimlimit": min(30, max(12, needed * 3)),
                "prop": "imageinfo",
                "iiprop": "url|size",
                "format": "json",
            }
        )
        gal_pages = (gal_data.get("query") or {}).get("pages") or {}
        extras: list[tuple[int, int, str, str, str, int, int]] = []
        for item in islice(gal_pages.values() if isinstance(gal_pages, dict) else (), 30):
            if not isinstance(item, dict) or not isinstance(item.get("imageinfo"), list) or not item["imageinfo"]:
                continue
            info = item["imageinfo"][0]
            if not isinstance(info, dict):
                continue
            f_title = str(item.get("title") or "").strip()
            url = normalize_http_url(str(info.get("url") or ""))
            w, h = _parse_count(info.get("width")), _parse_count(info.get("height"))
            if not url or url in seen_urls or _is_moegirl_noise_image(f_title, url, is_pageimage=False):
                continue
            if min(w, h) < 200:
                continue
            is_portrait = 1 if h >= w else 0
            extras.append((is_portrait, w * h, url, f"{top_title} {f_title}".strip(), f_title, w, h))
        extras.sort(key=lambda row: (row[0], row[1]), reverse=True)
        for _, _, url, label, f_title, w, h in extras:
            _append(url, label, top_title, w, h, is_pageimage=False, file_title=f_title)
            if len(out) >= needed:
                break

    offset = (page - 1) * limit
    return out[offset : offset + limit]


def _moegirl_candidate_titles(query: str) -> list[str]:
    """Derive clean candidate Moegirl article titles from a free-text image query."""
    raw_parts = [p.strip() for p in re.split(r"[\s/、,，·|]+", str(query or "")) if p.strip()]
    if not raw_parts:
        return []
    profiles_fn = load_search_site_profiles
    seed_games = {k.lower(): k for k in profiles_fn().get("bwiki_slug_seeds", {})}
    non_generic = [
        p for p in raw_parts
        if p.lower() not in _MOEGIRL_GENERIC_QUERY_TERMS
        and p.lower() not in _MOEGIRL_SHORT_LATIN_STOP
        and not p.lower().startswith("site:")
    ]
    if not non_generic:
        return []
    has_personify = any(cue in raw_parts or cue in str(query) for cue in _MOEGIRL_PERSONIFY_CUES)
    titles: list[str] = []

    def _add(t: str) -> None:
        t = t.strip()
        if t and t.lower() not in _MOEGIRL_SHORT_LATIN_STOP and t not in titles:
            titles.append(t)

    start = 0
    game_prefix = ""
    if len(non_generic) >= 2 and non_generic[0].lower() in seed_games:
        game_prefix = non_generic[0]
        start = 1
    primary = non_generic[start]

    if game_prefix:
        _add(f"{primary}({game_prefix})")
        _add(primary)
    else:
        stem = re.sub(r"[-_](?:chan|tan|kun|san)$", "", primary, flags=re.IGNORECASE)
        if stem != primary and stem:
            _add(f"{stem}娘")
        if has_personify and not primary.endswith("娘"):
            _add(f"{primary}娘")
        _add(primary)
        if stem != primary and stem:
            _add(stem)

    if start + 1 < len(non_generic):
        second = non_generic[start + 1]
        if second.lower() != primary.lower():
            if has_personify and not second.endswith("娘") and re.fullmatch(r"[A-Za-z0-9._-]+", second):
                _add(f"{second}娘")
            _add(second)
    return titles[:4]


def search_moegirl_images(
    query: str,
    *,
    limit: int = 6,
    page: int = 1,
    http_fetcher: HttpFetcher | None = None,
) -> list[dict[str, Any]]:
    """Search Moegirl Wiki via its official MediaWiki API (titles/redirects + opensearch fallback)."""
    q = str(query or "").strip()[:512]
    if not q or limit < 1:
        return []
    candidates = _moegirl_candidate_titles(q)
    if not candidates:
        return []
    images = fetch_moegirl_page_images(candidates, limit=limit, page=page, http_fetcher=http_fetcher)
    if images:
        return images

    # Opensearch fallback resolves full character names (e.g. "珂莱塔" -> "珂莱塔·莫塔里").
    anchor = candidates[1] if candidates[0].endswith(")") and len(candidates) > 1 else candidates[0]
    anchor = re.sub(r"\([^)]*\)$", "", anchor).strip()
    if not anchor:
        return []
    get_bytes = http_get_bytes
    fetch = http_fetcher or get_bytes
    qs = urllib.parse.urlencode({"action": "opensearch", "search": anchor, "limit": 3, "format": "json"})
    check_wave()
    try:
        st, _, raw, _ = fetch(
            f"https://zh.moegirl.org.cn/api.php?{qs}",
            {"Referer": "https://zh.moegirl.org.cn/", "Accept": "application/json"},
            4,
            512 * 1024,
        )
        if st != 200 or not raw:
            raise ValueError(f"HTTP {st} empty={not raw}")
        parsed = json.loads(_maybe_gunzip(raw).decode("utf-8", errors="ignore"))
    except (OSError, ValueError, TypeError, RecursionError) as error:
        record("discovery_source_unavailable", "moegirl_images", error)
        return []
    if not (isinstance(parsed, list) and len(parsed) >= 2 and isinstance(parsed[1], list)):
        return []
    hits = [
        str(t).strip() for t in parsed[1][:3]
        if isinstance(t, str) and str(t).strip() and anchor.lower() in str(t).lower()
    ][:2]
    if not hits:
        return []
    return fetch_moegirl_page_images(hits, limit=limit, page=page, http_fetcher=http_fetcher)


def extract_bwiki_slug_from_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url if "://" in url or url.startswith("//") else "//" + url)
        if parsed.hostname == "wiki.biligame.com":
            slug = parsed.path.strip("/").split("/", 1)[0]
            if re.fullmatch(r"[a-zA-Z0-9_-]+", slug):
                return slug
    except ValueError:
        pass
    return ""


def search_bwiki_images(
    wiki_slug: str,
    query: str,
    *,
    limit: int = 6,
    http_fetcher: HttpFetcher | None = None,
) -> list[dict[str, Any]]:
    """Search BWIKI's File namespace for original artwork with known dimensions."""
    from shared.discovery_contract import integer, MAX_PAGE
    limit = integer(limit, 'limit', 1, 16)

    if not re.fullmatch(r"[a-zA-Z0-9_-]+", wiki_slug) or not query.strip() or limit < 1:
        return []
    base = f"https://wiki.biligame.com/{wiki_slug}/"
    params = urllib.parse.urlencode({
        "action": "query", "generator": "search", "gsrnamespace": 6, "gsrsearch": query.strip(),
        "gsrlimit": limit * 2, "prop": "imageinfo", "iiprop": "url|size", "format": "json",
    }, quote_via=urllib.parse.quote)
    try:
        status, _, raw, _ = (http_fetcher or http_get_bytes)(
            base + "api.php?" + params, {"Referer": base}, 5, 2 * 1024 * 1024
        )
        if status != 200:
            record('discovery_source_unavailable', 'bwiki', ValueError(f'HTTP {status}'))
            return []
        pages = json.loads(_maybe_gunzip(raw)).get("query", {}).get("pages", {})
    except (ValueError, OSError, KeyError, TypeError) as error:
        record('discovery_source_unavailable', 'bwiki_images', error)
        return []
    out = []
    seen = set()
    for item in (pages.values() if isinstance(pages, dict) else pages or []):
        if not isinstance(item, dict) or not isinstance(item.get("imageinfo"), list) or not item["imageinfo"]:
            continue
        info = item["imageinfo"][0]
        title = str(item.get("title") or "")
        url = normalize_http_url(info.get("url") or "")
        name = (title + " " + urllib.parse.unquote(url.split("?")[0].rsplit("/", 1)[-1])).lower().replace("_", " ")
        w, h = _parse_count(info.get("width")), _parse_count(info.get("height"))
        if min(w, h) < 200 or not url.startswith(("http://", "https://")) or url in seen:
            continue
        if _is_low_quality_image_url(url) or any(
            word in name for word in ("icon", "bg.png", "btn", "frame", "border", "list-bg", "skill bg")
        ):
            continue
        seen.add(url)
        out.append({
            "image_url": url, "fallback_url": "", "source_url": info.get("descriptionurl") or base + urllib.parse.quote(title),
            "title": title, "width": w, "height": h, "source_kind": "bwiki_art", "engine": "bwiki",
            "domain": urllib.parse.urlsplit(url).hostname,
        })
        if len(out) >= limit:
            break
    return out


def search_bing_images(
    query: str,
    *,
    limit: int = 8,
    page: int = 1,
    aspect_hint: str = "any",
    style_hint: str = "any",
    min_size: str = "large",
    http_fetcher: HttpFetcher | None = None,
) -> list[dict[str, Any]]:
    """Server-side pure-HTTP Bing CN image search (returns original murl + fast Bing turl fallback)."""
    from shared.discovery_contract import integer, MAX_PAGE, MAX_CANDIDATES
    limit = integer(limit, 'limit', 1, 16)
    page = integer(page, 'page', 1, MAX_PAGE)

    q = str(query or "").strip()
    if not q:
        return []
    fetch = http_fetcher or (lambda u, h, t, m: http_get_bytes(u, h, t, m))
    filters = load_search_site_profiles()["bing_qft"]
    qft = (filters["min_size"].get(min_size, "") + filters["aspect_hint"].get(aspect_hint, "")
           + filters["style_hint"].get(style_hint, ""))
    count = max(6, limit * 2)
    params = {"q": q, "first": max(1, (page - 1) * count + 1), "count": count, "mmasync": 1}
    if qft:
        params["qft"] = qft
    def _fetch_bing(host: str, req_params: dict[str, Any]) -> str:
        url = f"https://{host}/images/async?" + urllib.parse.urlencode(req_params)
        check_wave()
        try:
            st, _h, raw, _u = fetch(
                url,
                {
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                    "Referer": f"https://{host}/images",
                },
                5,
                2 * 1024 * 1024,
            )
            if st != 200:
                raise ValueError(f"HTTP {st}")
            return _maybe_gunzip(raw).decode("utf-8", errors="ignore")
        except (OSError, ValueError, TypeError, KeyError) as error:
            record("discovery_source_unavailable", "bing_images", error)
            return ""

    # Try cn.bing.com first for compatibility, then fall back to www.bing.com when cn.bing.com
    # redirects to &cc=cn and returns an empty 200 body; relax strict qft only when HTML returned 0 items.
    txt = _fetch_bing("cn.bing.com", params)
    used_host = "cn.bing.com"
    if not txt:
        txt = _fetch_bing("www.bing.com", params)
        used_host = "www.bing.com"
    if txt and "qft" in params and not re.search(r'm="(\{[^"]+\})"', txt):
        relaxed = {k: v for k, v in params.items() if k != "qft"}
        relaxed_txt = _fetch_bing(used_host, relaxed)
        if relaxed_txt:
            txt = relaxed_txt
    if not txt:
        return []

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for hit in islice(re.finditer(r'm="(\{[^"]+\})"', txt), MAX_CANDIDATES):
        try:
            obj = json.loads(html_lib.unescape(hit.group(1)))
        except (ValueError, RecursionError):
            continue
        if not isinstance(obj, dict):
            continue
        murl = normalize_http_url(str(obj.get("murl") or ""))
        turl = normalize_http_url(str(obj.get("turl") or ""))
        purl = normalize_http_url(str(obj.get("purl") or ""))
        title = _strip_html_tags(obj.get("t") or "")[:90]
        if not murl.startswith(("http://", "https://")):
            continue
        if murl in seen or _is_low_quality_image_url(murl) or is_watermark_or_blocked_image_url(purl):
            continue
        seen.add(murl)
        out.append(
            {
                "image_url": murl,
                "fallback_url": turl if turl.startswith(("http://", "https://")) else "",
                "source_url": purl or murl,
                "title": title or q,
                "source_kind": "web_image",
                "engine": "bing",
                "width": _parse_count(obj.get("w") or obj.get("width")),
                "height": _parse_count(obj.get("h") or obj.get("height")),
            }
        )
        if len(out) >= limit:
            break
    return out


def search_360_images(
    query: str,
    *,
    limit: int = 8,
    page: int = 1,
    http_fetcher: HttpFetcher | None = None,
) -> list[dict[str, Any]]:
    """Server-side pure-HTTP 360 image search fallback."""
    from shared.discovery_contract import integer, MAX_PAGE
    limit = integer(limit, 'limit', 1, 16)
    page = integer(page, 'page', 1, MAX_PAGE)

    q = str(query or "").strip()
    if not q:
        return []
    fetch = http_fetcher or (lambda u, h, t, m: http_get_bytes(u, h, t, m))
    count = max(6, limit * 2)
    url = f"https://image.so.com/j?q={urllib.parse.quote(q)}&sn={max(0, (page - 1) * count)}&pn={count}"
    check_wave()
    try:
        st, _h, raw, _u = fetch(
            url,
            {"Referer": "https://image.so.com/", "Accept": "application/json, text/plain, */*"},
            6,
            2 * 1024 * 1024,
        )
        if st != 200 or not raw:
            record('discovery_source_unavailable', '360_images', ValueError(f'HTTP {st}; empty={not raw}'))
            return []
        j = json.loads(_maybe_gunzip(raw).decode("utf-8", errors="ignore"))
        if not isinstance(j, dict) or not isinstance(j.get("list"), list):
            raise ValueError("图片来源未返回合法列表")
        items = j["list"][:count]
    except (ValueError, OSError, KeyError, TypeError, RecursionError) as error:
        record('discovery_source_unavailable', '360_images', error)
        return []

    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for it in items:
        if not isinstance(it, dict):
            continue
        img_u = normalize_http_url(str(it.get("img") or it.get("thumb_bak") or ""))
        thumb_u = normalize_http_url(str(it.get("thumb") or ""))
        if not img_u.startswith(("http://", "https://")) or img_u in seen or _is_low_quality_image_url(img_u):
            continue
        if is_watermark_or_blocked_image_url(str(it.get("link") or "")):
            continue
        seen.add(img_u)
        out.append(
            {
                "image_url": img_u,
                "fallback_url": thumb_u if thumb_u.startswith(("http://", "https://")) else "",
                "source_url": normalize_http_url(str(it.get("link") or "")) or img_u,
                "title": _strip_html_tags(it.get("title") or "")[:90] or q,
                "width": int(it.get("width") or 0),
                "height": int(it.get("height") or 0),
                "source_kind": "web_image",
                "engine": "360",
            }
        )
        if len(out) >= limit:
            break
    return out


def extract_webpage_media(html_text: str, base_url: str, *, max_images: int = 6) -> dict[str, Any]:
    """Extract clean reference images (og:image / twitter:image / content <img>) & video URLs from raw HTML."""
    if not html_text:
        return {"images": [], "videos": []}

    images: list[dict[str, Any]] = []
    videos: list[str] = []
    seen_img: set[str] = set()
    seen_vid: set[str] = set()

    def _add_img(raw_u: str, priority: int, alt: str = "") -> None:
        u = normalize_http_url(html_lib.unescape(str(raw_u or "").strip()))
        if not u or u.startswith("data:"):
            return
        abs_u = urllib.parse.urljoin(base_url, u)
        if not abs_u.startswith(("http://", "https://")) or abs_u in seen_img:
            return
        if _is_low_quality_image_url(abs_u):
            return
        seen_img.add(abs_u)
        images.append({"url": abs_u, "priority": priority, "title": _strip_html_tags(alt)[:80]})

    def _add_vid(raw_u: str) -> None:
        u = normalize_http_url(html_lib.unescape(str(raw_u or "").strip()))
        if not u or u.startswith("data:"):
            return
        abs_u = urllib.parse.urljoin(base_url, u)
        if abs_u.startswith(("http://", "https://")) and abs_u not in seen_vid:
            seen_vid.add(abs_u)
            videos.append(abs_u)

    # 1. Meta tags: og:image, twitter:image, og:video
    for tag in re.findall(r"<meta\b[^>]+>", html_text, re.IGNORECASE):
        prop_m = re.search(r'(?:property|name)\s*=\s*["\']([^"\']+)["\']', tag, re.IGNORECASE)
        cont_m = re.search(r'content\s*=\s*["\']([^"\']+)["\']', tag, re.IGNORECASE)
        if not prop_m or not cont_m:
            continue
        key = prop_m.group(1).strip().lower()
        val = cont_m.group(1).strip()
        if key in ("og:image", "og:image:secure_url", "twitter:image", "twitter:image:src"):
            _add_img(val, priority=10)
        elif key in ("og:video", "og:video:url", "og:video:secure_url"):
            _add_vid(val)

    # 2. Content <img> tags (handle lazy-loading data-actualsrc / data-original / data-src / src)
    body_html = re.sub(r"<(script|style|noscript|nav|header|footer)[^>]*>[\s\S]*?</\1>", " ", html_text, flags=re.IGNORECASE)
    for tag in re.findall(r"<img\b[^>]+>", body_html, re.IGNORECASE):
        w_m = re.search(r'\bwidth\s*=\s*["\']?(\d+)', tag, re.IGNORECASE)
        h_m = re.search(r'\bheight\s*=\s*["\']?(\d+)', tag, re.IGNORECASE)
        w = int(w_m.group(1)) if w_m else 0
        h = int(h_m.group(1)) if h_m else 0
        if (w and w < 120) or (h and h < 120):
            continue
        alt_m = re.search(r'\balt\s*=\s*["\']([^"\']*)["\']', tag, re.IGNORECASE)
        alt = alt_m.group(1) if alt_m else ""
        src = ""
        for attr in ("data-actualsrc", "data-original", "data-lazy-src", "data-src", "src"):
            sm = re.search(rf'\b{attr}\s*=\s*["\']([^"\']+)["\']', tag, re.IGNORECASE)
            if sm and not sm.group(1).strip().startswith("data:"):
                src = sm.group(1).strip()
                break
        if src:
            prio = 7 if (w >= 300 or h >= 300) else 5
            _add_img(src, priority=prio, alt=alt)

    # 3. Direct <video> / <source> MP4 URLs
    for tag in re.findall(r"<(?:video|source)\b[^>]+>", body_html, re.IGNORECASE):
        sm = re.search(r'\bsrc\s*=\s*["\']([^"\']+)["\']', tag, re.IGNORECASE)
        if sm and ".mp4" in sm.group(1).lower():
            _add_vid(sm.group(1))

    images.sort(key=lambda x: x["priority"], reverse=True)
    return {"images": images[:max_images], "videos": videos[:3]}


def build_image_gallery_grid(image_paths: list[Path], out_jpg: Path, *, max_images: int = 9) -> Path | None:
    """Assemble multiple downloaded gallery images (e.g. XHS/Douyin 图文 notes) into a single VLM contact sheet."""
    valid = [p for p in image_paths if p and p.exists() and p.stat().st_size > 128][:max_images]
    if not valid:
        return None
    out_jpg.parent.mkdir(parents=True, exist_ok=True)
    if len(valid) == 1:
        if shutil.which("ffmpeg") is None:
            shutil.copy2(valid[0], out_jpg)
            return out_jpg
        r = subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(valid[0]), "-vf", "scale='min(1280,iw)':-2", "-q:v", "3", str(out_jpg)],
            capture_output=True,
            timeout=20,
        )
        if r.returncode == 0 and out_jpg.exists():
            return out_jpg
        shutil.copy2(valid[0], out_jpg)
        return out_jpg

    if shutil.which("ffmpeg") is None:
        shutil.copy2(valid[0], out_jpg)
        return out_jpg

    cols = 2 if len(valid) <= 4 else 3
    rows = int(math.ceil(len(valid) / cols))
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for p in valid:
        cmd.extend(["-i", str(p)])
    filters = []
    labels = []
    for idx in range(len(valid)):
        filters.append(
            f"[{idx}:v]scale=480:480:force_original_aspect_ratio=decrease,"
            f"pad=480:480:(ow-iw)/2:(oh-ih)/2:color=0x181818,setsar=1[v{idx}]"
        )
        labels.append(f"[v{idx}]")
    filters.append(f"{''.join(labels)}concat=n={len(valid)}:v=1:a=0,tile={cols}x{rows}:padding=6:color=0x111111[out]")
    cmd.extend(["-filter_complex", ";".join(filters), "-map", "[out]", "-frames:v", "1", "-q:v", "3", str(out_jpg)])
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=30)
        if r.returncode == 0 and out_jpg.exists() and out_jpg.stat().st_size > 1024:
            return out_jpg
    except Exception:
        pass
    shutil.copy2(valid[0], out_jpg)
    return out_jpg

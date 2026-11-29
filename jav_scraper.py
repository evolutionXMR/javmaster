import asyncio
import html
import json
import os
import re
import shutil
import tempfile
import time
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import aiohttp

try:
    # curl_cffi impersonates a real browser's TLS/JA3 fingerprint, which is
    # required to get past Cloudflare on JavDB/JavLibrary from the TrueNAS
    # network. Plain aiohttp is fingerprinted and returns 403 "Just a moment".
    from curl_cffi.requests import AsyncSession as _CurlAsyncSession
    _HAS_CURL_CFFI = True
except Exception:  # pragma: no cover - optional dependency / portable bundles
    _CurlAsyncSession = None
    _HAS_CURL_CFFI = False

try:
    from config import (
        FANZA_BASE_URL, JAVBUS_BASE_URL, JAVDB_BASE_URL, JAVLIBRARY_BASE_URL,
        METADATA_SOURCE_ORDER,
    )
except ImportError:  # Backward compatibility with older config.py in portable bundles.
    from config import JAVBUS_BASE_URL
    FANZA_BASE_URL = os.environ.get("FANZA_BASE_URL", "https://www.dmm.co.jp")
    JAVDB_BASE_URL = os.environ.get("JAVDB_BASE_URL", "https://javdb.com")
    JAVLIBRARY_BASE_URL = os.environ.get("JAVLIBRARY_BASE_URL", "https://www.javlibrary.com")
    METADATA_SOURCE_ORDER = os.environ.get("METADATA_SOURCE_ORDER", "javdb,javbus,javlibrary")

try:
    from config import SCRAPE_SOURCE_ORDER
except ImportError:  # Older config.py without a scraper-specific order.
    SCRAPE_SOURCE_ORDER = os.environ.get("SCRAPE_SOURCE_ORDER") or METADATA_SOURCE_ORDER

# Optional FlareSolverr (https://github.com/FlareSolverr/FlareSolverr) endpoint.
# TLS impersonation alone no longer passes JavLibrary's Cloudflare managed
# challenge; a real headless browser does. When set, a challenge page is solved
# once through FlareSolverr and the resulting ``cf_clearance`` cookie + user
# agent are reused by curl_cffi for all later requests (fast path).
FLARESOLVERR_URL = os.environ.get("FLARESOLVERR_URL", "").strip()
FLARESOLVERR_TIMEOUT = int(os.environ.get("FLARESOLVERR_TIMEOUT", "90") or 90)
# JavLibrary's Cloudflare rate limit answers HTTP 429 to bursts (~7 requests
# in a few seconds); one request every 2s was measured as sustainable.
HOST_MIN_INTERVAL = {"javlibrary.com": float(os.environ.get("JAVLIBRARY_MIN_INTERVAL", "2.5") or 2.5)}
RATE_LIMIT_RETRIES = 2
CF_CLEARANCE_FILE = os.environ.get(
    "CF_CLEARANCE_FILE", os.path.join(os.environ.get("DATA_DIR", "/app/data"), "cf_clearance.json")
)

# Browser impersonation profile used by curl_cffi to defeat Cloudflare.
IMPERSONATE = os.environ.get("SCRAPER_IMPERSONATE", "chrome124")

# Group 1 is the movie code; group 2 is an optional Chinese-subtitle marker
# directly after the code (``-C``/``_C``/``-CH``/``_CH``/``CH``). ``-CD1`` or a
# following letter word (``-Cute``) never counts as a subtitle marker because of
# the trailing (?![A-Z0-9]) guard. Text is upper-cased and ``_`` -> ``-`` first.
CODE_RE = re.compile(
    r"(?<![A-Z0-9])([A-Z]{2,8}-\d{2,5}|FC2[-\s]*PPV[-\s]*\d{5,8}|FC2[-\s]*\d{5,8})(-CH|-C|CH)?(?![A-Z0-9])",
    re.I,
)
SUBTITLE_EXTS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx"}
VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".wmv", ".mov", ".m4v", ".ts", ".m2ts", ".flv",
    ".rmvb", ".rm", ".mpg", ".mpeg", ".webm", ".iso",
}
# Titles of age-verification / region-block / anti-bot pages. These must never
# be accepted as movie metadata from any source.
_BLOCK_TITLE_MARKERS = (
    "年齢認証", "年齢確認", "age verification", "just a moment", "attention required",
    "access denied", "お住まいの地域からご利用になれません", "not available in your region",
)
# Raw-HTML markers only present on Cloudflare challenge pages.
_BLOCK_RAW_MARKERS = ("cf-chl", "cf_chl_opt", "cf-browser-verification")
_BLOCK_TEXT_MARKERS = ("お住まいの地域からご利用になれません", "not available in your region")
_XML_INVALID_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_UNSAFE_NAME_RE = re.compile(r"[\\/:*?\"<>|\x00-\x1f\x7f]")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.7",
    # JavBus otherwise redirects to /doc/driver-verify (age gate) and every
    # lookup fails; these cookies satisfy the gate and are harmless elsewhere.
    "Cookie": "age=verified; existmag=all",
}


def _strip_tags(raw: str) -> str:
    raw = re.sub(r"<(script|style).*?</\1>", " ", raw or "", flags=re.S | re.I)
    raw = re.sub(r"<br\s*/?>", "\n", raw, flags=re.I)
    raw = re.sub(r"<[^>]+>", " ", raw)
    return re.sub(r"[ \t\r\f\v]+", " ", html.unescape(raw)).strip()


def _clean_text(raw: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(raw or "")).strip()


def _truncate_bytes(text: str, max_bytes: int) -> str:
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text
    return data[:max_bytes].decode("utf-8", "ignore")


def _safe_name(name: str, fallback: str = "unknown", max_bytes: int = 120) -> str:
    """Filesystem-safe single path component, capped at ``max_bytes`` UTF-8 bytes."""
    name = unicodedata.normalize("NFKC", str(name or ""))
    name = _UNSAFE_NAME_RE.sub("", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    if not name:
        name = fallback
    return _truncate_bytes(name, max_bytes).rstrip(" .") or fallback


def _actor_folder_name(actors: list[str] | None) -> str:
    clean_actors = []
    for actor in actors or []:
        name = _safe_name(actor, "")
        if name and name not in clean_actors:
            clean_actors.append(name)
    if not clean_actors:
        return "未知女优"
    if len(clean_actors) > 3:
        return "多人作品"
    return _safe_name(",".join(clean_actors), "未知女优")


def _normalize_code(code: str) -> str:
    """Canonical display form; every FC2 variant becomes ``FC2-PPV-<digits>``."""
    code = unicodedata.normalize("NFKC", str(code or "")).upper().strip()
    m = re.fullmatch(r"FC2[-_\s]*(?:PPV[-_\s]*)?(\d{5,8})", code)
    if m:
        return f"FC2-PPV-{m.group(1)}"
    return code


def _split_code_key(key: str) -> tuple[str, str] | None:
    m = re.fullmatch(r"([A-Z0-9]*?[A-Z])(\d+)", key)
    return (m.group(1), m.group(2)) if m else None


def _code_key(code: str) -> str:
    """Comparison key: upper-case, no separators, numeric part without leading zeros."""
    text = re.sub(r"[^A-Z0-9]+", "", unicodedata.normalize("NFKC", str(code or "")).upper())
    parts = _split_code_key(text)
    if not parts:
        return text
    prefix, number = parts
    if prefix in ("FC2", "FC2PPV"):
        prefix = "FC2PPV"
    return f"{prefix}{int(number)}"


def _codes_match(a: str, b: str) -> bool:
    ka, kb = _code_key(a), _code_key(b)
    return bool(ka) and ka == kb


def _text_mentions_code(text: str, code: str) -> bool:
    """True when ``text`` contains ``code`` as a whole token (IPX-123 != SIPX-1234 / IPX-1234)."""
    parts = _split_code_key(_code_key(code))
    if not parts:
        return False
    prefix, number = parts
    if prefix == "FC2PPV":
        prefix_re = r"FC2[-_\s]*(?:PPV[-_\s]*)?"
    else:
        prefix_re = r"[-_\s]*".join(re.escape(p) for p in re.findall(r"[A-Z]+|\d+", prefix)) + r"[-_\s]*"
    pattern = rf"(?<![A-Z0-9]){prefix_re}0*{number}(?!\d)"
    return re.search(pattern, unicodedata.normalize("NFKC", str(text or "")), re.I) is not None


def extract_movie_code(path_or_name: str) -> str:
    text = unicodedata.normalize("NFKC", str(path_or_name or "")).upper().replace("_", "-")
    m = CODE_RE.search(text)
    if not m:
        return ""
    return _normalize_code(m.group(1))


def extract_movie_code_info(path_or_name: str) -> dict:
    text = unicodedata.normalize("NFKC", str(path_or_name or "")).upper().replace("_", "-")
    m = CODE_RE.search(text)
    if not m:
        return {"code": "", "local_code": "", "has_chinese_subtitle": False}
    code = _normalize_code(m.group(1))
    has_chinese_subtitle = bool(m.group(2))
    local_code = f"{code}-C" if has_chinese_subtitle else code
    return {"code": code, "local_code": local_code, "has_chinese_subtitle": has_chinese_subtitle}


def _first_group(pattern: str, text: str, flags=re.S | re.I) -> str:
    m = re.search(pattern, text or "", flags)
    return html.unescape(m.group(1)).strip() if m else ""


def _abs_url(url: str, base_url: str | None = None) -> str:
    url = html.unescape(url or "").strip()
    if url.startswith("//"):
        return "https:" + url
    base = (base_url or JAVBUS_BASE_URL).rstrip() or JAVBUS_BASE_URL
    return urljoin(base.rstrip("/") + "/", url)


def _dedupe_list(values: list[str]) -> list[str]:
    out = []
    for value in values or []:
        text = _clean_text(value)
        if text and text not in out:
            out.append(text)
    return out


def _metadata(code: str, source: str, url: str = "", **kwargs) -> dict:
    data = {
        "code": code.upper(),
        "title": code.upper(),
        "url": url,
        "cover": "",
        "date": "",
        "runtime": "",
        "director": "",
        "studio": "",
        "publisher": "",
        "series": "",
        "actors": [],
        "genres": [],
        "source": source,
        # Code shown on the fetched page itself; validated against the request.
        "page_code": "",
    }
    for key, value in kwargs.items():
        if value is not None:
            data[key] = value
    data["actors"] = _dedupe_list(data.get("actors") or [])
    data["genres"] = _dedupe_list(data.get("genres") or [])
    return data


def _label_value(page: str, zh_label: str) -> str:
    # JavBus detail blocks are usually: <p><span class="header">發行日期</span>: 2024-01-01</p>
    pattern = rf"<span[^>]*class=[\"']header[\"'][^>]*>\s*{re.escape(zh_label)}\s*:?\s*</span>(.*?)</p>"
    return _strip_tags(_first_group(pattern, page)).lstrip(":： ")


def _label_links(page: str, zh_label: str, href_part: str | None = None) -> list[str]:
    pattern = rf"<span[^>]*class=[\"']header[\"'][^>]*>\s*{re.escape(zh_label)}\s*:?\s*</span>(.*?)</p>"
    block = _first_group(pattern, page)
    if not block:
        return []
    vals = []
    for href, body in re.findall(r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", block, re.S | re.I):
        if href_part and href_part not in href:
            continue
        text = _strip_tags(body)
        if text and text not in vals:
            vals.append(text)
    if not vals:
        plain = _strip_tags(block).lstrip(":： ")
        if plain:
            vals.append(plain)
    return vals


def parse_javbus_detail(page: str, code: str, url: str) -> dict:
    title = _strip_tags(_first_group(r"<h3[^>]*>(.*?)</h3>", page))
    page_code = (_label_value(page, "識別碼") or _label_value(page, "识别码")
                 or extract_movie_code(title))
    if title.upper().startswith(code.upper()):
        title = title[len(code):].strip(" -_") or title
    cover = _first_group(r"<a[^>]+class=[\"']bigImage[\"'][^>]+href=[\"']([^\"']+)[\"']", page)
    if not cover:
        cover = _first_group(r"<img[^>]+src=[\"']([^\"']+)[\"'][^>]*(?:class=[\"']cover[\"']|id=[\"']bigImage[\"'])", page)
    actors = []
    for body in re.findall(r"<div[^>]+class=[\"'][^\"']*star-name[^\"']*[\"'][^>]*>(.*?)</div>", page, re.S | re.I):
        name = _strip_tags(body)
        if name and name not in actors:
            actors.append(name)
    # JavBus renders both genres and actors as <span class="genre">; actor spans
    # carry onmouseover and link to /star/. Only /genre/ links are genres.
    genres, star_actors = [], []
    for attrs, body in re.findall(r"<span\b([^>]*\bclass=[\"'][^\"']*\bgenre\b[^\"']*[\"'][^>]*)>(.*?)</span>", page, re.S | re.I):
        text = _strip_tags(body)
        if not text:
            continue
        hrefs = re.findall(r"<a\b[^>]*href=[\"']([^\"']+)[\"']", body, re.S | re.I)
        if any("/star/" in href for href in hrefs) or "onmouseover" in attrs.lower():
            if text not in star_actors:
                star_actors.append(text)
            continue
        if any("/genre/" in href for href in hrefs) and text not in genres:
            genres.append(text)
    if not actors:
        actors = star_actors or _label_links(page, "演員", "/star/") or _label_links(page, "演员", "/star/")
    if not genres:
        genres = _label_links(page, "類別", "/genre/") or _label_links(page, "类别", "/genre/")
    return _metadata(
        code, "javbus", url,
        title=title or code.upper(),
        cover=_abs_url(cover, JAVBUS_BASE_URL) if cover else "",
        date=_label_value(page, "發行日期") or _label_value(page, "发行日期"),
        runtime=_label_value(page, "長度") or _label_value(page, "长度"),
        director=(_label_links(page, "導演", "/director/") or _label_links(page, "导演", "/director/") or [""])[0],
        studio=(_label_links(page, "製作商", "/studio/") or _label_links(page, "制作商", "/studio/") or [""])[0],
        publisher=(_label_links(page, "發行商", "/label/") or _label_links(page, "发行商", "/label/") or [""])[0],
        series=(_label_links(page, "系列", "/series/") or [""])[0],
        actors=actors,
        genres=genres,
        page_code=page_code,
    )


def _dmm_field(page: str, labels: tuple[str, ...], links_only: bool = False) -> list[str]:
    for label in labels:
        pattern = rf"<tr[^>]*>\s*<td[^>]*>(?:<[^>]+>)*\s*{re.escape(label)}\s*(?:</[^>]+>)*\s*</td>\s*<td[^>]*>(.*?)</td>\s*</tr>"
        block = _first_group(pattern, page)
        if not block:
            pattern = rf"<th[^>]*>\s*{re.escape(label)}\s*</th>\s*<td[^>]*>(.*?)</td>"
            block = _first_group(pattern, page)
        if not block:
            continue
        vals = []
        for body in re.findall(r"<a\b[^>]*>(.*?)</a>", block, re.S | re.I):
            text = _strip_tags(body)
            if text and text not in vals:
                vals.append(text)
        if vals or links_only:
            return vals
        plain = _strip_tags(block).lstrip(":： ")
        return [plain] if plain else []
    return []


def _is_fanza_blocked_page(page: str) -> bool:
    text = _strip_tags(page)
    lowered = text.lower()
    blocked_markers = (
        "年齢認証",
        "年齢確認",
        "age verification",
        "お住まいの地域からご利用になれません",
        "not available in your region",
        "this content is not available in your region",
    )
    return any(marker.lower() in lowered for marker in blocked_markers)


def _looks_blocked(text: str) -> bool:
    lowered = str(text or "").lower()
    return any(marker.lower() in lowered for marker in _BLOCK_TITLE_MARKERS)


def _is_blocked_page(page: str) -> bool:
    """Age-verification, region-block or Cloudflare challenge page (any source)."""
    raw = str(page or "")
    lowered = raw.lower()
    if any(marker in lowered for marker in _BLOCK_RAW_MARKERS):
        return True
    heads = " ".join(
        _strip_tags(_first_group(pattern, raw))
        for pattern in (r"<title[^>]*>(.*?)</title>", r"<h1[^>]*>(.*?)</h1>")
    )
    if _looks_blocked(heads):
        return True
    text = _strip_tags(raw).lower()
    return any(marker.lower() in text for marker in _BLOCK_TEXT_MARKERS)


def _metadata_problem(meta: dict, code: str, require_page_code: bool = True) -> str:
    if not isinstance(meta, dict):
        return "元数据格式无效"
    title = _clean_text(meta.get("title"))
    if not title or _codes_match(title, code):
        return "标题为空"
    if _looks_blocked(title):
        return f"标题为年龄认证/地区限制/Cloudflare 验证页面: {title[:40]}"
    if not _codes_match(meta.get("code"), code):
        return f"番号不一致: {meta.get('code')}"
    if require_page_code:
        page_code = _clean_text(meta.get("page_code"))
        if not page_code:
            return "页面未标识番号"
        if not _codes_match(page_code, code):
            return f"页面番号 {page_code} 与请求番号不一致"
    return ""


def validate_metadata(meta: dict, code: str, require_page_code: bool = True) -> dict:
    """Common gate for every fetcher result; raise so the caller tries the next source."""
    problem = _metadata_problem(meta, code, require_page_code)
    if problem:
        source = meta.get("source") if isinstance(meta, dict) else ""
        raise ValueError(f"{source or '数据源'} 元数据无效 ({code}): {problem}")
    return meta


def _accept_detail(parser, page: str, status: int, code: str, url: str) -> tuple[dict | None, str]:
    """Parse a candidate detail page; return (meta, "") only for a valid, matching page."""
    if status != 200 or not page:
        return None, f"HTTP {status}"
    if _is_blocked_page(page):
        return None, "年龄认证/地区限制/Cloudflare 验证页面"
    try:
        meta = parser(page, code, url)
    except ValueError as exc:
        return None, str(exc)
    problem = _metadata_problem(meta, code)
    return (None, problem) if problem else (meta, "")


def _not_found(source: str, reason: str = "") -> ValueError:
    return ValueError(f"{source} 未找到" + (f" ({reason})" if reason else ""))


def _fanza_cid_code(cid: str) -> str:
    # DMM cids look like ipx00123, 1sdde00123 or h_1234abc00123.
    return re.sub(r"^(?:h_)?\d*", "", str(cid or "").strip().lower())


def parse_fanza_detail(page: str, code: str, url: str) -> dict:
    if _is_fanza_blocked_page(page):
        raise ValueError("FANZA/DMM 返回年龄认证或地区限制页面")
    title = (_strip_tags(_first_group(r"<h1[^>]*[^>]*>(.*?)</h1>", page))
             or _strip_tags(_first_group(r"<title[^>]*>(.*?)</title>", page)))
    title = re.sub(r"\s*-\s*FANZA.*$", "", title, flags=re.I).strip()
    page_code = _fanza_cid_code((_dmm_field(page, ("品番",)) or [""])[0]
                                or _first_group(r"cid=([A-Za-z0-9_]+)", url))
    cover = (_first_group(r"<meta[^>]+property=[\"']og:image[\"'][^>]+content=[\"']([^\"']+)[\"']", page)
             or _first_group(r"<img[^>]+id=[\"']package-image[\"'][^>]+src=[\"']([^\"']+)[\"']", page)
             or _first_group(r"<a[^>]+name=[\"']package-image[\"'][^>]+href=[\"']([^\"']+)[\"']", page))
    return _metadata(
        code, "fanza", url,
        title=title or code.upper(),
        cover=_abs_url(cover, FANZA_BASE_URL) if cover else "",
        date=(_dmm_field(page, ("発売日", "配信開始日", "配信日")) or [""])[0],
        runtime=(_dmm_field(page, ("収録時間", "再生時間")) or [""])[0],
        director=(_dmm_field(page, ("監督",), links_only=True) or [""])[0],
        studio=(_dmm_field(page, ("メーカー",), links_only=True) or [""])[0],
        publisher=(_dmm_field(page, ("レーベル",), links_only=True) or [""])[0],
        series=(_dmm_field(page, ("シリーズ",), links_only=True) or [""])[0],
        actors=_dmm_field(page, ("出演者", "女優"), links_only=True),
        genres=_dmm_field(page, ("ジャンル",), links_only=True),
        page_code=page_code,
    )


def parse_javdb_detail(page: str, code: str, url: str) -> dict:
    title = (_strip_tags(_first_group(r"<strong[^>]*class=[\"'][^\"']*current-title[^\"']*[\"'][^>]*>(.*?)</strong>", page))
             or _strip_tags(_first_group(r"<h2[^>]*[^>]*>(.*?)</h2>", page))
             or _strip_tags(_first_group(r"<title[^>]*>(.*?)</title>", page)))
    id_block = re.sub(r"\s+", "", _strip_tags(_first_group(r"<strong[^>]*>\s*(?:番號|番号|ID)\s*:?\s*</strong>(.*?)</div>", page)))
    page_code = (extract_movie_code(id_block) or id_block
                 or extract_movie_code(_strip_tags(_first_group(r"<h2[^>]*>(.*?)</h2>", page)))
                 or extract_movie_code(_strip_tags(_first_group(r"<title[^>]*>(.*?)</title>", page))))
    if title.upper().startswith(code.upper()):
        title = title[len(code):].strip(" -_") or title
    cover = (_first_group(r"<img[^>]+class=[\"'][^\"']*video-cover[^\"']*[\"'][^>]+src=[\"']([^\"']+)[\"']", page)
             or _first_group(r"<img[^>]+src=[\"']([^\"']+)[\"'][^>]+class=[\"'][^\"']*video-cover[^\"']*[\"']", page)
             or _first_group(r"<a[^>]+data-fancybox=[\"']gallery[\"'][^>]+href=[\"']([^\"']+\.jpg)[\"']", page)
             or _first_group(r"class=[\"']column column-video-cover[\"'][^>]*>.*?href=[\"']([^\"']+\.jpg)[\"']", page)
             or _first_group(r"<meta[^>]+property=[\"']og:image[\"'][^>]+content=[\"']([^\"']+)[\"']", page))
    def items(label: str) -> list[str]:
        block = _first_group(rf"<strong[^>]*>\s*{re.escape(label)}\s*:?\s*</strong>(.*?)</div>", page)
        vals = [_strip_tags(x) for x in re.findall(r"<a\b[^>]*>(.*?)</a>", block, re.S | re.I)]
        vals = _dedupe_list(vals)
        if vals:
            return vals
        plain = _strip_tags(block).lstrip(":： ")
        return [plain] if plain else []
    return _metadata(
        code, "javdb", url,
        title=title or code.upper(),
        cover=_abs_url(cover, JAVDB_BASE_URL) if cover else "",
        date=(items("日期") or items("Released Date") or [""])[0],
        runtime=(items("時長") or items("片长") or items("Duration") or [""])[0],
        studio=(items("片商") or items("Maker") or [""])[0],
        publisher=(items("發行") or items("发行") or items("Publisher") or [""])[0],
        series=(items("系列") or items("Series") or [""])[0],
        actors=items("演員") or items("演员") or items("Actor"),
        genres=items("類別") or items("类别") or items("Tags"),
        page_code=page_code,
    )


def _javlibrary_item(page: str, field: str) -> str:
    """Value cell of one ``<div id="video_xxx" class="item">`` row."""
    block = _first_group(rf"<div[^>]+id=[\"']{re.escape(field)}[\"'][^>]*>(.*?)</div>", page)
    if not block:
        return ""
    cells = re.findall(r"<td([^>]*)>(.*?)</td>", block, re.S | re.I)
    for attrs, body in cells:
        if re.search(r"class=[\"'](?:header|icon)[\"']", attrs):
            continue
        return _strip_tags(body).replace("\xa0", " ").strip()
    return ""


def parse_javlibrary_detail(page: str, code: str, url: str) -> dict:
    title = _strip_tags(_first_group(r"<div[^>]+id=[\"']video_title[\"'][^>]*>\s*<h3[^>]*>(.*?)</h3>", page))
    page_code = _javlibrary_item(page, "video_id") or extract_movie_code(title)
    for prefix in (page_code, code):
        if prefix and title.upper().startswith(prefix.upper()):
            title = title[len(prefix):].strip(" -_")
            break
    cover = _first_group(r"<img[^>]+id=[\"']video_jacket_img[\"'][^>]+src=[\"']([^\"']+)[\"']", page)
    cast = _first_group(r"<div[^>]+id=[\"']video_cast[\"'][^>]*>(.*?)</div>", page)
    actors = _dedupe_list([_strip_tags(x) for x in re.findall(r"<span[^>]+class=[\"']star[^\"']*[\"'][^>]*>\s*<a[^>]*>(.*?)</a>", cast or page, re.S | re.I)])
    genres_block = _first_group(r"<div[^>]+id=[\"']video_genres[\"'][^>]*>(.*?)</div>", page)
    genres = _dedupe_list([_strip_tags(x) for x in re.findall(r"<span[^>]+class=[\"']genre[^\"']*[\"'][^>]*>\s*<a[^>]*>(.*?)</a>", genres_block or page, re.S | re.I)])
    # JavLibrary appends the cast to the title ("... 七ツ森りり"); drop it.
    for actor in sorted(actors, key=len, reverse=True):
        if title.endswith(" " + actor):
            title = title[: -len(actor)].rstrip()
    runtime = re.sub(r"\D+", "", _javlibrary_item(page, "video_length"))
    return _metadata(
        code, "javlibrary", url,
        title=title or code.upper(),
        cover=urljoin(url or JAVLIBRARY_BASE_URL, cover) if cover else "",
        date=_javlibrary_item(page, "video_date"),
        runtime=runtime,
        director=_javlibrary_item(page, "video_director"),
        studio=_javlibrary_item(page, "video_maker"),
        publisher=_javlibrary_item(page, "video_label"),
        actors=actors,
        genres=genres,
        page_code=page_code,
    )


def parse_javlibrary_search(page: str, code: str, url: str) -> list[str]:
    """Detail URLs for exact code matches, regular (DVD/stream) editions first."""
    hits = []
    for href, title, page_code in re.findall(
        r"<div[^>]+class=[\"']video[\"'][^>]*>\s*<a[^>]+href=[\"']([^\"']+)[\"'][^>]*title=[\"']([^\"']*)[\"'][^>]*>\s*<div[^>]+class=[\"']id[\"'][^>]*>(.*?)</div>",
        page, re.S | re.I,
    ):
        if not _codes_match(_strip_tags(page_code), code):
            continue
        bluray = "ブルーレイ" in title or "blu-ray" in title.lower()
        hits.append((bluray, len(hits), urljoin(url, html.unescape(href))))
    return [u for _, _, u in sorted(hits)]


_CF_LOCK = asyncio.Lock()
_cf_clearance_cache: dict | None = None


def _is_cf_challenge(status: int, text: str) -> bool:
    if status not in (403, 429, 503):
        return False
    low = (text or "")[:20000].lower()
    return any(m in low for m in ("just a moment", "cf-chl", "challenge-platform", "cf_chl_opt", "attention required"))


def _load_clearances() -> dict:
    global _cf_clearance_cache
    if _cf_clearance_cache is None:
        try:
            with open(CF_CLEARANCE_FILE, encoding="utf-8") as f:
                data = json.load(f)
            _cf_clearance_cache = data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            _cf_clearance_cache = {}
    return _cf_clearance_cache


def _save_clearances(data: dict) -> None:
    directory = os.path.dirname(CF_CLEARANCE_FILE) or "."
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".cf_clearance.", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CF_CLEARANCE_FILE)
    except OSError:
        pass  # cache only; the next challenge is simply solved again


def _clearance_key(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _clearance_for(url: str) -> dict | None:
    entry = _load_clearances().get(_clearance_key(url))
    if not isinstance(entry, dict) or not entry.get("cookies") or not entry.get("user_agent"):
        return None
    if entry.get("expires") and float(entry["expires"]) < time.time():
        return None
    return entry


def _merge_cookie_header(base: str, cookies: dict) -> str:
    jar = {}
    for part in (base or "").split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            jar[k.strip()] = v.strip()
    jar.update({str(k): str(v) for k, v in (cookies or {}).items()})
    return "; ".join(f"{k}={v}" for k, v in jar.items())


def _headers_with_clearance(hdrs: dict, clearance: dict | None) -> dict:
    if not clearance:
        return hdrs
    out = dict(hdrs)
    out["User-Agent"] = clearance["user_agent"]
    out["Cookie"] = _merge_cookie_header(out.get("Cookie", ""), clearance["cookies"])
    return out


async def _flaresolverr_get(url: str, hdrs: dict) -> tuple[str, int] | None:
    """Solve a Cloudflare challenge via FlareSolverr; cache the clearance."""
    if not FLARESOLVERR_URL:
        return None
    endpoint = FLARESOLVERR_URL.rstrip("/")
    if not endpoint.endswith("/v1"):
        endpoint += "/v1"
    payload = {"cmd": "request.get", "url": url, "maxTimeout": FLARESOLVERR_TIMEOUT * 1000}
    # Site cookies we normally send (e.g. JavBus age gate) are passed along.
    base_cookies = [{"name": k.strip(), "value": v.strip()} for k, v in
                    (p.split("=", 1) for p in (hdrs.get("Cookie") or "").split(";") if "=" in p)]
    if base_cookies:
        payload["cookies"] = base_cookies
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(endpoint, json=payload, timeout=aiohttp.ClientTimeout(total=FLARESOLVERR_TIMEOUT + 30)) as resp:
                data = await resp.json(content_type=None)
    except Exception as exc:
        raise ValueError(f"FlareSolverr 不可用: {exc}") from exc
    if not isinstance(data, dict) or data.get("status") != "ok":
        raise ValueError(f"FlareSolverr 未能通过 Cloudflare 验证: {(data or {}).get('message') if isinstance(data, dict) else data}")
    solution = data.get("solution") or {}
    cookies = {c.get("name"): c.get("value") for c in solution.get("cookies") or [] if c.get("name")}
    if cookies.get("cf_clearance") and solution.get("userAgent"):
        store = _load_clearances()
        store[_clearance_key(url)] = {
            "cookies": cookies,
            "user_agent": solution["userAgent"],
            "solved_at": int(time.time()),
            # Cloudflare usually issues long cookie lifetimes but may revoke
            # earlier; a 403 challenge simply triggers a fresh solve.
            "expires": int(time.time()) + 7 * 24 * 3600,
        }
        _save_clearances(store)
    return solution.get("response") or "", int(solution.get("status") or 0)


async def _fetch_text(session, url: str, headers: dict | None = None) -> tuple[str, int]:
    """Fetch a URL as text.

    When curl_cffi is available we use it with browser TLS/JA3 impersonation so
    Cloudflare-protected sources (JavDB, JavLibrary) return real pages instead
    of 403 challenge pages. A cached FlareSolverr clearance is sent when known;
    if Cloudflare still answers with a challenge and FLARESOLVERR_URL is set,
    the page is solved (once, under a lock) through FlareSolverr.
    The passed-in aiohttp `session` is used only as a fallback when curl_cffi is
    not installed.
    """
    hdrs = headers or HEADERS
    clearance = _clearance_for(url)
    text, status = await _raw_fetch(session, url, _headers_with_clearance(hdrs, clearance))
    if FLARESOLVERR_URL and _is_cf_challenge(status, text):
        async with _CF_LOCK:
            # Another request may have solved it while we waited.
            fresh = _clearance_for(url)
            if fresh and fresh is not clearance and fresh.get("solved_at") != (clearance or {}).get("solved_at"):
                text, status = await _raw_fetch(session, url, _headers_with_clearance(hdrs, fresh))
                if not _is_cf_challenge(status, text):
                    return text, status
            solved = await _flaresolverr_get(url, hdrs)
            if solved:
                return solved
    return text, status


_host_locks: dict[str, asyncio.Lock] = {}
_host_last: dict[str, float] = {}


async def _raw_fetch(session, url: str, hdrs: dict) -> tuple[str, int]:
    """One HTTP GET with per-host pacing and bounded backoff on HTTP 429."""
    key = _clearance_key(url)
    interval = HOST_MIN_INTERVAL.get(key, 0.0)
    if not interval:
        return await _http_get(session, url, hdrs)
    lock = _host_locks.setdefault(key, asyncio.Lock())
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        async with lock:
            wait = _host_last.get(key, 0.0) + interval - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                text, status = await _http_get(session, url, hdrs)
            finally:
                _host_last[key] = time.monotonic()
        if status != 429 or attempt == RATE_LIMIT_RETRIES:
            return text, status
        await asyncio.sleep(15 * (attempt + 1))
    return text, status


async def _http_get(session, url: str, hdrs: dict) -> tuple[str, int]:
    if _HAS_CURL_CFFI and isinstance(session, _CurlAsyncSession):
        resp = await session.get(
            url, headers=hdrs, impersonate=IMPERSONATE, timeout=30, allow_redirects=True
        )
        return resp.text, resp.status_code
    async with session.get(url, headers=hdrs, timeout=30) as resp:
        text = await resp.text(errors="ignore")
        return text, resp.status


async def _fetch_javbus_metadata(session: aiohttp.ClientSession, code: str) -> dict:
    base = JAVBUS_BASE_URL.rstrip("/")
    detail_url = f"{base}/{quote(code, safe='-')}"
    page, status = await _fetch_text(session, detail_url)
    # Only a real detail page (title + matching 識別碼, not an age/CF page) is
    # accepted; anything else falls through to the search page.
    meta, reason = _accept_detail(parse_javbus_detail, page, status, code, detail_url)
    if meta:
        return meta
    search_url = f"{base}/search/{quote(code, safe='')}&type=1"
    search_page, search_status = await _fetch_text(session, search_url)
    if search_status == 200 and not _is_blocked_page(search_page):
        for href, block in re.findall(r"<a\s+class=[\"']movie-box[\"']\s+href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>", search_page, re.S | re.I):
            if not _text_mentions_code(_strip_tags(block), code):
                continue
            detail_url = _abs_url(href, JAVBUS_BASE_URL)
            detail_page, detail_status = await _fetch_text(session, detail_url)
            meta, reason = _accept_detail(parse_javbus_detail, detail_page, detail_status, code, detail_url)
            if meta:
                return meta
    raise _not_found("JavBus", reason)


async def _fetch_fanza_metadata(session: aiohttp.ClientSession, code: str) -> dict:
    base = FANZA_BASE_URL.rstrip("/")
    compact = code.replace("-", "").lower()
    headers = {**HEADERS, "Cookie": "age_check_done=1; ckcy=1", "Referer": base + "/"}
    candidate_urls = [
        f"{base}/digital/videoa/-/detail/=/cid={quote(compact)}/",
        f"{base}/mono/dvd/-/detail/=/cid={quote(compact)}/",
    ]
    reason = ""
    for url in candidate_urls:
        page, status = await _fetch_text(session, url, headers=headers)
        meta, reason = _accept_detail(parse_fanza_detail, page, status, code, url)
        if meta:
            return meta
    search_url = f"{base}/search/=/searchstr={quote(code)}/"
    page, status = await _fetch_text(session, search_url, headers=headers)
    if status == 200 and not _is_blocked_page(page):
        for href in re.findall(r"<a\b[^>]+href=[\"']([^\"']+/detail/=[^\"']+)[\"']", page, re.S | re.I):
            if not _codes_match(_fanza_cid_code(_first_group(r"cid=([A-Za-z0-9_]+)", href)), code):
                continue
            detail_url = _abs_url(href, FANZA_BASE_URL)
            detail_page, detail_status = await _fetch_text(session, detail_url, headers=headers)
            meta, reason = _accept_detail(parse_fanza_detail, detail_page, detail_status, code, detail_url)
            if meta:
                return meta
    raise _not_found("FANZA/DMM", reason)


async def _fetch_javdb_metadata(session: aiohttp.ClientSession, code: str) -> dict:
    base = JAVDB_BASE_URL.rstrip("/")
    search_url = f"{base}/search?q={quote(code)}&f=all"
    page, status = await _fetch_text(session, search_url)
    reason = f"HTTP {status}"
    if status == 200 and _is_blocked_page(page):
        reason = "年龄认证/地区限制/Cloudflare 验证页面"
    elif status == 200:
        # Search page contains result cards. JavDB puts a lot of nav/markup
        # before the results, so do NOT restrict the search to the top of the
        # page (an earlier [:8000] slice caused valid hits to be missed).
        links = re.findall(r"<a\b[^>]+href=[\"']([^\"']*/v/[^\"']+)[\"'][^>]*>(.*?)</a>", page, re.S | re.I)
        tried = set()
        # Only cards whose text carries the exact code (IPX-123 != SIPX-1234).
        for href, block in links:
            if href in tried or not _text_mentions_code(_strip_tags(block), code):
                continue
            tried.add(href)
            detail_url = _abs_url(href, JAVDB_BASE_URL)
            detail_page, detail_status = await _fetch_text(session, detail_url)
            meta, reason = _accept_detail(parse_javdb_detail, detail_page, detail_status, code, detail_url)
            if meta:
                return meta
        # Fallback when no card text carried the code: exact-code search usually
        # lists the match first; the detail page must still identify the code.
        if links and not tried and _text_mentions_code(_strip_tags(page), code):
            detail_url = _abs_url(links[0][0], JAVDB_BASE_URL)
            detail_page, detail_status = await _fetch_text(session, detail_url)
            meta, reason = _accept_detail(parse_javdb_detail, detail_page, detail_status, code, detail_url)
            if meta:
                return meta
        if "current-title" in page or "video-cover" in page:
            meta, reason = _accept_detail(parse_javdb_detail, page, status, code, search_url)
            if meta:
                return meta
    raise _not_found("JavDB", reason)


def _javlibrary_locale_url(url: str, lang: str) -> str:
    return re.sub(r"/(?:cn|tw|ja|en)/", f"/{lang}/", url, count=1)


async def _fetch_javlibrary_metadata(session: aiohttp.ClientSession, code: str) -> dict:
    """JavLibrary lookup.

    The Japanese page is authoritative for actor names (the Chinese locale
    translates some, e.g. 葵つかさ -> 葵司, which would split actor folders);
    genres and maker/label are then taken from the Chinese page when available.
    """
    base = JAVLIBRARY_BASE_URL.rstrip("/")
    search_url = f"{base}/ja/vl_searchbyid.php?keyword={quote(code)}"
    page, status = await _fetch_text(session, search_url)
    reason = f"HTTP {status}"
    meta = None
    if _is_cf_challenge(status, page) or (status == 200 and _is_blocked_page(page)):
        reason = "Cloudflare 验证页面" + ("" if FLARESOLVERR_URL else "（未配置 FLARESOLVERR_URL）")
    elif status == 200:
        if "video_title" in page:
            # A unique hit redirects straight to the detail page.
            meta, reason = _accept_detail(parse_javlibrary_detail, page, status, code, search_url)
        elif "検索結果がありません" in page or "搜寻没有结果" in page or "沒有結果" in page:
            reason = "搜索无结果"
        if not meta:
            for detail_url in parse_javlibrary_search(page, code, search_url)[:3]:
                detail_page, detail_status = await _fetch_text(session, detail_url)
                meta, reason = _accept_detail(parse_javlibrary_detail, detail_page, detail_status, code, detail_url)
                if meta:
                    break
    if not meta:
        raise _not_found("JavLibrary", reason)
    detail_url = meta.get("url") or search_url
    if "vl_searchbyid" in detail_url:
        canonical = _first_group(r"<link[^>]+rel=[\"']canonical[\"'][^>]+href=[\"']([^\"']+)[\"']", page) \
            or _first_group(r"<div[^>]+id=[\"']video_title[\"'][^>]*>\s*<h3[^>]*>\s*<a[^>]+href=[\"']([^\"']+)[\"']", page)
        detail_url = urljoin(search_url, canonical) if canonical else ""
    if detail_url:
        meta["url"] = _javlibrary_locale_url(detail_url, "cn")
        try:
            cn_page, cn_status = await _fetch_text(session, meta["url"])
            cn_meta, _ = _accept_detail(parse_javlibrary_detail, cn_page, cn_status, code, meta["url"])
            if cn_meta:
                # Chinese genres; romanised maker/label names (e.g. "S1 NO.1 STYLE").
                for key in ("genres", "studio", "publisher"):
                    if cn_meta.get(key):
                        meta[key] = cn_meta[key]
        except Exception:
            pass  # Japanese genres are still valid metadata
    return meta


# ---------------------------------------------------------------------------
# JavLibrary actress (star) pages, used by actress new-work monitoring.
# JavLibrary has no name search, so a star id is resolved once from the cast of
# a work we already know (from another source or the watchlist cache) and then
# cached in JAVLIBRARY_STARS_FILE.
# ---------------------------------------------------------------------------
JAVLIBRARY_STARS_FILE = os.environ.get(
    "JAVLIBRARY_STARS_FILE", os.path.join(os.environ.get("DATA_DIR", "/app/data"), "javlibrary_stars.json")
)
_STAR_NEGATIVE_TTL = 7 * 24 * 3600


def _name_key(name: str) -> str:
    return re.sub(r"[\s\u3000・･.]+", "", unicodedata.normalize("NFKC", str(name or ""))).lower()


def parse_javlibrary_cast(page: str) -> list[dict]:
    """[{id, name, aliases}] from a detail page's cast row."""
    block = _first_group(r"<div[^>]+id=[\"']video_cast[\"'][^>]*>(.*?)</div>", page) or ""
    stars = []
    for chunk in re.split(r"<span[^>]+class=[\"']cast[\"'][^>]*>", block)[1:]:
        m = re.search(r"vl_star\.php\?s=([A-Za-z0-9]+)[^>]*>(.*?)</a>", chunk, re.S | re.I)
        if not m:
            continue
        aliases = [_strip_tags(a) for a in re.findall(r"<span[^>]+class=[\"']alias[\"'][^>]*>(.*?)</span>", chunk, re.S | re.I)]
        stars.append({"id": m.group(1), "name": _strip_tags(m.group(2)), "aliases": [a for a in aliases if a]})
    return stars


def match_javlibrary_star(stars: list[dict], names: list[str]) -> dict | None:
    wanted = set()
    for n in names:
        if n:
            # "森沢かな（飯岡かなこ）" -> also "森沢かな" and "飯岡かなこ"
            wanted |= {_name_key(n), *(_name_key(x) for x in re.split(r"[()（）]", n) if x.strip())}
    wanted.discard("")
    for star in stars:
        keys = {_name_key(star["name"]), *(_name_key(a) for a in star.get("aliases") or [])}
        # "森沢かな（飯岡かなこ）" style names on other sites.
        keys |= {_name_key(x) for x in re.split(r"[()（）]", star["name"]) if x.strip()}
        if keys & wanted:
            return star
    return None


def _javlibrary_star_title(title: str, code: str, star_name: str) -> str:
    title = _clean_text(title)
    if title.upper().startswith(code.upper()):
        title = title[len(code):].strip(" -_")
    if star_name and title.endswith(" " + star_name):
        title = title[: -len(star_name)].rstrip()
    return title


def _dmm_large_cover(url: str) -> str:
    # pics.dmm.co.jp: ...ps.jpg is the small portrait thumb, ...pl.jpg the full jacket.
    return re.sub(r"ps\.jpg$", "pl.jpg", url) if "pics.dmm.co.jp" in (url or "") else url


def parse_javlibrary_star_list(page: str, url: str, star_name: str = "") -> list[dict]:
    """Text-mode star page: vid, code, title, date (newest first)."""
    works = []
    for vid, href, title, date in re.findall(
        r"<div[^>]+class=[\"']video[\"'][^>]+id=[\"']vid_(\w+)[\"'][^>]*>.*?<a[^>]+href=[\"']([^\"']+)[\"'][^>]*title=[\"']([^\"']*)[\"'].*?</td>\s*<td>(\d{4}-\d{2}-\d{2})</td>",
        page, re.S | re.I,
    ):
        title = html.unescape(title)
        code = extract_movie_code(title)
        if not code:
            continue
        works.append({"vid": vid, "code": code, "date": date, "title": _javlibrary_star_title(title, code, star_name),
                      "url": _javlibrary_locale_url(urljoin(url, html.unescape(href)), "cn")})
    return works


def parse_javlibrary_star_thumbs(page: str, url: str) -> dict:
    """Image-mode star page: vid -> cover URL."""
    covers = {}
    for vid, img in re.findall(
        r"<div[^>]+class=[\"']video[\"'][^>]+id=[\"']vid_(\w+)[\"'][^>]*>.*?<img[^>]+src=[\"']([^\"']+)[\"']",
        page, re.S | re.I,
    ):
        covers.setdefault(vid, _dmm_large_cover(urljoin(url, html.unescape(img))))
    return covers


def _load_star_cache() -> dict:
    try:
        with open(JAVLIBRARY_STARS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_star_cache(data: dict) -> None:
    directory = os.path.dirname(JAVLIBRARY_STARS_FILE) or "."
    try:
        os.makedirs(directory, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".javlibrary_stars.", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, JAVLIBRARY_STARS_FILE)
    except OSError:
        pass


async def _javlibrary_detail_page(session, code: str) -> tuple[str, str] | None:
    base = JAVLIBRARY_BASE_URL.rstrip("/")
    url = f"{base}/ja/vl_searchbyid.php?keyword={quote(code)}"
    page, status = await _fetch_text(session, url)
    if status != 200 or _is_blocked_page(page):
        return None
    if "video_title" in page:
        return page, url
    for detail_url in parse_javlibrary_search(page, code, url)[:1]:
        detail, st = await _fetch_text(session, detail_url)
        if st == 200 and "video_title" in detail:
            return detail, detail_url
    return None


async def resolve_javlibrary_star(session, names: list[str], known_codes: list[str], max_lookups: int = 3) -> dict | None:
    """Find (and cache) the JavLibrary star for an actress."""
    cache = _load_star_cache()
    keys = [_name_key(n) for n in names if _name_key(n)]
    for key in keys:
        entry = cache.get(key)
        if isinstance(entry, dict) and entry.get("id"):
            return entry
    now = int(time.time())
    if keys and all(isinstance(cache.get(k), dict) and cache[k].get("miss_until", 0) > now for k in keys) and not known_codes:
        return None
    star = None
    tried = 0
    for code in known_codes:
        if tried >= max_lookups:
            break
        tried += 1
        found = await _javlibrary_detail_page(session, code)
        if not found:
            continue
        star = match_javlibrary_star(parse_javlibrary_cast(found[0]), names)
        if star:
            break
    if star:
        entry = {"id": star["id"], "name": star["name"], "aliases": star.get("aliases") or [], "resolved_at": now}
        for key in set(keys) | {_name_key(star["name"])}:
            cache[key] = entry
    elif tried:
        for key in keys:
            cache[key] = {"miss_until": now + _STAR_NEGATIVE_TTL}
    if star or tried:
        _save_star_cache(cache)
    return cache[_name_key(star["name"])] if star else None


async def fetch_javlibrary_star_works(session, star: dict, pages: int = 1) -> list[dict]:
    base = JAVLIBRARY_BASE_URL.rstrip("/")
    sid = quote(str(star["id"]))
    works: list[dict] = []
    for page_no in range(1, max(1, pages) + 1):
        url = f"{base}/ja/vl_star.php?list&mode=2&s={sid}&page={page_no}"
        page, status = await _fetch_text(session, url)
        if status != 200:
            break
        rows = parse_javlibrary_star_list(page, url, star.get("name", ""))
        works.extend(rows)
        if len(rows) < 20:
            break
    if not works:
        return []
    thumbs_url = f"{base}/ja/vl_star.php?mode=2&s={sid}&page=1"
    page, status = await _fetch_text(session, thumbs_url)
    covers = parse_javlibrary_star_thumbs(page, thumbs_url) if status == 200 else {}
    out, seen = [], set()
    for w in works:
        if w["code"] in seen:
            continue
        seen.add(w["code"])
        out.append({"code": w["code"], "date": w["date"], "title": w["title"], "url": w["url"],
                    "image": covers.get(w["vid"], ""), "source": "javlibrary"})
    return out


async def fetch_javlibrary_actress_works(names: list[str], known_codes: list[str], pages: int = 1) -> tuple[str | None, list[dict]]:
    """(JavLibrary star name, works) or (None, []) — never raises."""
    if not _HAS_CURL_CFFI:
        return None, []
    try:
        async with _CurlAsyncSession() as session:
            star = await resolve_javlibrary_star(session, names, known_codes)
            if not star:
                return None, []
            return star.get("name"), await fetch_javlibrary_star_works(session, star, pages)
    except Exception:
        return None, []


FETCHERS = {
    "fanza": _fetch_fanza_metadata,
    "dmm": _fetch_fanza_metadata,
    "javdb": _fetch_javdb_metadata,
    "javbus": _fetch_javbus_metadata,
    "javlibrary": _fetch_javlibrary_metadata,
}


def metadata_source_order() -> list[str]:
    raw = SCRAPE_SOURCE_ORDER or "javdb,javbus,javlibrary"
    order = []
    for item in re.split(r"[,\s]+", raw.lower()):
        item = item.strip()
        if item in FETCHERS and item not in order:
            order.append(item)
    return order or ["javdb", "javbus", "javlibrary"]


async def _fetch_from_sources(session, code: str, errors: list[str]) -> dict | None:
    for source in metadata_source_order():
        try:
            meta = await FETCHERS[source](session, code)
            # Every fetcher result passes the same gate; invalid => next source.
            return validate_metadata(meta, code)
        except Exception as exc:
            errors.append(f"{source}: {exc}")
    return None


async def fetch_metadata(code: str) -> dict:
    code = _normalize_code(code)
    errors = []
    if _HAS_CURL_CFFI:
        async with _CurlAsyncSession() as session:
            meta = await _fetch_from_sources(session, code, errors)
    else:
        async with aiohttp.ClientSession() as session:
            meta = await _fetch_from_sources(session, code, errors)
    if meta:
        return meta
    raise ValueError(f"多数据源均未找到番号元数据: {code}; " + "; ".join(errors))

def _xml_text(text) -> str:
    # ElementTree escapes &<>" itself but writes XML 1.0-illegal control
    # characters verbatim, which makes the NFO unparsable; drop them.
    return _XML_INVALID_RE.sub("", str(text or ""))


def write_nfo(path: Path, meta: dict, video_filename: str) -> None:
    movie = ET.Element("movie")
    def add(tag, text):
        el = ET.SubElement(movie, tag)
        el.text = _xml_text(text)
    display_code = meta.get("local_code") or meta.get("code") or ""
    title = f"{display_code} {meta.get('title') or ''}".strip()
    add("title", title)
    add("originaltitle", meta.get("title") or title)
    add("sorttitle", display_code or title)
    add("num", display_code)
    add("id", display_code)
    add("premiered", meta.get("date") or "")
    add("releasedate", meta.get("date") or "")
    add("runtime", re.sub(r"\D+", "", str(meta.get("runtime") or "")))
    add("director", meta.get("director") or "")
    add("studio", meta.get("studio") or meta.get("publisher") or "")
    add("maker", meta.get("studio") or "")
    add("label", meta.get("publisher") or "")
    add("series", meta.get("series") or "")
    add("plot", meta.get("url") or "")
    add("fileinfo", video_filename)
    genres = list(meta.get("genres") or [])
    if meta.get("has_chinese_subtitle") and "中文字幕" not in genres:
        genres.append("中文字幕")
    for genre in genres:
        add("genre", genre)
        add("tag", genre)
    for actor_name in meta.get("actors") or []:
        actor = ET.SubElement(movie, "actor")
        ET.SubElement(actor, "name").text = _xml_text(actor_name)
    ET.ElementTree(movie).write(path, encoding="utf-8", xml_declaration=True)


async def _download_file(url: str, dest: Path) -> bool:
    if not url:
        return False
    async with aiohttp.ClientSession() as session:
        async with session.get(url, headers={**HEADERS, "Referer": JAVBUS_BASE_URL.rstrip("/") + "/"}, timeout=60) as resp:
            if resp.status >= 400:
                return False
            data = await resp.read()
    if not data:
        return False
    await asyncio.to_thread(dest.write_bytes, data)
    return True


def _subtitle_suffix(name: str) -> str:
    """``foo.chs.srt`` -> ``.chs.srt``; ``foo.srt`` -> ``.srt``."""
    path = Path(name)
    ext = path.suffix.lower()
    parts = path.stem.rsplit(".", 1)
    if len(parts) == 2 and re.fullmatch(r"[A-Za-z]{2,7}(?:[-_][A-Za-z0-9]{2,4})?", parts[1]):
        return f".{parts[1]}{ext}"
    return ext


def _stem_owns(name: str, stem: str) -> bool:
    lowered, stem = name.lower(), stem.lower()
    return lowered.startswith(stem) and len(lowered) > len(stem) and not lowered[len(stem)].isalnum()


def _plan_sidecar_subtitles(source: Path, dest_dir: Path, file_stem: str) -> list[tuple[Path, Path]]:
    """Subtitle files next to ``source`` that belong to it, with their destinations."""
    try:
        entries = sorted(p for p in source.parent.iterdir() if p.is_file())
    except OSError:
        return []
    videos = [p for p in entries if p.suffix.lower() in VIDEO_EXTS or p == source]
    only_video = all(p == source for p in videos)
    plan, taken = [], set()
    for sub in entries:
        ext = sub.suffix.lower()
        if ext not in SUBTITLE_EXTS:
            continue
        owners = [v for v in videos if _stem_owns(sub.name, v.stem)]
        if owners:
            # The longest matching stem wins (IPX-123-trailer.srt is not IPX-123's).
            if max(owners, key=lambda v: len(v.stem)) != source:
                continue
            rest = sub.name[len(source.stem):]
            rest = rest[:-len(ext)] + ext
        elif only_video:
            rest = _subtitle_suffix(sub.name)
        else:
            continue
        dest = dest_dir / f"{file_stem}{rest}"
        candidate, i = dest, 2
        while candidate.exists() or candidate in taken:
            candidate = dest.with_name(f"{dest.name[:-len(ext)]}_{i}{ext}")
            i += 1
        taken.add(candidate)
        plan.append((sub, candidate))
    return plan


def _move_no_clobber(src: Path, dst: Path) -> None:
    """Move ``src`` to ``dst``; never overwrite ``dst``; leave ``src`` intact on failure."""
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(f"目标已存在，拒绝覆盖: {dst}")
    try:
        # Same filesystem: link() refuses to replace an existing dst atomically.
        os.link(src, dst)
    except FileExistsError:
        raise FileExistsError(f"目标已存在，拒绝覆盖: {dst}") from None
    except OSError:
        # Cross-device or no hardlink support: copy+delete via shutil.move.
        if dst.exists():
            raise FileExistsError(f"目标已存在，拒绝覆盖: {dst}")
        try:
            shutil.move(str(src), str(dst))
        except BaseException:
            if src.exists() and dst.is_file():
                dst.unlink(missing_ok=True)
            raise
        return
    try:
        src.unlink()
    except BaseException:
        dst.unlink(missing_ok=True)
        raise


def _make_dirs(path: Path, undo: list) -> None:
    missing = []
    cur = path
    while not cur.exists():
        missing.append(cur)
        cur = cur.parent
    for folder in reversed(missing):
        try:
            folder.mkdir()
        except FileExistsError:
            continue
        undo.append(lambda folder=folder: folder.rmdir())


def _track_new_file(path: Path, undo: list) -> None:
    if not path.exists():
        undo.append(lambda path=path: path.unlink(missing_ok=True))


def _run_undo(undo: list) -> None:
    for action in reversed(undo):
        try:
            action()
        except Exception:
            pass


async def scrape_movie(source_path: str | Path, output_path: str | Path, parts: list | None = None, code_source: str | None = None) -> dict:
    """Fetch metadata, write NFO/images (+ sidecar subtitles), then move the video LAST.

    ``parts`` (ordered, >= 2 paths) scrapes one multi-part movie: the files are
    moved as ``<STEM>-cd1.ext``, ``<STEM>-cd2.ext`` … (Jellyfin/Kodi stacking).
    ``code_source`` is the file-name part before the part marker
    (e.g. ``IPX-123CH`` for ``IPX-123CH-CD1.mp4``) and is used for the code.

    If anything fails before every video is in place, everything this run
    created is removed and the source video(s) and subtitles are left as they were.
    """
    source = Path(source_path).resolve()
    output = Path(output_path).resolve()
    part_sources = [Path(p).resolve() for p in (parts or [])]
    if len(part_sources) == 1:
        part_sources = []
    if part_sources and source not in part_sources:
        raise ValueError("source_path must be one of parts")
    for item in part_sources or [source]:
        if not await asyncio.to_thread(item.is_file):
            raise ValueError(f"source video not found: {item}")
    code_info = extract_movie_code_info(code_source) if code_source else {"code": ""}
    if not code_info["code"]:
        code_info = extract_movie_code_info((part_sources[0] if part_sources else source).name)
    if part_sources and code_info.get("has_chinese_subtitle") and not code_source:
        # "IPX-123-C" inside an A/B/C set is part 3, not a subtitle marker.
        code_info = extract_movie_code_info(part_sources[0].name)
    if not code_info["code"]:
        code_info = extract_movie_code_info(str(source.parent))
    code = code_info["code"]
    if not code:
        raise ValueError(f"无法从文件名/目录名识别番号: {source}")
    meta = await fetch_metadata(code)
    validate_metadata(meta, code, require_page_code=False)
    meta["local_code"] = code_info["local_code"] or meta["code"]
    meta["has_chinese_subtitle"] = bool(code_info["has_chinese_subtitle"])
    display_code = meta["local_code"]
    file_stem = _safe_name(display_code, code)
    actor_folder = _actor_folder_name(meta.get("actors"))
    folder_name = _safe_name(meta["code"], code)
    dest_dir = output / actor_folder / folder_name
    extrafanart_dir = dest_dir / "extrafanart"
    if part_sources:
        moves = [(src, dest_dir / f"{file_stem}-cd{i}{src.suffix.lower()}", f"{file_stem}-cd{i}") for i, src in enumerate(part_sources, 1)]
    else:
        moves = [(source, dest_dir / f"{file_stem}{source.suffix.lower()}", file_stem)]
    dest_video = moves[0][1]
    nfo_path = dest_dir / f"{file_stem}.nfo"
    # Jellyfin reads a stacked movie's NFO from the first part's name.
    extra_nfos = [dest_dir / f"{moves[0][2]}.nfo"] if part_sources else []
    for _, dst, _ in moves:
        if await asyncio.to_thread(lambda dst=dst: dst.exists() or dst.is_symlink()):
            raise FileExistsError(f"目标视频已存在，拒绝覆盖: {dst}")
    undo: list = []
    image_results = {"extrafanart": str(extrafanart_dir)}
    subtitles = []
    try:
        await asyncio.to_thread(_make_dirs, extrafanart_dir, undo)
        await asyncio.to_thread(_track_new_file, nfo_path, undo)
        await asyncio.to_thread(write_nfo, nfo_path, meta, dest_video.name)
        for extra in extra_nfos:
            await asyncio.to_thread(_track_new_file, extra, undo)
            await asyncio.to_thread(write_nfo, extra, meta, dest_video.name)
        if meta.get("cover"):
            poster = dest_dir / "poster.jpg"
            thumb = dest_dir / "thumb.jpg"
            await asyncio.to_thread(_track_new_file, poster, undo)
            ok = await _download_file(meta["cover"], poster)
            image_results["poster"] = str(poster) if ok else ""
            if ok:
                await asyncio.to_thread(_track_new_file, thumb, undo)
                try:
                    await asyncio.to_thread(shutil.copy2, poster, thumb)
                    image_results["thumb"] = str(thumb)
                except Exception:
                    image_results["thumb"] = ""
        for src, _, stem in moves:
            plan = await asyncio.to_thread(_plan_sidecar_subtitles, src, dest_dir, stem)
            for sub_src, sub_dest in plan:
                await asyncio.to_thread(_move_no_clobber, sub_src, sub_dest)
                undo.append(lambda s=sub_src, d=sub_dest: _move_no_clobber(d, s))
                subtitles.append(str(sub_dest))
        # The video moves are the very last step; a failed later part moves
        # the earlier parts back.
        for src, dst, _ in moves:
            await asyncio.to_thread(_move_no_clobber, src, dst)
            undo.append(lambda s=src, d=dst: _move_no_clobber(d, s))
    except BaseException:
        await asyncio.to_thread(_run_undo, undo)
        raise
    return {
        "ok": True,
        "code": meta["code"],
        "local_code": display_code,
        "has_chinese_subtitle": bool(meta.get("has_chinese_subtitle")),
        "title": meta.get("title"),
        "source_path": str(source_path),
        "output_path": str(output),
        "save_dir": str(dest_dir),
        "video": str(dest_video),
        "nfo": str(nfo_path),
        "video_path": str(dest_video),
        "video_paths": [str(dst) for _, dst, _ in moves],
        "parts": len(moves) if part_sources else 1,
        "nfo_path": str(nfo_path),
        "subtitles": subtitles,
        "images": image_results,
        "metadata_url": meta.get("url"),
    }

import discord
from discord import app_commands
import aiohttp
import asyncio
import os
import json
import xml.etree.ElementTree as ET
import re
import html
from urllib.parse import quote

# 【核心改动】从 config.py 导入所有配置参数
try:
    from config import (
        TOKEN, REPORT_CHANNEL_ID, GOPEED_URL, GOPEED_TOKEN,
        DATA_DIR, WATCHLIST_FILE, BOT_TASKS_FILE, CLEANUP_PATH
    )
except ImportError:
    print("❌ 错误：找不到 config.py 文件，请确保它在 bot.py 同级目录下。")
    exit(1)

import app_core


def _admin_user_ids():
    raw = os.environ.get('DISCORD_ADMIN_USER_IDS', '')
    return {int(x) for x in re.split(r'[,\s]+', raw) if x.strip().isdigit()}


def is_authorized(interaction: discord.Interaction) -> bool:
    """Who may run JavMaster commands and press its buttons.

    DISCORD_ADMIN_USER_IDS (comma separated) wins when set; otherwise only
    server members with Administrator or Manage Server may use the bot.
    """
    admin_ids = _admin_user_ids()
    user = interaction.user
    if admin_ids:
        return user.id in admin_ids
    perms = getattr(user, 'guild_permissions', None)
    return bool(perms and (perms.administrator or perms.manage_guild))


async def _deny(interaction: discord.Interaction):
    msg = '⛔ 你没有权限使用 JavMaster。'
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except Exception:
        pass


class GuardedTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if is_authorized(interaction):
            return True
        await _deny(interaction)
        return False


class GuardedView(discord.ui.View):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if is_authorized(interaction):
            return True
        await _deny(interaction)
        return False


class DownloadBot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = GuardedTree(self)

    async def setup_hook(self):
        # Only slash commands live here. Scheduled jobs run in schedulers.py,
        # started from main.py whether or not Discord is enabled/connected;
        # the bot is only used to broadcast their reports.
        await self.tree.sync()
        print("✅ Slash commands synced!")

bot = DownloadBot()

# --- 异步数据读写辅助 ---
# Shared with the Web UI: atomic writes + one process-wide lock (app_core).
# bot.py has no JSON writer of its own: writes go through app_core helpers.
async def load_json(filepath, default=None):
    return await app_core.load_json(filepath, default)

def parse_size_to_bytes(size_str):
    match = re.search(r"([\d\.]+)\s*([KMGT])", size_str, re.I)
    if not match: return 0
    val, unit = float(match.group(1)), match.group(2).upper()
    if unit == 'K': return val * 1024
    elif unit == 'M': return val * 1024**2
    elif unit == 'G': return val * 1024**3
    elif unit == 'T': return val * 1024**4
    return val

def format_size(bytes_val):
    if bytes_val is None: return "0 B"
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if bytes_val < 1024: return f"{bytes_val:.2f} {unit}"
        bytes_val /= 1024
    return f"{bytes_val:.2f} PB"

# --- JAV 女优新作监控辅助 ---
ACTRESS_WATCHLIST_FILE = os.environ.get('ACTRESS_WATCHLIST_FILE', f'{DATA_DIR}/actress_watchlist.json')
try:
    from config import AVWIKIDB_BASE_URL, FANZA_BASE_URL, JAVBUS_BASE_URL, JAVDB_BASE_URL, METADATA_SOURCE_ORDER, R18DEV_BASE_URL
except ImportError:
    from config import JAVBUS_BASE_URL
    AVWIKIDB_BASE_URL = os.environ.get('AVWIKIDB_BASE_URL', 'https://avwikidb.com')
    R18DEV_BASE_URL = os.environ.get('R18DEV_BASE_URL', 'https://r18.dev')
    FANZA_BASE_URL = os.environ.get('FANZA_BASE_URL', 'https://www.dmm.co.jp')
    JAVDB_BASE_URL = os.environ.get('JAVDB_BASE_URL', 'https://javdb.com')
    METADATA_SOURCE_ORDER = os.environ.get('METADATA_SOURCE_ORDER', 'fanza,javdb,javbus,javlibrary')
MAX_SEEK_ACTRESSES = 5
MAX_SEEK_WORKS = 10

# 常见简体/误写 -> 日文/繁体名转换。先覆盖高频字符，匹配不到再给出错误。
NAME_CHAR_MAP = str.maketrans({
    '宫': '宮', '泽': '沢', '边': '辺', '濑': '瀬', '樱': '桜', '亚': '亜',
    '爱': '愛', '叶': '葉', '广': '広', '滨': '浜', '岛': '島', '绪': '緒',
    '实': '実', '阳': '陽', '优': '優', '梦': '夢', '遥': '遥', '龙': '龍',
    '冈': '岡', '条': '条', '乡': '郷', '飞': '飛', '鸟': '鳥', '铃': '鈴',
    '会': '會', '与': '與', '馆': '館', '采': '彩',
})

# 明确处理改名/常见误写；查询时会把这些候选全部拉一遍，选择发售日最新的一组。
NAME_ALIAS_VARIANTS = {
    '河北采花': ['河北彩花', '河北彩伽'],
    '河北彩花': ['河北彩花', '河北彩伽'],
    '河北彩伽': ['河北彩伽', '河北彩花'],
}

COMPILATION_PATTERNS = re.compile(
    r'(総集|全作品|BEST|ベスト|complete|コンプリート|合集|総集編|\d+時間|\d+H|永久保存版|女優\d+人|\d{2,}人(?:収録|出演|全員)?$|\d{2,}名)',
    re.I
)

CODE_RE = re.compile(r'\b[A-Z]{2,8}-\d{2,5}\b')
DATE_RE = re.compile(r'\d{4}-\d{2}-\d{2}')


def normalize_actress_query(name: str) -> str:
    return re.sub(r'\s+', ' ', (name or '').strip())


def actress_query_variants(name: str):
    base = normalize_actress_query(name)
    mapped = base.translate(NAME_CHAR_MAP)
    seed = [base, mapped]
    seed.extend(NAME_ALIAS_VARIANTS.get(base, []))
    seed.extend(NAME_ALIAS_VARIANTS.get(mapped, []))
    variants = []
    for item in seed:
        for v in [item, item.replace(' ', '')]:
            if v and v not in variants:
                variants.append(v)
    return variants


def javbus_headers():
    return {
        'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36',
        'Accept-Language': 'zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.7',
    }


def strip_tags(raw: str) -> str:
    raw = re.sub(r'<(script|style).*?</\1>', ' ', raw or '', flags=re.S | re.I)
    raw = re.sub(r'<[^>]+>', ' ', raw)
    return re.sub(r'\s+', ' ', html.unescape(raw)).strip()


def source_order_for_actress():
    order = []
    for item in re.split(r'[,\s]+', (METADATA_SOURCE_ORDER or 'fanza,javdb,javbus').lower()):
        if item in {'avwikidb', 'r18dev', 'fanza', 'dmm', 'javdb', 'javbus', 'javlibrary'} and item not in order:
            order.append(item)
    return order or ['avwikidb', 'r18dev', 'fanza', 'javdb', 'javbus']


def abs_url(url: str, base_url: str):
    url = html.unescape(url or '').strip()
    if url.startswith('//'):
        return 'https:' + url
    if url.startswith('/'):
        return base_url.rstrip('/') + url
    return url


def parse_javbus_list(page_text: str):
    results = []
    for href, block in re.findall(r'<a class="movie-box" href="([^"]+)">(.*?)</a>', page_text, re.S):
        title_m = re.search(r'<img[^>]+title="([^"]*)"', block)
        img_m = re.search(r'<img[^>]+src="([^"]+)"', block)
        dates = re.findall(r'<date>(.*?)</date>', block)
        code = html.unescape(dates[0]).strip() if dates else ''
        release_date = html.unescape(dates[1]).strip() if len(dates) > 1 else ''
        title = html.unescape(title_m.group(1)).strip() if title_m else strip_tags(block)
        image = html.unescape(img_m.group(1)).strip() if img_m else ''
        image = abs_url(image, JAVBUS_BASE_URL)
        if not code or not CODE_RE.search(code):
            continue
        results.append({
            'code': code,
            'date': release_date,
            'title': title,
            'url': abs_url(href, JAVBUS_BASE_URL),
            'image': image,
            'source': 'javbus',
            'is_compilation': bool(COMPILATION_PATTERNS.search(title)),
        })
    return results


def parse_javdb_list(page_text: str):
    results = []
    seen = set()
    # JavDB cards are usually anchors to /v/<id>. Keep this broad so minor UI changes still work.
    for href, block in re.findall(r'<a\b[^>]+href=["\']([^"\']*/v/[^"\']+)["\'][^>]*>(.*?)</a>', page_text, re.S | re.I):
        text = strip_tags(block)
        m = CODE_RE.search(text.upper())
        if not m:
            continue
        code = m.group(0).upper()
        if code in seen:
            continue
        seen.add(code)
        img = ''
        img_m = re.search(r'<img[^>]+(?:src|data-src)=["\']([^"\']+)["\']', block, re.S | re.I)
        if img_m:
            img = abs_url(img_m.group(1), JAVDB_BASE_URL)
        date_m = DATE_RE.search(text)
        title = text
        if title.upper().startswith(code):
            title = title[len(code):].strip(' -_') or text
        results.append({
            'code': code,
            'date': date_m.group(0) if date_m else '',
            'title': title,
            'url': abs_url(href, JAVDB_BASE_URL),
            'image': img,
            'source': 'javdb',
            'is_compilation': bool(COMPILATION_PATTERNS.search(title)),
        })
    return results


def parse_fanza_list(page_text: str):
    results = []
    seen = set()
    # FANZA search result cards link to detail pages; code is usually visible in the block text.
    for href, block in re.findall(r'<a\b[^>]+href=["\']([^"\']*/detail/=[^"\']+)["\'][^>]*>(.*?)</a>', page_text, re.S | re.I):
        text = strip_tags(block)
        m = CODE_RE.search(text.upper())
        if not m:
            continue
        code = m.group(0).upper()
        if code in seen:
            continue
        seen.add(code)
        img = ''
        img_m = re.search(r'<img[^>]+(?:src|data-src)=["\']([^"\']+)["\']', block, re.S | re.I)
        if img_m:
            img = abs_url(img_m.group(1), FANZA_BASE_URL)
        date_m = DATE_RE.search(text)
        title = text
        if title.upper().startswith(code):
            title = title[len(code):].strip(' -_') or text
        results.append({
            'code': code,
            'date': date_m.group(0) if date_m else '',
            'title': title,
            'url': abs_url(href, FANZA_BASE_URL),
            'image': img,
            'source': 'fanza',
            'is_compilation': bool(COMPILATION_PATTERNS.search(title)),
        })
    return results


def _r18_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ('name', 'title', 'text', 'value'):
            if value.get(key):
                return str(value.get(key))
    return ''


def _walk_json_items(data):
    if isinstance(data, list):
        for item in data:
            yield item
    elif isinstance(data, dict):
        # Common API shapes: {data: [...]}, {items: [...]}, {result: {items: [...]}}
        yielded = False
        for key in ('data', 'items', 'results', 'movies', 'videos'):
            value = data.get(key)
            if isinstance(value, list):
                yielded = True
                for item in value:
                    yield item
            elif isinstance(value, dict):
                yielded = True
                yield from _walk_json_items(value)
        if not yielded and any(k in data for k in ('title', 'dvd_id', 'content_id', 'date')):
            yield data


def parse_r18dev_items(data):
    results = []
    seen = set()
    for item in _walk_json_items(data):
        if not isinstance(item, dict):
            continue
        raw_code = ''
        for key in ('dvd_id', 'dvdId', 'product_id', 'productId', 'content_id', 'contentId', 'id'):
            raw_code = _r18_text(item.get(key))
            if CODE_RE.search(raw_code.upper()):
                break
        title = _r18_text(item.get('title') or item.get('name') or item.get('original_title'))
        haystack = ' '.join([raw_code, title, _r18_text(item.get('url') or item.get('URL'))]).upper()
        m = CODE_RE.search(haystack)
        if not m:
            continue
        code = m.group(0).upper()
        if code in seen:
            continue
        seen.add(code)
        date = _r18_text(item.get('date') or item.get('release_date') or item.get('releaseDate') or item.get('delivery_start_date'))
        dm = DATE_RE.search(date)
        image = _r18_text(item.get('image') or item.get('image_url') or item.get('jacket_full_url') or item.get('cover'))
        url = _r18_text(item.get('url') or item.get('URL')) or (FANZA_BASE_URL.rstrip('/') + f'/search/=/searchstr={code}/')
        results.append({
            'code': code,
            'date': dm.group(0) if dm else date,
            'title': title or code,
            'url': url,
            'image': image,
            'source': 'r18dev',
            'is_compilation': bool(COMPILATION_PATTERNS.search(title or '')),
        })
    results.sort(key=lambda x: x.get('date') or '0000-00-00', reverse=True)
    return results


def parse_avwikidb_actor_page(page_text: str):
    mt = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', page_text, re.S | re.I)
    if not mt:
        return '', []
    try:
        payload = json.loads(html.unescape(mt.group(1)))
    except Exception:
        return '', []
    props = payload.get('props', {}).get('pageProps', {})
    actor = props.get('actor') or {}
    canonical = _r18_text(actor.get('name'))
    movies = props.get('movies') or []
    results = []
    seen = set()
    for movie in movies:
        if not isinstance(movie, dict):
            continue
        code = _r18_text(movie.get('adultVideoId') or movie.get('avid') or movie.get('dvdId')).upper()
        m = CODE_RE.search(code)
        if not m:
            continue
        code = m.group(0).upper()
        if code in seen:
            continue
        seen.add(code)
        title = _r18_text(movie.get('title')) or code
        date = _r18_text(movie.get('dateOfPublication') or movie.get('date') or movie.get('releaseDate'))[:10]
        image = ''
        for key in ('imageUrl', 'image', 'packageImage', 'jacketImage'):
            image = _r18_text(movie.get(key))
            if image:
                break
        if not image and movie.get('fanzaContentId'):
            cid = str(movie.get('fanzaContentId'))
            image = f'https://pics.dmm.co.jp/digital/video/{cid}/{cid}pl.jpg'
        results.append({
            'code': code,
            'date': date,
            'title': title,
            'url': f"{AVWIKIDB_BASE_URL.rstrip('/')}/work/{code}/",
            'image': image,
            'source': 'avwikidb',
            'is_compilation': bool(COMPILATION_PATTERNS.search(title or '')),
        })
    results.sort(key=lambda x: x.get('date') or '0000-00-00', reverse=True)
    return canonical, results


async def fetch_avwikidb_works(session, variant: str):
    base = AVWIKIDB_BASE_URL.rstrip('/')
    headers = {**javbus_headers(), 'Referer': base + '/'}
    # AVWikiDB search serves the canonical actor page. The actor landing page only
    # includes a small mixed preview; fetch /works/?filter=single to get the latest
    # normal single-actress works instead of falling back to JavBus prematurely.
    urls = [
        f"{base}/search?q={quote(variant, safe='')}",
        f"{base}/actor/?q={quote(variant, safe='')}",
    ]
    for url in urls:
        try:
            text, status = await fetch_text(session, url, headers=headers)
        except Exception:
            text, status = None, None
        if not text:
            continue
        actor_path = ''
        m = re.search(r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']https?://[^/]+(/actor/\d+/)["\']', text, re.I)
        if m:
            actor_path = m.group(1)
        if not actor_path:
            m = re.search(r'<meta[^>]+property=["\']og:url["\'][^>]+content=["\']https?://[^/]+(/actor/\d+/)["\']', text, re.I)
            if m:
                actor_path = m.group(1)
        fetch_texts = [text]
        if actor_path:
            works_url = f"{base}{actor_path}works/?filter=single"
            try:
                works_text, _ = await fetch_text(session, works_url, headers=headers)
                if works_text:
                    fetch_texts.insert(0, works_text)
            except Exception:
                pass
        for candidate_text in fetch_texts:
            canonical, works = parse_avwikidb_actor_page(candidate_text)
            if works:
                return canonical or variant, works
    return variant, []


async def fetch_r18dev_works(session, variant: str):
    # r18.dev mirrors DMM/FANZA metadata as JSON and often works when FANZA pages are geo-blocked.
    # Try several query names because deployments/API versions differ; failures simply fall back.
    headers = {**javbus_headers(), 'Accept': 'application/json'}
    base = R18DEV_BASE_URL.rstrip('/')
    endpoints = [
        f"{base}/videos/vod/movies?keyword={quote(variant, safe='')}",
        f"{base}/videos/vod/movies?actress={quote(variant, safe='')}",
        f"{base}/videos/vod/movies?q={quote(variant, safe='')}",
    ]
    for url in endpoints:
        try:
            async with session.get(url, headers=headers, timeout=20) as resp:
                if resp.status != 200:
                    continue
                try:
                    data = await resp.json(content_type=None)
                except Exception:
                    continue
                works = parse_r18dev_items(data)
                if works:
                    return works
        except Exception:
            continue
    return []


async def fetch_text(session, url: str, headers=None):
    async with session.get(url, headers=headers or javbus_headers(), timeout=20) as resp:
        if resp.status != 200:
            return None, resp.status
        return await resp.text(), resp.status


def merge_works(existing, new_items):
    by_code = {item.get('code'): item for item in existing if item.get('code')}
    for item in new_items:
        code = item.get('code')
        if not code:
            continue
        old = by_code.get(code)
        if not old:
            by_code[code] = item
            continue
        # Prefer the earlier/higher-priority source. Only fill fields that are missing.
        merged = dict(old)
        source_chain = list(merged.get('source_chain') or ([merged.get('source')] if merged.get('source') else []))
        if item.get('source') and item.get('source') not in source_chain:
            source_chain.append(item.get('source'))
        for key in ('title', 'url', 'image', 'date', 'source'):
            if item.get(key) and not merged.get(key):
                merged[key] = item[key]
        if source_chain:
            merged['source_chain'] = source_chain
        merged['is_compilation'] = bool(old.get('is_compilation') or item.get('is_compilation'))
        by_code[code] = merged
    works = list(by_code.values())
    works.sort(key=lambda x: x.get('date') or '0000-00-00', reverse=True)
    return works


class ActressWorksResult(tuple):
    """``(canonical, works, matched_query, warning)``; unpacks like the old
    4-tuple. Extra attributes: ``javlibrary_star`` (the JavLibrary star name
    when one was resolved, the authoritative actress name) and
    ``source_errors`` ({source: [reason, ...]} for sources that returned no
    works)."""

    def __new__(cls, canonical, works, matched_query, warning, javlibrary_star=None, source_errors=None):
        obj = super().__new__(cls, (canonical, works, matched_query, warning))
        obj.javlibrary_star = javlibrary_star
        obj.source_errors = dict(source_errors or {})
        return obj


def _scraper_session():
    """Session for the scraper's fetch path: curl_cffi browser impersonation
    when installed (JavDB/JavBus fingerprint plain aiohttp), else aiohttp."""
    import jav_scraper
    if jav_scraper._HAS_CURL_CFFI:
        return jav_scraper._CurlAsyncSession()
    return aiohttp.ClientSession()


async def scraper_fetch_text(session, url: str, headers=None):
    """GET through jav_scraper._fetch_text (impersonation, JavBus age cookie,
    cached Cloudflare clearance / FlareSolverr). Returns (text, status)."""
    import jav_scraper
    return await jav_scraper._fetch_text(session, url, headers or dict(jav_scraper.HEADERS))


def list_page_problem(text, status) -> str:
    """Reason a search page yielded no works: HTTP error, block/verify page
    or simply no results."""
    import jav_scraper
    text = text or ''
    if status != 200:
        if jav_scraper._is_cf_challenge(status, text):
            return f"HTTP {status}（Cloudflare 验证）"
        return f"HTTP {status}"
    if not text.strip():
        return "空页面"
    if 'driver-verify' in text.lower() or jav_scraper._is_blocked_page(text):
        return "被拦截（年龄认证/Cloudflare 验证页面）"
    return "无结果"


def _actor_matches_query(actor: str, names) -> bool:
    """True when a site's actor name is one of the queried names/variants
    (substring either way, or equal after jav_scraper._name_key)."""
    import jav_scraper
    if not actor:
        return False
    names = [n for n in names if n]
    if any(n in actor or actor in n for n in names):
        return True
    key = jav_scraper._name_key(actor)
    return bool(key) and key in {jav_scraper._name_key(n) for n in names}


def format_source_errors(source_errors) -> str:
    parts = []
    for source, reasons in (source_errors or {}).items():
        if reasons:
            parts.append(f"{source}: {' / '.join(reasons[:3])}")
    return '；'.join(parts)


async def fetch_actress_works(query: str, limit: int = 5, known_codes=None):
    """Return (canonical_name, works, matched_query, warning).

    The result is an ActressWorksResult (see there for the extra
    ``javlibrary_star`` / ``source_errors`` attributes). ``known_codes``
    (e.g. codes cached in the watchlist) help resolve the actress on
    JavLibrary, which has no name search. A resolved JavLibrary star name is
    the canonical name (JavLibrary is the authoritative name database).
    """
    query = normalize_actress_query(query)
    if not query:
        return ActressWorksResult(None, [], None, '名字不能为空。')

    import jav_scraper
    matches = []
    javlibrary_cache = {}
    source_errors = {}

    def _fail(source, reason):
        reasons = source_errors.setdefault(source, [])
        reason = str(reason or '').strip()[:160] or '未知错误'
        if reason not in reasons:
            reasons.append(reason)

    headers_fanza = {**javbus_headers(), 'Cookie': 'age_check_done=1; ckcy=1', 'Referer': FANZA_BASE_URL.rstrip('/') + '/'}
    scrape_headers = dict(jav_scraper.HEADERS)  # includes the JavBus age-gate cookie
    async with aiohttp.ClientSession() as session, _scraper_session() as scrape_session:
        all_variants = actress_query_variants(query)
        for variant in all_variants:
            per_source = {}
            canonical = variant
            jl_star = None
            order = source_order_for_actress()
            for source in order:
                works, reason = [], ''
                try:
                    if source == 'javlibrary':
                        continue  # needs codes from the other sources; handled below
                    if source == 'avwikidb':
                        canonical_from_source, works = await fetch_avwikidb_works(session, variant)
                        if works and canonical_from_source:
                            canonical = canonical_from_source
                    elif source == 'r18dev':
                        works = await fetch_r18dev_works(session, variant)
                    elif source in {'fanza', 'dmm'}:
                        url = f"{FANZA_BASE_URL.rstrip('/')}/search/=/searchstr={quote(variant, safe='')}/"
                        text, status = await fetch_text(session, url, headers=headers_fanza)
                        works = parse_fanza_list(text or '') if text else []
                        if not works:
                            reason = list_page_problem(text, status)
                    elif source == 'javdb':
                        url = f"{JAVDB_BASE_URL.rstrip('/')}/search?q={quote(variant, safe='')}&f=all"
                        text, status = await scraper_fetch_text(scrape_session, url, scrape_headers)
                        works = parse_javdb_list(text or '') if status == 200 and text else []
                        if not works:
                            reason = list_page_problem(text, status)
                    elif source == 'javbus':
                        url = f"{JAVBUS_BASE_URL.rstrip('/')}/search/{quote(variant, safe='')}&type=1"
                        text, status = await scraper_fetch_text(scrape_session, url, scrape_headers)
                        works = parse_javbus_list(text or '') if status == 200 and text else []
                        if not works:
                            reason = list_page_problem(text, status)
                        else:
                            # 详情页更可信：从第一条作品中提取与查询匹配的演员名作为 canonical；
                            # 没有匹配时保留查询名，绝不退回到可能是共演者的最后一位演员。
                            try:
                                detail_text, detail_status = await scraper_fetch_text(scrape_session, works[0]['url'], scrape_headers)
                            except Exception:
                                detail_text, detail_status = None, None
                            if detail_text and detail_status == 200:
                                actor_candidates = re.findall(r'<a[^>]+href="[^"]*/star/[^"]+"[^>]*>(.*?)</a>', detail_text, re.S)
                                clean_actors = [strip_tags(a) for a in actor_candidates if strip_tags(a)]
                                for actor in clean_actors:
                                    if _actor_matches_query(actor, [variant, query, *all_variants]):
                                        canonical = actor
                                        break
                    else:
                        works = []
                    if not works and not reason:
                        reason = '无结果'
                except Exception as exc:
                    works = []
                    reason = f"{exc.__class__.__name__}: {exc}" if str(exc) else exc.__class__.__name__
                if works:
                    per_source[source] = works
                else:
                    _fail(source, reason)
            if 'javlibrary' in order:
                seen_codes = []
                for works in per_source.values():
                    for w in sorted(works, key=lambda x: x.get('date') or '', reverse=True):
                        c = w.get('code')
                        if c and c not in seen_codes and not w.get('is_compilation'):
                            seen_codes.append(c)
                codes = seen_codes[:4] + [c for c in (known_codes or []) if c and c not in seen_codes][:4]
                names = list(dict.fromkeys([variant, query, canonical]))
                cache_key = tuple(sorted(jav_scraper._name_key(n) for n in names))
                if cache_key not in javlibrary_cache:
                    javlibrary_cache[cache_key] = await jav_scraper.fetch_javlibrary_actress_works(names, codes)
                star_name, jl_works = javlibrary_cache[cache_key]
                if star_name:
                    # JavLibrary is the authoritative actress-name database.
                    canonical = star_name
                    jl_star = star_name
                if jl_works:
                    for w in jl_works:
                        w['is_compilation'] = bool(COMPILATION_PATTERNS.search(w.get('title') or ''))
                    per_source['javlibrary'] = jl_works
                elif not codes:
                    _fail('javlibrary', '没有可用于定位女优的番号')
                elif not getattr(jav_scraper, '_HAS_CURL_CFFI', False):
                    _fail('javlibrary', '未安装 curl_cffi')
                else:
                    _fail('javlibrary', '未解析到女优或无作品（可能被 Cloudflare 拦截）')
            combined = []
            # Merge in configured priority: earlier sources win per-field.
            for source in order:
                if per_source.get(source):
                    combined = merge_works(combined, per_source[source])
            if combined:
                first_date = combined[0].get('date') or '0000-00-00'
                matches.append((first_date, canonical, combined[:limit], variant, jl_star))

    if matches:
        # 多个别名都能命中时，选择最新发售日，避免“河北彩花”旧名漏掉“河北彩伽”新作。
        matches.sort(key=lambda x: x[0], reverse=True)
        _, canonical, works, variant, jl_star = matches[0]
        return ActressWorksResult(canonical, works, variant, None, javlibrary_star=jl_star, source_errors=source_errors)

    detail = format_source_errors(source_errors)
    warning = f"找不到女优 `{query}`。请尽量使用日文名，例如 `星宮一花`；如果是简体名我会自动尝试常见转换。"
    if detail:
        warning += f"\n各数据源：{detail}"
    return ActressWorksResult(None, [], None, warning, source_errors=source_errors)

async def load_actress_watchlist():
    data = await load_json(ACTRESS_WATCHLIST_FILE)
    if isinstance(data, list):
        # 新格式：[{name, aliases, latest_seen}]
        normalized = []
        for item in data:
            if isinstance(item, str):
                normalized.append({'name': item, 'aliases': [item], 'latest_seen': None})
            elif isinstance(item, dict) and item.get('name'):
                item.setdefault('aliases', [item['name']])
                item.setdefault('latest_seen', None)
                normalized.append(item)
        return normalized
    return []


def actress_watch_mutation(canonical, alias, matched_query, works, last_works=None):
    """Build the sync fn for app_core.mutate_actress_watchlist, shared by
    /watch and the web route: duplicate check + alias append, or append a new
    item. It runs on freshly loaded data under the JSON lock, so a concurrent
    background refresh is not clobbered. Returns (added, item_copy, latest)."""
    newest = (app_core.latest_original_work(works) or {}).get("code") if works else None

    def _apply(items):
        for item in items:
            if not isinstance(item, dict):
                continue
            aliases = set(item.get("aliases") or []) | {item.get("name")}
            if canonical in aliases or alias in aliases:
                latest = newest if works else item.get("latest_seen")
                item["latest_seen"] = item.get("latest_seen") or latest
                current = item.setdefault("aliases", [])
                if not isinstance(current, list):
                    current = item["aliases"] = [item.get("name")] if item.get("name") else []
                if alias and alias not in current:
                    current.append(alias)
                return False, dict(item), latest
        item = {"name": canonical, "aliases": sorted({x for x in (canonical, alias, matched_query) if x}), "latest_seen": newest}
        if last_works is not None:
            item["last_works"] = last_works
        items.append(item)
        return True, dict(item), newest

    return _apply


async def add_code_to_watchlist(code: str):
    code = (code or '').upper().strip()
    if not CODE_RE.fullmatch(code):
        return False, f"番号格式不正确：{code}"
    res = await app_core.add_codes([code])
    if res.get('existed'):
        return False, f"`{code}` 已经在番号 watchlist 里。"
    if res.get('errors'):
        return False, res['errors'][0]
    return True, f"✅ 已加入番号 watchlist：`{code}`"


def format_work_line(work):
    tag = ' 🧩合集/总集' if work.get('is_compilation') else ''
    return f"• `{work['code']}` | {work.get('date') or '未知日期'} | {work.get('title', '')[:90]}{tag}\n  {work.get('url', '')}"


def chunk_messages(header, sections, limit=1900):
    messages, cur = [], header
    for section in sections:
        addition = ('\n\n' if cur != header else '\n') + section
        if len(cur) + len(addition) > limit:
            messages.append(cur)
            cur = header + '\n' + section
        else:
            cur += addition
    if cur.strip():
        messages.append(cur)
    return messages

# --- 视图 UI 类 ---
class TaskDeleteView(GuardedView):
    def __init__(self, tasks):
        super().__init__(timeout=120)
        seen = set()
        for t in tasks:
            if len(self.children) >= 25:
                break
            task_id = str(t.get('id') or '').strip()
            custom_id = f"del_{task_id}"[:100]
            # Rows without an id (or duplicates) would produce clashing
            # custom_ids such as "del_None" and make discord reject the view.
            if not task_id or custom_id in seen:
                continue
            seen.add(custom_id)
            name = str(t.get('name') or 'Unknown')
            short_name = name[:15] + "..." if len(name) > 15 else name
            btn = discord.ui.Button(label=f"🗑️ 删 {short_name}", style=discord.ButtonStyle.danger, custom_id=custom_id)
            btn.callback = self.make_callback(task_id, name)
            self.add_item(btn)

    def _button(self, task_id):
        for child in self.children:
            if getattr(child, 'custom_id', None) == f"del_{task_id}"[:100]:
                return child
        return None

    def make_callback(self, task_id, full_name):
        async def callback(interaction: discord.Interaction):
            btn = self._button(task_id)
            if btn is not None:
                btn.disabled = True
                btn.label = "删除中..."
            await interaction.response.edit_message(view=self)
            try:
                res = await app_core.delete_task(task_id, True)
                error = res.get('error') if isinstance(res, dict) else None
            except Exception as exc:
                error = str(exc) or exc.__class__.__name__
            if error:
                if btn is not None:
                    btn.disabled = False
                    btn.label = f"🗑️ 删 {full_name[:15] + '...' if len(full_name) > 15 else full_name}"
                try:
                    await interaction.edit_original_response(view=self)
                except Exception:
                    pass
                return await interaction.followup.send(f"❌ 删除失败: **{full_name}** ({error})", ephemeral=True)
            if btn is not None:
                btn.style = discord.ButtonStyle.secondary
                btn.label = "已删除"
            try:
                await interaction.edit_original_response(view=self)
            except Exception:
                pass
            await interaction.followup.send(f"✅ 已强制删除任务并清理本地文件: **{full_name}**", ephemeral=True)
        return callback

async def addable_works(works):
    """Works that may still be added to the code watchlist: not already in
    Jellyfin and not already downloaded (same rule as the actress page)."""
    codes = [str(w.get('code') or '').upper() for w in works if w.get('code')]
    try:
        jf = await app_core.jellyfin_codes_presence(codes)
    except Exception:
        jf = {}
    try:
        dl = await app_core.download_codes_presence(codes)
    except Exception:
        dl = {}
    out = []
    for w in works:
        code = str(w.get('code') or '').upper()
        if (jf.get(code) or {}).get('in_jellyfin') or (dl.get(code) or {}).get('download_done'):
            continue
        out.append(w)
    return out


class SeekAddCodeView(GuardedView):
    def __init__(self, works):
        super().__init__(timeout=300)
        seen = set()
        for work in works[:25]:
            code = (work.get('code') or '').upper().strip()
            if not code or code in seen:
                continue
            seen.add(code)
            btn = discord.ui.Button(
                label=f"➕ {code}"[:80],
                style=discord.ButtonStyle.primary,
                custom_id=f"watch_code_{code}",
            )
            btn.callback = self.make_callback(code)
            self.add_item(btn)

    def make_callback(self, code):
        async def callback(interaction: discord.Interaction):
            added, msg = await add_code_to_watchlist(code)
            if added:
                for child in self.children:
                    if getattr(child, 'custom_id', None) == f"watch_code_{code}":
                        child.disabled = True
                        child.style = discord.ButtonStyle.success
                        child.label = f"✅ {code}"
                await interaction.response.edit_message(view=self)
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        return callback

class CleanConfirmView(GuardedView):
    def __init__(self, files_to_delete):
        super().__init__(timeout=60)
        self.files_to_delete = files_to_delete

    @discord.ui.button(label="确认清理", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(content="⏳ 正在清理中...", view=self)
        # Re-validated against a fresh candidate list inside app_core.
        result = await app_core.clean_junk_files(self.files_to_delete)
        await interaction.edit_original_response(content=f"✅ 清理完成！删除了 **{result.get('deleted_count', 0)}** 个文件。", view=None)

    @discord.ui.button(label="取消", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        for child in self.children: child.disabled = True
        await interaction.response.edit_message(content="🛑 清理已取消。", view=None)

# ================= 核心业务逻辑 =================

# One Nyaa check at a time (scheduler, /check and the web /api/check share it).
_nyaa_check_lock = asyncio.Lock()
NYAA_CHECK_BUSY_MESSAGE = '⏳ 已有一次检查正在运行，已跳过'


async def perform_nyaa_check():
    """Returns (pushed, logs). Skips immediately if a check is already running."""
    if _nyaa_check_lock.locked():
        print(NYAA_CHECK_BUSY_MESSAGE)
        return 0, [NYAA_CHECK_BUSY_MESSAGE]
    async with _nyaa_check_lock:
        return await _perform_nyaa_check_unlocked()


async def _perform_nyaa_check_unlocked():
    watchlist = await app_core.get_code_watchlist()
    if not watchlist: return 0, ["列表为空。"]
    new_bot_tasks = {}

    pushed, logs = 0, []
    successful_codes = [] 

    async with aiohttp.ClientSession() as session:
        for code in watchlist:
            url = f"https://sukebei.nyaa.si/?page=rss&q={code}&c=0_0&f=0"
            try:
                async with session.get(url, timeout=15) as resp:
                    if resp.status != 200:
                        logs.append(f"⚠️ `{code}`: 请求失败({resp.status})")
                        continue
                    root = ET.fromstring(await resp.text())
                    candidates = []
                    for item in root.findall('./channel/item'):
                        title = item.find('title').text if item.find('title') is not None else ""
                        link = item.find('link').text
                        size_node, seeders, infohash = None, 0, ''
                        for child in item:
                            if child.tag.endswith('size'): size_node = child
                            elif child.tag.endswith('infoHash'): infohash = (child.text or '').strip()
                            elif child.tag.endswith('seeders'):
                                try: seeders = int(child.text)
                                except: pass
                        if size_node is not None and parse_size_to_bytes(size_node.text) > 4 * 1024**3:
                            score = 0
                            title_lower = title.lower()
                            if 'offkab' in title_lower: score += 10000
                            if '[fhd]' in title_lower or '[fhdc]' in title_lower: score += 1000
                            score += seeders
                            candidates.append({'title': title, 'link': link, 'size_text': size_node.text, 'score': score, 'seeders': seeders, 'infohash': infohash})
                    
                    if candidates:
                        candidates.sort(key=lambda x: x['score'], reverse=True)
                        best_match = candidates[0]
                        # Use app_core so scheduled / manual Discord checks share the same
                        # Gopeed URL, token, and download path from the Web settings page.
                        infohash = best_match.get('infohash') or None
                        if infohash and not app_core._PUSH_INFOHASH_RE.fullmatch(str(infohash)):
                            infohash = None  # a malformed RSS hash must not block the push
                        try:
                            res = await app_core.push_resource_to_gopeed(best_match['link'], code, infohash=infohash)
                        except app_core.InvalidPushLink as exc:
                            logs.append(f"❌ `{code}`: 推送失败 ({exc})")
                            continue
                        pushed_resp = res.get('pushed') if isinstance(res, dict) else res
                        # Gopeed answers {"code": 0}, qBittorrent {"ok": True}, Aria2 a gid string.
                        pushed_ok = (isinstance(pushed_resp, dict) and (pushed_resp.get('code') == 0 or pushed_resp.get('ok') is True)) or (isinstance(pushed_resp, str) and bool(pushed_resp))
                        task_found = bool(res.get('task_found')) if isinstance(res, dict) else False
                        task = res.get('task') if isinstance(res, dict) and isinstance(res.get('task'), dict) else {}
                        task_id = task.get('id') or (pushed_resp.get('data') if isinstance(pushed_resp, dict) and isinstance(pushed_resp.get('data'), str) else None)

                        # app_core.push_resource_to_gopeed() returns a wrapper:
                        # {"pushed": <Gopeed API response>, "task_found": bool, ...}.
                        # Older bot code checked res["code"] directly and therefore reported
                        # successful Gopeed pushes as failures. Treat either a successful POST
                        # or a verified Gopeed task as success.
                        if pushed_ok or task_found:
                            new_bot_tasks[task_id or code] = code
                            tag_info = []
                            if 'offkab' in best_match['title'].lower(): tag_info.append("offkab")
                            if '[fhd]' in best_match['title'].lower() or '[fhdc]' in best_match['title'].lower(): tag_info.append("FHD")
                            tag_str = f"[{','.join(tag_info)}]" if tag_info else "[普通]"
                            task_suffix = f" | 任务:{task_id}" if task_id else ""
                            logs.append(f"✅ `{code}`: {tag_str} 已推送 | 大小:{best_match['size_text']} | 做种:{best_match['seeders']}{task_suffix}")
                            successful_codes.append(code)
                            pushed += 1
                        else:
                            err = ""
                            if isinstance(pushed_resp, dict):
                                err = pushed_resp.get('error') or pushed_resp.get('msg') or pushed_resp.get('message') or str(pushed_resp.get('code') or '')
                            logs.append(f"❌ `{code}`: 推送失败" + (f" ({err})" if err else ""))
                    else: logs.append(f"🔍 `{code}`: 无符合 >4GB 的资源")
            except Exception as e: logs.append(f"❌ `{code}`: 检查出错 ({e})")
                
    # Merge into the current files: the check can take minutes and the Web UI
    # may have added/removed codes meanwhile.
    if new_bot_tasks:
        def _merge_tasks(data):
            if isinstance(data, list):
                data = {tid: "" for tid in data}
            if not isinstance(data, dict):
                data = {}
            data.update(new_bot_tasks)
            return data
        await app_core.update_json(BOT_TASKS_FILE, {}, _merge_tasks)
    if successful_codes:
        done = {c.upper() for c in successful_codes}
        await app_core.update_json(WATCHLIST_FILE, [], lambda data: [c for c in (data if isinstance(data, list) else []) if str(c).upper() not in done])
    return pushed, logs

# ================= 定时与指令 =================

def format_code_check_report(pushed, logs, title=None):
    if title:
        report = f"**{title}**\n" + "\n".join(logs)
    elif pushed > 0:
        report = f"**🕒 自动番号检查报告**\n" + "\n".join(logs)
    else:
        report = f"**💤 自动番号检查完毕，无新货。**\n" + "\n".join(logs)
    return report[:1990]


async def send_code_check_report(pushed, logs, title=None):
    channel = bot.get_channel(REPORT_CHANNEL_ID)
    if not channel:
        return
    await channel.send(format_code_check_report(pushed, logs, title))


def format_download_completion_message(client, rows):
    label = {"gopeed": "Gopeed", "qbittorrent": "qBittorrent", "aria2": "Aria2"}.get(client, client)
    lines = [f"**✅ 下载完成 ({label})**"]
    for row in rows[:10]:
        name = str(row.get("name") or row.get("short_name") or "未命名任务")
        size = row.get("total_size_text") or row.get("progress_text") or ""
        tid = row.get("id") or ""
        suffix = f" | {size}" if size else ""
        task_suffix = f" | `{tid}`" if tid else ""
        lines.append(f"• **{name[:120]}**{suffix}{task_suffix}")
    if len(rows) > 10:
        lines.append(f"…还有 {len(rows)-10} 个完成任务")
    return "\n".join(lines)[:1990]


# The scheduled code search and download-completion check moved to
# schedulers.py (plain asyncio loops started by main.py), so they run even
# when Discord is disabled, has no token or cannot log in.

@bot.tree.command(name="add", description="批量添加代号")
async def add_code(interaction: discord.Interaction, code: str):
    codes = code.upper().replace('，', ' ').replace(',', ' ').split()
    added, exist, errors = [], [], []
    for c in codes:
        ok, msg = await add_code_to_watchlist(c)
        if ok:
            added.append(c)
        elif '已经' in msg:
            exist.append(c)
        else:
            errors.append(msg)
    msg = f"✅ 添加: `{' '.join(added)}`" if added else ""
    if exist: msg += f"\n⚠️ 已有: `{' '.join(exist)}`"
    if errors: msg += "\n❌ " + "\n❌ ".join(errors)
    await interaction.response.send_message(msg or "没有可添加的番号。")

@bot.tree.command(name="remove", description="批量移除代号")
async def remove_code(interaction: discord.Interaction, code: str):
    codes = code.upper().replace('，', ' ').replace(',', ' ').split()
    removed, not_found = [], []
    for c in codes:
        res = await app_core.remove_code(c)
        (removed if res.get('removed') else not_found).append(c)
    msg = f"✅ 移除: `{' '.join(removed)}`" if removed else ""
    if not_found: msg += f"\n❌ 缺席: `{' '.join(not_found)}`"
    await interaction.response.send_message(msg or "没有可移除的番号。")

@bot.tree.command(name="list", description="显示监控列表")
async def list_codes(interaction: discord.Interaction):
    watchlist = await app_core.get_code_watchlist()
    await interaction.response.send_message((f"**监控中:**\n" + "\n".join(f"- `{c}`" for c in watchlist))[:1990] if watchlist else "列表为空")

@bot.tree.command(name="check", description="手动执行择优检查")
async def check_nyaa(interaction: discord.Interaction):
    await interaction.response.defer()
    pushed, logs = await perform_nyaa_check()
    await interaction.followup.send(f"**📡 检查完毕！推送了 {pushed} 个任务**\n" + "\n".join(logs)[:1900])

@bot.tree.command(name="watch", description="添加 JAV 女优到新作 watchlist（支持常见简体名自动匹配）")
@app_commands.describe(name="女优名字，例如：星宫一花 / 星宮一花 / 河北彩花")
async def watch_actress(interaction: discord.Interaction, name: str):
    await interaction.response.defer()
    name = (name or '').strip()
    if not name or len(name) > 100:
        return await interaction.followup.send("❌ 女优名字不能为空，且最多 100 个字符。")
    # Slow scrape first; the watchlist is then changed under app_core's JSON
    # lock on freshly loaded data (no stale snapshot overwrite).
    canonical, works, matched_query, warning = await fetch_actress_works(name, limit=1)
    if warning:
        return await interaction.followup.send(f"❌ {warning}")

    added, _item, latest = await app_core.mutate_actress_watchlist(
        actress_watch_mutation(canonical, normalize_actress_query(name), matched_query, works))
    if not added:
        return await interaction.followup.send(
            f"⚠️ `{canonical}` 已在女优 watchlist。当前最新识别：`{latest}`"
        )
    preview = format_work_line(works[0]) if works else '暂无作品预览'
    await interaction.followup.send(
        f"✅ 已添加女优监控：**{canonical}**\n"
        f"匹配关键词：`{matched_query}`\n"
        f"当前最新：\n{preview}"
    )


@bot.tree.command(name="seek", description="查询女优最新作品；不填名字则查 watchlist 前 5 位")
@app_commands.describe(name="可选：女优名字；不填则使用女优 watchlist", count="可选：每位女优返回几部作品，默认 5，最多 10")
async def seek_actress(interaction: discord.Interaction, name: str | None = None, count: app_commands.Range[int, 1, MAX_SEEK_WORKS] = 5):
    await interaction.response.defer()

    targets = []
    if name:
        canonical, works, matched_query, warning = await fetch_actress_works(name, limit=count)
        if warning:
            return await interaction.followup.send(f"❌ {warning}")
        targets.append((canonical, works, matched_query))
    else:
        watchlist = await load_actress_watchlist()
        if not watchlist:
            return await interaction.followup.send("女优 watchlist 为空。请先用 `/watch name:女优名` 添加。")
        for item in watchlist[:MAX_SEEK_ACTRESSES]:
            canonical, works, matched_query, warning = await fetch_actress_works(item['name'], limit=count, known_codes=[w.get('code') for w in (item.get('last_works') or []) if isinstance(w, dict)][:8])
            if warning:
                targets.append((item['name'], [], '匹配失败'))
            else:
                targets.append((canonical, works, matched_query))

    first = True
    for canonical, works, matched_query in targets:
        prefix = "**🔎 JAV 女优最新作品查询**\n" if first else ""
        first = False
        if not works:
            await interaction.followup.send(f"{prefix}### {canonical}\n❌ 没有拉到作品。")
            continue
        selected = works[:count]
        addable = await addable_works(selected)
        body = '\n'.join(format_work_line(w) for w in selected)
        msg = f"{prefix}### {canonical}  最新 {min(count, len(selected))} 部\n匹配：`{matched_query}`\n{body}\n\n点下面按钮可把对应番号加入 `/add` 使用的番号 watchlist。"
        await interaction.followup.send(msg[:1900], view=SeekAddCodeView(addable) if addable else None)

@bot.tree.command(name="dlist", description="下载进度与管理")
async def dlist(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        rows = await app_core.task_display_rows("running", strict=True)
    except Exception as exc:
        return await interaction.followup.send(f"❌ 无法连接下载器: {exc}")
    if not rows: return await interaction.followup.send("无运行中任务。")
    msg = ["**📥 下载中:**"]
    for r in rows[:25]:
        msg.append(
            f"• **{str(r.get('name') or '未命名任务')[:60]}** - {r.get('progress', 0)}% | ↓ {r.get('download_speed_text', '')} | "
            f"↑ {r.get('upload_speed_text', '')} | 已下 {r.get('downloaded_text', '')} / {r.get('total_size_text', '')} | "
            f"{r.get('active_peers', 0)}/{r.get('total_peers', 0)}"
        )
    await interaction.followup.send("\n".join(msg)[:1990], view=TaskDeleteView(rows))

@bot.tree.command(name="done", description="最近完成的任务")
async def ddone(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        tasks_done = await app_core.list_tasks("done", strict=True)
    except Exception as exc:
        return await interaction.followup.send(f"❌ 无法连接下载器: {exc}")
    msg = ["**✅ 最近完成:**"]
    for t in tasks_done[:15]:
        msg.append(f"• {app_core._download_task_label(t)}")
    await interaction.followup.send("\n".join(msg)[:1990] if len(msg) > 1 else "无完成记录")

@bot.tree.command(name="clean", description="精准清理：只清理已完成 JAV 任务自身的小文件，避开归档目录")
async def clean_tasks(interaction: discord.Interaction):
    await interaction.response.defer()
    try:
        # Exact member files of completed JAV tasks only (see app_core).
        files = await app_core.find_cleanup_candidates()
    except Exception as exc:
        return await interaction.followup.send(f"❌ 无法连接下载器: {exc}")
    if not files:
        return await interaction.followup.send("✅ 干净得很！已完成任务里没有发现垃圾文件。")

    preview = "\n".join([os.path.basename(f) for f in files[:10]])
    if len(files) > 10: preview += f"\n...及其他 {len(files)-10} 个文件"

    warning_msg = f"⚠️ **精准扫描完成！在已完成任务中揪出 {len(files)} 个杂鱼文件，确认删除？**\n```text\n{preview}\n```"
    await interaction.followup.send(warning_msg[:1990], view=CleanConfirmView(files))


@bot.event
async def on_ready(): print(f'✅ {bot.user} 已上线')

async def start_discord_bot():
    await bot.start(TOKEN)

if __name__ == '__main__':
    bot.run(TOKEN)
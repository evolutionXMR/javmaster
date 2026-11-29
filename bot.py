import discord
from discord import app_commands
from discord.ext import tasks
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
        await self.tree.sync()
        print("✅ Slash commands synced!")
        if not code_search_scheduler.is_running():
            code_search_scheduler.start()
        if not download_completion_scheduler.is_running():
            download_completion_scheduler.start()

bot = DownloadBot()

# --- 异步数据读写辅助 ---
# Shared with the Web UI: atomic writes + one process-wide lock (app_core).
async def load_json(filepath, default=None):
    return await app_core.load_json(filepath, default)

async def save_json(filepath, data):
    await app_core.save_json(filepath, data)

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


async def fetch_actress_works(query: str, limit: int = 5, known_codes=None):
    """Return (canonical_name, works, matched_query, warning).

    ``known_codes`` (e.g. codes cached in the watchlist) help resolve the
    actress on JavLibrary, which has no name search.
    """
    query = normalize_actress_query(query)
    if not query:
        return None, [], None, '名字不能为空。'

    import jav_scraper
    matches = []
    javlibrary_cache = {}
    headers_fanza = {**javbus_headers(), 'Cookie': 'age_check_done=1; ckcy=1', 'Referer': FANZA_BASE_URL.rstrip('/') + '/'}
    async with aiohttp.ClientSession() as session:
        for variant in actress_query_variants(query):
            per_source = {}
            canonical = variant
            canonical_set = False
            order = source_order_for_actress()
            for source in order:
                try:
                    if source == 'javlibrary':
                        continue  # needs codes from the other sources; handled below
                    if source == 'avwikidb':
                        canonical_from_source, works = await fetch_avwikidb_works(session, variant)
                        if works and canonical_from_source:
                            canonical = canonical_from_source
                            canonical_set = True
                    elif source == 'r18dev':
                        works = await fetch_r18dev_works(session, variant)
                    elif source in {'fanza', 'dmm'}:
                        url = f"{FANZA_BASE_URL.rstrip('/')}/search/=/searchstr={quote(variant, safe='')}/"
                        text, status = await fetch_text(session, url, headers=headers_fanza)
                        works = parse_fanza_list(text or '') if text else []
                    elif source == 'javdb':
                        url = f"{JAVDB_BASE_URL.rstrip('/')}/search?q={quote(variant, safe='')}&f=all"
                        text, status = await fetch_text(session, url)
                        works = parse_javdb_list(text or '') if text else []
                    elif source == 'javbus':
                        url = f"{JAVBUS_BASE_URL.rstrip('/')}/search/{quote(variant, safe='')}&type=1"
                        text, status = await fetch_text(session, url)
                        works = parse_javbus_list(text or '') if text else []
                        if works:
                            # 详情页更可信：从第一条作品中提取站点显示的演员名，作为 canonical name。
                            detail_text, _ = await fetch_text(session, works[0]['url'])
                            if detail_text:
                                actor_candidates = re.findall(r'<a[^>]+href="[^"]*/star/[^"]+"[^>]*>(.*?)</a>', detail_text, re.S)
                                clean_actors = [strip_tags(a) for a in actor_candidates if strip_tags(a)]
                                for actor in clean_actors:
                                    if variant in actor or actor in variant or query in actor:
                                        canonical = actor
                                        break
                                else:
                                    if clean_actors:
                                        canonical = clean_actors[-1]
                    else:
                        works = []
                except Exception:
                    works = []
                if works:
                    per_source[source] = works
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
                if jl_works:
                    for w in jl_works:
                        w['is_compilation'] = bool(COMPILATION_PATTERNS.search(w.get('title') or ''))
                    per_source['javlibrary'] = jl_works
                    if star_name and not canonical_set:
                        canonical = star_name
            combined = []
            # Merge in configured priority: earlier sources win per-field.
            for source in order:
                if per_source.get(source):
                    combined = merge_works(combined, per_source[source])
            if combined:
                first_date = combined[0].get('date') or '0000-00-00'
                matches.append((first_date, canonical, combined[:limit], variant))

    if matches:
        # 多个别名都能命中时，选择最新发售日，避免“河北彩花”旧名漏掉“河北彩伽”新作。
        matches.sort(key=lambda x: x[0], reverse=True)
        _, canonical, works, variant = matches[0]
        return canonical, works, variant, None

    return None, [], None, f"找不到女优 `{query}`。请尽量使用日文名，例如 `星宮一花`；如果是简体名我会自动尝试常见转换。"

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


async def save_actress_watchlist(items):
    await save_json(ACTRESS_WATCHLIST_FILE, items)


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
        for t in tasks[:25]:
            name = t.get('name', 'Unknown')
            short_name = name[:15] + "..." if len(name) > 15 else name
            btn = discord.ui.Button(label=f"🗑️ 删 {short_name}", style=discord.ButtonStyle.danger, custom_id=f"del_{t.get('id')}"[:100])
            btn.callback = self.make_callback(t.get('id'), name)
            self.add_item(btn)

    def make_callback(self, task_id, full_name):
        async def callback(interaction: discord.Interaction):
            for child in self.children:
                if getattr(child, 'custom_id', None) == f"del_{task_id}"[:100]:
                    child.disabled = True
                    child.style = discord.ButtonStyle.secondary
                    child.label = "已删除"
            await interaction.response.edit_message(view=self)
            res = await app_core.delete_task(task_id, True)
            if isinstance(res, dict) and res.get('error'):
                return await interaction.followup.send(f"❌ 删除失败: **{full_name}** ({res.get('error')})", ephemeral=True)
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

async def perform_nyaa_check():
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
                        res = await app_core.push_resource_to_gopeed(best_match['link'], code, infohash=best_match.get('infohash'))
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

async def send_code_check_report(pushed, logs, title=None):
    channel = bot.get_channel(REPORT_CHANNEL_ID)
    if not channel:
        return
    if title:
        report = f"**{title}**\n" + "\n".join(logs)
    elif pushed > 0:
        report = f"**🕒 自动番号检查报告**\n" + "\n".join(logs)
    else:
        report = f"**💤 自动番号检查完毕，无新货。**\n" + "\n".join(logs)
    await channel.send(report[:1990])


@tasks.loop(minutes=1)
async def code_search_scheduler():
    """Settings-driven replacement for the old hardcoded 02:00 bot check."""
    # An uncaught exception would stop discord.ext.tasks loops for good.
    try:
        settings = await app_core.get_settings()
        state = await app_core.get_resource_state()
        if not app_core.scheduler_due(settings, state, "code_search"):
            return
        # Mark first so a crash mid-check does not re-run it every minute.
        await app_core.scheduler_mark_run("code_search")
        pushed, logs = await perform_nyaa_check()
        await send_code_check_report(pushed, logs)
    except Exception as exc:
        print(f"⚠️ code_search_scheduler error: {exc!r}")


@code_search_scheduler.before_loop
async def before_code_search_scheduler():
    await bot.wait_until_ready()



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


@tasks.loop(minutes=1)
async def download_completion_scheduler():
    try:
        settings = await app_core.get_settings()
        if not settings.get("download_completion_notify_enabled", True):
            return
        result = await app_core.check_download_completion_notifications()
        rows = result.get("new") or []
        if not rows:
            return
        channel = bot.get_channel(REPORT_CHANNEL_ID)
        if channel:
            await channel.send(format_download_completion_message(result.get("client"), rows))
    except Exception as exc:
        print(f"⚠️ download_completion_scheduler error: {exc!r}")


@download_completion_scheduler.before_loop
async def before_download_completion_scheduler():
    await bot.wait_until_ready()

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
    canonical, works, matched_query, warning = await fetch_actress_works(name, limit=1)
    if warning:
        return await interaction.followup.send(f"❌ {warning}")

    watchlist = await load_actress_watchlist()
    for item in watchlist:
        aliases = set(item.get('aliases', [])) | {item.get('name')}
        if canonical in aliases or normalize_actress_query(name) in aliases:
            latest = (app_core.latest_original_work(works) or {}).get('code') if works else item.get('latest_seen')
            item['latest_seen'] = item.get('latest_seen') or latest
            if normalize_actress_query(name) not in item['aliases']:
                item['aliases'].append(normalize_actress_query(name))
            await save_actress_watchlist(watchlist)
            return await interaction.followup.send(
                f"⚠️ `{canonical}` 已在女优 watchlist。当前最新识别：`{latest}`"
            )

    latest_seen = (app_core.latest_original_work(works) or {}).get('code') if works else None
    watchlist.append({
        'name': canonical,
        'aliases': sorted(set([canonical, normalize_actress_query(name), matched_query])),
        'latest_seen': latest_seen,
    })
    await save_actress_watchlist(watchlist)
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
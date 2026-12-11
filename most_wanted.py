"""Public Chinese JavLibrary charts (not personal lists)."""
import asyncio
import os
import re
import time
from html.parser import HTMLParser
from urllib.parse import urljoin

URL = 'https://www.javlibrary.com/cn/vl_mostwanted.php'
LIMIT = 20
TTL = 3600
URLS = {'most-wanted': URL, 'best-rated': 'https://www.javlibrary.com/cn/vl_bestrated.php'}
_locks = {k: asyncio.Lock() for k in URLS}
_retry_after = {}


def enabled():
    from config import METADATA_SOURCE_ORDER
    order = re.split(r'[,\s]+', METADATA_SOURCE_ORDER.lower().strip(' ,\t\n'))
    return order[0] == 'javlibrary'


class Cards(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.seen, self.fields = [], set(), []
        self.card = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        classes = (a.get('class') or '').split()
        if tag == 'div':
            if self.card is None:
                m = re.fullmatch(r'vid_([A-Za-z0-9]+)', a.get('id') or '')
                if not m or 'video' not in classes:
                    return
                self.card = dict(vid=m[1], code='', title='', image='', url='')
            self.fields.append(next((key for key in ('id', 'title') if key in classes), ''))
        elif self.card is not None:
            if tag == 'a' and not self.card['url']:
                vid = self.card['vid']; link = urljoin(URL, a.get('href') or '')
                if link in (f'https://www.javlibrary.com/cn/{vid}.html', f'https://www.javlibrary.com/cn/?v={vid}'):
                    self.card['url'] = link
            if tag == 'img' and not self.card['image'] and a.get('src'):
                self.card['image'] = urljoin(URL, a['src'])

    def handle_data(self, text):
        if self.card is not None and self.fields and self.fields[-1]:
            self.card['code' if self.fields[-1] == 'id' else 'title'] += text

    def handle_endtag(self, tag):
        if tag != 'div' or self.card is None:
            return
        self.fields.pop()
        if self.fields:
            return
        c, self.card = self.card, None
        c['code'] = c['code'].strip(); c['title'] = ' '.join(c['title'].split())
        key = c['code'].casefold()
        if key and c['url'] and c['title'] and key not in self.seen and len(self.rows) < LIMIT:
            self.seen.add(key); self.rows.append(c)


async def fetch_rows(kind='most-wanted'):
    import aiohttp
    import jav_scraper as js
    async with (js._CurlAsyncSession() if js._HAS_CURL_CFFI else aiohttp.ClientSession()) as session:
        page, status = await js._fetch_text(session, URLS[kind])
    if status != 200:
        raise RuntimeError(f'HTTP {status}')
    parser = Cards(); parser.feed(page); parser.close()
    if not parser.rows:
        raise ValueError('no chart cards')
    return parser.rows


async def chart(refresh=False, kind='most-wanted'):
    import app_core
    if not enabled():
        raise PermissionError('JavLibrary is not the primary metadata source')
    if kind not in URLS:
        raise ValueError('Unknown chart')
    async with _locks[kind]:
        path = os.path.join(app_core.DATA_DIR, 'javlibrary_' + kind.replace('-', '_') + '.json')
        cached = await app_core.load_json(path, {})
        good = isinstance(cached, dict) and isinstance(cached.get('items'), list) and cached['items'] and isinstance(cached.get('updated'), (float, int))
        if good and time.time() - cached['updated'] < (60 if refresh else TTL):
            return dict(cached, stale=False)
        if time.monotonic() >= _retry_after.get(kind, 0):
            try:
                rows = await asyncio.wait_for(fetch_rows(kind), timeout=65)
            except Exception as exc:
                print(f'{kind} sync failed: {type(exc).__name__}', flush=True)
                _retry_after[kind] = time.monotonic() + 60
            else:
                snapshot = dict(items=rows, updated=int(time.time()))
                await app_core.save_json(path, snapshot)
                return dict(snapshot, stale=False)
        if good:
            return dict(cached, stale=True)
        raise RuntimeError('JavLibrary 榜单暂时不可用，请稍后重试')

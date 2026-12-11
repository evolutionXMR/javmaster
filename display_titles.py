"""Ephemeral webpage translations. No scraper, disk, downloader or event hooks."""
import asyncio
from collections import OrderedDict, deque
import hashlib
import re
import time
import unicodedata

import title_providers

MAX_BATCH = 12
MAX_CHARS = 500
SOURCE_LIMIT = 2048
CACHE_LIMIT = 512
TTL = 3600
FAIL_TTL = 30
MAX_CONCURRENT = 3
MAX_PENDING = 24  # includes active jobs
MAX_BATCHES = 8
STARTS_PER_MINUTE = 48
TIMEOUT = 6

# Deliberately conservative: a rejected title is still rendered in its original form.
_UNSAFE = re.compile(r'[/\\<>@]|^[a-z]:|(?:https?|ftp|file|data|magnet|urn):|www\.|%[a-f0-9]{2}|'
                     r'\.(?:[a-z][a-z0-9]{0,15}|7z|\d{3})(?![a-z0-9])|(?<![a-z0-9])(?:\d{3,4}p|[xh][ ._-]?26[45]|'
                     r'web[ ._-]?dl|blu[ ._-]?ray|hevc)(?![a-z0-9])', re.I | re.ASCII)
_CODE = re.compile(r'(?<![a-z0-9])(?:[a-z]{2,10}[-_ ]?\d{2,8}|fc2[-_ ]?(?:ppv[-_ ]?)?\d+|\d{6}[-_]\d{2,4})(?![a-z0-9])', re.I | re.ASCII)
_KANA = re.compile(r'[ぁ-ゖァ-ヺ]')
_HAN = re.compile(r'[\u3400-\u9fff]')


def safe_title(text):
    if not isinstance(text, str) or not 1 <= len(text) <= MAX_CHARS or not text.strip():
        return False
    normalized = unicodedata.normalize('NFKC', text)
    return not (_UNSAFE.search(normalized) or any(unicodedata.category(c) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for c in normalized))


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).digest()


def _put(table, key, value, limit):
    table[key] = value
    table.move_to_end(key)
    if len(table) > limit:
        table.popitem(last=False)


def _names(values):
    if isinstance(values, str):
        return [values]
    return [v for v in values if isinstance(v, str) and v] if isinstance(values, (list, tuple)) else []


class DisplayTitles:
    """Shared within this single-event-loop worker. Admission happens without an await."""

    def __init__(self):
        self.sources = OrderedDict()  # digests -> (expiry, prefix length); None marks ineligible text
        self.cache = OrderedDict()
        self.pending = {}
        self.slots = asyncio.Semaphore(MAX_CONCURRENT)
        self.starts = deque()
        self.batches = 0

    def remember_actors(self, actors):
        now = time.monotonic()
        for name in _names(actors):
            if safe_title(name):
                _put(self.sources, _digest(name.strip()), (now + TTL, None), SOURCE_LIMIT)

    def observe(self, work, actors=()):
        """Only trusted movie metadata response paths call this, never the POST body."""
        if not isinstance(work, dict) or not safe_title(work.get('title')):
            return
        title = work['title'].strip()
        code = work.get('code')
        prefix = 0
        if isinstance(code, str) and code and title.upper().startswith(code.upper()):
            prefix = len(title) - len(title[len(code):].lstrip(' -_·:：'))
        prose = unicodedata.normalize('NFKC', title[prefix:])
        if _CODE.search(prose):  # don't send embedded catalog identifiers
            return
        evidence = prose
        names = _names(actors) + _names(work.get('actors')) + _names(work.get('scraped_actors'))
        self.remember_actors(names)
        for actor in names:
            evidence = evidence.replace(unicodedata.normalize('NFKC', actor), '')
        lang = work.get('title_language')
        eligible = (not lang or lang == 'ja') and (_KANA.search(evidence) or (lang == 'ja' and _HAN.search(evidence)))
        key, now = _digest(title), time.monotonic()
        old = self.sources.get(key)
        if eligible and old and old[1] is None and old[0] > now:
            return  # a known actor-only/non-Japanese record trumps weaker chart evidence
        _put(self.sources, key, (now + TTL, prefix if eligible else None), SOURCE_LIMIT)

    async def translate(self, titles, preferences):
        prefs = await preferences()
        target, provider, key, _ = prefs
        items = [dict(original=t, translated=None) for t in titles]
        result = dict(target=target, provider=provider, items=items)
        if target not in ('en', 'zh') or not title_providers.configured(provider, key) or self.batches >= MAX_BATCHES:
            return result
        self.batches += 1
        try:
            async def one(item):
                title = item['original'].strip()
                source = self.sources.get(_digest(title))
                if not source or source[1] is None or source[0] <= time.monotonic():
                    return
                prefix = source[1]
                text = title[prefix:]
                if prefix:
                    naked = self.sources.get(_digest(text))
                    if naked and naked[1] is None and naked[0] > time.monotonic():
                        return  # a code prefix does not turn a known actor's name into a title
                translated = await self._lookup(text, prefs, preferences)
                if translated:
                    item['translated'] = title[:prefix] + translated
            await asyncio.gather(*(one(item) for item in items))
            return result
        finally:
            self.batches -= 1

    async def _lookup(self, text, prefs, preferences):
        target, provider, _, _ = prefs
        k = (text, target, provider)
        cached = self.cache.get(k)
        if cached and cached[0] > time.monotonic():
            self.cache.move_to_end(k)
            return cached[1]
        job = self.pending.get(k)
        if job is None:
            if len(self.pending) >= MAX_PENDING:
                return None
            job = self.pending[k] = asyncio.create_task(self._fetch(k, prefs, preferences))
        return await asyncio.shield(job)  # a disconnected client cannot cancel a shared job

    async def _fetch(self, k, prefs, preferences):
        text, target, provider = k
        _, _, key, region = prefs
        try:
            async with self.slots:
                # Requests can queue while an administrator disables or changes the service.
                if prefs != await preferences():
                    return None
                now = time.monotonic()
                while self.starts and self.starts[0] <= now - 60:
                    self.starts.popleft()
                if len(self.starts) >= STARTS_PER_MINUTE:
                    return None
                self.starts.append(now)
                try:
                    candidate, reason = await asyncio.wait_for(
                        title_providers.fetch(provider, 'ja', target, text, key, region, TIMEOUT), TIMEOUT)
                    if (reason or not isinstance(candidate, str) or not candidate.strip() or len(candidate) > 1024
                            or candidate.strip() == text.strip() or (key and key in candidate)
                            or any(unicodedata.category(c) in ('Cc', 'Cs') for c in candidate)):
                        candidate = None
                except Exception:
                    candidate = None  # never reflect or log provider errors/titles/credentials
                _put(self.cache, k, (time.monotonic() + (TTL if candidate else FAIL_TTL), candidate), CACHE_LIMIT)
                return candidate
        finally:
            self.pending.pop(k, None)


display = DisplayTitles()

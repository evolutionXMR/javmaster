"""Authenticated ASGI requests + real temporary settings; only synthetic movie metadata."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import web as aio_web
from aiohttp.test_utils import TestServer

import app_core as core
import display_titles as dt
import title_providers
import web

ROUTE = '/api/display-titles/translate'
SOURCE = '春の庭を歩く'
ACTOR = '架空かな'
SETTING = 'web_title_translation_target'


class DisplayRoutes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.settings = self.root / 'settings.json'
        self.enterContext(patch.object(core, 'SETTINGS_FILE', str(self.settings)))
        self.service = dt.DisplayTitles()
        self.enterContext(patch.object(dt, 'display', self.service))
        for sid in ('reader-a', 'reader-b'):
            web.SESSIONS.add(sid)
            self.addCleanup(web.SESSIONS.discard, sid)

    async def http(self, path=ROUTE, payload=None, *, sid='reader-a', origin='http://test', method='POST', headers=(), chunk=None):
        path, _, query = path.partition('?')
        raw = json.dumps({'titles': [SOURCE]} if payload is None else payload).encode()
        scope = {'type': 'http', 'asgi': {'version': '3.0'}, 'http_version': '1.1', 'method': method,
                 'scheme': 'http', 'path': path, 'raw_path': path.encode(), 'query_string': query.encode(), 'root_path': '',
                 'headers': [(b'host', b'test'), (b'origin', origin.encode()), (b'content-type', b'application/json'),
                             (b'cookie', f'{web.SESSION_COOKIE}={sid}'.encode()), *headers],
                 'server': ('test', 80), 'client': ('test', 123)}
        messages = []
        position = 0
        async def receive():
            nonlocal position
            body = raw[position:position+(chunk or len(raw))]
            position += len(body)
            return {'type': 'http.request', 'body': body, 'more_body': position < len(raw)}
        async def send(message):
            messages.append(message)
        await web.app(scope, receive, send)
        return messages[0]['status'], json.loads(b''.join(m.get('body', b'') for m in messages))

    def observe(self, *titles):
        for title in titles:
            self.service.observe({'title': title, 'code': 'TEST-123'}, [ACTOR])

    async def test_schema_and_real_settings_health_independence(self):
        schema = web.app.openapi()['components']['schemas']
        self.assertIn(SETTING, schema['SettingsPayload']['properties'])
        titles = schema['DisplayTitlesPayload']['properties']['titles']
        self.assertEqual((titles['maxItems'], titles['items']['maxLength']), (12, 500))
        for attr, val in [('task_display_rows', []), ('list_tasks', []), ('get_code_watchlist', []),
                          ('get_actress_watchlist', []), ('get_config_summary', {}), ('get_resource_state', {}),
                          ('gopeed_connection_settings', {})]:
            self.enterContext(patch.object(core, attr, AsyncMock(return_value=val)))
        self.assertEqual((await self.http('/api/settings', method='GET'))[1]['data'][SETTING], '')
        self.assertFalse(self.settings.exists())
        fake = 'fixture-credential-only'
        self.settings.write_text(json.dumps({'title_translation_target': 'en'}))  # predates provider selection
        self.observe(SOURCE)
        with patch.object(title_providers, 'fetch', AsyncMock()) as fetch:
            for _ in range(2):
                status, body = await self.http()
                self.assertEqual((status, body['data']), (200, {'target': '', 'provider': 'local',
                                                                'items': [{'original': SOURCE, 'translated': None}]}))
            fetch.assert_not_awaited()
        for data in ({SETTING: 'zh', 'azure_translate_key': fake}, {'language': 'en'}):
            status, body = await self.http('/api/settings', data)
            self.assertEqual(status, 200)
            self.assertNotIn(fake, str(body))
        stored = json.loads(self.settings.read_bytes())
        self.assertEqual((stored[SETTING], stored['title_translation_target'], stored['title_translation_provider'], stored['azure_translate_key']),
                         ('zh', 'en', 'local', fake))
        for route in ('/api/settings', '/api/health'):
            status, body = await self.http(route, method='GET')
            data = body['data'] if route.endswith('settings') else body['data']['settings']
            self.assertEqual((status, data[SETTING], data['title_translation_target']), (200, 'zh', 'en'))
            self.assertNotIn(fake, str(body))
        before = self.settings.read_bytes()
        self.assertEqual((await self.http('/api/settings', {SETTING: 'other'}))[0], 422)
        with self.assertRaises(ValueError):
            await core.save_settings({SETTING: []})
        self.assertEqual(self.settings.read_bytes(), before)
        await self.http('/api/settings', {'title_translation_target': '', SETTING: 'en'})
        self.assertEqual((await core.get_settings())['title_translation_target'], '')

    async def test_auth_origin_and_invalid_input_fail_before_provider(self):
        self.observe(SOURCE)
        await core.save_settings({SETTING: 'en'})
        with patch.object(title_providers, 'fetch', AsyncMock()) as fetch:
            self.assertEqual((await self.http(sid='invalid'))[0], 401)
            self.assertEqual((await self.http(sid='invalid', payload={'titles': ['a'*90000]}))[0], 401)
            self.assertEqual((await self.http(payload={'titles': ['a'*90000]}, chunk=4096))[0], 413)
            self.assertEqual((await self.http(origin='https://other.test'))[0], 403)
            self.assertEqual((await self.http(headers=[(b'sec-fetch-site', b'cross-site')]))[0], 403)
            self.assertEqual((await self.http(ROUTE+'?provider=deepl'))[0], 422)
            for extra in ('target', 'provider', 'api_key', 'actors'):
                self.assertEqual((await self.http(payload={'titles': [SOURCE], extra: 'private-fixture'})),
                                 (422, {'detail': 'Invalid display titles payload'}))
            for bad in ([], [SOURCE]*13, ['x'*501], [' '], [1], [{'title': SOURCE}], ['私の作品.mkv'],
                        ['作品の名前.torrent'], [r'C:\私の映画'], ['../私の作品'], ['私のタイトル 1080p'],
                        ['https://example.invalid/あ'], ['example.invalid'], ['magnet:?xt=urn:btih:fixture'], ['\ud800']):
                self.assertEqual((await self.http(payload={'titles': bad})), (422, {'detail': 'Invalid display titles payload'}))
            fetch.assert_not_awaited()

    async def test_real_local_wire_chart_provenance_two_sessions_no_writes(self):
        calls = []
        async def respond(req):
            calls.append(await req.json())
            return aio_web.json_response({'translatedText': 'A spring walk'})
        local = aio_web.Application()
        local.router.add_post('/translate', respond)
        server = TestServer(local, host='127.0.0.1')
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.enterContext(patch.dict(os.environ, JAVMASTER_TRANSLATE_URL=str(server.make_url('/translate'))))
        self.settings.write_text(json.dumps({'title_translation_target': 'zh'}))
        await core.save_settings({SETTING: 'en'})
        wrapped = 'TEST-123 ' + SOURCE
        snapshot = {'items': [{'code': 'TEST-123', 'title': wrapped, 'download_task_name': '私のファイル名'}]}
        for name, value in [('get_code_watchlist', []), ('jellyfin_codes_presence', {}), ('download_codes_presence', {})]:
            self.enterContext(patch.object(core, name, AsyncMock(return_value=value)))
        self.enterContext(patch.object(web.most_wanted, 'chart', AsyncMock(return_value=snapshot)))
        await self.http('/api/best-rated', method='GET')
        watch = [{'name': ACTOR, 'has_new_work': True, 'new_work_title': ACTOR, 'aliases': []}]
        self.enterContext(patch.object(core, 'get_actress_watchlist', AsyncMock(return_value=watch)))
        await self.http('/api/watchlist/actresses', method='GET')
        original_files = {f.name: (f.read_bytes(), f.stat().st_mtime_ns) for f in self.root.iterdir()}
        titles = [wrapped, ACTOR, 'あれは任意の入力', '私のファイル名', 'TEST-123', 'Chinese or English', '春天的花园', wrapped]
        for sid in ('reader-a', 'reader-b'):
            status, body = await self.http(payload={'titles': titles}, sid=sid)
            self.assertEqual((status, body['data']['provider'], body['data']['target']), (200, 'local', 'en'))
            items = body['data']['items']
            self.assertEqual([r['original'] for r in items], titles)
            self.assertEqual([r['translated'] for r in items], ['TEST-123 A spring walk'] + [None]*6 + ['TEST-123 A spring walk'])
        self.assertEqual(calls, [{'source': 'ja', 'target': 'en', 'q': SOURCE, 'format': 'text'}])
        self.assertEqual({f.name: (f.read_bytes(), f.stat().st_mtime_ns) for f in self.root.iterdir()}, original_files)

    async def test_movie_metadata_candidate_only_and_no_search_on_translate(self):
        await core.save_settings({SETTING: 'en'})
        query, overview = '入力した検索語', '概要に書かれた文字'
        result = {'query': {'kind': 'movie', 'title': query}, 'candidates': [
            {'Name': SOURCE, 'ProviderIds': {'Tmdb': '123'}, 'Overview': overview}]}
        with patch.object(web.normal_media_service, 'search', AsyncMock(return_value=result)) as search:
            self.assertEqual((await self.http('/api/tasks/synthetic/media/search', {'kind': 'movie'}))[0], 200)
            with patch.object(title_providers, 'fetch', AsyncMock(return_value=('A walk', None))) as fetch:
                items = (await self.http(payload={'titles': [query, overview, SOURCE]}))[1]['data']['items']
                self.assertEqual([i['translated'] for i in items], [None, None, 'A walk'])
                fetch.assert_awaited_once()
            search.assert_awaited_once()

    async def test_cached_works_and_actress_notice_not_aliases_errors_or_filenames(self):
        import bot
        await core.save_settings({SETTING: 'zh'})
        alias, notice, err, task = 'あおい架空', '冬の知らせ', '架空のエラー', '私のダウンロード'
        rows = [{'title': SOURCE, 'code': 'TEST-121'}, {'title': 'TEST-122 ' + alias, 'code': 'TEST-122'}]
        items = [{'name': ACTOR, 'aliases': [alias], 'last_error': err, 'last_works': rows,
                  'has_new_work': True, 'new_work_title': notice, 'latest_seen': 'TEST-123'}]
        for attr, val in [('get_actress_watchlist', items), ('get_code_watchlist', []), ('jellyfin_codes_presence', {}),
                          ('download_codes_presence', {'TEST-121': {'download_task_name': task}})]:
            self.enterContext(patch.object(core, attr, AsyncMock(return_value=val)))
        with patch.object(bot, 'fetch_actress_works', AsyncMock()) as lookup:
            await self.http('/api/watchlist/actresses', method='GET')
            code, body = await self.http(f'/api/actresses/{ACTOR}/works?count=2', method='GET')
            self.assertEqual((code, body['data']['cache_hit']), (200, True))
            lookup.assert_not_awaited()
        self.service.observe({'title': 'TEST-123 '+ACTOR, 'code': 'TEST-123'})  # a chart does not carry cast
        with patch.object(title_providers, 'fetch', AsyncMock(return_value=('译文', None))) as fetch:
            titles = [SOURCE, notice, ACTOR, 'TEST-123 '+ACTOR, 'TEST-122 '+alias, err, task]
            result = (await self.http(payload={'titles': titles}))[1]['data']['items']
            self.assertEqual([i['translated'] for i in result], ['译文', '译文', None, None, None, None, None])
            self.assertEqual(fetch.await_count, 2)

    async def test_eligibility_failures_and_cache_key(self):
        self.observe(SOURCE, ACTOR, 'English ' + ACTOR, 'TEST-123', 'ABC-456 春の空', '春天的花园', 'A spring walk')
        self.service.observe({'title': '春の映画', 'title_language': 'en'})
        self.service.observe({'title': '春風', 'title_language': 'ja'})
        skipped = [ACTOR, 'English ' + ACTOR, 'TEST-123', 'ABC-456 春の空', '春天的花园', 'A spring walk', '春の映画']
        secret = 'not-a-real-azure-key'
        await core.save_settings({SETTING: 'en', 'title_translation_provider': 'azure', 'azure_translate_key': secret, 'azure_translate_region': 'eastus'})
        async def synthetic(provider, source, target, text, key, region, timeout):
            if text == '春風':
                return 'Translation', None
            if provider == 'azure' and target == 'zh':
                raise RuntimeError(secret)
            if provider == 'azure':
                return secret, None
            return ('Other provider' if target == 'zh' else SOURCE), None

        with patch.object(title_providers, 'fetch', AsyncMock(side_effect=synthetic)) as fetch:
            status, body = await self.http(payload={'titles': skipped + [SOURCE, '春風']})
            self.assertEqual([i['translated'] for i in body['data']['items']], [None]*(len(skipped)+1) + ['Translation'])
            self.assertEqual(fetch.await_count, 2)
            self.assertNotIn(secret, str(body))
            fetch.assert_any_await('azure', 'ja', 'en', SOURCE, secret, 'eastus', dt.TIMEOUT)
            await self.http()  # negative cache
            self.assertEqual(fetch.await_count, 2)
            await core.save_settings({SETTING: 'zh'})
            status, body = await self.http()
            self.assertEqual(body['data']['items'], [{'original': SOURCE, 'translated': None}])
            self.assertNotIn(secret, str(body))
            await core.save_settings({'title_translation_provider': 'mymemory'})
            self.assertEqual((await self.http())[1]['data']['items'][0]['translated'], 'Other provider')
            await core.save_settings({SETTING: 'en'})
            self.assertIsNone((await self.http())[1]['data']['items'][0]['translated'])
            for off in ('ja', ''):
                await core.save_settings({SETTING: off})
                self.assertIsNone((await self.http())[1]['data']['items'][0]['translated'])
            self.assertEqual(fetch.await_count, 5)

    async def test_corrupt_preferences_no_recovery_file_or_calls(self):
        self.settings.write_text('bad json')
        self.observe(SOURCE)
        with patch.object(title_providers, 'fetch', AsyncMock()) as fetch:
            self.assertEqual((await self.http())[1]['data']['target'], '')
            fetch.assert_not_awaited()
        self.assertEqual(list(self.root.iterdir()), [self.settings])
        self.assertEqual(self.settings.read_text(), 'bad json')


class DisplayLimits(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = dt.DisplayTitles()
        self.titles = [f'庭を歩く {i}' for i in range(40)]
        for t in self.titles:
            self.service.observe({'title': t})
        self.prefs = AsyncMock(return_value=('en', 'google_v1', '', ''))

    async def batch(self, titles):
        return (await self.service.translate(titles, self.prefs))['items']

    async def test_actual_parallel_bound_coalescing_and_queued_opt_out(self):
        active = peak = 0
        entered, release = asyncio.Event(), asyncio.Event()
        async def fetch(*args):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == dt.MAX_CONCURRENT:
                entered.set()
            await release.wait()
            active -= 1
            return 'Translated', None
        with patch.object(title_providers, 'fetch', AsyncMock(side_effect=fetch)) as call:
            first = asyncio.create_task(self.batch(self.titles[:12]))
            await asyncio.wait_for(entered.wait(), 1)
            follower = asyncio.create_task(self.batch(self.titles[:3]))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.prefs.return_value = ('', 'google_v1', '', '')
            release.set()
            a, b = await asyncio.gather(first, follower)
            self.assertEqual((peak, call.await_count), (3, 3))
            self.assertEqual(a[:3], b)
            self.assertTrue(all(i['translated'] is None for i in a[3:]))
            self.assertFalse(self.service.pending)

    async def test_rate_cache_source_bounds_and_expiration(self):
        clock = [100.0]
        with (patch.object(dt, 'time') as time_module, patch.object(dt, 'CACHE_LIMIT', 2), patch.object(dt, 'SOURCE_LIMIT', 3),
              patch.object(dt, 'STARTS_PER_MINUTE', 2), patch.object(title_providers, 'fetch', AsyncMock(return_value=('OK', None))) as call):
            time_module.monotonic.side_effect = lambda: clock[0]
            self.service = dt.DisplayTitles()
            a, b, c, d = self.titles[:4]
            for t in (a,b,c,d): self.service.observe({'title': t})
            self.assertEqual(len(self.service.sources), 3)
            first = await self.batch([a,b,c,d])
            self.assertEqual([r['translated'] for r in first], [None, 'OK', 'OK', None])
            self.assertEqual(call.await_count, 2)
            clock[0] += 61
            await self.batch([d])
            self.assertEqual((len(self.service.cache), call.await_count), (2, 3))
            clock[0] += dt.TTL+1
            self.assertIsNone((await self.batch([b]))[0]['translated'])
            self.service.observe({'title': d})
            await self.batch([d])
            self.assertEqual(call.await_count, 4)

    async def test_admission_limits_do_not_queue_unlimited_batches(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def fetch(*args):
            entered.set()
            await release.wait()
            return 'OK', None
        with patch.object(dt, 'MAX_BATCHES', 2), patch.object(dt, 'MAX_PENDING', 4), patch.object(title_providers, 'fetch', AsyncMock(side_effect=fetch)) as call:
            first = asyncio.create_task(self.batch(self.titles[:12]))
            await asyncio.wait_for(entered.wait(), 1)
            second = asyncio.create_task(self.batch(self.titles[:4]))
            await asyncio.sleep(0)
            third = await self.batch(self.titles[:1])
            self.assertIsNone(third[0]['translated'])
            self.assertEqual(len(self.service.pending), 4)
            release.set()
            a, b = await asyncio.gather(first, second)
            self.assertEqual(a[:4], b)
            self.assertEqual(call.await_count, 4)
            self.assertEqual([i['translated'] for i in a[4:]], [None]*8)

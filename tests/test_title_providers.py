"""Production adapters exercised against an isolated HTTP peer, never a paid API."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlsplit

from aiohttp import web
from aiohttp.test_utils import TestServer

import app_core as core
import jav_scraper as scraper
import title_providers as providers


SOURCE = '春の庭を歩く'
KEY = 'not-a-real-credential'
KEYS = {field: f'fixture-{field}' for field in providers.KEY_FIELDS.values()}


class SettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.file = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'settings.json'
        self.enterContext(patch.object(core, 'SETTINGS_FILE', str(self.file)))

    async def test_legacy_migration_independent_of_url_and_read_only(self):
        for endpoint in ('', 'http://localhost/translate'):
            for target in ('zh', 'en', 'ja'):
                with self.subTest(target=target, endpoint=endpoint), patch.dict(os.environ, JAVMASTER_TRANSLATE_URL=endpoint):
                    old = json.dumps({'title_translation_target': target, 'other': 'keep'})
                    self.file.write_text(old)
                    settings = await core.get_settings()
                    self.assertEqual(self.file.read_text(), old)
                    self.assertEqual(settings['title_translation_provider'], 'local')
                    self.assertEqual(settings['title_translation_configured'], bool(endpoint))
                    await core.save_settings({'preview_images': False})
                    raw = json.loads(self.file.read_text())
                    self.assertEqual((raw['title_translation_provider'], raw['title_translation_target'], raw['other']), ('local', target, 'keep'))
                    self.assertEqual((await core.save_settings({'title_translation_provider': 'google_v1'}))['title_translation_target'], target)

    async def test_new_unconfigured_and_explicit_defaults(self):
        with patch.dict(os.environ, JAVMASTER_TRANSLATE_URL='http://localhost/translate'):
            settings = await core.get_settings()
            self.assertEqual((settings['title_translation_provider'], settings['title_translation_target']), ('google_v1', ''))
            saved = await core.save_settings({'title_translation_target': 'zh'})
            self.assertEqual(saved['title_translation_provider'], 'google_v1')
            for provider in providers.PROVIDERS:
                outcome = await core.save_settings({'title_translation_provider': provider})
                self.assertEqual(outcome['title_translation_target'], 'zh')
                self.assertEqual(outcome['title_translation_configured'], provider not in providers.KEY_FIELDS)

    async def test_write_only_settings_health_and_validation(self):
        first = await core.save_settings({**KEYS, 'title_translation_provider': 'azure', 'azure_translate_region': 'eastus'})
        second = await core.save_settings({key: '' for key in KEYS})
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        raw = self.file.read_bytes()
        for key, value in KEYS.items():
            self.assertEqual(json.loads(raw)[key], value)
            for invalid in ('\n' + value, [value], {key: value}):
                with self.assertRaisesRegex(ValueError, '^Invalid translation credential$') as err:
                    await core.save_settings({key: invalid, 'language': 'ja'})
                self.assertNotIn(value, str(err.exception))
                self.assertEqual(self.file.read_bytes(), raw)
        for attr, result in [('task_display_rows', []), ('list_tasks', []), ('get_code_watchlist', []),
                             ('get_actress_watchlist', []), ('get_config_summary', {}), ('get_resource_state', {})]:
            self.enterContext(patch.object(core, attr, AsyncMock(return_value=result)))
        health = await core.health_summary()
        for payload in (first, second, await core.get_settings(), health['settings']):
            for field, value in KEYS.items():
                self.assertNotIn(field, payload)
                self.assertIs(payload[field + '_set'], True)
                self.assertNotIn(value, repr(payload) + repr(health))
        for name in ('title_translation_provider', 'azure_translate_region'):
            with self.assertRaises(ValueError) as err:
                await core.save_settings({name: [KEY]})
            self.assertNotIn(KEY, str(err.exception))
            self.assertEqual(self.file.read_bytes(), raw)


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.dict(scraper._TITLE_CACHE, clear=True))
        self.enterContext(patch.dict(providers._COOLDOWNS, clear=True))
        self.requests = []
        self.status, self.reply, self.headers = 200, {}, {}

        async def handle(req):
            self.requests.append((req.method, req.path, dict(req.query), req.headers.copy(),
                                  await req.json() if req.can_read_body else None))
            return web.json_response(self.reply, status=self.status, headers=self.headers)

        app = web.Application()
        app.router.add_route('*', '/{path:.*}', handle)
        server = TestServer(app, host='127.0.0.1')
        await server.start_server()
        self.addAsyncCleanup(server.close)
        endpoints = {'_GOOGLE_V1': 'https://translate.googleapis.com/translate_a/single',
                     '_MYMEMORY': 'https://api.mymemory.translated.net/get',
                     '_DEEPL_FREE': 'https://api-free.deepl.com/v2/translate',
                     '_DEEPL': 'https://api.deepl.com/v2/translate',
                     '_GOOGLE_CLOUD': 'https://translation.googleapis.com/language/translate/v2',
                     '_AZURE': 'https://api.cognitive.microsofttranslator.com/translate'}
        for name, url in endpoints.items():
            self.assertEqual(getattr(providers, name), url)
            parsed = urlsplit(url)
            self.enterContext(patch.object(providers, name, str(server.make_url('/' + parsed.netloc + parsed.path))))

    async def translate(self, provider, *, title=SOURCE, target='zh', **options):
        return await scraper._translate_title({'title': title}, target, provider, **options)

    async def test_keyless_contracts(self):
        for p, reply, query in [
                ('google_v1', [[['春', SOURCE], ['天', '']]], {'client': 'gtx', 'sl': 'ja', 'tl': 'zh-CN', 'dt': 't', 'q': SOURCE}),
                ('mymemory', {'responseStatus': 200, 'responseData': {'translatedText': '春天'}}, {'langpair': 'ja|zh-CN', 'q': SOURCE})]:
            self.reply = reply
            title, state = await self.translate(p)
            self.assertEqual((title, state['status']), ('春天', 'translated'))
            method, path, params, headers, body = self.requests[-1]
            self.assertEqual((method, params, body), ('GET', query, None))
            self.assertNotIn('Authorization', headers)
            self.assertNotIn('Cookie', headers)
            self.assertEqual(path, '/api.mymemory.translated.net/get' if p == 'mymemory' else '/translate.googleapis.com/translate_a/single')
        await self.translate('mymemory', title='歩く' * 100)
        self.assertEqual(len(self.requests), 2)

    async def test_byok_contracts(self):
        for p, target, key, region, path, auth, params, body, response, text in [
            ('deepl', 'zh', KEY + ':fx', '', '/api-free.deepl.com/v2/translate', {'Authorization': 'DeepL-Auth-Key ' + KEY + ':fx'}, {},
             {'text': [SOURCE], 'source_lang': 'JA', 'target_lang': 'ZH-HANS'}, {'translations': [{'text': '春天'}]}, '春天'),
            ('deepl', 'en', KEY, '', '/api.deepl.com/v2/translate', {'Authorization': 'DeepL-Auth-Key ' + KEY}, {},
             {'text': [SOURCE], 'source_lang': 'JA', 'target_lang': 'EN-US'}, {'translations': [{'text': 'spring'}]}, 'spring'),
            ('google_cloud', 'zh', KEY, '', '/translation.googleapis.com/language/translate/v2', {'x-goog-api-key': KEY}, {},
             {'q': [SOURCE], 'target': 'zh-CN', 'source': 'ja', 'format': 'text'}, {'data': {'translations': [{'translatedText': '春&amp;夏'}]}}, '春&夏'),
            ('azure', 'zh', KEY, 'eastus', '/api.cognitive.microsofttranslator.com/translate',
             {'Ocp-Apim-Subscription-Key': KEY, 'Ocp-Apim-Subscription-Region': 'eastus'}, {'api-version': '3.0', 'from': 'ja', 'to': 'zh-Hans'},
             [{'Text': SOURCE}], [{'translations': [{'text': '春天'}]}], '春天'),
            ('azure', 'en', KEY, '', '/api.cognitive.microsofttranslator.com/translate', {'Ocp-Apim-Subscription-Key': KEY},
             {'api-version': '3.0', 'from': 'ja', 'to': 'en'}, [{'Text': SOURCE}], [{'translations': [{'text': 'spring'}]}], 'spring')]:
            self.reply = response
            result = await self.translate(p, key=key, region=region, target=target)
            self.assertEqual(result, (text, {'target': target, 'status': 'translated'}))
            method, actual_path, actual_params, headers, actual_body = self.requests[-1]
            self.assertEqual((method, actual_path, actual_params, actual_body), ('POST', path, params, body))
            for header, value in auth.items():
                self.assertEqual(headers[header], value)
            if not region:
                self.assertNotIn('Ocp-Apim-Subscription-Region', headers)
            self.assertNotIn(KEY, repr(actual_params) + actual_path + repr(actual_body) + repr(result))

    async def test_provider_cooldown_no_retry_or_fallback(self):
        self.status, self.headers = 429, {'Retry-After': '3600'}
        for source in (SOURCE, SOURCE + 'よ'):
            self.assertEqual((await self.translate('google_v1', title=source))[1]['reason'], 'rate_limited')
        self.assertGreater(providers._COOLDOWNS['google_v1'] - providers.time.monotonic(), 3590)
        self.assertEqual(len(self.requests), 1)
        self.status, self.reply = 200, {'quotaFinished': True, 'responseStatus': 429, 'responseData': {'translatedText': 'quota exceeded'}}
        for _ in range(2):
            self.assertEqual(await self.translate('mymemory'), (SOURCE, {'target': 'zh', 'status': 'failed', 'reason': 'rate_limited'}))
        self.assertEqual(len(self.requests), 2)

    async def test_cache_is_bounded_and_only_caches_success(self):
        self.enterContext(patch.object(scraper, '_TITLE_CACHE_SIZE', 2))
        self.reply = {}
        self.assertEqual((await self.translate('google_v1'))[1]['reason'], 'invalid_response')
        self.reply = [[['春天']]]
        for target in ('zh', 'zh', 'en'):
            await self.translate('google_v1', target=target)
        self.reply = {'responseStatus': '200', 'responseData': {'translatedText': 'spring'}}
        await self.translate('mymemory', target='en')
        self.assertEqual(len(self.requests), 4)
        self.assertEqual(list(scraper._TITLE_CACHE), [('google_v1', 'ja', 'en', SOURCE), ('mymemory', 'ja', 'en', SOURCE)])

    async def test_error_body_redirect_and_success_echo_are_private(self):
        self.headers = {'Location': '/must-not-follow'}
        self.reply = {'data': {'translations': [{'translatedText': KEY}]}}
        with self.assertLogs(level='DEBUG') as logs:
            for self.status, reason in [(307, 'http_307'), (403, 'http_403'), (200, 'invalid_response')]:
                title, state = await self.translate('google_cloud', key=KEY)
                self.assertEqual((title, state), (SOURCE, {'target': 'zh', 'status': 'failed', 'reason': reason}))
        self.assertNotIn(KEY, repr(logs.output))
        self.assertEqual(len(self.requests), 3)
        self.assertTrue(all(r[1].endswith('/language/translate/v2') for r in self.requests))
        self.assertFalse(scraper._TITLE_CACHE)

    async def test_no_network_for_disabled_skipped_or_missing_credentials(self):
        for p in providers.PROVIDERS:
            for target in ('', 'ja'):
                self.assertEqual((await self.translate(p, target=target))[0], SOURCE)
        for p in providers.KEY_FIELDS:
            self.assertEqual((await self.translate(p))[1]['reason'], 'not_configured')
        self.assertEqual((await self.translate('unknown'))[1]['reason'], 'invalid_provider')
        self.assertFalse(self.requests)

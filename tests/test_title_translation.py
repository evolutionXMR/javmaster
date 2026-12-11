"""Synthetic fixtures; the only HTTP peer is an ephemeral loopback server."""
import asyncio
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from xml.etree import ElementTree as ET

from aiohttp import web
from aiohttp.test_utils import TestServer

import app_core as core
import jav_scraper as scraper
import title_providers


SOURCE = "春の空 & 海"


class TitleTranslationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.settings = self.root / 'settings.json'
        self.enterContext(patch.dict(scraper._TITLE_CACHE, clear=True))
        self.enterContext(patch.object(core, 'SETTINGS_FILE', str(self.settings)))
        self.requests = []
        self.request_headers = []
        self.reply = {'translatedText': 'Sky & sea'}
        self.status = 200
        self.delay = 0

        async def respond(request):
            self.requests.append((request.path, await request.json()))
            self.request_headers.append(request.headers.copy())
            await asyncio.sleep(self.delay)
            if self.status == 307:
                raise web.HTTPTemporaryRedirect(location='/other')
            if isinstance(self.reply, bytes):
                return web.Response(body=self.reply, content_type='application/json')
            return web.json_response(self.reply, status=self.status)

        app = web.Application()
        app.router.add_post('/prefix/translate', respond)
        app.router.add_post('/other', respond)
        self.server = TestServer(app, host='127.0.0.1')
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.enterContext(patch.dict(os.environ, JAVMASTER_TRANSLATE_URL=str(self.server.make_url('/prefix/translate'))))

    async def test_setting_round_trip_and_strict_allowlist(self):
        self.settings.write_text(json.dumps({'language': 'en', 'existing_key': 42, 'web_password_hash': 'fixture'}))
        settings = await core.get_settings()
        self.assertEqual(settings['title_translation_target'], '')
        self.assertIs(settings['title_translation_configured'], True)
        for target in ('zh', 'en', 'ja', ''):
            await core.save_settings({'title_translation_target': target})
            await core.save_settings({'preview_images': False})
            self.assertEqual((await core.get_settings())['title_translation_target'], target)
            raw = json.loads(self.settings.read_text())
            self.assertEqual((raw['existing_key'], raw['web_password_hash'], raw['language']), (42, 'fixture', 'en'))
            self.assertNotIn('title_translation_configured', raw)
        before = self.settings.read_bytes()
        for bad in ('auto', 'ZH', ' en', None, 1, False, [], {}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                await core.save_settings({'title_translation_target': bad, 'language': 'ja'})
            self.assertEqual(self.settings.read_bytes(), before)
        self.settings.write_text('{"title_translation_target": []}')
        self.assertEqual((await core.get_settings())['title_translation_target'], '')

    async def test_skip_without_http(self):
        for meta, target, expected in (
            ({'title': SOURCE}, '', 'disabled'), ({'title': SOURCE}, 'ja', 'keep_original'),
            ({'title': 'An English title', 'title_language': 'ja'}, 'zh', 'source_not_confirmed_ja'),
            ({'title': '這是中文標題'}, 'en', 'source_not_confirmed_ja'),
            ({'title': 'A day at sea はる', 'actors': ['はる']}, 'en', 'source_not_confirmed_ja'),
            ({'title': 'はる的故事', 'title_language': 'zh'}, 'en', 'source_not_confirmed_ja'),
        ):
            title, outcome = await scraper._translate_title(meta, target, 'local')
            self.assertEqual((title, outcome['reason']), (meta['title'], expected))
        self.assertFalse(self.requests)

    async def test_en_zh_full_url_and_payload(self):
        for target, meta, answer in (('en', {'title': SOURCE}, 'Spring sky'),
                                     ('zh', {'title': '春空', 'title_language': 'ja'}, '春天的天空')):
            self.reply = {'translatedText': answer}
            title, state = await scraper._translate_title(meta, target, 'local')
            self.assertEqual(self.requests[-1], ('/prefix/translate', {'q': meta['title'], 'source': 'ja', 'target': target, 'format': 'text'}))
            self.assertEqual((title, state), (answer, {'status': 'translated', 'target': target}))
        self.assertEqual(len(self.requests), 2)

    async def test_synthetic_parsers_keep_title_and_language_together(self):
        fanza = scraper.parse_fanza_detail('<h1>春空</h1>', 'IPX-123', 'https://fanza.test/cid=ipx123/')
        self.assertEqual((fanza['title'], fanza['title_language']), ('春空', 'ja'))
        page = ('<div id="video_title"><h3><a href="/ja/fixture">IPX-123 春空</a></h3></div>'
                '<div id="video_genres"><span class="genre"><a>春</a></span></div>')
        cn_page = page.replace('春空', '中文标题').replace('>春<', '>中文分類<')
        with patch.object(scraper, '_fetch_text', AsyncMock(side_effect=[(page, 200), (cn_page, 200)])):
            result = await scraper._fetch_javlibrary_metadata(None, 'IPX-123')
        self.assertIn('/cn/', result['url'])
        self.assertEqual((result['title'], result['title_language'], result['genres']), ('春空', 'ja', ['中文分類']))
        self.assertTrue(scraper._likely_japanese_title(result))

    async def test_reference_code_inside_source_title_is_protected(self):
        source = 'IPX-123 の続き'
        self.reply = {'translatedText': 'Sequel to IPX-124'}
        text, outcome = await scraper._translate_title({'title': source}, 'en', 'local')
        self.assertEqual((text, outcome['reason']), (source, 'identifier_changed'))

    async def assert_failure(self, reason):
        title, state = await scraper._translate_title({'title': SOURCE}, 'zh', 'local')
        self.assertEqual((title, state), (SOURCE, {'target': 'zh', 'status': 'failed', 'reason': reason}))

    async def test_missing_unreachable_and_timeout(self):
        await core.save_settings({'title_translation_provider': 'local'})
        with patch.dict(os.environ, JAVMASTER_TRANSLATE_URL=''):
            self.assertIs((await core.get_settings())['title_translation_configured'], False)
            await self.assert_failure('not_configured')
        self.delay = 0.15
        with patch.object(scraper, '_TRANSLATION_TIMEOUT', 0.04):
            await self.assert_failure('timeout')
        await self.server.close()
        await self.assert_failure('service_unavailable')

    async def test_error_and_redirect_no_follow_no_retry(self):
        for status in (503, 307):
            self.status = status
            await self.assert_failure(f'http_{status}')
        self.assertEqual([p for p, _ in self.requests], ['/prefix/translate'] * 2)

    async def test_invalid_and_unchanged_responses(self):
        for reply in (b'{malformed', None, [], {}, {'translatedText': ['not text']}, {'translatedText': ' '},
                      {'translatedText': 'invalid\x00'}, {'translatedText': 'a' * 70000}):
            self.reply = reply
            await self.assert_failure('invalid_response')
        self.reply = {'translatedText': SOURCE}
        title, state = await scraper._translate_title({'title': SOURCE}, 'en', 'local')
        self.assertEqual((title, state['status'], state['reason']), (SOURCE, 'skipped', 'unchanged'))

    async def scrape_task_fixture(self, multipart, target='en', expected_title=SOURCE, expected_requests=1, provider='local'):
        out = self.root / 'output'
        old = out / 'Actor' / 'IPX-123' / 'IPX-123.nfo'
        old.parent.mkdir(parents=True)
        old.write_bytes(b'<movie><num>IPX-123</num><title>Existing edition</title></movie>')
        os.utime(old, ns=(1_000_000_000, 1_000_000_000))
        old_snapshot = old.read_bytes(), old.stat().st_mtime_ns
        stem = 'IPX-123-LTX-C' if multipart else 'IPX-123-LTX'
        srcs = [self.root / name for name in ([stem + '-cd1.mkv', stem + '-cd2.mkv'] if multipart else [stem + '.mkv'])]
        for src in srcs:
            src.write_bytes(b'synthetic video')
        sub = srcs[0].with_suffix('.srt')
        sub.write_bytes(b'synthetic subtitle')
        members = [str(p) for p in [*srcs, sub]]
        layout = {'members': members, 'root': str(self.root)}
        selection = {'mode': 'multi_part' if multipart else 'single', 'base': stem,
                     'videos': [{'path': str(p)} for p in srcs], 'total_bytes': 100, 'selected_bytes': 100}
        meta = {'title': SOURCE, 'code': 'IPX-123', 'actors': ['Actor'], 'genres': ['Genre']}
        await core.save_settings({'title_translation_provider': provider, 'title_translation_target': target, 'scrape_output_path': str(out)})
        with (patch.object(core, '_safe_download_path', return_value=str(out)),
              patch.object(core, '_task_detail_for_scrape', AsyncMock(return_value=('qbittorrent', {'tags': 'JavMaster'}))),
              patch.object(core, '_task_layout_for_scrape', AsyncMock(return_value=layout)),
              patch.object(core, 'select_main_videos', return_value=selection),
              patch.object(core, '_cleanup_task_members', return_value={}),
              patch.object(scraper, 'canonical_actor_names', return_value=['Actor']),
              patch.object(scraper, 'fetch_metadata', AsyncMock(return_value=meta)) as lookup):
            result = (await core.scrape_completed_task('synthetic-task'))['scraper']
        lookup.assert_awaited_once_with('IPX-123')
        folder = out / 'Actor' / 'IPX-123'
        self.assertEqual([Path(p) for p in result['video_paths']], [folder / p.name for p in srcs])
        self.assertEqual((folder / sub.name).read_bytes(), b'synthetic subtitle')
        self.assertEqual(result['has_chinese_subtitle'], multipart)

        for name in ([stem + '.nfo', stem + '-cd1.nfo'] if multipart else [stem + '.nfo']):
            root = ET.parse(folder / name)
            self.assertEqual(root.findtext('title'), stem + ' ' + expected_title)
            self.assertEqual(root.findtext('originaltitle'), SOURCE)
            for tag in ('num', 'id'):
                self.assertEqual(root.findtext(tag), 'IPX-123')
            self.assertEqual(root.findtext('sorttitle'), stem)
            for tag in ('genre', 'tag'):
                self.assertEqual([e.text for e in root.findall(tag)], ['Genre', '中文字幕'] if multipart else ['Genre'])
        self.assertEqual(len(self.requests), expected_requests)
        self.assertEqual((old.read_bytes(), old.stat().st_mtime_ns), old_snapshot)
        return result

    async def test_saved_setting_through_multipart_nfos_and_sidecar(self):
        result = await self.scrape_task_fixture(multipart=True, expected_title='Sky & sea')
        self.assertEqual(result['title_translation']['status'], 'translated')

    async def test_saved_byok_provider_to_nfo_without_exposing_key(self):
        self.enterContext(patch.object(title_providers, '_AZURE', str(self.server.make_url('/prefix/translate'))))
        await core.save_settings({'azure_translate_key': 'fixture-only-key', 'azure_translate_region': 'eastus',
                                  'deepl_api_key': 'fixture-unused-key'})
        self.reply = [{'translations': [{'text': 'Spring sky'}]}]
        result = await self.scrape_task_fixture(False, provider='azure', expected_title='Spring sky')
        self.assertEqual(self.requests, [('/prefix/translate', [{'Text': SOURCE}])])
        self.assertEqual(self.request_headers[0]['Ocp-Apim-Subscription-Key'], 'fixture-only-key')
        self.assertEqual(self.request_headers[0]['Ocp-Apim-Subscription-Region'], 'eastus')
        self.assertNotIn('fixture-unused-key', str(self.request_headers))
        self.assertNotIn('fixture-only-key', repr(result))
        self.assertNotIn('fixture-unused-key', repr(result))

    async def test_disabled_nfo(self):
        result = await self.scrape_task_fixture(False, target='', expected_requests=0)
        self.assertEqual(result['title_translation']['status'], 'disabled')

    async def test_timeout_nfo(self):
        self.delay = 0.15
        with patch.object(scraper, '_TRANSLATION_TIMEOUT', 0.04):
            result = await self.scrape_task_fixture(False)
        self.assertEqual(result['title_translation']['reason'], 'timeout')

    async def test_unreachable_nfo(self):
        await self.server.close()
        result = await self.scrape_task_fixture(False, expected_requests=0)
        self.assertEqual(result['title_translation']['reason'], 'service_unavailable')

    async def test_malformed_nfo_fallback(self):
        self.reply = b'{malformed'
        result = await self.scrape_task_fixture(False)
        self.assertEqual(result['title_translation']['reason'], 'invalid_response')

    async def test_saved_setting_through_failed_single_scrape_keeps_source_title(self):
        self.status = 503
        # Deliberately echo private text in the fixture's error body. Neither
        # client logs nor the returned error should echo titles / remote bodies.
        self.reply = {'error': 'sensitive fixture detail: ' + SOURCE}
        output = io.StringIO()
        with (self.assertLogs(level='DEBUG') as logs, contextlib.redirect_stdout(output),
              contextlib.redirect_stderr(output)):
            result = await self.scrape_task_fixture(multipart=False)
        trace = '\n'.join(logs.output) + output.getvalue() + repr(result['title_translation'])
        self.assertNotIn(SOURCE, trace)
        self.assertNotIn('sensitive fixture detail', trace)
        self.assertTrue(result['ok'])  # scrape succeeded, translation did not
        self.assertEqual(result['title_translation'], {'target': 'en', 'status': 'failed', 'reason': 'http_503'})

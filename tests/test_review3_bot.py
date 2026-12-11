"""Regression tests for review 3 (bot / schedulers / watchlist names / push whitelist)."""
import asyncio
import base64
import inspect
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import app_core
import bot
import jav_scraper
import schedulers

HASH = "0123456789abcdef0123456789abcdef01234567"
REPO = Path(__file__).resolve().parent.parent


class _DummyCM:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


# --------------------------------------------------------------------------
# Task 1: schedulers independent of Discord
# --------------------------------------------------------------------------
class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    def _settings(self, **extra):
        base = {"discord_enabled": False, "code_search_enabled": True, "code_search_schedule_mode": "interval",
                "code_search_interval_hours": 6, "download_completion_notify_enabled": True}
        base.update(extra)
        return AsyncMock(return_value=base)

    async def test_code_search_runs_with_discord_disabled(self):
        get_channel = MagicMock()
        with patch.object(app_core, "get_settings", self._settings()), \
                patch.object(app_core, "get_resource_state", AsyncMock(return_value={"scheduler": {}})), \
                patch.object(app_core, "scheduler_mark_run", AsyncMock()) as mark, \
                patch.object(bot, "perform_nyaa_check", AsyncMock(return_value=(1, ["✅ `ABC-123`: 已推送"]))) as check, \
                patch.object(bot.bot, "get_channel", get_channel):
            await schedulers.run_loop("t", schedulers.code_search_tick, max_iterations=1)
        check.assert_awaited_once()
        mark.assert_awaited_once_with("code_search")
        get_channel.assert_not_called()  # Discord disabled: report only logged

    async def test_code_search_not_due_does_nothing(self):
        with patch.object(app_core, "get_settings", self._settings(code_search_enabled=False)), \
                patch.object(app_core, "get_resource_state", AsyncMock(return_value={"scheduler": {}})), \
                patch.object(app_core, "scheduler_mark_run", AsyncMock()) as mark, \
                patch.object(bot, "perform_nyaa_check", AsyncMock()) as check:
            self.assertIsNone(await schedulers.code_search_tick())
        check.assert_not_awaited()
        mark.assert_not_awaited()

    async def test_download_completion_runs_with_discord_disabled_and_state_advances(self):
        result = {"client": "qbittorrent", "new": [{"name": "ABC-123", "id": "h1"}]}
        with patch.object(app_core, "get_settings", self._settings()), \
                patch.object(app_core, "check_download_completion_notifications", AsyncMock(return_value=result)) as chk, \
                patch.object(schedulers, "notify", AsyncMock(return_value=False)) as notify:
            await schedulers.run_loop("t", schedulers.download_completion_tick, max_iterations=1)
        chk.assert_awaited_once()
        self.assertIn("ABC-123", notify.await_args.args[0])
        self.assertIn("下载完成", notify.await_args.args[0])

    async def test_download_completion_respects_setting(self):
        with patch.object(app_core, "get_settings", self._settings(download_completion_notify_enabled=False)), \
                patch.object(app_core, "check_download_completion_notifications", AsyncMock()) as chk:
            await schedulers.download_completion_tick()
        chk.assert_not_awaited()

    async def test_notify_skips_when_bot_not_ready(self):
        get_channel = MagicMock()
        with patch.object(app_core, "get_settings", self._settings(discord_enabled=True)), \
                patch.object(bot.bot, "is_ready", return_value=False), \
                patch.object(bot.bot, "get_channel", get_channel):
            self.assertFalse(await schedulers.notify("hello"))
        get_channel.assert_not_called()

    async def test_notify_skips_when_discord_disabled(self):
        get_channel = MagicMock()
        with patch.object(app_core, "get_settings", self._settings(discord_enabled=False)), \
                patch.object(bot.bot, "is_ready", return_value=True), \
                patch.object(bot.bot, "get_channel", get_channel):
            self.assertFalse(await schedulers.notify("hello"))
        get_channel.assert_not_called()

    async def test_notify_sends_when_ready(self):
        channel = MagicMock()
        channel.send = AsyncMock()
        with patch.object(app_core, "get_settings", self._settings(discord_enabled=True)), \
                patch.object(bot.bot, "is_ready", return_value=True), \
                patch.object(bot.bot, "is_closed", return_value=False), \
                patch.object(bot.bot, "get_channel", MagicMock(return_value=channel)):
            self.assertTrue(await schedulers.notify("hello"))
        channel.send.assert_awaited_once_with("hello")

    async def test_exception_in_one_iteration_does_not_kill_loop(self):
        calls = []

        async def tick():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("boom")

        sleep = AsyncMock()
        await schedulers.run_loop("t", tick, interval=60, max_iterations=3, sleep=sleep)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleep.await_count, 2)

    async def test_setup_hook_no_longer_starts_loops(self):
        with patch.object(bot.bot.tree, "sync", AsyncMock()) as sync:
            await bot.bot.setup_hook()
        sync.assert_awaited_once()
        self.assertFalse(hasattr(bot, "code_search_scheduler"))
        self.assertFalse(hasattr(bot, "download_completion_scheduler"))
        self.assertNotIn("tasks.loop", (REPO / "bot.py").read_text(encoding="utf-8"))
        # Slash commands are still registered.
        self.assertIsNotNone(bot.bot.tree.get_command("check"))
        self.assertIsNotNone(bot.bot.tree.get_command("watch"))

    async def test_importing_bot_does_not_connect(self):
        self.assertFalse(bot.bot.is_ready())
        self.assertIsNone(bot.bot.user)

    def test_schedulers_import_without_discord(self):
        out = subprocess.run([sys.executable, "-c", "import sys, schedulers; print('discord' in sys.modules)"],
                             cwd=str(REPO), capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip().splitlines()[-1], "False")

    async def test_main_starts_schedulers_independently(self):
        import main
        self.assertIn("start_schedulers()", inspect.getsource(main.main))
        with patch.object(main.schedulers, "run_schedulers", AsyncMock()) as run:
            await main.start_schedulers()
        run.assert_awaited_once()


# --------------------------------------------------------------------------
# Task 2: actress search fetch path
# --------------------------------------------------------------------------
JAVBUS_LIST = ('<a class="movie-box" href="https://www.javbus.com/ABC-123"><img src="/pics/x.jpg" title="Some title">'
               '<date>ABC-123</date><date>2026-11-01</date></a>')
JAVBUS_DETAIL_COSTARS = ('<a href="https://www.javbus.com/star/aaa">共演者A</a>'
                         '<a href="https://www.javbus.com/star/bbb">共演者B</a>')


class FetchActressWorksTests(unittest.IsolatedAsyncioTestCase):
    async def test_uses_scraper_fetch_and_reports_per_source_reasons(self):
        calls = []

        async def fake_fetch(session, url, headers=None):
            calls.append((url, headers))
            if "javdb" in url:
                return "<html><title>Just a moment...</title>cf-chl</html>", 403
            return '<html><a href="/doc/driver-verify?referer=x">verify</a></html>', 200

        with patch.object(bot, "source_order_for_actress", return_value=["javdb", "javbus", "javlibrary"]), \
                patch.object(bot, "_scraper_session", return_value=_DummyCM()), \
                patch.object(bot, "fetch_text", AsyncMock(side_effect=AssertionError("plain aiohttp used"))), \
                patch.object(jav_scraper, "_fetch_text", fake_fetch):
            res = await bot.fetch_actress_works("テスト")
        canonical, works, _, warning = res
        self.assertIsNone(canonical)
        self.assertEqual(works, [])
        self.assertIn("javdb: HTTP 403", warning)
        self.assertIn("Cloudflare", warning)
        self.assertIn("javbus: 被拦截", warning)
        self.assertIn("javlibrary:", warning)
        self.assertTrue(calls)
        for _url, headers in calls:
            self.assertIn("age=verified", headers.get("Cookie", ""))
        self.assertIn("javdb", res.source_errors)

    async def test_exception_reason_is_reported(self):
        async def boom(session, url, headers=None):
            raise RuntimeError("connection reset")

        with patch.object(bot, "source_order_for_actress", return_value=["javbus"]), \
                patch.object(bot, "_scraper_session", return_value=_DummyCM()), \
                patch.object(jav_scraper, "_fetch_text", boom):
            _, _, _, warning = await bot.fetch_actress_works("テスト")
        self.assertIn("javbus: RuntimeError: connection reset", warning)

    async def test_no_costar_canonical(self):
        async def fake_fetch(session, url, headers=None):
            if "/search/" in url:
                return JAVBUS_LIST, 200
            return JAVBUS_DETAIL_COSTARS, 200

        with patch.object(bot, "source_order_for_actress", return_value=["javbus"]), \
                patch.object(bot, "_scraper_session", return_value=_DummyCM()), \
                patch.object(jav_scraper, "_fetch_text", fake_fetch):
            canonical, works, matched, warning = await bot.fetch_actress_works("星宮一花")
        self.assertIsNone(warning)
        self.assertEqual(canonical, "星宮一花")
        self.assertEqual(matched, "星宮一花")
        self.assertEqual(works[0]["code"], "ABC-123")

    async def test_matching_actor_on_detail_page_is_canonical(self):
        detail = '<a href="https://www.javbus.com/star/aaa">共演者A</a><a href="https://www.javbus.com/star/c">星宮一花</a>'

        async def fake_fetch(session, url, headers=None):
            return (JAVBUS_LIST, 200) if "/search/" in url else (detail, 200)

        with patch.object(bot, "source_order_for_actress", return_value=["javbus"]), \
                patch.object(bot, "_scraper_session", return_value=_DummyCM()), \
                patch.object(jav_scraper, "_fetch_text", fake_fetch):
            canonical, _, _, _ = await bot.fetch_actress_works("星宫一花")
        self.assertEqual(canonical, "星宮一花")

    async def test_javlibrary_star_name_wins_and_is_exposed(self):
        avw = [{"code": "ABC-123", "date": "2026-11-01", "title": "t", "source": "avwikidb"}]
        jl = [{"code": "ABC-123", "date": "2026-11-01", "title": "t", "url": "u", "image": "", "source": "javlibrary"}]
        with patch.object(bot, "source_order_for_actress", return_value=["avwikidb", "javlibrary"]), \
                patch.object(bot, "_scraper_session", return_value=_DummyCM()), \
                patch.object(bot, "fetch_avwikidb_works", AsyncMock(return_value=("森沢かな", avw))), \
                patch.object(jav_scraper, "fetch_javlibrary_actress_works", AsyncMock(return_value=("飯岡かなこ", jl))):
            res = await bot.fetch_actress_works("森沢かな")
        canonical, works, matched, warning = res
        self.assertIsNone(warning)
        self.assertEqual(canonical, "飯岡かなこ")
        self.assertEqual(res.javlibrary_star, "飯岡かなこ")
        self.assertEqual(matched, "森沢かな")


# --------------------------------------------------------------------------
# Task 3: watchlist names follow JavLibrary
# --------------------------------------------------------------------------
class TmpFiles:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        d = Path(self.tmp.name)
        self.actress = str(d / "actress.json")
        self.state = str(d / "state.json")
        self.patches = [patch.object(app_core, "ACTRESS_WATCHLIST_FILE", self.actress),
                        patch.object(app_core, "RESOURCE_STATE_FILE", self.state)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def write(self, path, data):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)

    def read(self, path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)


class WatchlistNameTests(TmpFiles, unittest.IsolatedAsyncioTestCase):
    async def test_watch_add_uses_star_name_with_aliases(self):
        works = [{"code": "ABC-123", "date": "2026-11-01", "title": "t"}]
        result = bot.ActressWorksResult("飯岡かなこ", works, "森沢かな", None, javlibrary_star="飯岡かなこ")
        inter = MagicMock()
        inter.response.defer = AsyncMock()
        inter.followup.send = AsyncMock()
        with patch.object(bot, "fetch_actress_works", AsyncMock(return_value=result)):
            await bot.watch_actress.callback(inter, "森沢かな")
        items = self.read(self.actress)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["name"], "飯岡かなこ")
        self.assertIn("森沢かな", items[0]["aliases"])
        self.assertIn("飯岡かなこ", items[0]["aliases"])
        self.assertIn("已添加", inter.followup.send.await_args.args[0])

    def test_web_mutation_uses_canonical_star_name(self):
        items = []
        added, item, _ = bot.actress_watch_mutation("飯岡かなこ", "森沢 かな", "森沢かな", [], last_works=[])(items)
        self.assertTrue(added)
        self.assertEqual(item["name"], "飯岡かなこ")
        self.assertEqual(set(item["aliases"]), {"飯岡かなこ", "森沢 かな", "森沢かな"})

    async def _refresh(self, star):
        works = [{"code": "NEW-002", "date": "2026-12-01", "title": "new"},
                 {"code": "OLD-001", "date": "2026-10-01", "title": "old"}]
        result = bot.ActressWorksResult(star, works, "森沢かな", None, javlibrary_star=star)
        with patch.object(bot, "fetch_actress_works", AsyncMock(return_value=result)):
            return await app_core.refresh_actress_works(delay_seconds=0)

    async def test_refresh_renames_keeps_aliases_and_updates_actress_updates(self):
        self.write(self.actress, [{"name": "森沢かな", "aliases": ["森沢かな"], "latest_seen": "OLD-001", "last_works": []},
                                  {"name": "他人", "aliases": ["他人"], "latest_seen": None}])
        self.write(self.state, {"actress_updates": [{"name": "森沢かな", "latest": "OLD-001"}, {"name": "他人", "latest": "X-1"}]})
        res = await self._refresh("飯岡かなこ")
        items = self.read(self.actress)
        renamed = items[0]
        self.assertEqual(renamed["name"], "飯岡かなこ")
        self.assertIn("森沢かな", renamed["aliases"])
        self.assertIn("飯岡かなこ", renamed["aliases"])
        self.assertEqual(renamed["latest_seen"], "NEW-002")
        self.assertTrue(renamed.get("has_new_work"))
        self.assertEqual(items[1]["name"], "他人")
        updates = self.read(self.state)["actress_updates"]
        names = [u["name"] for u in updates]
        self.assertNotIn("森沢かな", names)
        self.assertEqual(updates[0]["name"], "飯岡かなこ")   # new update uses the new name
        self.assertEqual(updates[0]["latest"], "NEW-002")
        self.assertEqual(updates[1], {"name": "飯岡かなこ", "latest": "OLD-001"})  # old entry renamed
        self.assertEqual(updates[2]["name"], "他人")
        self.assertEqual(res["updates"][0]["name"], "飯岡かなこ")

    async def test_refresh_does_not_rename_onto_existing_item(self):
        self.write(self.actress, [{"name": "森沢かな", "aliases": ["森沢かな"], "latest_seen": "OLD-001"},
                                  {"name": "飯岡かなこ", "aliases": ["飯岡かなこ"], "latest_seen": None}])
        self.write(self.state, {"actress_updates": [{"name": "森沢かな", "latest": "OLD-001"}]})
        await self._refresh("飯岡かなこ")
        items = self.read(self.actress)
        self.assertEqual([i["name"] for i in items], ["森沢かな", "飯岡かなこ"])
        self.assertEqual(items[0]["latest_seen"], "NEW-002")  # refresh data still merged
        names = [u["name"] for u in self.read(self.state)["actress_updates"]]
        self.assertIn("森沢かな", names)
        self.assertNotIn("飯岡かなこ", names[1:])

    async def test_refresh_without_star_keeps_name(self):
        self.write(self.actress, [{"name": "森沢かな", "aliases": ["森沢かな"], "latest_seen": "OLD-001"}])
        works = [{"code": "OLD-001", "date": "2026-10-01", "title": "old"}]
        with patch.object(bot, "fetch_actress_works", AsyncMock(return_value=("别名", works, "森沢かな", None))):
            await app_core.refresh_actress_works(delay_seconds=0)
        self.assertEqual(self.read(self.actress)[0]["name"], "森沢かな")


# --------------------------------------------------------------------------
# Task 4: push link whitelist
# --------------------------------------------------------------------------
class PushWhitelistTests(unittest.IsolatedAsyncioTestCase):
    def test_accepts(self):
        b32 = base64.b32encode(bytes.fromhex(HASH)).decode()
        for link in (f"magnet:?xt=urn:btih:{HASH}",
                     f"magnet:?xt=urn:btih:{HASH.upper()}&dn=ABC-123&tr=udp%3A%2F%2Ftracker",
                     f"magnet:?dn=x&xt=urn:btih:{b32}",
                     "https://sukebei.nyaa.si/download/4123456.torrent"):
            self.assertEqual(app_core.validate_push_link(link), link)
        app_core.validate_push_link("https://sukebei.nyaa.si/download/1.torrent", infohash=HASH)
        app_core.validate_push_link("https://sukebei.nyaa.si/download/1.torrent", infohash=b32.lower())
        app_core.validate_push_link("https://sukebei.nyaa.si/download/1.torrent", infohash=None)
        app_core.validate_push_link("https://sukebei.nyaa.si/download/1.torrent", infohash="")

    def test_rejects(self):
        bad = [
            "http://sukebei.nyaa.si/download/1.torrent",
            "https://evil.example/download/1.torrent",
            "https://sukebei.nyaa.si.evil.example/download/1.torrent",
            "https://sukebei.nyaa.si/download/1.torrent?x=1",
            "https://sukebei.nyaa.si/download/abc.torrent",
            "https://sukebei.nyaa.si/view/1",
            "magnet:?dn=no-hash",
            f"magnet:?xt=urn:btih:{HASH[:-1]}",
            "magnet:?xt=urn:btih:" + "1" * 32,   # '1' is not base32
            "magnet:?xt=urn:sha1:" + HASH,
            "javascript:alert(1)",
            "file:///etc/passwd",
            "https://sukebei.nyaa.si/download/1\n.torrent",
            f"magnet:?xt=urn:btih:{HASH}\r\nX: y",
            "",
            None,
        ]
        # Surrounding whitespace is stripped, never pushed.
        self.assertEqual(app_core.validate_push_link(" https://sukebei.nyaa.si/download/1.torrent\n"),
                         "https://sukebei.nyaa.si/download/1.torrent")
        for link in bad:
            with self.subTest(link=link):
                with self.assertRaises(ValueError):
                    app_core.validate_push_link(link)
        for ih in ("xyz", HASH + "0", "g" * 40):
            with self.subTest(infohash=ih):
                with self.assertRaises(app_core.InvalidPushLink):
                    app_core.validate_push_link("https://sukebei.nyaa.si/download/1.torrent", infohash=ih)

    async def test_push_rejects_before_contacting_downloader(self):
        with patch.object(app_core, "selected_download_client", AsyncMock(return_value="qbittorrent")) as sel, \
                patch.object(app_core, "qbittorrent_api", AsyncMock()) as qb:
            with self.assertRaises(app_core.InvalidPushLink):
                await app_core.push_resource_to_downloader("https://evil.example/1.torrent", "ABC-123")
        sel.assert_not_awaited()
        qb.assert_not_awaited()

    def _rss(self, link, infohash=HASH):
        return ('<?xml version="1.0"?><rss xmlns:nyaa="https://sukebei.nyaa.si/xmlns/nyaa"><channel><item>'
                f'<title>ABC-123 [FHD]</title><link>{link}</link><nyaa:size>5.0 GiB</nyaa:size>'
                f'<nyaa:seeders>10</nyaa:seeders><nyaa:infoHash>{infohash}</nyaa:infoHash></item></channel></rss>')

    def _fake_session(self, rss):
        class Resp(_DummyCM):
            status = 200

            async def text(self):
                return rss

        class Session(_DummyCM):
            def __init__(self, *a, **k):
                pass

            def get(self, url, timeout=None):
                return Resp()
        return Session

    async def _nyaa(self, link, infohash=HASH):
        qb = AsyncMock(return_value={"ok": True, "text": "Ok."})
        with patch.object(bot, "_nyaa_check_lock", asyncio.Lock()), \
                patch.object(bot.aiohttp, "ClientSession", self._fake_session(self._rss(link, infohash))), \
                patch.object(app_core, "get_code_watchlist", AsyncMock(return_value=["ABC-123"])), \
                patch.object(app_core, "selected_download_client", AsyncMock(return_value="qbittorrent")), \
                patch.object(app_core, "qbittorrent_connection_settings", AsyncMock(return_value={})), \
                patch.object(app_core, "qbittorrent_api", qb), \
                patch.object(app_core, "record_javmaster_task", AsyncMock()), \
                patch.object(app_core, "wait_for_download_task", AsyncMock(return_value=None)), \
                patch.object(app_core, "update_json", AsyncMock()):
            pushed, logs = await bot.perform_nyaa_check()
        return pushed, logs, qb

    async def test_nyaa_check_pushes_still_pass(self):
        pushed, logs, qb = await self._nyaa("https://sukebei.nyaa.si/download/4123456.torrent")
        self.assertEqual(pushed, 1, logs)
        self.assertIn("已推送", logs[0])
        self.assertEqual(qb.await_args.kwargs["data"]["urls"], "https://sukebei.nyaa.si/download/4123456.torrent")

    async def test_nyaa_check_bad_infohash_does_not_block_push(self):
        pushed, logs, _ = await self._nyaa("https://sukebei.nyaa.si/download/7.torrent", infohash="nothex")
        self.assertEqual(pushed, 1, logs)

    async def test_nyaa_check_reports_rejected_link(self):
        pushed, logs, qb = await self._nyaa("https://evil.example/download/1.torrent")
        self.assertEqual(pushed, 0)
        self.assertIn("推送失败", logs[0])
        qb.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()

"""Regression tests for the second review round (web.py / bot.py).

All app_core network/file side effects are mocked. app_core functions that
the parallel app_core change introduces are patched with create=True.
"""
import asyncio
import json
import shutil
import subprocess
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import app_core
import bot
import web
from fastapi import HTTPException

SESSION = "review2-web-test-session"


async def asgi(path, method="POST", body=None, authenticated=True, headers=(), raw_body=None, query=b""):
    """Drive web.app with a raw ASGI scope (fastapi.testclient is unavailable)."""
    messages = []
    if authenticated:
        web.SESSIONS.add(SESSION)
    if raw_body is not None:
        raw = raw_body
    else:
        raw = json.dumps(body).encode() if body is not None else b""
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": query, "root_path": "",
             "headers": [(b"content-type", b"application/json"), (b"host", b"testserver"),
                         (b"cookie", f"{web.SESSION_COOKIE}={SESSION if authenticated else 'invalid'}".encode()), *headers],
             "server": ("testserver", 80), "client": ("10.0.0.9", 1234)}

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    async def send(message):
        messages.append(message)

    try:
        await web.app(scope, receive, send)
    finally:
        if authenticated:
            web.SESSIONS.discard(SESSION)
    start = next(m for m in messages if m["type"] == "http.response.start")
    payload = b"".join(m.get("body", b"") for m in messages)
    try:
        data = json.loads(payload) if payload else None
    except ValueError:
        data = payload
    return start["status"], data


class TranslationSettingsRoutes(unittest.IsolatedAsyncioTestCase):
    async def test_keys_are_write_only_on_settings_and_health(self):
        keys = ('deepl_api_key', 'google_translate_api_key', 'azure_translate_key')
        payload = {key: 'test-only-' + key for key in keys}
        payload.update(title_translation_provider='azure', title_translation_target='zh', azure_translate_region='eastus')
        for method, path, service, result in [
            ('POST', '/api/settings', 'save_settings', payload), ('GET', '/api/settings', 'get_settings', payload),
            ('GET', '/api/health', 'health_summary', {'settings': payload})
        ]:
            with self.subTest(method=method, path=path), patch.object(app_core, service, AsyncMock(return_value=result)) as mock:
                status, data = await asgi(path, method=method, body=payload if method == 'POST' else None)
                self.assertEqual(status, 200)
                if method == 'POST':
                    mock.assert_awaited_once_with(payload)
                public = data['data']['settings'] if path.endswith('health') else data['data']
                self.assertEqual(public['azure_translate_region'], 'eastus')
                for key in keys:
                    self.assertIs(public[key + '_set'], True)
                    self.assertNotIn(key, public)
                    self.assertNotIn(payload[key], json.dumps(data))

    async def test_save_warnings_and_errors_do_not_echo_keys(self):
        marker = 'synthetic-fixture-marker'
        payload = {'deepl_api_key': marker}
        for result, error, expected in [({'warnings': ['unexpected ' + marker]}, None, 200),
                                        (None, ValueError(marker), 400), (None, OSError(marker), 500)]:
            with patch.object(app_core, 'save_settings', AsyncMock(return_value=result, side_effect=error)):
                status, data = await asgi('/api/settings', body=payload)
                self.assertEqual(status, expected)
                self.assertNotIn(marker, json.dumps(data))

    async def test_invalid_settings_never_echo_input(self):
        marker = 'invalid-fixture-not-a-credential'
        for path in ('/api/settings', '/api/jellyfin/test', '/api/tasks/fixture/scrape'):
            for body in ({'deepl_api_key': [marker]}, {'title_translation_provider': marker}, [marker]):
                with self.subTest(path=path, body_type=type(body)):
                    status, data = await asgi(path, body=body)
                    self.assertEqual(status, 422)
                    self.assertNotIn(marker, json.dumps(data))
        status, data = await asgi('/api/settings', raw_body=b'{"deepl_api_key":"broken-fixture"')
        self.assertEqual(status, 422)
        self.assertNotIn('broken-fixture', json.dumps(data))


class CleanupRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_preview_lists_candidates(self):
        paths = ["/downloads/A/a.txt", "/downloads/B/b.url"]
        with patch.object(app_core, "find_cleanup_candidates", AsyncMock(return_value=paths)), \
                patch.object(app_core, "clean_junk_files", AsyncMock(), create=True) as clean:
            status, data = await asgi("/api/clean/preview", method="GET")
            self.assertEqual(status, 200)
            self.assertEqual(data["data"], {"paths": paths, "count": 2})
            clean.assert_not_called()
            status, _ = await asgi("/api/clean/preview", method="GET", authenticated=False)
            self.assertEqual(status, 401)

    async def test_clean_requires_strict_confirm_and_paths(self):
        cases = [
            (None, 400),
            ({}, 400),
            ({"confirm": False, "paths": ["/x"]}, 400),
            ({"paths": ["/x"]}, 400),
            ({"confirm": True}, 400),
            ({"confirm": "true", "paths": ["/x"]}, 422),
            ({"confirm": 1, "paths": ["/x"]}, 422),
            ({"confirm": True, "paths": "/x"}, 422),
            ({"confirm": True, "paths": [1]}, 422),
            ({"confirm": True, "paths": ["/x"], "all": True}, 422),
        ]
        for body, expected in cases:
            with self.subTest(body=body), patch.object(app_core, "clean_junk_files", AsyncMock(), create=True) as clean:
                status, _ = await asgi("/api/clean", body=body)
                self.assertEqual(status, expected)
                clean.assert_not_called()

    async def test_clean_passes_exact_paths(self):
        result = {"deleted_count": 1, "deleted": ["a.txt"]}
        with patch.object(app_core, "clean_junk_files", AsyncMock(return_value=result), create=True) as clean:
            status, data = await asgi("/api/clean", body={"confirm": True, "paths": ["/downloads/A/a.txt"]})
            self.assertEqual(status, 200)
            self.assertEqual(data["data"], result)
            clean.assert_awaited_once_with(["/downloads/A/a.txt"])
            status, _ = await asgi("/api/clean", body={"confirm": True, "paths": ["/x"]}, authenticated=False)
            self.assertEqual(status, 401)
            self.assertEqual(clean.await_count, 1)

    async def test_discord_clean_confirm_passes_previewed_list(self):
        files = ["/downloads/A/a.txt"]
        view = bot.CleanConfirmView(files)
        inter = MagicMock()
        inter.response.edit_message = AsyncMock()
        inter.edit_original_response = AsyncMock()
        with patch.object(app_core, "clean_junk_files", AsyncMock(return_value={"deleted_count": 1, "deleted": ["a.txt"]}), create=True) as clean:
            await view.confirm.callback(inter)
        clean.assert_awaited_once_with(files)
        self.assertIn("1", inter.edit_original_response.await_args.kwargs["content"])


class TaskRouteTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_requires_strict_confirmation(self):
        for body, expected in [(None, 400), ({}, 400), ({"confirm_delete": False}, 400),
                               ({"confirm_delete": "yes"}, 422), ({"confirm_delete": 1}, 422),
                               ({"confirm_delete": True, "x": 1}, 422)]:
            with self.subTest(body=body), patch.object(app_core, "delete_task", AsyncMock()) as delete:
                status, _ = await asgi("/api/tasks/abc/delete", body=body)
                self.assertEqual(status, expected)
                delete.assert_not_called()
        with patch.object(app_core, "delete_task", AsyncMock(return_value={"ok": True})) as delete:
            status, data = await asgi("/api/tasks/abc/delete", body={"confirm_delete": True})
        self.assertEqual(status, 200)
        delete.assert_awaited_once_with("abc", True)

    async def test_value_errors_become_400(self):
        cases = [("delete", "delete_task", {"confirm_delete": True}), ("pause", "pause_task", None),
                 ("resume", "resume_task", None), ("scrape", "scrape_completed_task", None)]
        for action, name, body in cases:
            with self.subTest(action=action), patch.object(app_core, name, AsyncMock(side_effect=ValueError("无效的任务 ID"))):
                status, data = await asgi(f"/api/tasks/bad%20id/{action}", body=body)
                self.assertEqual(status, 400)
                self.assertEqual(data["detail"], "无效的任务 ID")

    async def test_pause_resume_success(self):
        for action, name in [("pause", "pause_task"), ("resume", "resume_task")]:
            with self.subTest(action=action), patch.object(app_core, name, AsyncMock(return_value={"ok": True})) as call:
                status, data = await asgi(f"/api/tasks/t1/{action}")
                self.assertEqual(status, 200)
                call.assert_awaited_once_with("t1")


class LoginThrottleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        web._login_failures.clear()
        web._password_failures.clear()

    def tearDown(self):
        web._login_failures.clear()
        web._password_failures.clear()

    def test_semaphore_limits_to_two(self):
        self.assertIsInstance(web._login_semaphore, asyncio.Semaphore)
        self.assertEqual(web._login_semaphore._value, 2)

    async def test_parallel_requests_cannot_bypass_limit(self):
        gate = asyncio.Event()
        active = {"now": 0, "max": 0, "calls": 0}

        async def verify(username, password):
            active["calls"] += 1
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
            await gate.wait()
            active["now"] -= 1
            return False

        headers = [(b"x-real-ip", b"203.0.113.7")]
        with patch.object(web, "_login_semaphore", asyncio.Semaphore(2)), \
                patch.object(app_core, "verify_web_login", side_effect=verify), \
                patch.object(web.asyncio, "sleep", AsyncMock()):
            tasks = [asyncio.create_task(asgi("/api/auth/login", body={"username": "a", "password": "b"}, authenticated=False, headers=headers)) for _ in range(12)]
            for _ in range(50):
                await asyncio.wait(tasks, timeout=0.01)
                if sum(t.done() for t in tasks) >= 7:
                    break
            gate.set()
            codes = sorted(status for status, _ in await asyncio.gather(*tasks))
        self.assertEqual(codes.count(401), 5)
        self.assertEqual(codes.count(429), 7)
        self.assertEqual(active["calls"], 5)
        self.assertLessEqual(active["max"], 2)

    async def test_success_releases_reservation_and_uses_x_real_ip(self):
        headers = [(b"x-real-ip", b"198.51.100.1"), (b"x-forwarded-for", b"1.1.1.1")]
        with patch.object(app_core, "verify_web_login", AsyncMock(return_value=False)), patch.object(web.asyncio, "sleep", AsyncMock()):
            for _ in range(4):
                status, _ = await asgi("/api/auth/login", body={"username": "a", "password": "b"}, authenticated=False, headers=headers)
                self.assertEqual(status, 401)
        self.assertEqual(len(web._login_failures["198.51.100.1"]), 4)
        self.assertNotIn("1.1.1.1", web._login_failures)
        with patch.object(app_core, "verify_web_login", AsyncMock(return_value=True)), \
                patch.object(app_core, "get_web_auth_settings", AsyncMock(return_value={"uses_default_password": False})):
            status, _ = await asgi("/api/auth/login", body={"username": "a", "password": "good"}, authenticated=False, headers=headers)
        self.assertEqual(status, 200)
        self.assertNotIn("198.51.100.1", web._login_failures)
        for sid in [s for s in list(web.SESSIONS) if s != SESSION]:
            web.SESSIONS.discard(sid)

    async def test_failure_map_is_pruned(self):
        old = time.time() - web.LOGIN_WINDOW_SECONDS - 10
        for i in range(web.LOGIN_FAILURES_MAX_KEYS + 50):
            web._login_failures[f"stale-{i}"] = [old]
        web._login_failures["recent"] = [time.time()]
        with patch.object(app_core, "verify_web_login", AsyncMock(return_value=False)), patch.object(web.asyncio, "sleep", AsyncMock()):
            await asgi("/api/auth/login", body={"username": "a", "password": "b"}, authenticated=False, headers=[(b"x-real-ip", b"192.0.2.5")])
        self.assertLess(len(web._login_failures), 10)
        self.assertIn("recent", web._login_failures)
        self.assertIn("192.0.2.5", web._login_failures)

    async def test_password_change_is_throttled_per_session(self):
        wrong = AsyncMock(return_value={"ok": False, "error": "当前密码不正确"})
        with patch.object(app_core, "change_web_password", wrong):
            codes = [(await asgi("/api/auth/password", body={"current_password": "x", "new_password": "longpassword"}))[0] for _ in range(6)]
        self.assertEqual(codes, [400] * 5 + [429])
        self.assertEqual(wrong.await_count, 5)

    async def test_password_change_other_errors_do_not_count(self):
        short = AsyncMock(return_value={"ok": False, "error": "新密码至少需要 8 位"})
        with patch.object(app_core, "change_web_password", short):
            codes = [(await asgi("/api/auth/password", body={"current_password": "x", "new_password": "s"}))[0] for _ in range(7)]
        self.assertEqual(codes, [400] * 7)
        self.assertNotIn(SESSION, web._password_failures)


class ActressAddTests(unittest.IsolatedAsyncioTestCase):
    def fake_mutate(self, items, order):
        async def mutate(fn):
            order.append("mutate")
            return fn(items)
        return mutate

    async def test_web_add_new_and_alias_inside_mutate(self):
        order = []
        items = [{"name": "星宮一花", "latest_seen": "SONE-1"}]  # no aliases key
        works = [{"code": "SONE-9", "title": "t", "date": "2026-01-01"}]

        async def fetch(name, limit=5, known_codes=None):
            order.append("fetch")
            return ("星宮一花", works, None, None)

        with patch.object(bot, "fetch_actress_works", side_effect=fetch), \
                patch.object(app_core, "mutate_actress_watchlist", side_effect=self.fake_mutate(items, order), create=True), \
                patch.object(app_core, "save_actress_watchlist", AsyncMock()) as save, \
                patch.object(app_core, "get_actress_watchlist", AsyncMock(side_effect=AssertionError("snapshot read"))):
            status, data = await asgi("/api/watchlist/actresses", body={"name": "  星宫一花 "})
            self.assertEqual(status, 200, data)
            self.assertFalse(data["data"]["added"])
            self.assertEqual(order, ["fetch", "mutate"])
            self.assertIn(bot.normalize_actress_query("星宫一花"), items[0]["aliases"])
            self.assertEqual(items[0]["latest_seen"], "SONE-1")

            order.clear()

            async def fetch_new(name, limit=5, known_codes=None):
                order.append("fetch")
                return ("河北彩花", works, None, None)  # matched_query None must be filtered

            with patch.object(bot, "fetch_actress_works", side_effect=fetch_new):
                status, data = await asgi("/api/watchlist/actresses", body={"name": "河北彩花"})
            self.assertEqual(status, 200, data)
            self.assertTrue(data["data"]["added"])
            new = items[-1]
            self.assertEqual(new["name"], "河北彩花")
            self.assertNotIn(None, new["aliases"])
            self.assertEqual(new["aliases"], sorted(set(new["aliases"])))
            self.assertEqual(new["latest_seen"], "SONE-9")
            self.assertEqual(new["last_works"], works)
            save.assert_not_called()

    async def test_web_add_rejects_bad_names_before_fetch(self):
        for name in ["", "   ", "x" * 101]:
            with self.subTest(name=name[:5]), patch.object(bot, "fetch_actress_works", AsyncMock()) as fetch, \
                    patch.object(app_core, "mutate_actress_watchlist", AsyncMock(), create=True) as mutate:
                status, _ = await asgi("/api/watchlist/actresses", body={"name": name})
                self.assertEqual(status, 400)
                fetch.assert_not_called()
                mutate.assert_not_called()

    async def test_web_add_warning_does_not_mutate(self):
        with patch.object(bot, "fetch_actress_works", AsyncMock(return_value=(None, [], None, "找不到"))), \
                patch.object(app_core, "mutate_actress_watchlist", AsyncMock(), create=True) as mutate:
            status, data = await asgi("/api/watchlist/actresses", body={"name": "nobody"})
        self.assertEqual(status, 400)
        self.assertEqual(data["detail"], "找不到")
        mutate.assert_not_called()

    async def test_bot_watch_uses_mutate_and_has_no_writer(self):
        self.assertFalse(hasattr(bot, "save_actress_watchlist"))
        self.assertFalse(hasattr(bot, "save_json"))
        src = Path(bot.__file__).read_text(encoding="utf-8")
        self.assertNotIn("save_json(", src)
        order = []
        items = [{"name": "星宮一花", "aliases": None, "latest_seen": None}]
        inter = MagicMock()
        inter.response.defer = AsyncMock()
        inter.followup.send = AsyncMock()

        async def fetch(name, limit=5, known_codes=None):
            order.append("fetch")
            return ("星宮一花", [{"code": "SONE-2", "title": "t"}], "星宮一花", None)

        with patch.object(bot, "fetch_actress_works", side_effect=fetch), \
                patch.object(app_core, "mutate_actress_watchlist", side_effect=self.fake_mutate(items, order), create=True):
            await bot.watch_actress.callback(inter, "星宫一花")
            self.assertEqual(order, ["fetch", "mutate"])
            self.assertIn("已在女优", inter.followup.send.await_args.args[0])
            self.assertIn(bot.normalize_actress_query("星宫一花"), items[0]["aliases"])
            self.assertEqual(items[0]["latest_seen"], "SONE-2")

            async def fetch_new(name, limit=5, known_codes=None):
                return ("新人", [], None, None)

            with patch.object(bot, "fetch_actress_works", side_effect=fetch_new):
                await bot.watch_actress.callback(inter, "新人")
        self.assertEqual(items[-1], {"name": "新人", "aliases": sorted({"新人", bot.normalize_actress_query("新人")}), "latest_seen": None})
        self.assertIn("已添加", inter.followup.send.await_args.args[0])


class NyaaCheckLockTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_check_is_skipped_while_running(self):
        gate = asyncio.Event()

        async def watchlist():
            await gate.wait()
            return []

        with patch.object(bot, "_nyaa_check_lock", asyncio.Lock()), \
                patch.object(app_core, "get_code_watchlist", AsyncMock(side_effect=watchlist)) as get:
            first = asyncio.create_task(bot.perform_nyaa_check())
            await asyncio.sleep(0)
            pushed, logs = await bot.perform_nyaa_check()
            self.assertEqual(pushed, 0)
            self.assertEqual(logs, [bot.NYAA_CHECK_BUSY_MESSAGE])
            self.assertIn("已跳过", logs[0])
            gate.set()
            self.assertEqual(await first, (0, ["列表为空。"]))
            self.assertEqual(get.await_count, 1)
            # Lock released afterwards: the next check runs normally.
            self.assertEqual(await bot.perform_nyaa_check(), (0, ["列表为空。"]))

    async def test_lock_is_module_level_asyncio_lock(self):
        self.assertIsInstance(bot._nyaa_check_lock, asyncio.Lock)

    async def test_web_check_returns_skip_shape(self):
        with patch.object(bot, "perform_nyaa_check", AsyncMock(return_value=(0, [bot.NYAA_CHECK_BUSY_MESSAGE]))):
            status, data = await asgi("/api/check")
        self.assertEqual(status, 200)
        self.assertEqual(data["data"], {"pushed": 0, "logs": [bot.NYAA_CHECK_BUSY_MESSAGE]})


class ActressRefreshSchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        web.actress_refresh_task = None

    async def test_failed_refresh_still_marks_scheduler(self):
        with patch.object(app_core, "refresh_actress_works", AsyncMock(side_effect=RuntimeError("boom"))), \
                patch.object(app_core, "scheduler_mark_run", AsyncMock()) as mark:
            self.assertTrue(web.start_actress_refresh(mark_scheduler=True))
            task = web.actress_refresh_task
            self.assertIsNone(await task)  # does not re-raise
        mark.assert_awaited_once_with("actress_search")
        self.assertIsNone(web.actress_refresh_task)

    async def test_manual_refresh_does_not_mark_and_guard_blocks_duplicates(self):
        gate = asyncio.Event()

        async def refresh():
            await gate.wait()
            return {"ok": True}

        with patch.object(app_core, "refresh_actress_works", AsyncMock(side_effect=refresh)), \
                patch.object(app_core, "scheduler_mark_run", AsyncMock()) as mark:
            self.assertTrue(web.start_actress_refresh(mark_scheduler=False))
            task = web.actress_refresh_task
            self.assertFalse(web.start_actress_refresh(mark_scheduler=True))
            gate.set()
            self.assertEqual(await task, {"ok": True})
        mark.assert_not_called()


class ImageProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_malformed_port_is_400(self):
        for url in ["https://pics.dmm.co.jp:99999/digital/x.jpg", "https://pics.dmm.co.jp:abc/digital/x.jpg"]:
            with self.subTest(url=url):
                with self.assertRaises(HTTPException) as cm:
                    await web._proxy_image(url)
                self.assertEqual(cm.exception.status_code, 400)
        status, _ = await asgi("/api/image-proxy", method="GET", query=b"url=https%3A%2F%2Fpics.dmm.co.jp%3A99999%2Fdigital%2Fx.jpg")
        self.assertEqual(status, 400)

    def fake_session(self, responses, seen):
        class FakeContent:
            def __init__(self, data):
                self.data = data

            async def iter_chunked(self, n):
                yield self.data

        class FakeResp:
            def __init__(self, status, headers, data=b""):
                self.status, self.headers, self.content = status, headers, FakeContent(data)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class FakeSession:
            def get(self, url, headers=None, **kwargs):
                seen.append((url, headers.get("Referer")))
                return FakeResp(*responses.pop(0))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        return lambda *a, **k: FakeSession()

    async def test_redirect_hop_uses_its_own_referer_and_private_cache(self):
        data = b"\xff\xd8img\xff\xd9"
        seen = []
        responses = [(302, {"Location": "https://c1.jdbstatic.com/covers/ab/x.jpg"}),
                     (200, {"Content-Type": "image/jpeg", "Content-Length": str(len(data))}, data)]
        with patch.object(web.aiohttp, "ClientSession", self.fake_session(responses, seen)):
            resp = await web._proxy_image("https://www.javbus.com/pics/cover/x.jpg")
        self.assertEqual(seen, [("https://www.javbus.com/pics/cover/x.jpg", "https://www.javbus.com/"),
                                ("https://c1.jdbstatic.com/covers/ab/x.jpg", "https://javdb.com/")])
        self.assertEqual(resp.body, data)
        self.assertEqual(resp.headers["cache-control"], "private, max-age=604800")

    async def test_redirect_to_malformed_port_is_rejected(self):
        seen = []
        responses = [(302, {"Location": "https://imgsrc.dmm.com:99999/pics/x.jpg"})]
        with patch.object(web.aiohttp, "ClientSession", self.fake_session(responses, seen)):
            with self.assertRaises(HTTPException) as cm:
                await web._proxy_image("https://pics.dmm.co.jp/digital/video/x/xpl.jpg")
        self.assertEqual(cm.exception.status_code, 502)


class TaskDeleteViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_rows_without_id_are_skipped(self):
        view = bot.TaskDeleteView([{"name": "no id"}, {"id": None, "name": "none"}, {"id": "a", "name": "A"},
                                   {"id": "a", "name": "dup"}, {"id": "b", "name": "B"}])
        self.assertEqual([c.custom_id for c in view.children], ["del_a", "del_b"])

    def inter(self):
        inter = MagicMock()
        inter.response.edit_message = AsyncMock()
        inter.edit_original_response = AsyncMock()
        inter.followup.send = AsyncMock()
        return inter

    async def test_label_changes_only_after_success(self):
        view = bot.TaskDeleteView([{"id": "a", "name": "A"}])
        btn = view.children[0]
        inter = self.inter()
        with patch.object(app_core, "delete_task", AsyncMock(side_effect=ValueError("无效的任务 ID"))):
            await btn.callback(inter)
        self.assertNotEqual(btn.label, "已删除")
        self.assertFalse(btn.disabled)
        self.assertIn("无效的任务 ID", inter.followup.send.await_args.args[0])

        inter = self.inter()
        with patch.object(app_core, "delete_task", AsyncMock(return_value={"error": "HTTP 500"})):
            await btn.callback(inter)
        self.assertNotEqual(btn.label, "已删除")
        self.assertIn("HTTP 500", inter.followup.send.await_args.args[0])

        inter = self.inter()
        with patch.object(app_core, "delete_task", AsyncMock(return_value={"ok": True})) as delete:
            await btn.callback(inter)
        delete.assert_awaited_once_with("a", True)
        self.assertEqual(btn.label, "已删除")
        self.assertTrue(btn.disabled)
        self.assertIn("✅", inter.followup.send.await_args.args[0])


class SettingsWarningsTests(unittest.IsolatedAsyncioTestCase):
    async def test_warnings_are_passed_through(self):
        result = {"saved": True, "warnings": ["Gopeed 地址无效"]}
        with patch.object(app_core, "save_settings", AsyncMock(return_value=result)):
            status, data = await asgi("/api/settings", body={"language": "zh"})
        self.assertEqual(status, 200)
        self.assertEqual(data["data"]["warnings"], ["Gopeed 地址无效"])


class EmbeddedScriptTests(unittest.TestCase):
    def scripts(self):
        import re
        return [s for html in (web.INDEX_HTML, web.LOGIN_HTML) for s in re.findall(r"<script>(.*?)</script>", html, re.S)]

    def test_source_level_hardening(self):
        index = web.INDEX_HTML
        self.assertIn("setInterval(pollDownloads,3000)", index)
        self.assertNotIn("},500)", index)
        self.assertNotIn("/api/tasks/${id}", index)
        self.assertNotIn("/api/resources/${selectedCode}", index)
        self.assertNotIn("selectCode('${c.code}')", index)
        self.assertIn("confirm_delete:true", index)
        self.assertIn("/api/clean/preview", index)

    def test_scripts_parse_and_ui_behaviour(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            for i, script in enumerate(self.scripts()):
                path = Path(tmp) / f"s{i}.js"
                path.write_text(script, encoding="utf-8")
                r = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
        ui = Path(__file__).with_name("test_review2_ui.js")
        r = subprocess.run([node, str(ui)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()

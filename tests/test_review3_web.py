"""Regression tests for the third review round (web.py): security headers,
session idle timeout / absolute cap, read-only actress-works GET + POST refresh,
and the sponsor page markup. All app_core / scraper side effects are mocked.
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote
from unittest.mock import AsyncMock, patch

import app_core
import bot
import web

SESSION = "review3-web-test-session"


async def asgi(path, method="POST", body=None, authenticated=True, query=b""):
    """Drive web.app with a raw ASGI scope (fastapi.testclient is unavailable)."""
    messages = []
    if authenticated:
        web.SESSIONS.add(SESSION)
    raw = json.dumps(body).encode() if body is not None else b""
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "http", "path": unquote(path), "raw_path": path.encode(), "query_string": query, "root_path": "",
             "headers": [(b"content-type", b"application/json"), (b"host", b"testserver"),
                         (b"cookie", f"{web.SESSION_COOKIE}={SESSION if authenticated else 'invalid'}".encode())],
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
    headers = {k.decode().lower(): v.decode() for k, v in start["headers"]}
    payload = b"".join(m.get("body", b"") for m in messages)
    try:
        data = json.loads(payload) if payload else None
    except ValueError:
        data = payload
    return start["status"], data, headers


class SecurityHeaderTests(unittest.IsolatedAsyncioTestCase):
    CSP = "frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'"

    async def test_csp_and_existing_headers_on_pages_and_api(self):
        with patch.object(app_core, "health_summary", AsyncMock(return_value={})):
            for path, method, auth, expected in [("/", "GET", False, 200), ("/", "GET", True, 200),
                                                 ("/api/health", "GET", True, 200), ("/api/health", "GET", False, 401)]:
                with self.subTest(path=path, auth=auth):
                    status, _, headers = await asgi(path, method=method, authenticated=auth)
                    self.assertEqual(status, expected)
                    self.assertEqual(headers.get("content-security-policy"), self.CSP)
                    self.assertEqual(headers.get("x-frame-options"), "DENY")
                    self.assertEqual(headers.get("x-content-type-options"), "nosniff")
                    self.assertEqual(headers.get("referrer-policy"), "same-origin")

    def test_csp_does_not_restrict_inline_scripts(self):
        # The UI uses inline <script> and onclick handlers.
        self.assertNotIn("script-src", web.CONTENT_SECURITY_POLICY)
        self.assertNotIn("default-src", web.CONTENT_SECURITY_POLICY)


class FakeClock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def req(sid):
    return SimpleNamespace(cookies={web.SESSION_COOKIE: sid} if sid else {})


class SessionTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.saved = dict(web.SESSIONS)
        web.SESSIONS.clear()
        web._last_session_prune = 0.0
        self.clock = FakeClock()
        self.patcher = patch.object(web.time, "time", self.clock)
        self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        web.SESSIONS.clear()
        web.SESSIONS.update(self.saved)
        web._last_session_prune = 0.0

    def test_constants(self):
        self.assertEqual(web.SESSION_TTL_SECONDS, 14 * 24 * 3600)
        self.assertEqual(web.SESSION_IDLE_SECONDS, 12 * 3600)
        self.assertEqual(web.SESSION_TOUCH_INTERVAL_SECONDS, 60)

    def test_idle_timeout_expires_and_removes(self):
        web.SESSIONS.add("a")
        start = self.clock.now
        self.clock.now = start + web.SESSION_IDLE_SECONDS - 1
        self.assertTrue(web.valid_session(req("a")))
        self.clock.now = start + 2 * web.SESSION_IDLE_SECONDS - 2  # 12 h - 1 s after the last request
        self.assertTrue(web.valid_session(req("a")))
        self.clock.now += web.SESSION_IDLE_SECONDS  # 12 h idle
        self.assertFalse(web.valid_session(req("a")))
        self.assertNotIn("a", web.SESSIONS)
        self.assertFalse(web.valid_session(req("a")))
        self.assertFalse(web.valid_session(req(None)))

    def test_last_seen_refreshed_at_most_once_a_minute(self):
        web.SESSIONS.add("a")
        start = self.clock.now
        self.clock.now = start + 30
        self.assertTrue(web.valid_session(req("a")))
        self.assertEqual(web.SESSIONS["a"]["last_seen"], start)
        self.clock.now = start + 61
        self.assertTrue(web.valid_session(req("a")))
        self.assertEqual(web.SESSIONS["a"]["last_seen"], start + 61)
        self.clock.now = start + 100
        self.assertTrue(web.valid_session(req("a")))
        self.assertEqual(web.SESSIONS["a"]["last_seen"], start + 61)

    def test_absolute_cap_even_when_active(self):
        web.SESSIONS.add("a")
        start = self.clock.now
        expires = web.SESSIONS["a"]["expires"]
        self.assertEqual(expires, start + web.SESSION_TTL_SECONDS)
        t = start
        while t + 3600 < expires:
            t += 3600
            self.clock.now = t
            self.assertTrue(web.valid_session(req("a")), t - start)
        self.assertEqual(web.SESSIONS["a"]["expires"], expires)  # sliding never extends the cap
        self.clock.now = expires
        self.assertFalse(web.valid_session(req("a")))
        self.assertNotIn("a", web.SESSIONS)

    def test_expired_sessions_are_pruned(self):
        web.SESSIONS.add("idle")
        web.SESSIONS.add("busy")
        web.SESSIONS["old"] = {"expires": self.clock.now - 1, "last_seen": self.clock.now - 10}
        web.SESSIONS["legacy"] = self.clock.now + 999  # pre-upgrade float value: treated as invalid
        self.clock.now += web.SESSION_IDLE_SECONDS - 10
        self.assertTrue(web.valid_session(req("busy")))
        self.assertNotIn("old", web.SESSIONS)
        self.assertNotIn("legacy", web.SESSIONS)
        self.clock.now += 20
        response = web.Response()
        sid = web._new_session(SimpleNamespace(headers={}, url=SimpleNamespace(scheme="http")), response)
        self.assertEqual(set(web.SESSIONS), {"busy", sid})
        self.assertEqual(web.SESSIONS[sid], {"expires": self.clock.now + web.SESSION_TTL_SECONDS, "last_seen": self.clock.now})
        self.assertIn(f"Max-Age={web.SESSION_TTL_SECONDS}", response.headers["set-cookie"])

    def test_logout_and_discard_still_work(self):
        web.SESSIONS.add("a")
        web.SESSIONS.discard("a")
        self.assertFalse(web.valid_session(req("a")))


class ActressWorksRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cached = [{"code": f"SONE-{i}", "title": "t", "date": "2026-01-0%d" % (i % 9 + 1)} for i in range(5)]
        self.items = [{"name": "星宮一花", "aliases": ["星宫一花"], "last_works": list(self.cached)}]
        self.live = [{"code": f"LIVE-{i}", "title": "t", "date": "2026-02-01"} for i in range(30)]
        self.fetch = AsyncMock(return_value=("星宮一花", self.live, "星宮一花", None))
        self.merge = AsyncMock()
        self.patches = [
            patch.object(bot, "fetch_actress_works", self.fetch),
            patch.object(app_core, "_merge_actress_item", self.merge),
            patch.object(app_core, "get_actress_watchlist", AsyncMock(side_effect=lambda: [dict(i) for i in self.items])),
            patch.object(app_core, "get_settings", AsyncMock(return_value={"preview_images": True})),
            patch.object(app_core, "get_code_watchlist", AsyncMock(return_value=["SONE-1"])),
            patch.object(app_core, "jellyfin_codes_presence", AsyncMock(return_value={})),
            patch.object(app_core, "download_codes_presence", AsyncMock(return_value={})),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def assert_shape(self, data):
        self.assertEqual(set(data["data"]), {"canonical", "matched_query", "preview_images", "cache_hit", "works"})
        for work in data["data"]["works"]:
            for key in ("in_watchlist", "in_jellyfin", "jellyfin_item_name", "downloading", "download_done",
                        "download_status", "download_task_name"):
                self.assertIn(key, work)

    async def test_get_rejects_refresh_without_side_effects(self):
        path = "/api/actresses/%E6%98%9F%E5%AE%AE%E4%B8%80%E8%8A%B1/works"
        for query in [b"refresh=true", b"refresh=1", b"count=5&refresh=yes"]:
            with self.subTest(query=query):
                status, data, _ = await asgi(path, method="GET", query=query)
                self.assertEqual(status, 400)
                self.assertIn("POST", data["detail"])
        self.fetch.assert_not_called()
        self.merge.assert_not_called()

    async def test_get_serves_cache(self):
        for query in [b"count=5", b"count=5&refresh=false"]:
            status, data, _ = await asgi("/api/actresses/%E6%98%9F%E5%AE%AB%E4%B8%80%E8%8A%B1/works", method="GET", query=query)
            self.assertEqual(status, 200, data)
            self.assert_shape(data)
            self.assertTrue(data["data"]["cache_hit"])
            self.assertEqual(data["data"]["canonical"], "星宮一花")
            self.assertEqual([w["code"] for w in data["data"]["works"]], [w["code"] for w in self.cached])
        self.fetch.assert_not_called()
        self.merge.assert_not_called()

    async def test_get_small_cache_fetches_live_but_does_not_write(self):
        status, data, _ = await asgi("/api/actresses/%E6%98%9F%E5%AE%AE%E4%B8%80%E8%8A%B1/works", method="GET", query=b"count=15")
        self.assertEqual(status, 200, data)
        self.assert_shape(data)
        self.assertFalse(data["data"]["cache_hit"])
        self.assertEqual(len(data["data"]["works"]), 15)
        self.fetch.assert_awaited_once()
        self.merge.assert_not_called()

    async def test_post_refresh_fetches_and_persists(self):
        status, data, _ = await asgi("/api/actresses/%E6%98%9F%E5%AE%AB%E4%B8%80%E8%8A%B1/works/refresh",
                                     body={"count": 3, "since": "2026-01-01"})
        self.assertEqual(status, 200, data)
        self.assert_shape(data)
        self.assertFalse(data["data"]["cache_hit"])
        self.assertEqual([w["code"] for w in data["data"]["works"]], ["LIVE-0", "LIVE-1", "LIVE-2"])
        self.fetch.assert_awaited_once()
        self.assertEqual(self.fetch.await_args.kwargs["limit"], 50)
        self.merge.assert_awaited_once()
        saved = self.merge.await_args.args[0]
        self.assertEqual(saved["name"], "星宮一花")
        self.assertEqual(saved["last_works"], self.live[:50])
        self.assertIn("last_checked", saved)

    async def test_post_refresh_without_body_and_unknown_actress(self):
        status, data, _ = await asgi("/api/actresses/nobody/works/refresh")
        self.assertEqual(status, 200, data)
        self.assertEqual(len(data["data"]["works"]), 5)
        self.merge.assert_not_called()  # not on the watchlist: nothing to write

    async def test_post_refresh_auth_validation_and_warning(self):
        status, _, _ = await asgi("/api/actresses/x/works/refresh", body={}, authenticated=False)
        self.assertEqual(status, 401)
        for body in [{"count": "5"}, {"count": 5, "refresh": True}, {"since": 1}]:
            with self.subTest(body=body):
                status, _, _ = await asgi("/api/actresses/x/works/refresh", body=body)
                self.assertEqual(status, 422)
        self.fetch.assert_not_called()
        self.fetch.return_value = (None, [], None, "找不到")
        status, data, _ = await asgi("/api/actresses/%E6%98%9F%E5%AE%AE%E4%B8%80%E8%8A%B1/works/refresh", body={})
        self.assertEqual(status, 400)
        self.assertEqual(data["detail"], "找不到")
        self.merge.assert_not_called()

    async def test_get_route_is_get_only(self):
        status, _, _ = await asgi("/api/actresses/x/works", method="POST", body={})
        self.assertEqual(status, 405)


class SponsorPageTests(unittest.TestCase):
    def support(self):
        html = web.INDEX_HTML
        a = html.index('<section id="support"')
        return html[a:html.index("</section>", a)]

    def test_links_and_images(self):
        support = self.support()
        for href in ["https://t.me/FOW_T", "https://qr.alipay.com/tsx12924ku3uecvqg7nxp35",
                     "https://www.paypal.com/qrcodes/managed/f1384a5e-3552-4acd-9922-9b5a6a9d07f7"]:
            self.assertIn(f'href="{href}" target="_blank" rel="noopener noreferrer"', support)
        for src in ["/assets/tele.png", "/assets/sponsor/sponsor-wechat.png", "/assets/sponsor/sponsor-alipay.png",
                    "/assets/sponsor/sponsor-paypal.png"]:
            self.assertIn(f'src="{src}"', support)
        self.assertEqual(support.count('<article class="supportBox">'), 4)
        self.assertNotIn("二维码中的个人头像", web.INDEX_HTML)
        self.assertIn('<dialog id="supportLightbox"', web.INDEX_HTML)

    def test_embedded_scripts_parse_and_ui_test(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        import re
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            for i, script in enumerate(s for html in (web.INDEX_HTML, web.LOGIN_HTML) for s in re.findall(r"<script>(.*?)</script>", html, re.S)):
                path = Path(tmp) / f"s{i}.js"
                path.write_text(script, encoding="utf-8")
                r = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
        r = subprocess.run([node, str(Path(__file__).with_name("test_review3_ui.js"))], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()

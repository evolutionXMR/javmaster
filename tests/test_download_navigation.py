"""Exercise the real ASGI route without starting schedulers or external requests."""
import asyncio
from html.parser import HTMLParser
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

import web
import app_core


class DownloadNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, authenticated=True):
        messages = []
        session = "download-navigation-test-only"
        if authenticated:
            web.SESSIONS.add(session)
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http", "path": "/api/downloader/open", "raw_path": b"/api/downloader/open", "query_string": b"", "root_path": "", "headers": [(b"cookie", f"{web.SESSION_COOKIE}={session if authenticated else 'invalid'}".encode())], "server": ("test", 80), "client": ("test", 123)}
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        async def send(message):
            messages.append(message)
        try:
            await web.app(scope, receive, send)
        finally:
            web.SESSIONS.discard(session)
        start = next(m for m in messages if m["type"] == "http.response.start")
        return start["status"], dict(start["headers"]), b"".join(m.get("body", b"") for m in messages)

    async def test_route_reads_current_selection_on_each_click(self):
        self.assertTrue(any(getattr(r, "path", None) == "/api/downloader/open" for r in web.app.routes), "open-downloader route is missing")
        for client, url in [("qbittorrent", "https://nas.example/qbt/"), ("gopeed", "http://nas:9999/api/v1")]:
            with patch.object(app_core, "get_settings", AsyncMock(return_value={"download_client": client, f"{client}_url": url})):
                status, headers, body = await self.request()
                self.assertEqual(status, 307)
                self.assertEqual(headers[b"location"].decode(), "http://nas:9999/" if client == "gopeed" else url)
                self.assertIn(b"no-store", headers[b"cache-control"])

    async def test_auth_and_missing_aria2_webui(self):
        status, headers, _ = await self.request(authenticated=False)
        self.assertEqual(status, 401)
        self.assertNotIn(b"location", headers)
        with patch.object(app_core, "get_settings", AsyncMock(return_value={"download_client": "aria2", "aria2_url": "http://nas:6800/jsonrpc"})):
            status, headers, body = await self.request()
            self.assertEqual(status, 400)
            self.assertNotIn(b"location", headers)
            self.assertIn(b"Aria2", body)

    async def test_browser_link_follows_tabs_and_opens_new_tab(self):
        class Tags(HTMLParser):
            def __init__(self):
                super().__init__()
                self.ids = []
                self.attrs = {}
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if "id" in attrs:
                    self.ids.append(attrs["id"])
                    self.attrs[attrs["id"]] = attrs
        tags = Tags()
        tags.feed(web.INDEX_HTML)
        self.assertIn("openDownloaderBtn", tags.ids)
        self.assertEqual(tags.ids.index("openDownloaderBtn"), tags.ids.index("downloadsDoneTab") + 1)
        attrs = tags.attrs["openDownloaderBtn"]
        self.assertEqual(attrs["href"], "/api/downloader/open")
        self.assertEqual(attrs["target"], "_blank")
        self.assertIn("noopener", attrs["rel"])
        self.assertIn("noreferrer", attrs["rel"])

    async def test_webui_settings_round_trip_preserves_secrets(self):
        keys = [f"{client}_webui_url" for client in ("gopeed", "qbittorrent", "aria2")]
        self.assertTrue(set(keys).issubset(web.SettingsPayload.model_fields), "Web UI settings fields are missing")
        store = {"qbittorrent_password": "never-return-me", "jellyfin_api_key": "keep-me"}
        async def read(path, default=None):
            return dict(store)
        async def save(path, value):
            store.clear()
            store.update(value)
        async def update(path, default, mutate):
            data = dict(store)
            replacement = mutate(data)
            await save(path, data if replacement is None else replacement)
            return dict(store)
        with patch.object(app_core, "load_json", read), patch.object(app_core, "save_json", save), patch.object(app_core, "update_json", update):
            await app_core.save_settings({key: "https://ui.example/" for key in keys})
            settings = await app_core.get_settings()
            for key in keys:
                self.assertEqual(settings[key], "https://ui.example/")
            self.assertEqual(store["qbittorrent_password"], "never-return-me")
            self.assertNotIn("qbittorrent_password", settings)
            self.assertNotIn("jellyfin_api_key", settings)
            await app_core.save_settings({keys[0]: ""})
            self.assertEqual((await app_core.get_settings())[keys[0]], "")


if __name__ == "__main__":
    unittest.main()

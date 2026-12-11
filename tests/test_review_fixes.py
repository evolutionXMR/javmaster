"""Regression tests for the 2026-11 review fixes (app_core / web / bot)."""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app_core as core

HASH = "0123456789abcdef0123456789abcdef01234567"


class TmpFilesMixin:
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        d = Path(self.tmp.name)
        self.files = {
            "tasks": str(d / "javmaster_tasks.json"),
            "bot": str(d / "bot_tasks.json"),
            "watch": str(d / "watchlist.json"),
            "settings": str(d / "settings.json"),
            "state": str(d / "resource_state.json"),
            "actress": str(d / "actress.json"),
        }
        self.patches = [
            patch.object(core, "JAVMASTER_TASKS_FILE", self.files["tasks"]),
            patch.object(core, "BOT_TASKS_FILE", self.files["bot"]),
            patch.object(core, "WATCHLIST_FILE", self.files["watch"]),
            patch.object(core, "SETTINGS_FILE", self.files["settings"]),
            patch.object(core, "RESOURCE_STATE_FILE", self.files["state"]),
            patch.object(core, "ACTRESS_WATCHLIST_FILE", self.files["actress"]),
        ]
        for p in self.patches:
            p.start()
        core._registry_cache.update(key=None, data=None)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        core._registry_cache.update(key=None, data=None)
        self.tmp.cleanup()


class JavMasterTaskRegistryTests(TmpFilesMixin, unittest.IsolatedAsyncioTestCase):
    async def test_registered_task_is_jav_even_with_tv_like_name(self):
        name = "Some.Random.Name.2024.1080p"
        self.assertNotEqual(core.classify_task_media({"name": name, "hash": HASH}, "qbittorrent")["media_type"], "jav")
        await core.record_javmaster_task("qbittorrent", infohash=HASH, link="https://sukebei.nyaa.si/download/1.torrent", code="IPX-123")
        result = core.classify_task_media({"name": name, "hash": HASH}, "qbittorrent")
        self.assertEqual(result["media_type"], "jav")
        self.assertTrue(result["jav_scrape_eligible"])

    async def test_qbittorrent_tag_and_gopeed_link_and_aria2_following(self):
        self.assertEqual(core.classify_task_media({"name": "whatever", "tags": "foo, JavMaster"}, "qbittorrent")["media_type"], "jav")
        link = "https://sukebei.nyaa.si/download/42.torrent"
        await core.record_javmaster_task("gopeed", link=link)
        self.assertEqual(core.classify_task_media({"id": "x", "meta": {"req": {"url": link}, "res": {"name": "zzz"}}}, "gopeed")["media_type"], "jav")
        await core.record_javmaster_task("aria2", task_id="meta-gid")
        task = {"gid": "bt-gid", "following": "meta-gid", "bittorrent": {"info": {"name": "zzz"}}}
        self.assertEqual(core.classify_task_media(task, "aria2")["media_type"], "jav")

    async def test_legacy_bot_task_ids_count(self):
        with open(self.files["bot"], "w", encoding="utf-8") as f:
            json.dump({"DsLCfOaiKcf_VHun273X5": "", "IPX-123": "IPX-123"}, f)
        task = {"id": "DsLCfOaiKcf_VHun273X5", "meta": {"res": {"name": "zzz"}}}
        self.assertEqual(core.classify_task_media(task, "gopeed")["media_type"], "jav")

    async def test_magnet_base32_hash_is_normalized(self):
        import base64
        b32 = base64.b32encode(bytes.fromhex(HASH)).decode()
        self.assertEqual(core.infohash_from_link(f"magnet:?xt=urn:btih:{b32}&dn=x"), HASH)

    async def test_push_tags_qbittorrent_and_records(self):
        calls = []

        async def fake_qb(endpoint, method="GET", data=None, overrides=None):
            calls.append((endpoint, data))
            return {"ok": True, "text": "Ok."}

        with patch.object(core, "selected_download_client", AsyncMock(return_value="qbittorrent")), \
                patch.object(core, "qbittorrent_connection_settings", AsyncMock(return_value={"download_path": "/video"})), \
                patch.object(core, "qbittorrent_api", fake_qb):
            await core.push_resource_to_downloader(f"magnet:?xt=urn:btih:{HASH}", None)
        self.assertEqual(calls[0][1]["tags"], core.JAVMASTER_TASK_TAG)
        self.assertEqual(core.classify_task_media({"name": "x", "hash": HASH}, "qbittorrent")["media_type"], "jav")

    async def test_qbittorrent_fails_text_is_an_error(self):
        with patch.object(core, "selected_download_client", AsyncMock(return_value="qbittorrent")), \
                patch.object(core, "qbittorrent_connection_settings", AsyncMock(return_value={})), \
                patch.object(core, "qbittorrent_api", AsyncMock(return_value={"ok": True, "text": "Fails."})):
            res = await core.push_resource_to_downloader("https://sukebei.nyaa.si/download/1.torrent", None)
        self.assertIn("error", res["pushed"])
        self.assertFalse(os.path.exists(self.files["tasks"]))


class JsonStateTests(TmpFilesMixin, unittest.IsolatedAsyncioTestCase):
    async def test_concurrent_adds_are_not_lost(self):
        codes = [f"ABP-{100 + i}" for i in range(40)]
        await asyncio.gather(*(core.add_codes([c]) for c in codes))
        self.assertEqual(sorted(await core.get_code_watchlist()), sorted(codes))

    async def test_corrupt_file_is_backed_up_not_silently_lost(self):
        with open(self.files["watch"], "w", encoding="utf-8") as f:
            f.write('["IPX-1", ')
        self.assertEqual(await core.load_json(self.files["watch"], []), [])
        backups = [p for p in os.listdir(self.tmp.name) if p.startswith("watchlist.json.corrupt-")]
        self.assertEqual(len(backups), 1)

    async def test_stale_long_job_does_not_overwrite_seen_markers(self):
        with open(self.files["state"], "w", encoding="utf-8") as f:
            json.dump({"codes": {}, "updates": [{"code": "OLD-1"}], "actress_updates": []}, f)

        async def slow_search(code, limit=50):
            await core.mark_home_updates_seen()   # user clears badges meanwhile
            return [{"link": "l1", "title": "t"}]

        with patch.object(core, "search_sukebei", slow_search):
            await core.refresh_code_resources("IPX-123")
        state = await core.get_resource_state()
        self.assertEqual(state["updates"], [])
        self.assertEqual(state["codes"]["IPX-123"]["links"], ["l1"])


class AuthAndSecretsTests(TmpFilesMixin, unittest.IsolatedAsyncioTestCase):
    async def test_password_hash_never_returned(self):
        with open(self.files["settings"], "w", encoding="utf-8") as f:
            json.dump({"web_password_hash": "abc", "qbittorrent_password": "p"}, f)
        settings = await core.get_settings()
        for key in core.SECRET_SETTING_KEYS:
            self.assertNotIn(key, settings)

    async def test_legacy_hash_login_upgrades_to_pbkdf2(self):
        with open(self.files["settings"], "w", encoding="utf-8") as f:
            json.dump({"web_username": "admin", "web_password_hash": core._legacy_password_hash("s3cret!!")}, f)
        self.assertFalse(await core.verify_web_login("admin", "wrong"))
        self.assertTrue(await core.verify_web_login("admin", "s3cret!!"))
        with open(self.files["settings"], encoding="utf-8") as f:
            self.assertTrue(json.load(f)["web_password_hash"].startswith("pbkdf2_sha256$"))
        self.assertTrue(await core.verify_web_login("admin", "s3cret!!"))

    async def test_saved_secret_not_sent_to_new_url(self):
        with open(self.files["settings"], "w", encoding="utf-8") as f:
            json.dump({"qbittorrent_url": "http://nas:8080", "qbittorrent_password": "pw", "jellyfin_url": "https://jf", "jellyfin_api_key": "k"}, f)
        same = await core.qbittorrent_connection_settings(True, {"qbittorrent_url": "http://nas:8080/"})
        other = await core.qbittorrent_connection_settings(True, {"qbittorrent_url": "http://evil.example"})
        self.assertEqual(same["password"], "pw")
        self.assertEqual(other["password"], "")
        self.assertEqual((await core.jellyfin_connection_settings(True, {"jellyfin_url": "https://evil"}))["api_key"], "")
        self.assertEqual((await core.jellyfin_connection_settings(True, {}))["api_key"], "k")

    def test_env_quoting(self):
        self.assertEqual(core._quote_env_value("a b"), '"a b"')
        self.assertEqual(core._quote_env_value("plain"), "plain")
        with self.assertRaises(ValueError):
            core.set_dotenv_value("X", "a\nB=1")


class CleanupScopeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, rel, size=10):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * size)
        return p

    def test_single_file_task_in_shared_dir_never_touches_neighbours(self):
        mine = self._write("jav/IPX-123.txt")
        other = self._write("jav/other-task.mp4")
        partial = self._write("jav/running.mkv.!qB")
        result = core._cleanup_task_members({"root": None, "members": [str(mine)]})
        self.assertFalse(mine.exists())
        self.assertTrue(other.exists())
        self.assertTrue(partial.exists())
        self.assertTrue((self.root / "jav").is_dir())
        self.assertEqual(result["reason"], "task_has_no_own_folder")

    def test_task_folder_keeps_subtitles_temp_and_non_members(self):
        junk = self._write("IPX-123/ad.mp4")
        sub = self._write("IPX-123/IPX-123.srt")
        temp = self._write("IPX-123/x.part")
        stranger = self._write("IPX-123/not-a-member.txt")
        nested = self._write("IPX-123/extra/readme.txt")
        members = [str(p) for p in (junk, sub, temp, nested)]
        result = core._cleanup_task_members({"root": str(self.root / "IPX-123"), "members": members})
        self.assertFalse(junk.exists())
        self.assertFalse(nested.exists())
        self.assertFalse((self.root / "IPX-123/extra").exists())
        for kept in (sub, temp, stranger):
            self.assertTrue(kept.exists(), kept)
        self.assertFalse(result["task_folder_deleted"])

    def test_symlink_member_is_not_followed(self):
        target = self._write("outside/keep.txt")
        link = self.root / "IPX-1/link.txt"
        link.parent.mkdir()
        link.symlink_to(target)
        core._cleanup_task_members({"root": str(link.parent), "members": [str(link)]})
        self.assertTrue(target.exists())


class LayoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_aria2_uses_task_files_not_download_dir(self):
        detail = {"dir": "/downloads", "bittorrent": {"mode": "multi", "info": {"name": "IPX-123"}},
                  "files": [{"path": "/downloads/IPX-123/IPX-123.mp4", "selected": "true"}, {"path": "/downloads/IPX-123/ad.txt", "selected": "false"}]}
        with patch.object(core, "_task_folder_for_source", side_effect=lambda p: Path(p)), patch("pathlib.Path.exists", return_value=True):
            layout = await core._task_layout_for_scrape("aria2", detail)
        self.assertEqual(layout["root"], "/downloads/IPX-123")
        self.assertEqual(layout["members"], ["/downloads/IPX-123/IPX-123.mp4"])

    async def test_qbittorrent_no_subfolder_has_no_root(self):
        detail = {"hash": "h", "save_path": "/video", "root_path": "", "content_path": "/video/IPX-123.mp4"}
        with patch.object(core, "qbittorrent_api", AsyncMock(return_value=[{"name": "IPX-123.mp4", "priority": 1}])):
            layout = await core._task_layout_for_scrape("qbittorrent", detail)
        self.assertIsNone(layout["root"])
        self.assertEqual(layout["members"], ["/downloads/IPX-123.mp4"])

    async def test_output_dirs_are_refused(self):
        detail = {"hash": "h", "save_path": "/video", "root_path": ""}
        with patch.object(core, "qbittorrent_api", AsyncMock(return_value=[{"name": "JAV_Sorted/a/IPX-1.mp4"}])):
            with self.assertRaises(ValueError):
                await core._task_layout_for_scrape("qbittorrent", detail)


class CompletionNotifyTests(TmpFilesMixin, unittest.IsolatedAsyncioTestCase):
    async def test_offline_downloader_does_not_create_empty_baseline(self):
        with patch.object(core, "get_settings", AsyncMock(return_value={})), \
                patch.object(core, "selected_download_client", AsyncMock(return_value="qbittorrent")), \
                patch.object(core, "task_display_rows", AsyncMock(side_effect=RuntimeError("offline"))):
            res = await core.check_download_completion_notifications()
        self.assertIn("error", res)
        rows = [{"id": str(i), "name": f"t{i}", "client": "qbittorrent"} for i in range(3)]
        with patch.object(core, "get_settings", AsyncMock(return_value={})), \
                patch.object(core, "selected_download_client", AsyncMock(return_value="qbittorrent")), \
                patch.object(core, "task_display_rows", AsyncMock(return_value=rows)):
            first = await core.check_download_completion_notifications()
        self.assertFalse(first["initialized"])
        self.assertEqual(first["new"], [])

    async def test_many_done_tasks_are_not_reannounced(self):
        rows = [{"id": str(i), "name": f"t{i}", "client": "qbittorrent"} for i in range(30)]
        ctx = dict(get_settings=AsyncMock(return_value={}), selected_download_client=AsyncMock(return_value="qbittorrent"), task_display_rows=AsyncMock(return_value=rows))
        with patch.object(core, "_COMPLETION_SEEN_CAP", 10), patch.multiple(core, **ctx):
            await core.check_download_completion_notifications()
            second = await core.check_download_completion_notifications()
            third = await core.check_download_completion_notifications()
        self.assertEqual(second["new"], [])
        self.assertEqual(third["new"], [])


class WebAuthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        import web
        self.web = web
        web._login_failures.clear()

    def tearDown(self):
        self.web._login_failures.clear()

    async def request(self, path, method="POST", body=None, headers=()):
        messages = []
        raw = json.dumps(body).encode() if body is not None else b""
        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
                 "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
                 "headers": [(b"content-type", b"application/json"), (b"host", b"testserver"), *headers],
                 "server": ("testserver", 80), "client": ("1.2.3.4", 123)}

        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        async def send(message):
            messages.append(message)

        await self.web.app(scope, receive, send)
        return next(m["status"] for m in messages if m["type"] == "http.response.start")

    async def test_login_is_rate_limited(self):
        with patch.object(core, "verify_web_login", AsyncMock(return_value=False)), patch("web.asyncio.sleep", AsyncMock()):
            codes = [await self.request("/api/auth/login", body={"username": "a", "password": "b"}) for _ in range(6)]
        self.assertEqual(codes[:5], [401] * 5)
        self.assertEqual(codes[5], 429)

    async def test_cross_origin_post_blocked_and_docs_disabled(self):
        self.assertEqual(await self.request("/api/auth/logout", headers=[(b"origin", b"https://evil.example")]), 403)
        self.assertEqual(await self.request("/api/auth/logout", headers=[(b"origin", b"http://testserver")]), 200)
        self.assertEqual(await self.request("/docs", method="GET"), 404)
        self.assertEqual(await self.request("/openapi.json", method="GET"), 404)

    async def test_settings_endpoint_hides_password_hash(self):
        session = "review-fixes-test"
        self.web.SESSIONS.add(session)
        try:
            with patch.object(core, "load_json", AsyncMock(return_value={"web_password_hash": "h", "jellyfin_api_key": "k"})):
                settings = await core.get_settings()
        finally:
            self.web.SESSIONS.discard(session)
        self.assertNotIn("web_password_hash", settings)
        self.assertNotIn("jellyfin_api_key", settings)


class DiscordPermissionTests(unittest.TestCase):
    def test_only_admins_or_listed_users(self):
        import bot

        class Perms:
            def __init__(self, admin=False, manage=False):
                self.administrator, self.manage_guild = admin, manage

        class User:
            def __init__(self, uid, perms=None):
                self.id = uid
                if perms is not None:
                    self.guild_permissions = perms

        class Inter:
            def __init__(self, user):
                self.user = user

        with patch.dict(os.environ, {"DISCORD_ADMIN_USER_IDS": ""}):
            self.assertTrue(bot.is_authorized(Inter(User(1, Perms(admin=True)))))
            self.assertTrue(bot.is_authorized(Inter(User(1, Perms(manage=True)))))
            self.assertFalse(bot.is_authorized(Inter(User(1, Perms()))))
            self.assertFalse(bot.is_authorized(Inter(User(1))))  # DM
        with patch.dict(os.environ, {"DISCORD_ADMIN_USER_IDS": "42, 7"}):
            self.assertTrue(bot.is_authorized(Inter(User(42))))
            self.assertFalse(bot.is_authorized(Inter(User(1, Perms(admin=True)))))


if __name__ == "__main__":
    unittest.main()


class ImageProxyTargetTests(unittest.TestCase):
    def test_allowlist_and_redirect_hops(self):
        import web
        ok = [
            "https://pics.dmm.co.jp/digital/video/ymtk133/ymtk133pl.jpg",
            "https://imgsrc.dmm.com/pics/mono/movie/n/now_printing/now_printing.jpg?q=88",
            "https://awsimgsrc.dmm.co.jp/pics_dig/digital/video/x/xpl.jpg",
            "https://www.javbus.com/pics/thumb/cojq.jpg",
            "https://c0.jdbstatic.com/covers/rk/Rkpqqz.jpg",
        ]
        bad = [
            "http://192.168.8.88:18080/api/settings",
            "https://pics.dmm.co.jp@192.168.8.88/digital/video/x.jpg",
            "https://pics.dmm.co.jp:8443/digital/video/x.jpg",
            "https://www.javbus.com/doc/driver-verify",
            "file:///etc/passwd",
            "https://evil.jdbstatic.com.example/covers/x.jpg",
        ]
        for u in ok:
            self.assertIsNotNone(web._image_proxy_target(u), u)
        for u in bad:
            self.assertIsNone(web._image_proxy_target(u), u)


class CoverTokenTests(unittest.TestCase):
    def test_token_hides_upstream_url_and_round_trips(self):
        import web
        url = "https://pics.dmm.co.jp/mono/movie/adult/adn796/adn796pl.jpg"
        token = web.encode_cover_token(url)
        self.assertNotIn("adult", token)
        self.assertNotIn("dmm", token)
        self.assertRegex(token, r"^[A-Za-z0-9_-]+$")
        self.assertEqual(web.decode_cover_token(token), url)
        self.assertIsNone(web.decode_cover_token("../etc/passwd"))
        self.assertIsNone(web.decode_cover_token("a"))

    def test_js_encoder_matches_python(self):
        import shutil, subprocess, web
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")
        src = Path(web.__file__).read_text(encoding="utf-8")
        fn = src[src.index("function coverSrc(u){"):src.index("function jsArg(v){")]
        url = "https://pics.dmm.co.jp/mono/movie/adult/h_1843clst009/h_1843clst009pl.jpg?x=星宮"
        out = subprocess.run([node, "-e", fn + f"console.log(coverSrc({json.dumps(url)}))"], capture_output=True, text=True).stdout.strip()
        self.assertEqual(out, "/api/cover/v2/" + web.encode_cover_token(url))


class ImageProxyFullBodyTests(unittest.IsolatedAsyncioTestCase):
    async def test_whole_body_is_returned_not_first_chunk(self):
        import web

        class FakeContent:
            def __init__(self, data):
                self.data = data

            async def read(self, n=-1):          # old code path: only first chunk
                return self.data[:1000]

            async def iter_chunked(self, n):
                for i in range(0, len(self.data), 1000):
                    yield self.data[i:i + 1000]

        data = b"\xff\xd8" + b"x" * 50000 + b"\xff\xd9"

        class FakeResp:
            status = 200
            headers = {"Content-Type": "image/jpeg", "Content-Length": str(len(data))}
            content = FakeContent(data)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class FakeSession:
            def get(self, *a, **k):
                return FakeResp()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        with patch.object(web.aiohttp, "ClientSession", lambda *a, **k: FakeSession()):
            resp = await web._proxy_image("https://pics.dmm.co.jp/mono/movie/adult/x/xpl.jpg")
        self.assertEqual(len(resp.body), len(data))


class CoverCropCssTests(unittest.TestCase):
    def test_work_cover_shows_front_of_jacket(self):
        import web
        src = Path(web.__file__).read_text(encoding="utf-8")
        rule = src[src.index(".workCover{"):src.index("}", src.index(".workCover{"))]
        self.assertIn("object-fit:cover", rule)
        self.assertIn("object-position:100% 50%", rule)
        self.assertIn("height:170px", rule)

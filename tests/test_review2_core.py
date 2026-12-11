"""Regression tests for the second review round (app_core / config)."""
import asyncio
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import app_core as core
import config

MB = 1024 * 1024
GB = 1024 * MB
HASH = "0123456789abcdef0123456789abcdef01234567"
HASH2 = "89abcdef0123456789abcdef0123456789abcdef"
GID = "2089b05ecca3d829"
QB_DONE = {"hash": HASH, "name": "IPX-123", "tags": "JavMaster", "progress": 1, "amount_left": 0, "state": "stalledUP"}


def _tmpdir():
    return tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())


class TmpStateMixin:
    def setUp(self):
        self.tmp = _tmpdir()
        d = Path(self.tmp.name)
        self.dir = d
        self.files = {
            "settings": str(d / "settings.json"),
            "actress": str(d / "actress.json"),
            "state": str(d / "resource_state.json"),
            "dotenv": str(d / "envdir" / ".env"),
        }
        self.patches = [
            patch.object(core, "SETTINGS_FILE", self.files["settings"]),
            patch.object(core, "ACTRESS_WATCHLIST_FILE", self.files["actress"]),
            patch.object(core, "RESOURCE_STATE_FILE", self.files["state"]),
            patch.object(core, "DOTENV_FILE", self.files["dotenv"]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def write_settings(self, data):
        with open(self.files["settings"], "w", encoding="utf-8") as f:
            json.dump(data, f)

    def read_settings(self):
        with open(self.files["settings"], encoding="utf-8") as f:
            return json.load(f)


def sparse(path, size):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)
    return str(path)


# --------------------------------------------------------------------- fix 1
class JunkCleanupTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = _tmpdir()
        self.root = Path(self.tmp.name) / "IPX-123"
        self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def layout(self, spec):
        members = [sparse(self.root / name, size) for name, size in spec.items()]
        return {"root": str(self.root), "members": members}

    async def candidates(self, layout, task=QB_DONE):
        with patch.object(core, "selected_download_client", AsyncMock(return_value="qbittorrent")), \
                patch.object(core, "list_tasks", AsyncMock(return_value=[dict(task)])), \
                patch.object(core, "_task_layout_for_scrape", AsyncMock(return_value=layout)):
            return [Path(p).name for p in await core.find_cleanup_candidates()]

    async def test_short_last_disc_is_not_junk(self):
        layout = self.layout({"IPX-123-cd1.mp4": int(1.5 * GB), "IPX-123-cd2.mp4": 350 * MB, "ad.url": 100})
        self.assertEqual(await self.candidates(layout), ["ad.url"])

    async def test_small_feature_kept_ad_video_and_url_are_junk_subtitles_never(self):
        layout = self.layout({"IPX-123.mp4": 350 * MB, "ad.mp4": 5 * MB, "ad.url": 100, "x.sup": 2 * MB,
                              "y.pgs": 10, "z.smi": 10, "IPX-123.srt": 10})
        # 350 MiB is above the 300 MB floor and >= 90 % of the task, so the
        # selection succeeds and the 5 MiB ad clip is a candidate too.
        self.assertEqual(sorted(await self.candidates(layout)), ["ad.mp4", "ad.url"])

    async def test_refused_selection_protects_every_video(self):
        layout = self.layout({"IPX-123.mp4": 700 * MB, "IPX-123-uncensored.mp4": 650 * MB, "ad.mp4": 5 * MB, "ad.txt": 10})
        self.assertEqual(await self.candidates(layout), ["ad.txt"])

    async def test_temp_and_symlink_members_skipped(self):
        layout = self.layout({"IPX-123.mp4": 400 * MB, "ad.url": 10})
        part = sparse(self.root / "next.mkv.part", 10)
        link = self.root / "link.txt"
        link.symlink_to(self.root / "ad.url")
        layout["members"] += [part, str(link)]
        names = await self.candidates(layout)
        # The .part member makes select_main_videos refuse, so no video is a
        # candidate; non-video junk still is, temp files / symlinks never.
        self.assertEqual(names, ["ad.url"])

    async def test_incomplete_task_is_skipped(self):
        layout = self.layout({"IPX-123.mp4": 400 * MB, "ad.url": 10})
        task = dict(QB_DONE, state="checkingUP")
        self.assertEqual(await self.candidates(layout, task), [])

    async def test_clean_requires_confirmed_paths_and_rechecks(self):
        layout = self.layout({"IPX-123.mp4": 350 * MB, "ad.url": 100, "x.sup": 10})
        with self.assertRaisesRegex(ValueError, "请先预览"):
            await core.clean_junk_files(None)
        with self.assertRaises(ValueError):
            await core.clean_junk_files()
        sup = str(self.root / "x.sup")
        url = str(self.root / "ad.url")
        with patch.object(core, "find_cleanup_candidates", AsyncMock(return_value=[url])):
            result = await core.clean_junk_files([url, sup, layout["members"][0]])
        self.assertEqual(result["deleted_count"], 1)
        self.assertFalse(os.path.exists(url))
        self.assertTrue(os.path.exists(sup))
        self.assertTrue(os.path.exists(layout["members"][0]))


# --------------------------------------------------------------------- fix 2
class CompletionCheckTests(unittest.IsolatedAsyncioTestCase):
    def test_ensure_task_complete_per_client(self):
        core._ensure_task_complete("gopeed", {"status": "done"})
        core._ensure_task_complete("aria2", {"status": "complete"})
        core._ensure_task_complete("qbittorrent", QB_DONE)
        bad = [
            ("gopeed", {"status": "running"}), ("gopeed", {"status": "pause"}), ("gopeed", {}),
            ("aria2", {"status": "paused"}), ("aria2", {"status": "active"}),
            ("qbittorrent", dict(QB_DONE, progress=0.5)),
            ("qbittorrent", dict(QB_DONE, amount_left=10)),
            ("qbittorrent", {k: v for k, v in QB_DONE.items() if k != "amount_left"}),
        ]
        for state in ("checkingUP", "moving", "missingFiles", "error", "stalledDL", "metaDL", "allocating"):
            bad.append(("qbittorrent", dict(QB_DONE, state=state)))
        for client, detail in bad:
            with self.subTest(client=client, detail=detail), self.assertRaisesRegex(ValueError, "尚未下载完成"):
                core._ensure_task_complete(client, detail)

    async def test_running_task_refused_before_layout(self):
        layout_mock = AsyncMock()
        with patch.object(core, "get_settings", AsyncMock(return_value={})), \
                patch.object(core, "selected_download_client", AsyncMock(return_value="gopeed")), \
                patch.object(core, "gopeed_api", AsyncMock(return_value={"code": 0, "data": {"id": "abc", "status": "running", "meta": {"req": {"labels": {"creator": "JavMaster"}}}}})), \
                patch.object(core, "_task_layout_for_scrape", layout_mock), \
                patch.object(core, "scrape_single_movie", AsyncMock()) as scrape:
            with self.assertRaisesRegex(ValueError, "尚未下载完成"):
                await core.scrape_completed_task("abc")
        layout_mock.assert_not_called()
        scrape.assert_not_called()

    async def test_qb_paused_task_refused(self):
        row = dict(QB_DONE, progress=0.4, amount_left=100, state="pausedDL")
        with patch.object(core, "selected_download_client", AsyncMock(return_value="qbittorrent")), \
                patch.object(core, "qbittorrent_api", AsyncMock(return_value=[row])):
            with self.assertRaisesRegex(ValueError, "尚未下载完成"):
                await core._task_detail_for_scrape(HASH)

    async def test_qb_wanted_file_not_finished_refused(self):
        detail = {"hash": HASH, "save_path": "/video", "root_path": ""}
        files = [{"name": "IPX-123.mp4", "priority": 1, "progress": 0.99}, {"name": "x.txt", "priority": 0, "progress": 0}]
        with patch.object(core, "qbittorrent_api", AsyncMock(return_value=files)):
            with self.assertRaisesRegex(ValueError, "尚未下载完成"):
                await core._task_layout_for_scrape("qbittorrent", detail)
        files[0]["progress"] = 1
        with patch.object(core, "qbittorrent_api", AsyncMock(return_value=files)):
            layout = await core._task_layout_for_scrape("qbittorrent", detail)
        self.assertEqual(layout["members"], ["/downloads/IPX-123.mp4"])

    async def test_aria2_control_file_sibling_refused(self):
        detail = {"dir": "/downloads", "files": [{"path": "/downloads/IPX-123.mp4", "selected": "true"}]}
        with patch("app_core.os.path.lexists", side_effect=lambda p: str(p).endswith(".aria2")):
            with self.assertRaisesRegex(ValueError, "尚未下载完成"):
                await core._task_layout_for_scrape("aria2", detail)
        with patch("app_core.os.path.lexists", return_value=False):
            layout = await core._task_layout_for_scrape("aria2", detail)
        self.assertEqual(layout["members"], ["/downloads/IPX-123.mp4"])


# --------------------------------------------------------------------- fix 3
class QbFileListTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_file_list_never_falls_back_to_folder_walk(self):
        detail = {"hash": HASH, "save_path": "/video", "root_path": "/video/IPX-123", "content_path": "/video/IPX-123"}
        for records in ({"error": "HTTP 403: Forbidden"}, [], {"text": "x"}, None):
            with self.subTest(records=records), \
                    patch.object(core, "qbittorrent_api", AsyncMock(return_value=records)), \
                    patch("pathlib.Path.rglob", side_effect=AssertionError("folder walked")):
                with self.assertRaisesRegex(ValueError, "文件清单"):
                    await core._task_layout_for_scrape("qbittorrent", detail)


# --------------------------------------------------------------------- fix 4
class TaskIdValidationTests(unittest.IsolatedAsyncioTestCase):
    def test_validate_task_id(self):
        self.assertEqual(core.validate_task_id("qbittorrent", HASH.upper()), HASH.upper())
        self.assertEqual(core.validate_task_id("qbittorrent", "a" * 64), "a" * 64)
        self.assertEqual(core.validate_task_id("aria2", GID), GID)
        self.assertEqual(core.validate_task_id("gopeed", "DsLCfOaiKcf_VHun273X5"), "DsLCfOaiKcf_VHun273X5")
        bad = [("qbittorrent", "all"), ("qbittorrent", f"{HASH}|{HASH2}"), ("qbittorrent", HASH[:-1]),
               ("aria2", "all"), ("aria2", GID + "0"), ("gopeed", "../x"), ("gopeed", "a/b"), ("gopeed", "x" * 65),
               ("gopeed", ""), ("other", HASH)]
        for client, value in bad:
            with self.subTest(client=client, value=value), self.assertRaisesRegex(ValueError, "无效的任务 ID"):
                core.validate_task_id(client, value)

    async def test_qbittorrent_api_central_hashes_guard(self):
        conn = AsyncMock(side_effect=AssertionError("must not connect"))
        with patch.object(core, "qbittorrent_connection_settings", conn):
            for data in ({"hashes": "all"}, {"hashes": f"{HASH}|all"}, {"hashes": ""}, {"hash": "x"}):
                with self.subTest(data=data):
                    res = await core.qbittorrent_api("torrents/delete", method="POST", data=data)
                    self.assertEqual(res, {"error": "无效的任务 ID"})
        conn.assert_not_called()

    async def test_qbittorrent_api_guard_allows_real_hashes(self):
        with patch.object(core, "qbittorrent_connection_settings", AsyncMock(return_value={"url": "http://qb"})), \
                patch.object(core, "qbittorrent_session", AsyncMock(side_effect=RuntimeError("offline"))) as session:
            res = await core.qbittorrent_api("torrents/info", data={"hashes": f"{HASH}|{HASH2}"})
        session.assert_awaited_once()
        self.assertEqual(res, {"error": "offline"})

    async def test_user_actions_reject_invalid_ids_without_calling_downloader(self):
        qb = AsyncMock(return_value={"ok": True})
        with patch.object(core, "selected_download_client", AsyncMock(return_value="qbittorrent")), \
                patch.object(core, "qbittorrent_api", qb):
            for fn in (core.delete_task, core.pause_task, core.resume_task):
                with self.subTest(fn=fn.__name__):
                    res = await fn("all")
                    self.assertEqual(res, {"error": "无效的任务 ID"})
            with self.assertRaisesRegex(ValueError, "无效的任务 ID"):
                await core._task_detail_for_scrape(f"{HASH}|{HASH2}")
            qb.assert_not_called()
            await core.delete_task(HASH, False)
        qb.assert_awaited_once_with("torrents/delete", method="POST", data={"hashes": HASH, "deleteFiles": "false"})


# --------------------------------------------------------------------- fix 5
class PathTraversalTests(unittest.TestCase):
    def test_dot_segments_rejected(self):
        for path in ("/downloads/../app/data", "/downloads/a/../../x", "/video/../etc", "/downloads/./a",
                     "/data/../etc/passwd", "/downloads/a/..", "/downloads/a/\x00b"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                core._safe_download_path(path)
        with self.assertRaises(ValueError):
            core._validated_member("/downloads/a/../../x")
        with self.assertRaises(ValueError):
            core._safe_download_path("/downloads/JAV_Sorted/../../etc", allow_sorted=True)

    def test_normal_paths_still_map(self):
        self.assertEqual(core._safe_download_path("/video/IPX-123/a.mp4"), "/downloads/IPX-123/a.mp4")
        self.assertEqual(core._safe_download_path("/downloads/"), "/downloads/")
        self.assertEqual(core._safe_download_path("/downloads//IPX-1//a..b.mp4"), "/downloads/IPX-1/a..b.mp4")
        self.assertEqual(core._safe_download_path("/downloads/JAV_Sorted", allow_sorted=True), "/downloads/JAV_Sorted")


# --------------------------------------------------------------- fixes 6, 7
class DotenvAndModesTests(TmpStateMixin, unittest.IsolatedAsyncioTestCase):
    def test_default_dotenv_lives_in_data_dir(self):
        if "JAVMASTER_DOTENV_FILE" not in os.environ:
            self.assertEqual(config.DOTENV_FILE, os.path.join(config.DATA_DIR, ".env"))
            self.assertNotEqual(os.path.dirname(config.DOTENV_FILE), os.getcwd())

    def test_set_dotenv_value_atomic_and_mode(self):
        core.set_dotenv_value("DISCORD_BOT_TOKEN", "abc")
        path = self.files["dotenv"]
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path, "w", encoding="utf-8") as f:
            f.write("A=1\nDISCORD_BOT_TOKEN=old\n# c\n")
        os.chmod(path, 0o640)
        core.set_dotenv_value("DISCORD_BOT_TOKEN", "new value")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), 'A=1\nDISCORD_BOT_TOKEN="new value"\n# c\n')
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o640)
        self.assertEqual(sorted(os.listdir(os.path.dirname(path))), [".env"])

    async def test_token_write_failure_keeps_other_settings(self):
        self.write_settings({"language": "zh"})
        with patch.object(core, "update_config_token", AsyncMock(side_effect=PermissionError("read-only .env"))):
            result = await core.save_settings({"language": "en", "bot_token": "tok"})
        self.assertEqual(self.read_settings()["language"], "en")
        self.assertEqual(result["language"], "en")
        self.assertTrue(result["warnings"])
        self.assertIn("read-only", result["warnings"][0])

    def test_settings_file_is_private(self):
        core._save_json_sync(self.files["settings"], {"qbittorrent_password": "x"})
        self.assertEqual(stat.S_IMODE(os.stat(self.files["settings"]).st_mode), 0o600)
        os.chmod(self.files["settings"], 0o644)   # written by the old buggy version
        core._save_json_sync(self.files["settings"], {"qbittorrent_password": "y"})
        self.assertEqual(stat.S_IMODE(os.stat(self.files["settings"]).st_mode), 0o600)

    def test_other_files_keep_mode_or_use_umask_and_umask_untouched(self):
        other = str(self.dir / "watch.json")
        with patch("app_core.os.umask", side_effect=AssertionError("umask changed at runtime")):
            core._save_json_sync(other, [])
            self.assertEqual(stat.S_IMODE(os.stat(other).st_mode), 0o666 & ~core._UMASK)
            os.chmod(other, 0o640)
            core._save_json_sync(other, [1])
        self.assertEqual(stat.S_IMODE(os.stat(other).st_mode), 0o640)
        self.assertEqual(core._current_umask(), core._UMASK)


# --------------------------------------------------------------------- fix 8
class UpdateJsonSafetyTests(TmpStateMixin, unittest.IsolatedAsyncioTestCase):
    async def test_unreadable_file_is_not_overwritten(self):
        target = self.dir / "state.json"
        target.mkdir()   # exists, but open() fails with an OSError
        mutate = MagicMock(return_value=None)
        with self.assertRaises(OSError):
            await core.update_json(str(target), {}, mutate)
        mutate.assert_not_called()
        self.assertTrue(target.is_dir())
        self.assertEqual(await core.load_json(str(target), {"d": 1}), {"d": 1})  # read-only path unchanged

    async def test_corrupt_file_without_backup_is_not_overwritten(self):
        target = self.dir / "watch.json"
        target.write_text('["IPX-1", ', encoding="utf-8")
        with patch("app_core.shutil.copy2", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                await core.update_json(str(target), [], lambda d: d.append("X"))
        self.assertEqual(target.read_text(encoding="utf-8"), '["IPX-1", ')

    async def test_corrupt_file_with_backup_still_recovers(self):
        target = self.dir / "watch.json"
        target.write_text('["IPX-1", ', encoding="utf-8")
        await core.update_json(str(target), [], lambda d: d.append("X"))
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), ["X"])
        self.assertTrue(any(p.startswith("watch.json.corrupt-") for p in os.listdir(self.dir)))


# --------------------------------------------------------------------- fix 9
class StaleSnapshotTests(TmpStateMixin, unittest.IsolatedAsyncioTestCase):
    async def test_save_settings_applies_to_fresh_data_and_never_touches_login(self):
        self.write_settings({"web_username": "admin", "web_password_hash": "pbkdf2_sha256$1$s$old", "language": "zh"})

        async def concurrent_password_change(token):
            # Another request changes the password while the .env is written.
            data = self.read_settings()
            data["web_password_hash"] = "pbkdf2_sha256$1$s$new"
            data["jellyfin_enabled"] = True
            self.write_settings(data)

        with patch.object(core, "update_config_token", concurrent_password_change):
            result = await core.save_settings({"language": "en", "bot_token": "tok", "web_password_hash": "evil", "web_username": "evil", "web_password_salt": "x"})
        saved = self.read_settings()
        self.assertEqual(saved["web_password_hash"], "pbkdf2_sha256$1$s$new")
        self.assertEqual(saved["web_username"], "admin")
        self.assertNotIn("web_password_salt", saved)
        self.assertTrue(saved["jellyfin_enabled"])
        self.assertEqual(saved["language"], "en")
        self.assertEqual(result["warnings"], [])
        self.assertTrue(result["bot_token_set"])
        self.assertNotIn("web_password_hash", result)

    async def test_mutate_actress_watchlist(self):
        with open(self.files["actress"], "w", encoding="utf-8") as f:
            json.dump(["A", {"name": "B"}, 5, {"x": 1}], f)

        def add(items):
            self.assertEqual([i["name"] for i in items], ["A", "B"])
            self.assertEqual(items[0], {"name": "A", "aliases": ["A"], "latest_seen": None})
            items.append({"name": "C", "aliases": ["C"], "latest_seen": None})
            return "added"

        self.assertEqual(await core.mutate_actress_watchlist(add), "added")
        self.assertEqual([i["name"] for i in await core.get_actress_watchlist()], ["A", "B", "C"])
        with open(self.files["actress"], encoding="utf-8") as f:
            self.assertEqual(json.load(f)[1], {"name": "B", "aliases": ["B"], "latest_seen": None})

    async def test_mutate_actress_watchlist_error_writes_nothing(self):
        # Sequential on purpose: the module-wide asyncio.Lock binds to the first
        # loop that contends for it, which would break later test cases' loops.
        for i in range(20):
            await core.mutate_actress_watchlist(lambda items, i=i: items.append({"name": f"N{i}"}))
        self.assertEqual(len(await core.get_actress_watchlist()), 20)

        def boom(items):
            items.clear()
            raise RuntimeError("no")

        with self.assertRaises(RuntimeError):
            await core.mutate_actress_watchlist(boom)
        self.assertEqual(len(await core.get_actress_watchlist()), 20)


# -------------------------------------------------------------------- fix 10
class SecretFollowsUrlTests(TmpStateMixin, unittest.IsolatedAsyncioTestCase):
    BASE = {
        "gopeed_url": "http://192.168.8.88:9999", "gopeed_token": "gt",
        "qbittorrent_url": "http://nas:8080", "qbittorrent_password": "qp",
        "aria2_url": "http://nas:6800/jsonrpc", "aria2_secret": "as",
        "jellyfin_url": "https://jf.example", "jellyfin_api_key": "jk",
    }

    async def test_origin_change_drops_secret_path_change_keeps_it(self):
        self.write_settings(dict(self.BASE))
        result = await core.save_settings({
            "gopeed_url": "http://192.168.8.88:9999/api/v1",      # path only
            "qbittorrent_url": "http://NAS:8080/",                # case/slash only
            "aria2_url": "http://evil.example:6800/jsonrpc",      # new host
            "jellyfin_url": "https://jf.example:8443",           # new port
        })
        saved = self.read_settings()
        self.assertEqual(saved["gopeed_token"], "gt")
        self.assertEqual(saved["qbittorrent_password"], "qp")
        self.assertNotIn("aria2_secret", saved)
        self.assertNotIn("jellyfin_api_key", saved)
        self.assertFalse(saved["aria2_secret_set"])
        self.assertFalse(saved["jellyfin_api_key_set"])
        self.assertFalse(result["aria2_secret_set"])
        self.assertTrue(result["qbittorrent_password_set"])

    async def test_new_secret_with_new_url_is_kept(self):
        self.write_settings(dict(self.BASE))
        await core.save_settings({"qbittorrent_url": "https://other:9090", "qbittorrent_password": "new"})
        self.assertEqual(self.read_settings()["qbittorrent_password"], "new")
        await core.save_settings({"qbittorrent_url": "http://third:9090", "qbittorrent_password": ""})
        self.assertNotIn("qbittorrent_password", self.read_settings())

    async def test_env_gopeed_token_only_for_env_origin(self):
        with patch.object(core, "GOPEED_TOKEN", "envtok"), patch.object(core, "GOPEED_URL", "http://192.168.8.88:9999/api/v1"):
            self.write_settings({"gopeed_url": "http://192.168.8.88:9999"})
            conn = await core.gopeed_connection_settings(True)
            self.assertEqual(conn["token"], "envtok")
            self.assertTrue((await core.get_settings())["gopeed_token_set"])
            self.write_settings({"gopeed_url": "http://other-host:9999"})
            conn = await core.gopeed_connection_settings(True)
            self.assertEqual(conn["token"], "")
            self.assertFalse((await core.get_settings())["gopeed_token_set"])
            self.write_settings({"gopeed_url": "http://other-host:9999", "gopeed_token": "saved"})
            self.assertEqual((await core.gopeed_connection_settings(True))["token"], "saved")


# -------------------------------------------------------------------- fix 11
class FakeResp:
    def __init__(self, status, text):
        self.status, self._text = status, text

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    instances = []
    next_post = None

    def __init__(self, *a, **kw):
        self.closed = False
        self.post_result = FakeSession.next_post
        FakeSession.instances.append(self)

    def post(self, url, **kw):
        if isinstance(self.post_result, BaseException):
            raise self.post_result
        return self.post_result

    async def close(self):
        self.closed = True


class QbSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeSession.instances = []

    async def run_api(self, post_result):
        FakeSession.next_post = post_result
        conn = {"url": "http://qb", "username": "admin", "password": "pw"}
        with patch.object(core.aiohttp, "ClientSession", FakeSession), \
                patch.object(core, "qbittorrent_connection_settings", AsyncMock(return_value=conn)):
            return await core.qbittorrent_api("app/version")

    async def test_login_rejected_returns_error_and_closes(self):
        res = await self.run_api(FakeResp(403, "Fails."))
        self.assertIn("login failed", res["error"])
        self.assertTrue(all(s.closed for s in FakeSession.instances))

    async def test_connection_error_returns_error_and_closes(self):
        res = await self.run_api(core.aiohttp.ClientConnectionError("refused"))
        self.assertIn("refused", res["error"])
        self.assertEqual(len(FakeSession.instances), 1)
        self.assertTrue(FakeSession.instances[0].closed)


# -------------------------------------------------------------------- fix 12
class GopeedRowsTests(unittest.IsolatedAsyncioTestCase):
    async def test_deleted_task_with_null_data_does_not_break_list(self):
        tasks = [{"id": "gone", "name": "IPX-123", "status": "done"}, {"id": "ok1", "name": "SONE-573", "status": "done"}]

        async def fake_gopeed(endpoint, method="GET", data=None):
            if "gone" in endpoint:
                return {"code": 0, "data": None}
            if endpoint.endswith("/stats"):
                return {"code": 0, "data": {"activePeers": 2}}
            return {"code": 0, "data": {"status": "done", "meta": {"res": {"size": 100}}, "progress": {"downloaded": 100}}}

        with patch.object(core, "selected_download_client", AsyncMock(return_value="gopeed")), \
                patch.object(core, "list_tasks", AsyncMock(return_value=tasks)), \
                patch.object(core, "gopeed_api", fake_gopeed):
            rows = await core.task_display_rows("done")
        self.assertEqual([r["id"] for r in rows], ["gone", "ok1"])
        self.assertEqual(rows[0]["media_type"], "jav")   # classified from the list row (IPX prefix)
        self.assertEqual(rows[1]["active_peers"], 2)


# -------------------------------------------------------------------- fix 13
class MinScrapeBytesTests(unittest.TestCase):
    def test_floor_is_clamped_to_100mb(self):
        self.assertGreaterEqual(core.MIN_SCRAPE_VIDEO_BYTES, 100 * MB)
        env = dict(os.environ, SCRAPE_MIN_VIDEO_MB="1")
        code = "import app_core; print(app_core.MIN_SCRAPE_VIDEO_BYTES)"
        out = subprocess.run([sys.executable, "-c", code], env=env, cwd=os.path.dirname(os.path.abspath(core.__file__)),
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(int(out.stdout.strip().splitlines()[-1]), 100 * MB)


# -------------------------------------------------------------------- fix 14
class ScraperMembersTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_mode_passes_exact_members(self):
        layout = {"root": "/downloads/SONE-573", "members": ["/downloads/SONE-573/SONE-573.mp4", "/downloads/SONE-573/SONE-573.srt"]}
        selection = {"mode": "single", "videos": [{"path": layout["members"][0], "size": 100}], "base": "", "total_bytes": 101, "selected_bytes": 100}
        scraper = AsyncMock(return_value={"code": "SONE-573"})
        with patch.object(core, "get_settings", AsyncMock(return_value={})), \
                patch.object(core, "_task_detail_for_scrape", AsyncMock(return_value=("qbittorrent", dict(QB_DONE, name="SONE-573")))), \
                patch.object(core, "_task_layout_for_scrape", AsyncMock(return_value=layout)), \
                patch.object(core, "select_main_videos", return_value=selection), \
                patch.object(core, "scrape_single_movie", scraper), \
                patch.object(core, "_verify_scrape_result"), \
                patch.object(core, "_cleanup_task_members", return_value={}):
            await core.scrape_completed_task(HASH)
        scraper.assert_awaited_once_with(layout["members"][0], "/downloads/JAV_Sorted", members=layout["members"])


if __name__ == "__main__":
    unittest.main()

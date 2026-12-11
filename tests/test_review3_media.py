"""Review 3 regressions for ordinary movie/TV import.

Synthetic files only beneath TMPDIR (or the system temp dir); Jellyfin and
downloader calls are mocked. Never touches real media libraries.
"""
import errno
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest import mock
from unittest.mock import AsyncMock, Mock, patch
import xml.etree.ElementTree as ET

import normal_media as media


def _load_service(name):
    path = Path(__file__).resolve().parents[1] / "normal_media_service.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.source = self.base / "downloads"
        self.output = self.base / "shows"
        self.source.mkdir()
        self.output.mkdir()
        self.meta = {"Name": "Example Show", "ProductionYear": 2020, "ProviderIds": {"Tmdb": "123"}}

    def file(self, name, data=b"synthetic video bytes"):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)

    def plan(self, files, kind="tv", metadata=None, roots=None):
        return media.build_plan(files, metadata or self.meta, kind, str(self.output), roots or [str(self.source)])

    def spy_digest(self):
        """Record the inode of every SHA-256 pass over file content."""
        calls = []
        real = media._digest

        def spy(fd, expected):
            calls.append(os.fstat(fd).st_ino)
            return real(fd, expected)
        return calls, mock.patch.object(media, "_digest", side_effect=spy)

    @staticmethod
    def cross_device():
        link = os.link

        def fake(src, dst, **kwargs):
            if not str(src).startswith(".normal-media-"):
                raise OSError(errno.EXDEV, "synthetic cross-filesystem source")
            return link(src, dst, **kwargs)
        return mock.patch.object(media.os, "link", side_effect=fake)


class HashingCostTests(_Fixture):
    def test_hardlink_move_never_hashes_content(self):
        videos = [self.file("Show.S01E01.mkv", b"one" * 5000), self.file("Show.S01E02.mkv", b"two" * 5000)]
        subtitle = self.file("Show.S01E01.zh.srt", b"subtitle")
        plan = self.plan(videos + [subtitle])
        inodes = {p: Path(p).stat().st_ino for p in videos + [subtitle]}
        calls, spy = self.spy_digest()
        with spy:
            result = media.move_plan(plan)
        self.assertEqual(calls, [], "same-inode destinations need no content read")
        self.assertEqual(result["linked"], 3)
        self.assertEqual(result["source_removed"], 3)
        for item in plan["files"]:
            self.assertFalse(Path(item["source"]).exists())
            self.assertEqual(Path(item["destination"]).stat().st_ino, inodes[item["source"]])

    def test_cross_filesystem_copy_hashes_each_destination_once_and_source_while_copying(self):
        videos = [self.file("Show.S01E01.mkv", b"a" * 3_000_000), self.file("Show.S01E02.mkv", b"b" * 1000)]
        plan = self.plan(videos)
        source_inodes = {Path(p).stat().st_ino for p in videos}
        calls, spy = self.spy_digest()
        with spy, self.cross_device():
            result = media.move_plan(plan)
        self.assertEqual(result["copied"], 2)
        self.assertEqual(result["source_removed"], 2)
        destination_inodes = sorted(Path(item["destination"]).stat().st_ino for item in plan["files"])
        self.assertEqual(sorted(calls), destination_inodes, "each copied destination is hashed exactly once")
        self.assertFalse(source_inodes & set(calls), "the source digest comes from the copy pass")
        self.assertEqual(Path(plan["files"][0]["destination"]).read_bytes(), b"a" * 3_000_000)

    def test_existing_identical_copy_hashes_source_and_destination_once_each(self):
        video = self.file("Film.mkv", b"film bytes" * 1000)
        plan = self.plan([video], "movie", dict(self.meta, Name="Film"))
        destination = Path(plan["files"][0]["destination"])
        destination.parent.mkdir()
        destination.write_bytes(Path(video).read_bytes())
        expected = sorted([Path(video).stat().st_ino, destination.stat().st_ino])
        calls, spy = self.spy_digest()
        with spy:
            result = media.move_plan(plan)
        self.assertEqual(sorted(calls), expected)
        self.assertEqual(result["existing"], 1)
        self.assertFalse(Path(video).exists())

    def test_destination_changed_after_barrier_keeps_source(self):
        first = self.file("Show.S01E01.mkv")
        second = self.file("Show.S01E02.mkv")
        plan = self.plan([first, second])
        rename = media._rename_noreplace
        calls = []

        def tamper(*args):
            if not calls:
                # Stat change on the second destination after the barrier.
                target = plan["files"][1]["destination"]
                state = os.stat(target)
                os.utime(target, ns=(state.st_atime_ns, state.st_mtime_ns + 1_000_000))
            calls.append(args)
            return rename(*args)

        with mock.patch.object(media, "_rename_noreplace", side_effect=tamper):
            with self.assertRaises(media.ExecutionError) as caught:
                media.move_plan(plan)
        self.assertEqual(caught.exception.result["source_removed"], 1)
        self.assertTrue(Path(second).exists(), "unverified destination never authorises source removal")


class NfoRaceTests(_Fixture):
    def episodes_meta(self):
        return dict(self.meta, Episodes=[
            {"Name": "Pilot", "ParentIndexNumber": 1, "IndexNumber": 1, "ProviderIds": {"Tmdb": "9001"}},
            {"Name": "Second", "ParentIndexNumber": 1, "IndexNumber": 2, "ProviderIds": {"Tmdb": "9002"}}])

    def test_nfo_rewritten_mid_move_is_a_warning_not_an_abort(self):
        videos = [self.file("Show.S01E01.mkv"), self.file("Show.S01E02.mkv")]
        plan = self.plan(videos, metadata=self.episodes_meta())
        tvshow = plan["nfo"][0]["path"]
        episode2 = plan["nfo"][2]["path"]
        rename = media._rename_noreplace
        calls = []

        def jellyfin_rewrites(*args):
            rename(*args)
            if not calls:
                Path(tvshow).write_text('<?xml version="1.0"?>\n<tvshow><title>Saved by Jellyfin</title>'
                                        '<uniqueid type="tmdb">123</uniqueid><tmdbid>123</tmdbid></tvshow>')
                Path(episode2).write_text("<episodedetails><title>Jellyfin</title><season>1</season>"
                                          "<episode>2</episode></episodedetails>")
            calls.append(args)

        with mock.patch.object(media, "_rename_noreplace", side_effect=jellyfin_rewrites):
            result = media.move_plan(plan)
        self.assertEqual(result["source_removed"], 2)
        self.assertEqual(result["remaining_sources"], [])
        changed = [w for w in result["warnings"] if "changed after verification" in w]
        self.assertTrue(any(tvshow in w for w in changed))
        self.assertTrue(any(episode2 in w for w in changed))
        self.assertIn("Saved by Jellyfin", Path(tvshow).read_text(), "never overwritten")

    def test_retry_accepts_equivalent_existing_episode_nfo(self):
        videos = [self.file("Show.S01E01.mkv"), self.file("Show.S01E02.mkv")]
        plan = self.plan(videos, metadata=self.episodes_meta())
        episode1 = Path(plan["nfo"][1]["path"])
        episode1.parent.mkdir(parents=True)
        jellyfin = ('<?xml version="1.0" encoding="utf-8" standalone="yes"?>\n<episodedetails>\n'
                    '  <title>Pilot (localized)</title>\n  <uniqueid type="tmdb" default="true">9001</uniqueid>\n'
                    '  <tmdbid>9001</tmdbid>\n  <uniqueid type="tvrage">x y</uniqueid>\n'
                    '  <season>1</season>\n  <episode>01</episode>\n  <dateadded>2026-12-01</dateadded>\n'
                    '</episodedetails>\n')
        episode1.write_text(jellyfin)
        result = media.move_plan(plan)
        self.assertEqual(result["source_removed"], 2)
        self.assertEqual(episode1.read_text(), jellyfin)
        self.assertTrue(any("equivalent" in w for w in result["warnings"]))

    def test_non_equivalent_existing_nfo_still_conflicts(self):
        videos = [self.file("Show.S01E01.mkv")]
        plan = self.plan(videos, metadata=self.episodes_meta())
        episode1 = Path(plan["nfo"][1]["path"])
        episode1.parent.mkdir(parents=True)
        for content in ("<episodedetails><uniqueid type='tmdb'>9001</uniqueid><season>1</season><episode>2</episode></episodedetails>",
                        "<episodedetails><uniqueid type='tmdb'>7777</uniqueid><season>1</season><episode>1</episode></episodedetails>",
                        "<movie><season>1</season><episode>1</episode></movie>", "not xml"):
            with self.subTest(content=content[:40]):
                episode1.write_text(content)
                with self.assertRaisesRegex(ValueError, "Conflicting existing metadata"):
                    media.move_plan(plan)
                self.assertTrue(Path(videos[0]).exists())
                self.assertEqual(episode1.read_text(), content)

    def test_existing_equivalent_movie_nfo_does_not_block_preview(self):
        video = self.file("Film.mkv")
        meta = {"Name": "Film", "ProductionYear": 2001, "ProviderIds": {"Tmdb": "55", "Imdb": "tt55"}}
        plan = self.plan([video], "movie", meta)
        nfo = Path(plan["nfo"][0]["path"])
        nfo.parent.mkdir()
        nfo.write_text("<movie><title>Jellyfin film</title><uniqueid type='tmdb'>55</uniqueid></movie>")
        plan = self.plan([video], "movie", meta)
        result = media.move_plan(plan)
        self.assertEqual(result["moved"], 1)
        self.assertIn("Jellyfin film", nfo.read_text())


class SeriesFolderTests(_Fixture):
    def test_folder_name_provider_tag_is_reused_without_nfo(self):
        existing = self.output / "示例剧 (2020) [tmdbid-123]"
        existing.mkdir()
        plan = self.plan([self.file("Show.S01E01.mkv")])
        self.assertEqual(plan["output_dir"], str(existing))
        other = self.output / "Another [tmdbid-999]"
        other.mkdir()
        self.assertEqual(self.plan([self.file("Show.S01E02.mkv")])["output_dir"], str(existing))

    def test_tvdb_and_imdb_folder_tags_and_no_match_creates_new_folder(self):
        meta = {"Name": "Tagged", "ProviderIds": {"Tvdb": "77"}}
        tagged = self.output / "Tagged Old Name [tvdbid-77]"
        tagged.mkdir()
        self.assertEqual(self.plan([self.file("Show.S01E01.mkv")], metadata=meta)["output_dir"], str(tagged))
        meta = {"Name": "Fresh", "ProviderIds": {"Imdb": "tt42"}}
        plan = self.plan([self.file("Show.S01E02.mkv")], metadata=meta)
        self.assertEqual(Path(plan["output_dir"]).name, "Fresh")
        (self.output / "Fresh Old {imdb-tt42}").mkdir()
        self.assertEqual(Path(self.plan([self.file("Show.S01E03.mkv")], metadata=meta)["output_dir"]).name, "Fresh Old {imdb-tt42}")

    def test_tmdb_match_with_other_id_conflict_warns(self):
        existing = self.output / "Show [tmdbid-123] [tvdbid-1]"
        existing.mkdir()
        plan = self.plan([self.file("Show.S01E01.mkv")], metadata=dict(self.meta, ProviderIds={"Tmdb": "123", "Tvdb": "2"}))
        self.assertEqual(plan["output_dir"], str(existing))
        self.assertTrue(any("tvdb" in w for w in plan["warnings"]))

    def test_jellyfin_library_path_is_reused(self):
        library = self.output / "Library Folder Without Tags"
        library.mkdir()
        meta = dict(self.meta, SeriesPaths=[str(library)])
        plan = self.plan([self.file("Show.S01E01.mkv")], metadata=meta)
        self.assertEqual(plan["output_dir"], str(library))
        self.assertTrue(plan["files"][0]["destination"].startswith(str(library / "Season 01") + "/"))
        # The plan is reproducible from its stored metadata (move_plan rebuild).
        self.assertEqual(plan["metadata"]["SeriesPaths"], [str(library)])
        result = media.move_plan(plan)
        self.assertEqual(result["moved"], 1)

    def test_jellyfin_path_outside_root_or_raw_release_is_refused(self):
        outside = self.base / "anime" / "Example Show"
        outside.mkdir(parents=True)
        raw = self.output / "Example.Show.2020.1080p.WEB-DL"
        raw.mkdir()
        meta = dict(self.meta, SeriesPaths=[str(outside), str(raw)])
        plan = self.plan([self.file("Show.S01E01.mkv")], metadata=meta)
        self.assertEqual(Path(plan["output_dir"]).name, "Example Show (2020) [tmdbid-123]")
        self.assertTrue(any("outside the output root" in w for w in plan["warnings"]))
        self.assertTrue(any("raw release" in w for w in plan["warnings"]))

    def test_more_than_one_matching_series_folder_is_refused(self):
        first = self.output / "First"
        second = self.output / "Second [tmdbid-123]"
        first.mkdir()
        second.mkdir()
        meta = dict(self.meta, SeriesPaths=[str(first)])
        with self.assertRaisesRegex(ValueError, "Multiple series directories"):
            self.plan([self.file("Show.S01E01.mkv")], metadata=meta)

    def test_jellyfin_folder_with_conflicting_nfo_is_refused(self):
        library = self.output / "Library"
        library.mkdir()
        (library / "tvshow.nfo").write_text("<tvshow><uniqueid type='tmdb'>999</uniqueid></tvshow>")
        with self.assertRaises(ValueError):
            self.plan([self.file("Show.S01E01.mkv")], metadata=dict(self.meta, SeriesPaths=[str(library)]))


class SeasonFolderTests(_Fixture):
    def series(self):
        folder = self.output / "Example Show (2020) [tmdbid-123]"
        folder.mkdir()
        return folder

    def test_existing_season_variants_are_reused(self):
        folder = self.series()
        for name in ("Season 1", "S02", "Specials"):
            (folder / name).mkdir()
        plan = self.plan([self.file("Show.S01E01.mkv"), self.file("Show.S02E03.mkv"), self.file("Show.S00E01.mkv"),
                          self.file("Show.S03E01.mkv")])
        parents = {(item["season"], Path(item["destination"]).parent.name) for item in plan["files"]}
        self.assertEqual(parents, {(1, "Season 1"), (2, "S02"), (0, "Specials"), (3, "Season 03")})
        media.move_plan(plan)
        self.assertEqual(sorted(p.name for p in folder.iterdir() if p.is_dir()),
                         ["S02", "Season 03", "Season 1", "Specials"])

    def test_canonical_folder_wins_and_ambiguous_variants_are_refused(self):
        folder = self.series()
        (folder / "Season 1").mkdir()
        (folder / "Season 01").mkdir()
        (folder / "Season 2").mkdir()
        (folder / "S2").mkdir()
        plan = self.plan([self.file("Show.S01E01.mkv")])
        self.assertEqual(Path(plan["files"][0]["destination"]).parent.name, "Season 01")
        with self.assertRaisesRegex(ValueError, "season 2"):
            self.plan([self.file("Show.S02E01.mkv")])


class EpisodeSanitisingTests(_Fixture):
    def test_sanitize_truncates_drops_and_skips(self):
        long_title = "很长的中文分集标题" * 10
        clean = media.sanitize_episode_metadata({"Name": long_title + "\x01", "Overview": "x" * 200000,
            "ParentIndexNumber": 1, "IndexNumber": 2, "ProductionYear": 99, "PremiereDate": "not a date",
            "ProviderIds": {"Tmdb": "1", "Imdb": "bad id!", "Tvdb": None, "tmdb": "2"}})
        self.assertLessEqual(len(clean["Name"].encode()), 160)
        self.assertTrue(long_title.startswith(clean["Name"]))
        self.assertEqual(len(clean["Overview"].encode()), 100000)
        self.assertEqual(clean["ProviderIds"], {"Tmdb": "1"})
        self.assertIsNone(clean["ProductionYear"])
        self.assertIsNone(clean["PremiereDate"])
        self.assertIsNone(media.sanitize_episode_metadata({"ParentIndexNumber": 150, "IndexNumber": 1}))
        self.assertIsNone(media.sanitize_episode_metadata({"ParentIndexNumber": 1, "IndexNumber": 0}))

    def test_long_cjk_title_in_library_episode_does_not_fail_plan(self):
        episodes = [media.sanitize_episode_metadata(e) for e in (
            {"Name": "超长标题" * 30, "ParentIndexNumber": 2, "IndexNumber": 9, "ProviderIds": {"Tmdb": "x y"}},
            {"Name": "第一集" * 60, "ParentIndexNumber": 1, "IndexNumber": 1, "ProviderIds": {"Tmdb": "501"}})]
        plan = self.plan([self.file("Show.S01E01.mkv")], metadata=dict(self.meta, Episodes=episodes))
        tree = ET.fromstring(plan["nfo"][1]["content"])
        self.assertTrue(tree.findtext("title").startswith("第一集"))
        self.assertEqual(tree.find("uniqueid[@type='tmdb']").text, "501")


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.svc = _load_service("service_review3")
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.addCleanup(self.tmp.cleanup)
        self.output = Path(self.tmp.name) / "shows"
        self.output.mkdir()
        self.core = types.SimpleNamespace()

    def jellyfin(self, series, episodes):
        calls = []

        async def request(core, method, endpoint, **kwargs):
            calls.append((method, endpoint, kwargs))
            if method == "POST":
                return [{"Name": "Show", "ProviderIds": {"Tmdb": "123", "Tvdb": "456"}}]
            if endpoint == "/Items":
                return {"Items": series, "TotalRecordCount": len(series)}
            if endpoint.startswith("/Shows/"):
                return {"Items": episodes, "TotalRecordCount": len(episodes)}
            raise AssertionError(endpoint)
        return calls, patch.object(self.svc, "_jellyfin_request", request)

    def test_map_library_path(self):
        self.assertEqual(self.svc.map_library_path("/shows/Show (2020)", "/shows"), "/shows/Show (2020)")
        self.assertEqual(self.svc.map_library_path("/show/Show/", "/shows"), "/shows/Show")
        for value, root in (("/movies/Film", "/shows"), ("/shows", "/shows"), ("/shows/../etc", "/shows"),
                            ("/media/anime/Show", "/shows"), ("/shows/Other/Show", "/shows/TV"), ("relative", "/shows"),
                            ("/shows/a\x00b", "/shows"), ("", "/shows")):
            with self.subTest(value=value):
                self.assertIsNone(self.svc.map_library_path(value, root))

    async def test_series_path_requested_mapped_and_outside_root_refused(self):
        series = [{"Id": "a", "ProviderIds": {"Tmdb": "123"}, "Path": "/jf/shows/Show Canonical"},
                  {"Id": "b", "ProviderIds": {"Tmdb": "123", "Tvdb": "999"}, "Path": "/media/anime/Show"},
                  {"Id": "c", "ProviderIds": {"Tmdb": "777"}, "Path": "/jf/shows/Unrelated"}]
        calls, jf = self.jellyfin(series, [])
        with jf, patch.object(self.svc, "LIBRARY_SHOWS_MAP", {"/jf/shows": str(self.output)}):
            result = await self.svc.metadata_details(self.core, {"Name": "Show", "ProviderIds": {"Tmdb": "123"}}, "tv",
                                                     output_root=str(self.output))
        items = next(kw for method, endpoint, kw in calls if endpoint == "/Items")
        self.assertIn("Path", items["params"]["Fields"].split(","))
        self.assertEqual(result["SeriesPaths"], [str(self.output / "Show Canonical")])
        self.assertTrue(any("/media/anime/Show" in w for w in result["Warnings"]))
        self.assertTrue(any("tvdb" in w for w in result["Warnings"]))
        (self.output / "Show Canonical").mkdir()
        video = Path(self.tmp.name) / "dl" / "Show.S01E01.mkv"
        video.parent.mkdir()
        video.write_bytes(b"x")
        plan = media.build_plan([str(video)], result, "tv", str(self.output), [str(video.parent)])
        self.assertEqual(plan["output_dir"], str(self.output / "Show Canonical"))

    async def test_episode_records_are_sanitised_individually(self):
        episodes = [{"Name": "非常长的中文标题" * 20, "ParentIndexNumber": 1, "IndexNumber": 1,
                     "ProviderIds": {"Tmdb": "11", "Imdb": "not valid!"}, "Overview": "简介"},
                    {"Name": "Out of range", "ParentIndexNumber": 1, "IndexNumber": 5000},
                    {"Name": "Bad id only", "ParentIndexNumber": 1, "IndexNumber": 2, "ProviderIds": {"Tvdb": "a b"}}]
        _, jf = self.jellyfin([{"Id": "a", "ProviderIds": {"Tmdb": "123"}}], episodes)
        with jf:
            result = await self.svc.metadata_details(self.core, {"Name": "Show", "ProviderIds": {"Tmdb": "123"}}, "tv")
        self.assertEqual([(e["ParentIndexNumber"], e["IndexNumber"]) for e in result["Episodes"]], [(1, 1), (1, 2)])
        self.assertLessEqual(len(result["Episodes"][0]["Name"].encode()), 160)
        self.assertEqual(result["Episodes"][0]["ProviderIds"], {"Tmdb": "11"})
        self.assertEqual(result["Episodes"][1]["ProviderIds"], {})
        self.assertTrue(any("跳过 1" in w for w in result["Warnings"]))
        media._metadata(result)  # the whole record set now validates strictly

    def test_identity_rule_is_shared(self):
        cases = [({"Tmdb": "1", "Tvdb": "2"}, {"tmdb": "1", "tvdb": "3"}, True),
                 ({"Tmdb": "1"}, {"Tmdb": "2", "Tvdb": "2"}, False),
                 ({"Tvdb": "2", "Imdb": "tt1"}, {"tvdb": "2", "imdb": "tt9"}, False),
                 ({"Imdb": "tt1"}, {"Tvdb": "5"}, False), ({"Tvdb": "5"}, {"tvdb": "5"}, True)]
        for left, right, expected in cases:
            with self.subTest(left=left, right=right):
                self.assertEqual(self.svc._same_provider(left, right), expected)
                self.assertEqual(media.provider_match(left, right)[0], expected)

    async def test_preview_passes_output_root_and_shows_service_warnings(self):
        context = {"client": "qbittorrent", "task_id": "abc", "signature": [], "files": ["/x"], "source_roots": ["/x"]}
        self.svc.SEARCHES["s"] = {"context": context, "candidates": [{"Name": "Show", "ProviderIds": {"Tmdb": "1"}}],
                                  "kind": "tv", "created": time.monotonic()}
        fake = types.ModuleType("normal_media")
        stored = {"output_dir": "/shows/Show", "files": [], "warnings": ["plan warning"]}
        fake.build_plan = Mock(return_value=stored)
        details = AsyncMock(return_value={"Name": "Show", "Warnings": ["service warning"]})
        self.core.get_settings = AsyncMock(return_value={})
        with patch.dict(sys.modules, {"normal_media": fake}), \
                patch.object(self.svc, "_unchanged", AsyncMock(return_value=context)), \
                patch.object(self.svc, "metadata_details", details), \
                patch.object(self.svc, "_output_root", return_value="/shows"):
            preview = await self.svc.preview(self.core, "abc", "s", 0)
        self.assertEqual(details.call_args.kwargs["output_root"], "/shows")
        self.assertEqual(preview["warnings"], ["plan warning", "service warning"])
        self.assertEqual(self.svc.PREVIEWS[preview["preview_token"]]["plan"]["warnings"], ["plan warning"])


class SuccessResultTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.svc = _load_service("service_review3_success")
        self.core = types.SimpleNamespace(get_settings=AsyncMock(return_value={}),
                                          qbittorrent_api=AsyncMock(return_value={"ok": True}),
                                          list_tasks=AsyncMock(return_value=[]))
        self.fake = types.ModuleType("normal_media")

    async def run_job(self, client, paused, settings=None):
        context = {"client": client, "task_id": "abc", "signature": [], "files": [], "source_roots": []}
        item = {"context": context, "created": time.monotonic(), "output": "/shows", "kind": "tv", "metadata": {}, "plan": {}}
        self.fake.move_plan = Mock(return_value={"moved": 1, "source_removed": 1, "warnings": []})
        self.core.get_settings = AsyncMock(return_value=settings or {})
        self.svc.JOBS["j"] = {"status": "running", "result": None, "error": None}
        with patch.dict(sys.modules, {"normal_media": self.fake}), \
                patch.object(self.svc, "_stop_for_move", AsyncMock(return_value=paused)), \
                patch.object(self.svc, "_unchanged", AsyncMock(return_value=context)), \
                patch.object(self.svc, "_poster", AsyncMock(return_value=None)), \
                patch.object(self.svc, "_output_root", return_value="/shows"), \
                patch.object(self.svc, "_remove_record_after_move", AsyncMock()):
            await self.svc._run(self.core, item, "j", (client, "abc"))
        return self.svc.job_status("j")

    async def test_success_reports_paused_task_that_must_not_resume(self):
        status = await self.run_job("qbittorrent", True)
        self.assertEqual(status["status"], "done")
        state = status["result"]["downloader_task"]
        self.assertEqual(set(state), {"paused_for_move", "kept_paused", "reason"})
        self.assertTrue(state["paused_for_move"])
        self.assertTrue(state["kept_paused"])
        self.assertIn("重新下载", state["reason"])
        self.assertNotIn("torrents/resume", [c.args[0] for c in self.core.qbittorrent_api.await_args_list])

    async def test_success_variants(self):
        state = (await self.run_job("qbittorrent", False))["result"]["downloader_task"]
        self.assertEqual((state["paused_for_move"], state["kept_paused"]), (False, True))
        state = (await self.run_job("aria2", None))["result"]["downloader_task"]
        self.assertEqual((state["paused_for_move"], state["kept_paused"]), (False, False))
        status = await self.run_job("qbittorrent", True, {"scrape_remove_task_after_success": True})
        self.assertTrue(status["result"]["task_record_removed"])
        self.assertFalse(status["result"]["downloader_task"]["kept_paused"])


if __name__ == "__main__":
    unittest.main()

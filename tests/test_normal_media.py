"""Synthetic, stdlib-only tests; never operate on the media libraries."""
import errno
import importlib
import json
import os
from pathlib import Path
import tempfile
import concurrent.futures
import fcntl
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

try:
    media = importlib.import_module("normal_media")
except ModuleNotFoundError:
    media = None


class NormalMediaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.source = self.base / "downloads"
        self.output = self.base / "library"
        self.source.mkdir()
        self.output.mkdir()
        self.meta = {"Name": "Example Show", "ProductionYear": 2020,
                     "ProviderIds": {"Tmdb": "123", "Tvdb": "456"},
                     "Overview": "A <story> & friends.",
                     "ImageUrl": "https://example.invalid/poster.jpg"}

    def file(self, name, data=b"synthetic video\x00bytes"):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)

    def plan(self, files, kind="tv", metadata=None):
        return media.build_plan(files, metadata or self.meta, kind,
                                str(self.output), [str(self.source)])

    def test_samples_directory_remains_visible_with_exact_parent_authorization(self):
        video = self.file('Show.Complete/Season 01/Show.S01E01.mkv')
        sample = self.file('Show.Complete/Samples/Show.S01E02.mkv')
        plan = media.build_plan([video, sample], self.meta, 'tv', str(self.output), [str(Path(video).parent), str(Path(sample).parent)])
        self.assertEqual([item['source'] for item in plan['files']], [video])
        self.assertEqual(plan['skipped'], [{'source': sample, 'reason': 'sample_or_trailer'}])

    def test_query_infers_release_title_year_and_kind(self):
        self.assertIsNotNone(media, "normal_media module must be implemented")
        cases = [
            ("The.Show.2020.S02E03.1080p.WEB-DL.x265-GRP", [],
             {"kind": "tv", "title": "The Show", "year": 2020}),
            ("A.Movie.1999.2160p.BluRay.mkv", [],
             {"kind": "movie", "title": "A Movie", "year": 1999}),
            ("Example.Show.S02.COMPLETE", [],
             {"kind": "tv", "title": "Example Show", "year": None}),
            ("Example Show", ["Example.Show.1x02.mkv"],
             {"kind": "tv", "title": "Example Show", "year": None}),
            ("1917.2019.1080p.mkv", [],
             {"kind": "movie", "title": "1917", "year": 2019}),
        ]
        for name, filenames, expected in cases:
            with self.subTest(name=name):
                self.assertEqual(media.infer_media_query(name, filenames), expected)

    def test_exact_single_file_source_in_library_root_does_not_authorize_root(self):
        video = self.output / 'Raw.Movie.2020.mkv'
        video.write_bytes(b'synthetic movie')
        sibling = self.output / 'do-not-touch.mkv'
        sibling.write_bytes(b'unrelated')
        plan = media.build_plan([str(video)], self.meta, 'movie', str(self.output), [str(video)])
        result = media.execute_plan(plan)
        self.assertGreater(result['verified'], 0)
        self.assertEqual(video.read_bytes(), b'synthetic movie')
        self.assertEqual(sibling.read_bytes(), b'unrelated')
        self.assertEqual(len(plan['files']), 1)
        with self.assertRaises(ValueError):
            media.build_plan([str(sibling)], self.meta, 'movie', str(self.output), [str(video)])

    def test_movie_plan_is_exact_serializable_and_nfo_escaped(self):
        self.assertTrue(hasattr(media, "build_plan"), "build_plan must exist")
        video = self.file("A.Movie.2020.1080p.mkv")
        self.file("not-supplied.mp4")
        plan = self.plan([video], kind="movie")
        self.assertEqual(plan["output_dir"], str(self.output / "Example Show (2020) [tmdbid-123]"))
        self.assertEqual(plan["files"], [{"source": video, "destination": str(Path(plan["output_dir"]) / "Example Show (2020).mkv")}])
        self.assertEqual(plan["provider_ids"], {"tmdb": "123", "tvdb": "456"})
        self.assertEqual(json.loads(json.dumps(plan)), plan)
        tree = ET.fromstring(plan["nfo"][0]["content"])
        self.assertEqual(tree.tag, "movie")
        self.assertEqual(tree.findtext("plot"), self.meta["Overview"])
        self.assertEqual(tree.find("uniqueid[@type='tmdb']").text, "123")
        self.assertEqual(list(self.output.iterdir()), [], "planning must not write")

    def test_tv_seasons_and_subtitles_share_one_series_directory(self):
        sources = [self.file("Show.S01E01.mkv"), self.file("Show.S01E02.mkv"),
                   self.file("Show.2x01.mp4"), self.file("Season 02/Show.E02.mkv"),
                   self.file("Show.S01E01.en.forced.srt", b"subtitles")]
        plan = self.plan(sources)
        self.assertEqual(len(plan["files"]), 5)
        self.assertEqual(len(plan["nfo"]), 5)
        self.assertEqual([(f["season"], f["episode"]) for f in plan["files"] if Path(f["source"]).suffix in {".mkv", ".mp4"}], [(2, 2), (2, 1), (1, 1), (1, 2)])
        for item in plan["files"]:
            self.assertIn(f"Season {item['season']:02}", item["destination"])

        subtitle = next(f for f in plan["files"] if f["source"].endswith(".srt"))
        self.assertTrue(subtitle["destination"].endswith("Example Show - S01E01.en.forced.srt"))
        for item in plan["nfo"]:
            tree = ET.fromstring(item["content"])
            if tree.tag == "episodedetails":
                self.assertIsNone(tree.find("uniqueid"), "Series IDs are not episode IDs")
                self.assertIsNotNone(tree.find("season"))

    def test_episode_ambiguity_is_rejected_not_silently_numbered(self):
        for name in ("Show.S01E01E02.mkv", "Show.S01E01-E02.mkv", "Show.S01E01-02.mkv", "Show.1x02x03.mkv", "Show.S01E01.S01E02.mkv", "Special.mkv", "Season 01/01.mkv", "Season 02/Show.S01E01.mkv", "Show.S01E00.mkv"):
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    self.plan([self.file(name)])
        plan = self.plan([self.file("Show.S00E01.mkv")])
        self.assertEqual(plan["files"][0]["season"], 0)
        self.assertEqual(plan["files"][0]["episode"], 1)

    def test_incomplete_samples_trailers_and_unsupplied_files_excluded(self):
        video = self.file("Movie.2020.mkv")
        others = [self.file(p) for p in ("Samples/Movie.mkv", "movie-trailer.mp4", "x.mkv.part", "x.mp4.!qB", "x.mkv.aria2", "x.mkv.crdownload", "x.mkv.gopeed", "random.srt", "notes.txt")]
        self.file("Movie.2020.en.srt")
        plan = self.plan([video] + others, "movie")
        self.assertEqual([f["source"] for f in plan["files"]], [video])
        self.assertEqual(len(plan["skipped"]), len(others))
        with self.assertRaises(ValueError):
            self.plan([video, self.file("Other.Movie.mkv")], "movie")
        with self.assertRaises(ValueError):
            self.plan([video, self.file("Movie.2020.mkv.aria2")], "movie")
        with self.assertRaises(ValueError):
            self.plan([self.file("Show.S01E01.a.mkv"), self.file("Show.S01E01.b.mkv")])

    def test_source_boundaries_and_symlinks_are_rejected(self):
        good = self.file("Movie.mkv")
        escaped = self.base / "outside.mkv"
        escaped.write_bytes(b"outside")
        linked_file = self.source / "linked.mkv"
        linked_file.symlink_to(good)
        linked_dir = self.source / "linked-dir"
        linked_dir.symlink_to(self.source, target_is_directory=True)
        for path in (str(escaped), str(self.source) + "/../outside.mkv", "relative.mkv", "/", str(self.source), str(linked_file), str(linked_dir / "Movie.mkv")):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    self.plan([path], "movie")
        for roots in (["/"], [str(self.output)], []):
            with self.subTest(roots=roots):
                with self.assertRaises(ValueError):
                    media.build_plan([good], self.meta, "movie", str(self.output), roots)
        fake_output = self.base / "symlink-library"
        fake_output.symlink_to(self.output, target_is_directory=True)
        with self.assertRaises(ValueError):
            media.build_plan([good], self.meta, "movie", str(fake_output), [str(self.source)])

    def test_episode_metadata_is_used_only_for_matching_episode(self):
        metadata = dict(self.meta, Episodes=[{
            "Name": "Pilot & Home", "Overview": "The <actual> episode plot.",
            "PremiereDate": "2020-04-05T00:00:00.0000000Z", "ProductionYear": 2020,
            "ParentIndexNumber": 1, "IndexNumber": 1, "ProviderIds": {"Tmdb": "9001"}}])
        plan = self.plan([self.file("Show.S01E01.mkv"), self.file("Show.S01E02.mkv")], metadata=metadata)
        episode = ET.fromstring(plan["nfo"][1]["content"])
        self.assertEqual(episode.findtext("title"), "Pilot & Home")
        self.assertEqual(episode.findtext("plot"), "The <actual> episode plot.")
        self.assertEqual(episode.findtext("aired"), "2020-04-05")
        self.assertEqual(episode.find("uniqueid[@type='tmdb']").text, "9001")
        fallback = ET.fromstring(plan["nfo"][2]["content"])
        self.assertIsNone(fallback.find("plot"))
        self.assertIsNone(fallback.find("uniqueid"))
        self.assertTrue(any("S01E02" in w for w in plan["warnings"]))

    def test_untrusted_metadata_cannot_make_unsafe_names_or_xml(self):
        source = self.file("Movie.mkv")
        for change in ({"ProviderIds": {"Tmdb": "../../escape"}}, {"Name": ".."},
                       {"Name": "bad\x00title"}, {"ProductionYear": "../../year"},
                       {"Overview": "bad\x01xml"}, {"Name": "x" * 300},
                       {"ProviderIds": {"Tmdb": "123", "tmdb": "999"}}):
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    self.plan([source], "movie", dict(self.meta, **change))
        safe = self.plan([source], "movie", {"Name": "A/B: C", "ProviderIds": {}})
        self.assertEqual(safe["title"], "A-B- C")
        self.assertIsNone(safe["year"])

    def test_series_reuse_preserves_compatible_nfo_not_raw_source_folder(self):
        first = self.plan([self.file("Show.S01E01.mkv")])
        canonical = self.output / "Old Series Label"
        canonical.mkdir()
        existing = first["nfo"][0]["content"]
        (canonical / "tvshow.nfo").write_text(existing)
        raw = self.output / "Example.Show.S02.RELEASE"
        raw.mkdir()
        (raw / "tvshow.nfo").write_text(existing)
        video = raw / "Show.S02E01.mkv"
        video.write_bytes(b"raw download")
        metadata = dict(self.meta, Name="Renamed Localized Show", Overview="Enriched overview")
        plan = media.build_plan([str(video)], metadata, "tv", str(self.output), [str(raw)])
        self.assertEqual(plan["output_dir"], str(canonical))
        self.assertEqual(plan["nfo"][0]["content"], existing)
        self.assertEqual(plan["title"], "Example Show")
        self.assertTrue(any("preserv" in w.lower() for w in plan["warnings"]))
        self.assertEqual((raw / "tvshow.nfo").read_text(), existing)
        (canonical / "tvshow.nfo").unlink()
        canonical.rmdir()
        fresh = media.build_plan([str(video)], self.meta, "tv", str(self.output), [str(raw)])
        self.assertEqual(Path(fresh["output_dir"]).name, "Example Show (2020) [tmdbid-123]")
        self.assertFalse(Path(fresh["output_dir"]).exists())

    def test_existing_conflicting_or_unsafe_nfo_is_never_replaceable(self):
        video = self.file("Show.S01E01.mkv")
        plan = self.plan([video])
        folder = Path(plan["output_dir"])
        folder.mkdir()
        nfo = folder / "tvshow.nfo"
        for content in ('<tvshow><uniqueid type="tmdb">999</uniqueid></tvshow>',
                        '<!DOCTYPE tvshow [<!ENTITY x "unsafe">]><tvshow><title>&x;</title></tvshow>',
                        "x" * (256 * 1024 + 1), '<movie><title>Wrong kind</title></movie>'):
            with self.subTest(content=content[:40]):
                nfo.write_text(content)
                with self.assertRaises(ValueError):
                    self.plan([video])
                self.assertEqual(nfo.read_text(), content)

    def test_execute_hardlinks_originals_and_is_idempotent(self):
        self.assertTrue(hasattr(media, "execute_plan"), "execute_plan must exist")
        for kind, name in (("movie", "Film.mkv"), ("tv", "Show.S01E01.mkv")):
            with self.subTest(kind=kind):
                metadata = dict(self.meta, Name=kind)
                video = self.file(name)
                subtitle = self.file(str(Path(name).with_suffix(".en.srt")), b"subtitle bytes")
                plan = self.plan([video, subtitle], kind, metadata)
                first = media.execute_plan(plan)
                self.assertEqual(first["linked"], 2)
                self.assertEqual(first["copied"], 0)
                self.assertEqual(first["verified"], len(plan["files"]) + len(plan["nfo"]))
                self.assertEqual(first["output_dir"], plan["output_dir"])
                for item in plan["files"]:
                    self.assertTrue(os.path.samefile(item["source"], item["destination"]))
                    self.assertEqual(Path(item["source"]).read_bytes(), Path(item["destination"]).read_bytes())
                for item in plan["nfo"]:
                    self.assertEqual(Path(item["path"]).read_text(), item["content"])
                second = media.execute_plan(json.loads(json.dumps(plan)))
                self.assertEqual(second["linked"], 0)
                self.assertEqual(second["copied"], 0)
                self.assertEqual(second["existing"], len(plan["files"]) + len(plan["nfo"]))
                self.assertEqual(first["verified"], second["verified"])

    def test_all_conflicts_are_preflighted_before_any_writes(self):
        for conflict_kind in ("video", "episode_nfo", "symlink_parent", "symlink_destination"):
            with self.subTest(conflict_kind=conflict_kind):
                metadata = dict(self.meta, Name=conflict_kind, ProviderIds={"Tmdb": conflict_kind})
                plan = self.plan([self.file("Show.S01E01.mkv"), self.file("Show.S02E01.mkv")], metadata=metadata)
                target = Path(plan["files"][1]["destination"])
                target.parent.mkdir(parents=True)
                if conflict_kind == "video":
                    target.write_bytes(b"user original video")
                elif conflict_kind == "episode_nfo":
                    target = target.with_suffix(".nfo")
                    target.write_bytes(b"<episodedetails><title>User NFO</title></episodedetails>")
                elif conflict_kind == "symlink_parent":
                    target.parent.rmdir()
                    target.parent.symlink_to(self.source, target_is_directory=True)
                else:
                    target.symlink_to(plan["files"][1]["source"])
                before = {str(p): p.read_bytes() for p in Path(plan["output_dir"]).rglob("*") if p.is_file() and not p.is_symlink()}
                with self.assertRaises(ValueError):
                    media.execute_plan(plan)
                self.assertFalse(Path(plan["files"][0]["destination"]).exists())
                self.assertFalse((Path(plan["output_dir"]) / "tvshow.nfo").exists())
                for path, content in before.items():
                    self.assertEqual(Path(path).read_bytes(), content)

    def test_cross_device_copy_fallback_is_complete_exclusive_and_repeatable(self):
        video = self.file("Movie.mkv", b"synthetic cross-device video" * 1000)
        plan = self.plan([video], "movie")
        original_link = os.link
        def cross_device(src, dst, **kwargs):
            if not str(src).startswith(".normal-media-"):
                raise OSError(errno.EXDEV, "synthetic cross-device boundary")
            return original_link(src, dst, **kwargs)
        with mock.patch.object(media.os, "link", side_effect=cross_device):
            result = media.execute_plan(plan)
        target = Path(plan["files"][0]["destination"])
        self.assertEqual(result["copied"], 1)
        self.assertEqual(result["linked"], 0)
        self.assertEqual(target.read_bytes(), Path(video).read_bytes())
        self.assertFalse(os.path.samefile(video, target))
        self.assertEqual(media.execute_plan(plan)["existing"], 2)
        self.assertEqual(list(self.output.rglob("*.tmp")), [])

    def test_failed_copy_or_late_apply_rolls_back_only_our_outputs(self):
        self.assertTrue(hasattr(media, "ExecutionError"), "Failures need explicit partial-result reporting")
        video = self.file("Movie.mkv", b"x" * (2 * 1024 * 1024))
        plan = self.plan([video], "movie")
        original_link, original_pread = os.link, os.pread
        def cross_device(src, dst, **kwargs):
            if not str(src).startswith(".normal-media-"):
                raise OSError(errno.EXDEV, "cross device")
            return original_link(src, dst, **kwargs)
        def read_failure(fd, size, offset):
            if offset:
                raise OSError(errno.EIO, "synthetic failed read")
            return original_pread(fd, size, offset)
        with mock.patch.object(media.os, "link", side_effect=cross_device), mock.patch.object(media.os, "pread", side_effect=read_failure):
            with self.assertRaises(media.ExecutionError) as caught:
                media.execute_plan(plan)
        self.assertEqual(caught.exception.result["verified"], 0)
        self.assertFalse(Path(plan["files"][0]["destination"]).exists())
        self.assertTrue(Path(video).exists())
        self.assertEqual(list(self.output.rglob("*.tmp")), [])
        tv = self.plan([self.file("Show.S01E01.mkv"), self.file("Show.S01E02.mkv")])
        def late_failure(src, dst, **kwargs):
            if str(src) == "Show.S01E02.mkv":
                raise OSError(errno.EIO, "synthetic late failure")
            return original_link(src, dst, **kwargs)
        with mock.patch.object(media.os, "link", side_effect=late_failure):
            with self.assertRaises(media.ExecutionError) as caught:
                media.execute_plan(tv)
        self.assertEqual(caught.exception.result["rolled_back"], 1)
        self.assertTrue(all(not Path(item["destination"]).exists() for item in tv["files"]))
        self.assertTrue(all(Path(item["source"]).exists() for item in tv["files"]))

    def test_poster_is_bounded_jpeg_and_never_overwrites(self):
        video = self.file("Movie.mkv")
        plan = self.plan([video], "movie")
        for data in (b"", b"<html>error</html>", b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff" + b"x" * (10 * 1024 * 1024)):
            with self.subTest(size=len(data)):
                with self.assertRaises(ValueError):
                    media.execute_plan(plan, poster_bytes=data)
                self.assertFalse(Path(plan["output_dir"]).exists())
        # This fixture tests the documented JPEG-magic gate, not an image decoder.
        jpeg = b"\xff\xd8\xff\xe0" + b"synthetic jpeg body" + b"\xff\xd9"
        result = media.execute_plan(plan, poster_bytes=jpeg)
        poster = Path(plan["output_dir"]) / "poster.jpg"
        self.assertEqual(poster.read_bytes(), jpeg)
        self.assertEqual(result["poster_written"], 1)
        self.assertEqual(result["verified"], 3)
        self.assertEqual(media.execute_plan(plan, poster_bytes=jpeg)["existing"], 3)
        # A different existing poster is kept (never overwritten) with a warning.
        kept = media.execute_plan(plan, poster_bytes=jpeg[:-2] + b"other\xff\xd9")
        self.assertTrue(kept["poster_preserved_existing"])
        self.assertTrue(any("poster" in w.lower() for w in kept["warnings"]))
        self.assertEqual(kept["poster_written"], 0)
        self.assertEqual(poster.read_bytes(), jpeg)


    def test_plan_tampering_and_changed_sources_fail_before_writes(self):
        video = self.file("Movie.mkv")
        original = self.plan([video], "movie")
        for field in ("destination", "nfo", "source_state", "output_dir"):
            plan = json.loads(json.dumps(original))
            if field == "destination":
                plan["files"][0][field] = str(self.base / "outside.mkv")
            elif field == "nfo":
                plan["nfo"][0]["content"] = "<movie><title>Forged</title></movie>"
            elif field == "source_state":
                plan["source_state"][video][2] = 999999
            else:
                plan[field] = str(self.base)
            with self.subTest(field=field), self.assertRaises(ValueError):
                media.execute_plan(plan)
            self.assertEqual(list(self.output.iterdir()), [])
        Path(video).write_bytes(b"changed source after preview")
        with self.assertRaises(ValueError):
            media.execute_plan(original)
        target = self.base / "outside.mkv"
        target.write_bytes(b"external original")
        Path(video).unlink()
        Path(video).symlink_to(target)
        with self.assertRaises(ValueError):
            media.execute_plan(original)
        self.assertEqual(list(self.output.iterdir()), [])

    def test_atomic_commit_does_not_clobber_a_racing_file(self):
        video = self.file("Movie.mkv")
        plan = self.plan([video], "movie")
        original_link = os.link
        def race(src, dst, **kwargs):
            if str(dst).endswith(".mkv"):
                fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=kwargs["dst_dir_fd"])
                with os.fdopen(fd, "wb") as stream:
                    stream.write(b"external racing original")
            return original_link(src, dst, **kwargs)
        with mock.patch.object(media.os, "link", side_effect=race):
            with self.assertRaises(media.ExecutionError):
                media.execute_plan(plan)
        self.assertEqual(Path(plan["files"][0]["destination"]).read_bytes(), b"external racing original")
        self.assertEqual(list(self.output.rglob("*.tmp")), [])
        self.assertEqual(Path(video).read_bytes(), b"synthetic video\x00bytes")

    def test_multiple_season_applies_reuse_series_and_preserve_originals(self):
        first = self.plan([self.file("Release1/Show.S01E01.mkv"), self.file("Release1/Show.S01E02.mkv")])
        media.execute_plan(first)
        existing_nfo = Path(first["nfo"][0]["path"]).read_bytes()
        second = self.plan([self.file("Release2/Show.S02E01.mkv")], metadata=dict(self.meta, Name="New Localized Name", Overview="Richer overview"))
        self.assertEqual(first["output_dir"], second["output_dir"])
        media.execute_plan(second)
        self.assertEqual(Path(first["nfo"][0]["path"]).read_bytes(), existing_nfo)
        self.assertEqual(len(list(self.output.rglob("*.mkv"))), 3)
        self.assertTrue(all(Path(item["source"]).exists() for item in first["files"] + second["files"]))

    def test_same_output_root_lock_blocks_threads_and_processes(self):
        plan = self.plan([self.file("Movie.mkv")], "movie")
        fd = os.open(self.output, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            ready = threading.Event()
            def run():
                ready.set()
                return media.execute_plan(plan)
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(run)
                self.assertTrue(ready.wait(2))
                time.sleep(0.05)
                self.assertFalse(first.done())
                self.assertFalse(Path(plan["output_dir"]).exists())
                fcntl.flock(fd, fcntl.LOCK_UN)
                self.assertEqual(first.result(timeout=5)["linked"], 1)
                results = list(pool.map(lambda _: media.execute_plan(plan), range(2)))
                self.assertTrue(all(result["existing"] == 2 for result in results))
            fcntl.flock(fd, fcntl.LOCK_EX)
            code = "import json,sys,normal_media; p=json.loads(sys.stdin.readline()); print('ready',flush=True); print(json.dumps(normal_media.execute_plan(p)),flush=True)"
            child = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                child.stdin.write(json.dumps(plan) + "\n")
                child.stdin.flush()
                self.assertEqual(child.stdout.readline().strip(), "ready")
                time.sleep(0.05)
                self.assertIsNone(child.poll())
                fcntl.flock(fd, fcntl.LOCK_UN)
                stdout, stderr = child.communicate(timeout=5)
                self.assertEqual(child.returncode, 0, stderr)
                self.assertEqual(json.loads(stdout)["existing"], 2)
            finally:
                if child.poll() is None:
                    child.kill()
                    child.communicate()
        finally:
            os.close(fd)

    def test_conflicting_shared_series_ids_are_not_a_new_series(self):
        first = self.plan([self.file("Show.S01E01.mkv")])
        media.execute_plan(first)
        metadata = dict(self.meta, Name="Changed title", ProviderIds={"Tmdb": "123", "Tvdb": "999"})
        # Review 3 identity rule (shared with the service): when both sides
        # carry TMDB it alone decides; other-ID conflicts only warn.
        second = self.plan([self.file("Show.S02E01.mkv")], metadata=metadata)
        self.assertEqual(second["output_dir"], first["output_dir"])
        self.assertTrue(any("tvdb" in w for w in second["warnings"]))
        # Without TMDB on one side, a partial ID conflict is still refused.
        no_tmdb = dict(metadata, ProviderIds={"Tvdb": "456", "Imdb": "tt1"})
        Path(first["nfo"][0]["path"]).write_text(
            '<tvshow><title>X</title><uniqueid type="tvdb">456</uniqueid><uniqueid type="imdb">tt2</uniqueid></tvshow>')
        with self.assertRaises(ValueError):
            self.plan([self.file("Show.S03E01.mkv")], metadata=no_tmdb)

    def test_output_root_replaced_after_lock_open_is_rejected(self):
        plan = self.plan([self.file("Movie.mkv")], "movie")
        moved = self.base / "moved-root"
        original_flock = fcntl.flock
        def replace_root(fd, operation):
            original_flock(fd, operation)
            self.output.rename(moved)
            self.output.mkdir()
        with mock.patch.object(media.fcntl, "flock", side_effect=replace_root):
            with self.assertRaises(ValueError):
                media.execute_plan(plan)
        self.assertEqual(list(moved.iterdir()), [])
        self.assertEqual(list(self.output.iterdir()), [])

    def test_partial_task_roots_and_empty_main_files_are_rejected(self):
        partial = self.source / "task.part"
        partial.mkdir()
        video = partial / "Movie.mkv"
        video.write_bytes(b"unfinished")
        with self.assertRaises(ValueError):
            media.build_plan([str(video)], self.meta, "movie", str(self.output), [str(partial)])
        with self.assertRaises(ValueError):
            self.plan([self.file("Empty.mkv", b"")], "movie")

    def test_oversized_generated_filename_is_rejected_before_writes(self):
        video = self.file("x.mkv")
        subtitle = self.file("x." + "en." * 60 + "srt", b"subtitles")
        metadata = dict(self.meta, Name="X" * 150)
        with self.assertRaises(ValueError):
            plan = self.plan([video, subtitle], "movie", metadata)
            media.execute_plan(plan)
        self.assertEqual(list(self.output.iterdir()), [])


if __name__ == "__main__":
    unittest.main()

"""Regression tests for ordinary-media import false positives and cleanup safety.

Synthetic files only beneath TMPDIR (or the system temp dir); downloader calls
are mocked. Never touches real media libraries.
"""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import AsyncMock, Mock, patch

import normal_media as media

JPEG_A = b"\xff\xd8\xff\xe0poster A\xff\xd9"
JPEG_B = b"\xff\xd8\xff\xe0poster B differs\xff\xd9"


class _Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.source = self.base / "downloads"
        self.output = self.base / "library"
        self.source.mkdir()
        self.output.mkdir()
        self.meta = {"Name": "Example", "ProductionYear": 2024, "ProviderIds": {"Tmdb": "42"}}

    def file(self, name, data=b"synthetic video bytes"):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)

    def plan(self, files, kind="movie", roots=None, task_root=None, metadata=None):
        return media.build_plan(files, metadata or self.meta, kind, str(self.output),
                                roots or [str(self.source)], task_root=task_root)


class IncompleteDetectionTests(_Fixture):
    def test_part_inside_title_is_a_complete_video(self):
        for name in ("Dune.Part.Two.2024.2160p.mkv",
                     "Harry.Potter.and.the.Deathly.Hallows.Part.2.mkv",
                     "Dune.Part.Two.2024.2160p/Dune.Part.Two.2024.2160p.mkv",
                     "Kill.Bill.Vol.1.tmp.Edition.mkv"):
            with self.subTest(name=name):
                video = self.file(name)
                plan = self.plan([video], metadata=dict(self.meta, Name=name.replace("/", " ")))
                self.assertEqual([f["source"] for f in plan["files"]], [video])
                self.assertEqual(plan["skipped"], [])
        tv = self.plan([self.file("Show.Part.One.S01E01.mkv")], kind="tv")
        self.assertEqual(len(tv["files"]), 1)

    def test_real_downloader_suffixes_and_aria2_control_file_are_incomplete(self):
        video = self.file("Show.S01E01.mkv")
        partials = [self.file(n) for n in ("Show.S01E02.mkv.part", "Show.S01E03.mkv.!qB", "Show.S01E04.mkv.aria2",
                                           "Show.S01E05.mkv.crdownload", "Show.S01E06.mkv.tmp",
                                           "Show.S01E07.mkv.gopeed", "Show.S01E08.mkv.PART")]
        controlled = self.file("Show.S01E09.mkv")
        self.file("Show.S01E09.mkv.aria2", b"aria2 control")  # on disk, not supplied
        plan = self.plan([video, controlled] + partials, kind="tv")
        self.assertEqual([f["source"] for f in plan["files"]], [video])
        self.assertEqual({s["source"]: s["reason"] for s in plan["skipped"]},
                         {p: "incomplete" for p in partials + [controlled]})
        moved = media.move_plan(plan)
        self.assertEqual(moved["moved"], 1)
        self.assertTrue(Path(controlled).exists(), "incomplete members are never moved")


class ExtraFilterTests(_Fixture):
    def test_trailer_word_in_series_title_is_main_media(self):
        sources = [self.file("Trailer.Park.Boys.S01E01.mkv"),
                   self.file("Trailer.Park.Boys.S01/Trailer.Park.Boys.S01E02.mkv"),
                   self.file("Sample.Show.S01E03.mkv"),
                   self.file("Extras.Galore.S01E04.mkv")]
        plan = self.plan(sources, kind="tv")
        self.assertEqual(sorted(f["source"] for f in plan["files"]), sorted(sources))
        self.assertEqual(plan["skipped"], [])

    def test_dedicated_end_tokens_and_extras_folders_are_skipped(self):
        main = self.file("Movie.2024.mkv")
        extras = [self.file(n) for n in ("Movie.2024-trailer.mkv", "Movie.2024.sample.mkv",
                                         "Movie.2024 - Trailer.mkv", "Movie.2024_Featurette.mkv",
                                         "Movie.2024-extra.mp4", "Extras/Making Of.mkv",
                                         "Featurettes/Interview.mkv", "TRAILERS/Teaser One.mkv",
                                         "samples/Clip.mkv")]
        plan = self.plan([main] + extras)
        self.assertEqual([f["source"] for f in plan["files"]], [main])
        self.assertEqual({s["source"]: s["reason"] for s in plan["skipped"]},
                         {p: "sample_or_trailer" for p in extras})


class SourceDirectoryPruneTests(_Fixture):
    def test_shared_save_directory_and_task_root_survive(self):
        task = self.source / "Show.S01"
        video = self.file("Show.S01/Season 01/Show.S01E01.mkv")
        plan = self.plan([video], kind="tv", roots=[str(Path(video).parent)], task_root=str(task))
        result = media.move_plan(plan)
        self.assertEqual(result["moved"], 1)
        self.assertFalse((task / "Season 01").exists())
        self.assertTrue(task.is_dir(), "task root itself is retained")
        self.assertTrue(self.source.is_dir(), "shared save_path is never removed")

    def test_loose_file_in_shared_category_directory_never_removes_it(self):
        category = self.source / "tv"
        for roots, task_root in (([str(category)], None),          # old broad directory authorization
                                 ([str(category)], str(category)),  # caller wrongly names the shared dir
                                 (None, None)):                     # exact-file authorization
            with self.subTest(roots=roots, task_root=task_root):
                video = self.file("tv/Film.2024.mkv")
                plan = self.plan([video], roots=roots or [video], task_root=task_root)
                result = media.move_plan(plan)
                self.assertEqual(result["moved"], 1)
                self.assertEqual(result["directories_pruned"], 0)
                self.assertTrue(category.is_dir(), "shared category directory must survive even when empty")
                self.assertEqual(list(category.iterdir()), [])
                for path in Path(plan["output_dir"]).iterdir():
                    path.unlink()
                Path(plan["output_dir"]).rmdir()

    def test_task_root_overlapping_output_is_rejected(self):
        video = self.file("Film.mkv")
        with self.assertRaises(ValueError):
            self.plan([video], task_root=str(self.base))


class ExistingPosterTests(_Fixture):
    def test_different_existing_series_poster_is_kept_and_import_continues(self):
        first = self.plan([self.file("s1/Show.S01E01.mkv")], kind="tv", roots=[str(self.source / "s1")])
        media.move_plan(first, JPEG_A)
        poster = Path(first["output_dir"]) / "poster.jpg"
        self.assertEqual(poster.read_bytes(), JPEG_A)
        second_source = self.file("s2/Show.S02E01.mkv")
        second = self.plan([second_source], kind="tv", roots=[str(self.source / "s2")])
        self.assertEqual(second["output_dir"], first["output_dir"])
        result = media.move_plan(second, JPEG_B)
        self.assertEqual(result["moved"], 1)
        self.assertTrue(result["poster_preserved_existing"])
        self.assertEqual(result["poster_written"], 0)
        self.assertTrue(any("poster" in w.lower() for w in result["warnings"]))
        self.assertEqual(poster.read_bytes(), JPEG_A)
        self.assertFalse(Path(second_source).exists())
        self.assertTrue(Path(second["files"][0]["destination"]).is_file())
        same = media.execute_plan(self.plan([self.file("s3/Show.S03E01.mkv")], kind="tv",
                                            roots=[str(self.source / "s3")]), JPEG_A)
        self.assertFalse(same["poster_preserved_existing"])

    def test_existing_poster_symlink_is_not_followed_or_replaced(self):
        plan = self.plan([self.file("Film.mkv")])
        Path(plan["output_dir"]).mkdir()
        outside = self.base / "outside.jpg"
        outside.write_bytes(b"unrelated")
        (Path(plan["output_dir"]) / "poster.jpg").symlink_to(outside)
        result = media.move_plan(plan, JPEG_B)
        self.assertTrue(result["poster_preserved_existing"])
        self.assertTrue((Path(plan["output_dir"]) / "poster.jpg").is_symlink())
        self.assertEqual(outside.read_bytes(), b"unrelated")


def _load_service(name):
    path = Path(__file__).resolve().parents[1] / "normal_media_service.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ServiceSourceRootTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.svc = _load_service("service_regression_roots")
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / "downloads"
        self.source.mkdir()
        self.svc.SOURCE_MAP = {"/downloads": str(self.source)}
        self.svc.SOURCE_ROOTS = [str(self.source)]
        self.core = types.SimpleNamespace(
            selected_download_client=AsyncMock(return_value="qbittorrent"),
            classify_task_media=lambda task, client: {"media_type": "tv_movie"},
            list_tasks=AsyncMock(), qbittorrent_api=AsyncMock())

    def qb(self, save, content, names):
        self.core.list_tasks.return_value = [{"hash": "abc", "name": "x", "save_path": save,
                                              "content_path": content, "progress": 1}]
        self.core.qbittorrent_api.return_value = [{"name": n, "size": 10, "progress": 1} for n in names]

    def touch(self, relative):
        path = self.source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test-video")
        return path

    async def test_single_file_torrent_in_shared_category_authorizes_only_the_file(self):
        video = self.touch("tv/Dune.Part.Two.2024.2160p.mkv")
        self.touch("tv/Other.Task.mkv")
        self.qb("/downloads/tv", "/downloads/tv/Dune.Part.Two.2024.2160p.mkv", ["Dune.Part.Two.2024.2160p.mkv"])
        context = await self.svc.load_task(self.core, "abc")
        self.assertEqual(context["source_roots"], [str(video)])
        self.assertIsNone(context["task_root"])

    async def test_no_subfolder_layout_never_treats_save_path_as_task_root(self):
        video = self.touch("tv/Show.S01E01.mkv")
        self.qb("/downloads/tv", "/downloads/tv", ["Show.S01E01.mkv"])
        context = await self.svc.load_task(self.core, "abc")
        self.assertIsNone(context["task_root"])
        self.assertEqual(context["source_roots"], [str(video)])

    async def test_multi_file_torrent_root_is_the_task_root(self):
        video = self.touch("tv/Show.S01/Season 01/Show.S01E01.mkv")
        self.qb("/downloads/tv", "/downloads/tv/Show.S01", ["Show.S01/Season 01/Show.S01E01.mkv"])
        context = await self.svc.load_task(self.core, "abc")
        self.assertEqual(context["task_root"], str(self.source / "tv" / "Show.S01"))
        self.assertEqual(context["source_roots"], [str(video.parent)])

    async def test_aria2_multi_file_root_and_http_download(self):
        video = self.touch("Show.S01/Show.S01E01.mkv")
        self.core.selected_download_client.return_value = "aria2"
        task = {"gid": "abc", "status": "complete",
                "files": [{"path": "/downloads/Show.S01/Show.S01E01.mkv", "length": "10", "completedLength": "10"}],
                "bittorrent": {"mode": "multi", "info": {"name": "Show.S01"}}}
        self.core.list_tasks.return_value = [task]
        context = await self.svc.load_task(self.core, "abc")
        self.assertEqual(context["task_root"], str(video.parent))
        task["bittorrent"] = {}
        context = await self.svc.load_task(self.core, "abc")
        self.assertIsNone(context["task_root"])
        self.assertEqual(context["source_roots"], [str(video)])

    async def test_new_incomplete_suffixes_are_rejected_but_part_titles_map(self):
        self.assertEqual(self.svc.map_source("/downloads/Dune.Part.Two.2024/Dune.Part.Two.2024.mkv"),
                         self.source / "Dune.Part.Two.2024" / "Dune.Part.Two.2024.mkv")
        for path in ("/downloads/a.mkv.crdownload", "/downloads/a.mkv.gopeed", "/downloads/a.mkv.tmp"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.svc.map_source(path)
        self.touch("Show.S01/Show.S01E01.mkv")
        self.qb("/downloads", "/downloads/Show.S01", ["Show.S01/Show.S01E01.mkv", "Show.S01/Show.S01E02.mkv.crdownload"])
        with self.assertRaises(ValueError):
            await self.svc.load_task(self.core, "abc")

    async def test_preview_passes_task_root_to_build_plan(self):
        context = {"client": "qbittorrent", "task_id": "abc", "signature": [], "files": ["/x"],
                   "source_roots": ["/x"], "task_root": "/downloads/Show"}
        self.svc.SEARCHES["s"] = {"context": context, "candidates": [{"Name": "Show", "ProviderIds": {"Tmdb": "1"}}],
                                  "kind": "tv", "created": time.monotonic()}
        fake = types.ModuleType("normal_media")
        fake.build_plan = Mock(return_value={"output_dir": "/shows/Show", "files": []})
        self.core.get_settings = AsyncMock(return_value={})
        with patch.dict(sys.modules, {"normal_media": fake}), \
                patch.object(self.svc, "_unchanged", AsyncMock(return_value=context)), \
                patch.object(self.svc, "metadata_details", AsyncMock(return_value={})), \
                patch.object(self.svc, "_output_root", return_value="/shows"):
            await self.svc.preview(self.core, "abc", "s", 0)
        self.assertEqual(fake.build_plan.call_args.kwargs["task_root"], "/downloads/Show")


class ServiceResumeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.svc = _load_service("service_regression_resume")
        self.context = {"client": "qbittorrent", "task_id": "abc", "signature": [], "files": [], "source_roots": []}
        self.item = {"context": self.context, "created": time.monotonic(), "output": "/shows", "kind": "tv",
                     "metadata": {}, "plan": {}}
        self.core = types.SimpleNamespace(get_settings=AsyncMock(return_value={}),
                                          qbittorrent_api=AsyncMock(return_value={"ok": True}),
                                          list_tasks=AsyncMock(return_value=[]))
        self.svc.JOBS["j"] = {"status": "running", "result": None, "error": None}
        self.fake = types.ModuleType("normal_media")
        self.fake.move_plan = Mock()

    async def run_job(self, stop):
        with patch.dict(sys.modules, {"normal_media": self.fake}), \
                patch.object(self.svc, "_stop_for_move", stop), \
                patch.object(self.svc, "_unchanged", AsyncMock(return_value=self.context)), \
                patch.object(self.svc, "_poster", AsyncMock(return_value=None)), \
                patch.object(self.svc, "_output_root", return_value="/shows"):
            await self.svc._run(self.core, self.item, "j", ("qbittorrent", "abc"))
        return self.svc.job_status("j")

    def endpoints(self):
        return [call.args[0] for call in self.core.qbittorrent_api.await_args_list]

    async def test_failure_before_any_move_resumes_paused_task(self):
        class NothingMoved(Exception):
            result = {"moved": 0, "source_removed": 0, "recovery_sources": [], "destinations_preserved": True}
        for error in (ValueError("preflight conflict"), NothingMoved("metadata publication failed")):
            with self.subTest(error=type(error).__name__):
                self.core.qbittorrent_api.reset_mock()
                self.fake.move_plan.side_effect = error
                status = await self.run_job(AsyncMock(return_value=True))
                self.assertEqual(status["status"], "error")
                self.assertEqual(self.endpoints(), ["torrents/resume"])
                state = status["result"]["downloader_task"]
                self.assertTrue(state["resumed"])
                self.assertFalse(state["kept_paused"])
                self.assertEqual(status["result"]["source_removed"], 0)

    async def test_partial_progress_keeps_task_paused_and_says_so(self):
        class Partial(Exception):
            result = {"moved": 1, "source_removed": 1, "remaining_sources": ["/downloads/e2.mkv"], "recovery_sources": []}
        self.fake.move_plan.side_effect = Partial("second unlink failed")
        status = await self.run_job(AsyncMock(return_value=True))
        self.assertEqual(self.endpoints(), [])
        state = status["result"]["downloader_task"]
        self.assertTrue(state["kept_paused"])
        self.assertFalse(state["resumed"])
        self.assertIn("暂停", state["reason"])
        self.assertEqual(status["result"]["remaining_sources"], ["/downloads/e2.mkv"])

    async def test_task_already_stopped_by_user_is_not_resumed(self):
        self.fake.move_plan.side_effect = ValueError("conflict")
        status = await self.run_job(AsyncMock(return_value=False))
        self.assertEqual(self.endpoints(), [])
        self.assertIsNone(status["result"])

    async def test_resume_falls_back_to_start_and_reports_resume_failure(self):
        self.fake.move_plan.side_effect = ValueError("conflict")
        self.core.qbittorrent_api.side_effect = [{"error": "HTTP 404"}, {"ok": True}]
        status = await self.run_job(AsyncMock(return_value=True))
        self.assertEqual(self.endpoints(), ["torrents/resume", "torrents/start"])
        self.assertTrue(status["result"]["downloader_task"]["resumed"])
        self.core.qbittorrent_api.reset_mock()
        self.core.qbittorrent_api.side_effect = [{"error": "HTTP 500"}]
        status = await self.run_job(AsyncMock(return_value=True))
        state = status["result"]["downloader_task"]
        self.assertFalse(state["resumed"])
        self.assertIn("resume_error", state)

    async def test_stop_for_move_reports_whether_it_paused(self):
        self.core.qbittorrent_api.side_effect = [[{"hash": "abc", "progress": 1, "state": "stoppedUP"}]]
        self.assertFalse(await self.svc._stop_for_move(self.core, self.context))
        self.core.qbittorrent_api.side_effect = [[{"hash": "abc", "progress": 1, "state": "uploading"}], {"ok": True},
                                                 [{"hash": "abc", "progress": 1, "state": "pausedUP"}]]
        self.assertTrue(await self.svc._stop_for_move(self.core, self.context))
        self.core.qbittorrent_api.side_effect = [[{"hash": "abc", "progress": 1, "state": "uploading"}], {"ok": True},
                                                 [{"hash": "abc", "progress": 0.5, "state": "downloading"}]]
        with self.assertRaises(ValueError) as caught:
            await self.svc._stop_for_move(self.core, self.context)
        self.assertTrue(caught.exception.paused_for_move)

    async def test_pause_issued_then_stop_verification_failure_resumes(self):
        self.core.qbittorrent_api.side_effect = [[{"hash": "abc", "progress": 1, "state": "uploading"}], {"ok": True},
                                                 [{"hash": "abc", "progress": 0.5, "state": "downloading"}], {"ok": True}]
        status = await self.run_job(self.svc._stop_for_move)
        self.assertEqual(status["status"], "error")
        self.fake.move_plan.assert_not_called()
        self.assertEqual(self.endpoints()[-1], "torrents/resume")
        self.assertTrue(status["result"]["downloader_task"]["resumed"])


if __name__ == "__main__":
    unittest.main()

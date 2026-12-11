"""Regression tests for the second review round of normal_media / normal_media_service."""
import importlib
import importlib.util
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
media = importlib.import_module("normal_media")

META = {"Name": "Example Show", "ProductionYear": 2020, "ProviderIds": {"Tmdb": "123"}}


class _Tmp(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.source = self.base / "downloads"
        self.output = self.base / "library"
        self.source.mkdir()
        self.output.mkdir()

    def file(self, name, data=b"synthetic video"):
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)


class MultiEpisodeGuardTests(_Tmp):
    SINGLE = {
        "Show.S01E05.x264-GRP.mkv": (1, 5),
        "Show S01E05 x265.mkv": (1, 5),
        "Show.S01E05.h264.mkv": (1, 5),
        "Show.S01E05.H265.mkv": (1, 5),
        "Show.1x05.x264.mkv": (1, 5),
        "Show.S01E05-x265.mkv": (1, 5),
        "Show.S01E05.x.264.mkv": (1, 5),
        "Show.S01E05.1080p.WEB-DL.x265-GRP.mkv": (1, 5),
        "Show.S01E05.2160p.mkv": (1, 5),
        "Show.S01E05 - 720p.mkv": (1, 5),
        "Show.S01E05-1080p.mkv": (1, 5),
        "Show.S01E05.10bit.x265.mkv": (1, 5),
        "Show.S01E05.Episode.Title.mkv": (1, 5),
        "Season 01/Show.E05.x264.mkv": (1, 5),
    }
    MULTI = ("Show.S01E05E06.mkv", "Show.S01E05-E06.mkv", "Show.S01E05-06.mkv", "Show.S01E05 S01E06.mkv",
             "Show.1x05x06.mkv", "Show.S01E05+06.mkv", "Show.S01E05.E06.mkv", "Show S01E05 - 06.mkv",
             "Show.S01E05.S01E06.mkv", "Show.S01E05-E06.1080p.x264.mkv")

    def test_codec_and_resolution_tokens_are_single_episodes(self):
        for name, expected in self.SINGLE.items():
            with self.subTest(name=name):
                self.assertEqual(media._episode(self.file(name)), expected)

    def test_real_multi_episode_forms_still_raise(self):
        for name in self.MULTI:
            with self.subTest(name=name):
                with self.assertRaisesRegex(ValueError, "Multi-episode"):
                    media._episode(self.file(name))

    def test_x264_season_pack_is_planned(self):
        files = [self.file(f"Show.S01.1080p.x264-GRP/Show.S01E{n:02}.1080p.WEB-DL.x264-GRP.mkv") for n in (1, 2, 3)]
        plan = media.build_plan(files, META, "tv", str(self.output), [str(self.source)])
        self.assertEqual([(f["season"], f["episode"]) for f in plan["files"]], [(1, 1), (1, 2), (1, 3)])


class ExtrasFolderScopeTests(_Tmp):
    def test_category_dir_named_extras_above_task_root_is_ignored(self):
        task_root = self.source / "extras" / "Show.S01"
        video = self.file("extras/Show.S01/Show.S01E01.mkv")
        sample = self.file("extras/Show.S01/Samples/Show.S01E02.mkv")
        plan = media.build_plan([video, sample], META, "tv", str(self.output), [str(Path(video).parent), str(Path(sample).parent)],
                                task_root=str(task_root))
        self.assertEqual([f["source"] for f in plan["files"]], [video])
        self.assertEqual(plan["skipped"], [{"source": sample, "reason": "sample_or_trailer"}])

    def test_show_literally_named_extras_without_task_root(self):
        videos = [self.file(f"Extras/Season 0{s}/Extras.S0{s}E01.mkv") for s in (1, 2)]
        plan = media.build_plan(videos, META, "tv", str(self.output), sorted({str(Path(v).parent) for v in videos}))
        self.assertEqual(sorted(f["source"] for f in plan["files"]), sorted(videos))
        self.assertEqual(plan["skipped"], [])

    def test_exact_file_authorisation_ignores_ancestor_names(self):
        video = self.file("trailers/Movie.2020.mkv")
        plan = media.build_plan([video], META, "movie", str(self.output), [video])
        self.assertEqual([f["source"] for f in plan["files"]], [video])

    def test_extras_inside_task_still_skipped_without_task_root(self):
        video = self.file("Movie.2020/Movie.2020.mkv")
        extra = self.file("Movie.2020/Featurettes/Making.Of.mkv")
        plan = media.build_plan([video, extra], META, "movie", str(self.output), [str(self.source / "Movie.2020")])
        self.assertEqual([f["source"] for f in plan["files"]], [video])
        self.assertEqual(plan["skipped"], [{"source": extra, "reason": "sample_or_trailer"}])


def _load_service(name):
    path = Path(__file__).resolve().parents[1] / "normal_media_service.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.svc = _load_service("service_review2")
        self.temp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.addCleanup(self.temp.cleanup)
        self.source = Path(self.temp.name) / "downloads"
        self.source.mkdir()
        self.svc.SOURCE_MAP = {"/downloads": str(self.source)}
        self.svc.SOURCE_ROOTS = [str(self.source)]
        self.core = types.SimpleNamespace(
            selected_download_client=AsyncMock(return_value="qbittorrent"),
            classify_task_media=lambda task, client: {"media_type": "tv_movie"},
            list_tasks=AsyncMock(), qbittorrent_api=AsyncMock(), gopeed_api=AsyncMock())

    def touch(self, relative):
        path = self.source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"test-video")
        return path

    def qb(self, save, content, files):
        self.core.list_tasks.return_value = [{"hash": "abc", "name": "Show.S01", "save_path": save,
                                              "content_path": content, "progress": 1}]
        self.core.qbittorrent_api.return_value = files

    async def test_qb_multi_file_without_subfolder_in_download_root(self):
        videos = [self.touch("Show.S01E01.mkv"), self.touch("Show.S01E02.mkv")]
        self.touch("Other.Task.mkv")
        for content in ("/downloads", "/downloads/", ""):
            with self.subTest(content=content):
                self.qb("/downloads", content, [{"name": v.name, "size": 10, "progress": 1} for v in videos])
                context = await self.svc.load_task(self.core, "abc")
                self.assertIsNone(context["task_root"])
                self.assertEqual(context["files"], [str(v) for v in videos])
                self.assertEqual(context["source_roots"], sorted(str(v) for v in videos))

    async def test_qb_files_error_dict_or_non_dicts_raise_value_error(self):
        self.touch("Show.S01/Show.S01E01.mkv")
        for payload in ({"error": "HTTP 403 Forbidden"}, None, "Fails.", ["Show.S01/Show.S01E01.mkv"]):
            with self.subTest(payload=payload):
                self.qb("/downloads", "/downloads/Show.S01", payload)
                with self.assertRaises(ValueError) as ctx:
                    await self.svc.load_task(self.core, "abc")
                self.assertIn("qBittorrent", str(ctx.exception))

    async def test_gopeed_without_opts_path_is_refused(self):
        self.touch("Show.S01/Show.S01E01.mkv")
        self.core.selected_download_client.return_value = "gopeed"
        self.core.list_tasks.return_value = [{"id": "g1", "name": "Show.S01", "status": "done"}]
        full = {"id": "g1", "status": "done", "meta": {"opts": {}, "res": {"name": "Show.S01", "files": [{"name": "Show.S01E01.mkv", "path": "", "size": 10}]}}}
        self.core.gopeed_api.return_value = {"data": full}
        with self.assertRaisesRegex(ValueError, "opts.path"):
            await self.svc.load_task(self.core, "g1")
        full["meta"]["opts"]["path"] = "/downloads"
        context = await self.svc.load_task(self.core, "g1")
        self.assertEqual(context["files"], [str(self.source / "Show.S01" / "Show.S01E01.mkv")])
        self.core.gopeed_api.return_value = ["not", "a", "dict"]
        with self.assertRaises(ValueError):
            await self.svc.load_task(self.core, "g1")

    async def test_aria2_non_dict_files_raise_value_error(self):
        self.core.selected_download_client.return_value = "aria2"
        self.core.list_tasks.return_value = [{"gid": "abc", "status": "complete", "files": ["/downloads/x.mkv"]}]
        with self.assertRaises(ValueError):
            await self.svc.load_task(self.core, "abc")

    async def test_os_errors_become_value_errors(self):
        self.core.list_tasks.side_effect = PermissionError(13, "Permission denied", "/downloads/x")
        with self.assertRaises(ValueError) as ctx:
            await self.svc.load_task(self.core, "abc")
        self.assertIsInstance(ctx.exception.__cause__, PermissionError)
        with self.assertRaises(ValueError):
            await self.svc.search(self.core, "abc", "Show", "tv", None)
        self.svc.SEARCHES["s"] = {"context": {"client": "qbittorrent", "task_id": "abc"},
                                  "candidates": [{"Name": "Show", "ProviderIds": {"Tmdb": "1"}}],
                                  "kind": "tv", "created": time.monotonic()}
        with patch.object(self.svc, "_unchanged", AsyncMock(side_effect=OSError(5, "I/O error"))):
            with self.assertRaises(ValueError):
                await self.svc.preview(self.core, "abc", "s", 0)


if __name__ == "__main__":
    unittest.main()

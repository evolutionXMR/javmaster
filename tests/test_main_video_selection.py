"""Main-video selection by share of task size, and multi-part (cd1/A/B/C) scraping."""
import asyncio
import os
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app_core as core
import jav_scraper

MB = 1024 * 1024


class SelectMainVideosTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.root = Path(self.tmp.name) / "task"
        self.root.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def files(self, spec):
        paths = []
        for name, size in spec.items():
            p = self.root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            with open(p, "wb") as f:
                f.truncate(size)          # sparse: real size, no disk use
            paths.append(str(p))
        return {"root": str(self.root), "members": paths}

    def pick(self, spec, **kw):
        sel = core.select_main_videos(self.files(spec), min_bytes=kw.pop("min_bytes", 100 * MB), **kw)
        return sel["mode"], [Path(v["path"]).name for v in sel["videos"]]

    def test_single_under_4gb_with_junk_is_selected(self):
        mode, names = self.pick({"IPX-123.mp4": 2500 * MB, "ad.mp4": 30 * MB, "cover.jpg": 1 * MB, "x.url": 1})
        self.assertEqual((mode, names), ("single", ["IPX-123.mp4"]))

    def test_two_versions_or_big_extra_is_refused(self):
        with self.assertRaisesRegex(ValueError, "90%"):
            self.pick({"IPX-123.mp4": 3000 * MB, "IPX-123-1080p.mp4": 1500 * MB})

    def test_ad_only_folder_is_refused_by_floor(self):
        with self.assertRaisesRegex(ValueError, "小于"):
            self.pick({"ad.mp4": 50 * MB, "a.txt": 1})

    def test_temp_files_refuse(self):
        with self.assertRaisesRegex(ValueError, "未完成"):
            self.pick({"IPX-123.mp4": 2000 * MB, "IPX-123.mp4.!qB": 10 * MB})

    def test_part_styles(self):
        cases = [
            {"IPX-123-cd1.mp4": 1900 * MB, "IPX-123-cd2.mp4": 1800 * MB, "ad.mp4": 20 * MB},
            {"IPX-123-A.mp4": 1500 * MB, "IPX-123-B.mp4": 1500 * MB, "IPX-123-C.mp4": 400 * MB},
            {"IPX-123A.mp4": 1500 * MB, "IPX-123B.mp4": 1500 * MB},
            {"hhd800.com@IPX-123_part1.mkv": 1500 * MB, "hhd800.com@IPX-123_part2.mkv": 1400 * MB},
            {"IPX-123-1.mp4": 1500 * MB, "IPX-123-2.mp4": 1400 * MB},
            {"IPX-123ch-cd1.mp4": 1500 * MB, "IPX-123ch-cd2.mp4": 1400 * MB},
            {"sub/CD1.mp4": 1500 * MB, "sub/CD2.mp4": 1400 * MB},
        ]
        for spec in cases:
            with self.subTest(spec=list(spec)):
                for p in self.root.rglob("*"):
                    if p.is_file():
                        p.unlink()
                mode, names = self.pick(spec)
                self.assertEqual(mode, "multi_part")
                self.assertGreaterEqual(len(names), 2)
                self.assertEqual(names, sorted(names))

    def test_short_last_part_is_not_left_behind(self):
        mode, names = self.pick({"IPX-123-cd1.mp4": 3800 * MB, "IPX-123-cd2.mp4": 150 * MB})
        self.assertEqual((mode, names), ("multi_part", ["IPX-123-cd1.mp4", "IPX-123-cd2.mp4"]))

    def test_lone_C_is_chinese_subtitle_not_part(self):
        mode, names = self.pick({"IPX-123-C.mp4": 2000 * MB, "ad.mp4": 10 * MB})
        self.assertEqual((mode, names), ("single", ["IPX-123-C.mp4"]))

    def test_incomplete_or_mixed_sets_are_not_parts(self):
        # A + C without B is not a set; neither is two different codes.
        with self.assertRaises(ValueError):
            self.pick({"IPX-123-A.mp4": 1500 * MB, "IPX-123-C.mp4": 1500 * MB})
        with self.assertRaises(ValueError):
            self.pick({"IPX-123-cd1.mp4": 1500 * MB, "IPX-456-cd2.mp4": 1500 * MB})

    def test_cd_part_base_keeps_chinese_marker(self):
        sel = core.select_main_videos(self.files({"IPX-123ch-cd1.mp4": 1500 * MB, "IPX-123ch-cd2.mp4": 1500 * MB}), min_bytes=1)
        self.assertEqual(jav_scraper.extract_movie_code_info(sel["base"])["local_code"], "IPX-123-C")


def good_meta(code):
    return {"code": code, "title": "Title", "actors": ["女優A"], "genres": [], "cover": "https://example.test/c.jpg",
            "url": f"https://www.javbus.com/{code}", "source": "javbus", "page_code": code}


class MultiPartScrapeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.tmp = Path(self._tmp.name)
        self.src = self.tmp / "src"
        self.src.mkdir()
        self.out = self.tmp / "out"
        self.stack = ExitStack()

        async def fake_fetch(code):
            return good_meta(code)

        async def fake_dl(url, dest):
            dest.write_bytes(b"jpg")
            return True

        self.stack.enter_context(patch.object(jav_scraper, "fetch_metadata", fake_fetch))
        self.stack.enter_context(patch.object(jav_scraper, "_download_file", fake_dl))

    def tearDown(self):
        self.stack.close()
        self._tmp.cleanup()

    def test_parts_become_cd_stack_with_both_nfos(self):
        parts = []
        for letter in "ABC":
            p = self.src / f"IPX-123-{letter}.mp4"
            p.write_bytes(letter.encode())
            parts.append(p)
        (self.src / "IPX-123-B.srt").write_text("sub")
        result = asyncio.run(jav_scraper.scrape_movie(parts[0], self.out, parts=parts, code_source="IPX-123"))
        dest = self.out / "女優A" / "IPX-123"
        self.assertEqual([Path(p).name for p in result["video_paths"]], ["IPX-123-cd1.mp4", "IPX-123-cd2.mp4", "IPX-123-cd3.mp4"])
        self.assertEqual((dest / "IPX-123-cd3.mp4").read_bytes(), b"C")
        self.assertTrue((dest / "IPX-123.nfo").is_file())
        self.assertTrue((dest / "IPX-123-cd1.nfo").is_file())
        self.assertTrue((dest / "IPX-123-cd2.srt").is_file())
        self.assertFalse(any(p.exists() for p in parts))
        self.assertNotIn("中文字幕", (dest / "IPX-123.nfo").read_text(encoding="utf-8"))

    def test_failed_later_part_rolls_back_everything(self):
        parts = [self.src / "IPX-123-cd1.mp4", self.src / "IPX-123-cd2.mp4"]
        for p in parts:
            p.write_bytes(b"v")
        real_move = jav_scraper._move_no_clobber

        def flaky(src, dst):
            if src.name == "IPX-123-cd2.mp4":
                raise OSError("disk full")
            return real_move(src, dst)

        with patch.object(jav_scraper, "_move_no_clobber", flaky):
            with self.assertRaises(OSError):
                asyncio.run(jav_scraper.scrape_movie(parts[0], self.out, parts=parts, code_source="IPX-123"))
        self.assertTrue(all(p.exists() for p in parts))
        self.assertFalse((self.out / "女優A" / "IPX-123").exists())


class ScrapeCompletedTaskMultiPartTests(unittest.IsolatedAsyncioTestCase):
    async def test_parts_passed_to_scraper_and_verified(self):
        layout = {"root": "/downloads/IPX-123", "members": ["/downloads/IPX-123/IPX-123-cd1.mp4", "/downloads/IPX-123/IPX-123-cd2.mp4"]}
        selection = {"mode": "multi_part", "videos": [{"path": m, "size": 10} for m in layout["members"]], "base": "IPX-123", "total_bytes": 21, "selected_bytes": 20}
        scraper = AsyncMock(return_value={"video_paths": ["a", "b"], "video_path": "a"})
        with patch.object(core, "get_settings", AsyncMock(return_value={})), \
                patch.object(core, "_task_detail_for_scrape", AsyncMock(return_value=("qbittorrent", {"name": "IPX-123", "tags": "JavMaster"}))), \
                patch.object(core, "_task_layout_for_scrape", AsyncMock(return_value=layout)), \
                patch.object(core, "select_main_videos", return_value=selection), \
                patch.object(core, "scrape_single_movie", scraper), \
                patch.object(core, "_verify_scrape_result") as verify, \
                patch.object(core, "_cleanup_task_members", return_value={}) as cleanup:
            await core.scrape_completed_task("t")
        scraper.assert_awaited_once_with(layout["members"][0], "/downloads/JAV_Sorted", parts=layout["members"], code_source="IPX-123", members=layout["members"])
        self.assertEqual(verify.call_args.args[3], layout["members"])
        cleanup.assert_called_once_with(layout, 2)


if __name__ == "__main__":
    unittest.main()

"""Regression tests for the second review round of jav_scraper.scrape_movie."""
import asyncio
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import jav_scraper  # noqa: E402

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 2000 + b"\xff\xd9"


def good_meta(code, **extra):
    data = {"code": code, "title": "作品名", "url": f"https://example.test/{code}",
            "cover": "https://example.test/cover.jpg", "actors": ["女優A"], "genres": [],
            "page_code": code, "source": "fake"}
    data.update(extra)
    return data


def run(coro):
    return asyncio.run(coro)


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.tmp = Path(self._tmp.name)
        self.downloads = self.tmp / "downloads"
        self.downloads.mkdir()
        self.out = self.tmp / "out"
        self.out.mkdir()
        self.dest = self.out / "女優A" / "IPX-123"
        self.stack = ExitStack()
        self.fetched = []
        self.download_calls = []

        async def fake_fetch(code):
            self.fetched.append(code)
            return good_meta(code)

        async def fake_download(url, dest):
            self.download_calls.append(dest)
            dest.write_bytes(JPEG)
            return True

        self.stack.enter_context(patch.object(jav_scraper, "fetch_metadata", fake_fetch))
        self.stack.enter_context(patch.object(jav_scraper, "_download_file", fake_download))

    def tearDown(self):
        self.stack.close()
        self._tmp.cleanup()

    def make(self, rel, data=b"video"):
        path = self.downloads / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path


class SubtitleSweepTests(_Base):
    def test_shared_folder_moves_only_this_tasks_subtitle(self):
        video = self.make("IPX-123.mp4")
        own = self.make("IPX-123.srt", b"own")
        other_video = self.make("ABP-456.mp4")
        other_sub = self.make("ABP-456.srt", b"other")
        loose = self.make("random.ass", b"loose")
        result = run(jav_scraper.scrape_movie(video, self.out, members=[str(video), str(own)]))
        self.assertEqual(result["subtitles"], [str(self.dest / "IPX-123.srt")])
        self.assertEqual((self.dest / "IPX-123.srt").read_bytes(), b"own")
        for kept in (other_video, other_sub, loose):
            self.assertTrue(kept.exists(), kept)
        self.assertEqual(sorted(p.name for p in self.dest.iterdir() if p.suffix in {".srt", ".ass"}), ["IPX-123.srt"])

    def test_manual_call_without_members_takes_only_stem_owned_subtitles(self):
        video = self.make("IPX-123.mp4")
        self.make("IPX-123.zh.srt", b"own")
        loose = self.make("random.ass", b"loose")   # only video in folder: still not claimed
        result = run(jav_scraper.scrape_movie(video, self.out))
        self.assertEqual(result["subtitles"], [str(self.dest / "IPX-123.zh.srt")])
        self.assertTrue(loose.exists())

    def test_single_video_member_task_claims_ownerless_member_subtitle(self):
        video = self.make("IPX-123/IPX-123.mp4")
        sub = self.make("IPX-123/chs.ass", b"chs")
        result = run(jav_scraper.scrape_movie(video, self.out, members=[str(video), str(sub)]))
        self.assertEqual(result["subtitles"], [str(self.dest / "IPX-123.chs.ass")])
        self.assertEqual((self.dest / "IPX-123.chs.ass").read_bytes(), b"chs")
        self.assertFalse(sub.exists())

    def test_ownerless_subtitle_not_in_members_is_not_moved(self):
        video = self.make("IPX-123/IPX-123.mp4")
        sub = self.make("IPX-123/chs.ass", b"chs")
        result = run(jav_scraper.scrape_movie(video, self.out, members=[str(video)]))
        self.assertEqual(result["subtitles"], [])
        self.assertTrue(sub.exists())

    def test_ownerless_subtitle_not_claimed_when_task_has_several_videos(self):
        video = self.make("IPX-123/IPX-123.mp4")
        extra = self.make("IPX-123/bonus.mp4", b"b")
        sub = self.make("IPX-123/chs.ass", b"chs")
        result = run(jav_scraper.scrape_movie(video, self.out, members=[str(video), str(extra), str(sub)]))
        self.assertEqual(result["subtitles"], [])
        self.assertTrue(sub.exists())

    def test_member_subtitle_owned_by_another_member_video_stays(self):
        video = self.make("pack/IPX-123.mp4")
        trailer = self.make("pack/IPX-123-trailer.mp4", b"t")
        mine = self.make("pack/IPX-123.srt", b"mine")
        theirs = self.make("pack/IPX-123-trailer.srt", b"t")
        members = [str(p) for p in (video, trailer, mine, theirs)]
        result = run(jav_scraper.scrape_movie(video, self.out, members=members))
        self.assertEqual(result["subtitles"], [str(self.dest / "IPX-123.srt")])
        self.assertTrue(theirs.exists())


class ExistingMetadataTests(_Base):
    def test_existing_nfo_is_never_overwritten(self):
        video = self.make("IPX-123.mp4")
        self.dest.mkdir(parents=True)
        (self.dest / "IPX-123.nfo").write_text("old nfo", encoding="utf-8")
        (self.dest / "IPX-123-poster.jpg").write_bytes(b"old poster")
        with self.assertRaises(FileExistsError) as ctx:
            run(jav_scraper.scrape_movie(video, self.out))
        self.assertIn("NFO", str(ctx.exception))
        self.assertEqual((self.dest / "IPX-123.nfo").read_text(encoding="utf-8"), "old nfo")
        self.assertEqual((self.dest / "IPX-123-poster.jpg").read_bytes(), b"old poster")
        self.assertEqual(video.read_bytes(), b"video")
        self.assertEqual(self.download_calls, [])
        self.assertFalse((self.dest / "IPX-123-thumb.jpg").exists())

    def test_existing_first_part_nfo_is_never_overwritten(self):
        parts = [self.make("IPX-123-cd1.mp4", b"1"), self.make("IPX-123-cd2.mp4", b"2")]
        self.dest.mkdir(parents=True)
        (self.dest / "IPX-123-cd1.nfo").write_text("old", encoding="utf-8")
        with self.assertRaises(FileExistsError):
            run(jav_scraper.scrape_movie(parts[0], self.out, parts=parts, code_source="IPX-123"))
        self.assertEqual((self.dest / "IPX-123-cd1.nfo").read_text(encoding="utf-8"), "old")
        self.assertFalse((self.dest / "IPX-123.nfo").exists())
        self.assertTrue(all(p.exists() for p in parts))

    def test_existing_poster_is_kept_and_copied_to_missing_thumb(self):
        video = self.make("IPX-123ch.mp4")       # second version (IPX-123-C) of a sorted movie
        self.dest.mkdir(parents=True)
        (self.dest / "IPX-123.mp4").write_bytes(b"first version")
        (self.dest / "IPX-123.nfo").write_text("<movie><num>IPX-123</num></movie>", encoding="utf-8")
        (self.dest / "IPX-123-C-poster.jpg").write_bytes(b"old poster")
        result = run(jav_scraper.scrape_movie(video, self.out))
        self.assertEqual(self.download_calls, [])
        self.assertEqual((self.dest / "IPX-123-C-poster.jpg").read_bytes(), b"old poster")
        self.assertEqual((self.dest / "IPX-123-C-thumb.jpg").read_bytes(), b"old poster")
        self.assertTrue(result["images"]["poster_existing"])
        self.assertEqual(result["images"]["poster"], str(self.dest / "IPX-123-C-poster.jpg"))
        self.assertEqual((self.dest / "IPX-123.nfo").read_text(encoding="utf-8"), "<movie><num>IPX-123</num></movie>")
        self.assertTrue((self.dest / "IPX-123-C.mp4").is_file())

    def test_existing_poster_and_thumb_are_both_kept(self):
        video = self.make("IPX-123.mp4")
        self.dest.mkdir(parents=True)
        (self.dest / "IPX-123-poster.jpg").write_bytes(b"P")
        (self.dest / "IPX-123-thumb.jpg").write_bytes(b"T")
        result = run(jav_scraper.scrape_movie(video, self.out))
        self.assertEqual((self.dest / "IPX-123-poster.jpg").read_bytes(), b"P")
        self.assertEqual((self.dest / "IPX-123-thumb.jpg").read_bytes(), b"T")
        self.assertTrue(result["images"]["thumb_existing"])

    def test_failure_does_not_remove_preexisting_poster(self):
        video = self.make("IPX-123.mp4")
        self.dest.mkdir(parents=True)
        (self.dest / "IPX-123-poster.jpg").write_bytes(b"P")
        real_move = jav_scraper._move_no_clobber

        def flaky(src, dst):
            if Path(src) == video.resolve():
                raise OSError("disk full")
            return real_move(src, dst)

        with patch.object(jav_scraper, "_move_no_clobber", flaky), self.assertRaises(OSError):
            run(jav_scraper.scrape_movie(video, self.out))
        self.assertEqual((self.dest / "IPX-123-poster.jpg").read_bytes(), b"P")
        self.assertFalse((self.dest / "IPX-123.nfo").exists())
        self.assertFalse((self.dest / "IPX-123-thumb.jpg").exists())
        self.assertTrue(video.exists())


class _FakeResponse:
    def __init__(self, status, body, error=None):
        self.status, self.body, self.error = status, body, error
        self.content = self

    async def __aenter__(self):
        if self.error:
            raise self.error
        return self

    async def __aexit__(self, *exc):
        return False

    async def iter_chunked(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]


def _fake_session(status=200, body=b"", error=None):
    class Session:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, **kwargs):
            return _FakeResponse(status, body, error)
    return Session


class DownloadFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir())
        self.dest = Path(self._tmp.name) / "poster.jpg"

    def tearDown(self):
        self._tmp.cleanup()

    def download(self, **kwargs):
        with patch.object(jav_scraper.aiohttp, "ClientSession", _fake_session(**kwargs)):
            return run(jav_scraper._download_file("https://example.test/c.jpg", self.dest))

    def test_valid_images_are_written(self):
        for body in (JPEG, b"\x89PNG\r\n\x1a\n" + b"\0" * 2000, b"RIFF\0\0\0\0WEBP" + b"\0" * 2000, b"GIF89a" + b"\0" * 2000):
            with self.subTest(magic=body[:4]):
                self.dest.unlink(missing_ok=True)
                self.assertTrue(self.download(body=body))
                self.assertEqual(self.dest.read_bytes(), body)

    def test_network_errors_return_false(self):
        for error in (asyncio.TimeoutError(), jav_scraper.aiohttp.ClientError("boom"), OSError("reset")):
            with self.subTest(error=type(error).__name__):
                self.assertFalse(self.download(error=error))
                self.assertFalse(self.dest.exists())

    def test_non_image_or_tiny_body_is_rejected(self):
        for status, body in ((200, b"<html>blocked</html>" * 100), (200, b"\xff\xd8\xff" + b"\0" * 100),
                             (200, b""), (404, JPEG)):
            with self.subTest(status=status, body=body[:8]):
                self.assertFalse(self.download(status=status, body=body))
                self.assertFalse(self.dest.exists())

    def test_scrape_survives_failed_cover_download(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR") or tempfile.gettempdir()) as tmp:
            video = Path(tmp) / "IPX-123.mp4"
            video.write_bytes(b"v")

            async def fake_fetch(code):
                return good_meta(code)

            with patch.object(jav_scraper, "fetch_metadata", fake_fetch), \
                    patch.object(jav_scraper.aiohttp, "ClientSession", _fake_session(error=asyncio.TimeoutError())):
                result = run(jav_scraper.scrape_movie(video, Path(tmp) / "out"))
            dest = Path(result["save_dir"])
            self.assertTrue((dest / "IPX-123.mp4").is_file())
            self.assertEqual(result["images"]["poster"], "")
            self.assertFalse((dest / "IPX-123-poster.jpg").exists())
            self.assertFalse((dest / "IPX-123-thumb.jpg").exists())


class ConcurrentScrapeTests(_Base):
    def test_same_movie_scraped_twice_concurrently(self):
        first = self.make("a/IPX-123.mp4", b"first")
        second = self.make("b/IPX-123.mp4", b"second")

        async def slow_download(url, dest):
            await asyncio.sleep(0.05)
            dest.write_bytes(JPEG)
            return True

        async def both():
            return await asyncio.gather(jav_scraper.scrape_movie(first, self.out),
                                        jav_scraper.scrape_movie(second, self.out), return_exceptions=True)

        with patch.object(jav_scraper, "_download_file", slow_download):
            results = run(both())
        ok = [r for r in results if isinstance(r, dict)]
        errors = [r for r in results if isinstance(r, BaseException)]
        self.assertEqual(len(ok), 1, results)
        self.assertEqual(len(errors), 1, results)
        self.assertIsInstance(errors[0], FileExistsError)
        winner = first if ok[0]["source_path"] == str(first) else second
        loser = second if winner is first else first
        self.assertEqual((self.dest / "IPX-123.mp4").read_bytes(), b"first" if winner is first else b"second")
        self.assertTrue((self.dest / "IPX-123.nfo").is_file())
        self.assertEqual((self.dest / "IPX-123-poster.jpg").read_bytes(), JPEG)
        self.assertTrue((self.dest / "IPX-123-thumb.jpg").is_file())
        self.assertTrue(loser.exists())
        self.assertEqual(jav_scraper._DEST_LOCKS, {})

    def test_lock_is_held_through_video_move(self):
        video = self.make("IPX-123.mp4")
        seen = []
        real_move = jav_scraper._move_no_clobber

        def move(src, dst):
            key = os.path.normcase(str(self.dest.resolve()))
            entry = jav_scraper._DEST_LOCKS.get(key)
            seen.append(bool(entry and entry[1].locked()))
            return real_move(src, dst)

        with patch.object(jav_scraper, "_move_no_clobber", move):
            run(jav_scraper.scrape_movie(video, self.out))
        self.assertTrue(seen and all(seen))


class CodeFallbackTests(_Base):
    def test_folder_fallback_uses_immediate_parent_only(self):
        video = self.make("ABP-111/misc/video.mp4")
        with self.assertRaises(ValueError):
            run(jav_scraper.scrape_movie(video, self.out))
        self.assertEqual(self.fetched, [])
        self.assertTrue(video.exists())

    def test_folder_fallback_from_parent_name(self):
        video = self.make("IPX-123/video.mp4")
        result = run(jav_scraper.scrape_movie(video, self.out))
        self.assertEqual(self.fetched, ["IPX-123"])
        self.assertEqual(Path(result["video_path"]), self.dest / "IPX-123.mp4")


if __name__ == "__main__":
    unittest.main()
